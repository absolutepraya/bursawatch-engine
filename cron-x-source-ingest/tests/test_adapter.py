from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cron-x-source-ingest" / "bin"))
from adapter import _item, endpoints, plan_legacy_cursor_seed, run_once
import runner
from runner import format_fatal, format_heartbeat, process_pending

sys.path.insert(0, str(ROOT / "cron-x-account-watch" / "bin"))
from config import REVIEWED_PUBLISHERS, load_watch_config
from models import DiscordChannel, PostKind, SourceMedia, SourcePost
import pipeline_owner
import state
from compatible_catalog_transition import _require_x_transition_chain
import compatible_catalog_transition as x_transition
from source_ingest import IntakeBlocked

NOW = datetime(2026, 9, 24, tzinfo=timezone.utc)


@pytest.fixture
def fresh_catalog(monkeypatch):
    configured = load_watch_config(ROOT / "cron-x-account-watch/config/watches.json")
    enabled = {"kutekians", "rickyho1989", "writingtorch", "arvinhonami", "doktermarket", "txthariansaham", "aldotjahjadi8", "kobeissiletter"}
    profiles = tuple(replace(p, enabled=p.id in enabled, source="rsshub") for p in configured.profiles)
    rows = [{
        "platform": "x", "endpoint_id": f"x:{p.handle.casefold()}",
        "publisher_id": REVIEWED_PUBLISHERS[p.id], "address": p.handle, "provider_id": None,
        "capability_id": capability, "verification_status": "verified",
        "enabled": p.enabled and capability in {"company_news", "macro_news"},
    } for p in profiles for capability in ("company_news", "macro_news", "swing_chart_context")]
    rows.sort(key=lambda row: (row["endpoint_id"], row["capability_id"]))
    digest = hashlib.sha256(x_transition._canonical(rows)).hexdigest()
    monkeypatch.setattr(x_transition, "REVIEWED_PROJECTION_SHA256", digest)
    return {"revision": 8, "subscriptions": rows}, profiles


def test_fresh_revision_eight_bootstraps_without_historical_output(tmp_path, fresh_catalog):
    snapshot, profiles = fresh_catalog
    inbox = Inbox()
    root = tmp_path / "fresh"
    def fetch(profile, **_kwargs):
        return [SourcePost(profile.id, "10", f"https://x.com/{profile.handle}/status/10", NOW,
                           "<p>Market</p>", PostKind.NORMAL, None, None, (), ())]
    result = run_once(snapshot, profiles, root, inbox, NOW, fetch_profile=fetch)
    assert len(result) == 8 and all(row["status"] == "bootstrapped" for row in result)
    assert inbox.events == []
    marker = json.loads((root / "catalog-revision.json").read_text())
    assert marker["generation"]["mode"] == "future_only"
    assert not (root / "catalog-transitions").exists()
    assert all(row["accepted"] == 0 for row in run_once(snapshot, profiles, root, inbox, NOW, fetch_profile=fetch))


@pytest.mark.parametrize("existing", ["cursor", "unrelated", "legacy_marker"])
def test_fresh_generation_never_adopts_existing_state(tmp_path, fresh_catalog, existing):
    snapshot, profiles = fresh_catalog
    if existing == "cursor":
        (tmp_path / "x-kutekians").mkdir()
        (tmp_path / "x-kutekians/cursor.json").write_text('{"anchor":"10"}')
    elif existing == "legacy_marker":
        (tmp_path / "catalog-revision.json").write_text('{"revision":8}')
    else:
        (tmp_path / "unexpected").write_text("retained")
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(IntakeBlocked):
        run_once(snapshot, profiles, tmp_path, Inbox(), NOW, fetch_profile=lambda *_a, **_k: [])
    assert before == {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_fresh_generation_rejects_changed_projection_and_future_revision(tmp_path, fresh_catalog):
    snapshot, profiles = fresh_catalog
    changed = json.loads(json.dumps(snapshot))
    changed["subscriptions"][0]["settings"] = {"changed": True}
    for candidate in (changed, dict(snapshot, revision=9)):
        with pytest.raises(IntakeBlocked):
            run_once(candidate, profiles, tmp_path, Inbox(), NOW, fetch_profile=lambda *_a, **_k: [])
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("tamper", ["digest", "version", "permission", "journal", "revision"])
def test_fresh_generation_revalidates_its_frozen_proof(tmp_path, fresh_catalog, tamper):
    snapshot, profiles = fresh_catalog
    run_once(snapshot, profiles, tmp_path, Inbox(), NOW, fetch_profile=lambda *_a, **_k: [])
    marker = tmp_path / "catalog-revision.json"
    record = json.loads(marker.read_text())
    if tamper == "digest":
        record["generation"]["projection_sha256"] = "0" * 64
    elif tamper == "version":
        record["generation"]["version"] = 2
    elif tamper == "permission":
        marker.chmod(0o644)
    elif tamper == "journal":
        (tmp_path / "catalog-transitions").mkdir(mode=0o700)
    else:
        snapshot = dict(snapshot, revision=9)
    marker.write_text(json.dumps(record))
    with pytest.raises(IntakeBlocked):
        run_once(snapshot, profiles, tmp_path, Inbox(), NOW, fetch_profile=lambda *_a, **_k: [])


def test_fresh_generation_rejects_symlinked_root(tmp_path, fresh_catalog):
    snapshot, profiles = fresh_catalog
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    root = tmp_path / "link"
    root.symlink_to(target, target_is_directory=True)
    with pytest.raises(IntakeBlocked):
        run_once(snapshot, profiles, root, Inbox(), NOW, fetch_profile=lambda *_a, **_k: [])
    assert list(target.iterdir()) == []


def test_fresh_generation_resumes_after_hard_crash_before_marker_link(tmp_path, fresh_catalog):
    snapshot, profiles = fresh_catalog
    root = tmp_path / "fresh"
    code = """
import os, sys, json
from pathlib import Path
import compatible_catalog_transition as transition
transition.os.link = lambda *_args: os._exit(77)
transition._write_fresh_generation_marker(Path(sys.argv[1]), json.loads(sys.argv[2]))
"""
    record = x_transition._fresh_generation_record(8, snapshot, profiles)
    result = subprocess.run([sys.executable, "-c", code, str(root), json.dumps(record)],
                            env=dict(os.environ, PYTHONPATH=str(ROOT / "cron-x-source-ingest/bin")),
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 77, result.stderr
    assert list(root.iterdir()) == []
    assert len(list(tmp_path.glob(".x-generation-*"))) == 1
    outcomes = run_once(snapshot, profiles, root, Inbox(), NOW, fetch_profile=lambda *_a, **_k: [])
    assert len(outcomes) == 8
    assert json.loads((root / "catalog-revision.json").read_text()) == record


def test_x_revision_eight_requires_both_completed_journal_edges(tmp_path):
    root = tmp_path / "source"
    directory = root / "catalog-transitions"
    directory.mkdir(parents=True, mode=0o700)
    projection_hash = "877e8fce0e374dc2c94e876455d10087298ff837071d82c19d059e0450bef3d3"
    for start, end in ((5, 7), (7, 8)):
        metadata = {"reason": "Reviewed unchanged X reader projection."}
        if start == 7:
            metadata = {"transition_type": "x-compatible-catalog-transition", "projection_sha256": projection_hash,
                        "prior_catalog_sha256": "a" * 64, "target_catalog_sha256": "b" * 64, "watch_config_revision": 9,
                        "reason": "The complete effective X subscription projection is unchanged across catalog revisions 7 and 8."}
        plan = {"version": 1, "status": "preview", "apply": False, "state_root": str(root),
                "transition_path": str(directory / f"{start}-to-{end}.json"), "from_revision": start,
                "to_revision": end, "state_files": {}, "seeds": [], "revision_only": True, "metadata": metadata}
        path = directory / f"{start}-to-{end}.json"
        path.write_text(json.dumps({"version": 1, "status": "complete", "plan": plan, "seeded_endpoints": []}))
        path.chmod(0o600)
    _require_x_transition_chain(root, 8)
    path = directory / "7-to-8.json"
    journal = json.loads(path.read_text())
    journal["status"] = "applying"
    path.write_text(json.dumps(journal))
    with pytest.raises(IntakeBlocked):
        _require_x_transition_chain(root, 8)
    _require_x_transition_chain(root, 7, allow_in_progress_edge=True)


def test_x_catalog_transition_preview_and_apply_preserve_cursor_bytes(tmp_path, monkeypatch):
    root = tmp_path / "source"
    directory = root / "catalog-transitions"
    directory.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    (root / "catalog-revision.json").write_text('{"revision":7}')
    marker = root / "catalog-revision.json"
    marker.chmod(0o600)
    prior_path = directory / "5-to-7.json"
    legacy_plan = {
        "version": 1, "status": "preview", "apply": False, "state_root": str(root),
        "transition_path": str(prior_path), "from_revision": 5, "to_revision": 7,
        "state_files": {}, "seeds": [], "metadata": {"reason": "Reviewed unchanged X projection across catalog revisions."},
        "revision_only": True,
    }
    prior_path.write_text(json.dumps({"version": 1, "status": "complete", "plan": legacy_plan, "seeded_endpoints": []}))
    prior_path.chmod(0o600)
    profile_config = load_watch_config(ROOT / "cron-x-account-watch/config/watches.json")
    enabled_ids = {"kutekians", "rickyho1989", "writingtorch", "arvinhonami", "doktermarket", "txthariansaham", "aldotjahjadi8", "kobeissiletter"}
    profiles = tuple(replace(profile, enabled=profile.id in enabled_ids) for profile in profile_config.profiles)
    monkeypatch.setattr(x_transition, "load_watch_config_for_run", lambda: SimpleNamespace(revision=9, config=SimpleNamespace(profiles=profiles)))
    rows = [{
        "platform": "x", "endpoint_id": f"x:{profile.handle.casefold()}",
        "publisher_id": REVIEWED_PUBLISHERS[profile.id], "address": profile.handle, "provider_id": None,
        "capability_id": capability, "verification_status": "verified",
        "enabled": profile.id in enabled_ids and capability in {"company_news", "macro_news"},
    } for profile in profiles for capability in ("company_news", "macro_news", "swing_chart_context")]
    rows.sort(key=lambda row: (row["endpoint_id"], row["capability_id"]))
    projection_hash = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    monkeypatch.setattr(x_transition, "REVIEWED_PROJECTION_SHA256", projection_hash)
    prior = {"revision": 7, "subscriptions": rows}
    target = {"revision": 8, "subscriptions": rows}
    cursor = root / "x-writingtorch" / "cursor.json"
    cursor.parent.mkdir(mode=0o700)
    cursor_bytes = b'{"initialized":true,"anchor":"2105222314002677829","position":null}'
    cursor.write_bytes(cursor_bytes)
    cursor.chmod(0o600)

    plan = x_transition.preview(prior, target, root)
    assert plan["projection_sha256"] == projection_hash
    assert cursor.read_bytes() == cursor_bytes
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    assert x_transition.apply(plan, prior, target, root)["status"] == "applied"
    assert json.loads(marker.read_text()) == {"revision": 8}
    assert cursor.read_bytes() == cursor_bytes
    x_transition.require_catalog_revision(root, 8, lambda *_args: None)


def test_x_source_heartbeat_reports_empty_runs_and_warns_on_pending_work():
    clean = format_heartbeat(NOW, {"source": [{"endpoint_id": "x:kutekians", "status": "empty", "accepted": 0}], "work": []})
    assert clean == "🫀 bursawatch-x-source-ingest · 07:00 WIB · endpoints=1 accepted=0 work=0 pending=0"

    degraded = format_heartbeat(NOW, {
        "source": [{"endpoint_id": "x:kutekians", "status": "blocked", "accepted": 0}],
        "work": [{"status": "retry"}],
    })
    assert degraded == "🫀 bursawatch-x-source-ingest · 07:00 WIB · endpoints=1 accepted=0 work=1 pending=1 ⚠️"
    assert format_fatal(NOW) == "❌ bursawatch-x-source-ingest · 07:00 WIB · failed: source processing failed"


def test_group_capabilities_select_one_reviewed_x_endpoint():
    profile = replace(next(item for item in load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles if item.id == "wavetiga"), enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    publisher_id = REVIEWED_PUBLISHERS[profile.id]
    snapshot = {"revision": 17, "subscriptions": [
        {"platform": "x", "endpoint_id": endpoint_id, "publisher_id": publisher_id,
         "address": profile.handle, "provider_id": None, "capability_id": capability,
         "verification_status": "verified", "enabled": True}
        for capability in ("company_news", "macro_news", "swing_chart_context")
    ]}
    selected, by_endpoint = endpoints(snapshot, (profile,))
    assert set(selected) == {endpoint_id}
    assert selected[endpoint_id]["capabilities"] == {"company_news", "macro_news", "swing_chart_context"}
    assert selected[endpoint_id]["publisher_id"] == publisher_id
    assert by_endpoint[endpoint_id].id == profile.id


def test_group_and_legacy_work_are_claimed_by_one_x_owner_handler():
    class WorkInbox:
        def claim(self, pipelines, limit):
            assert set(pipelines) == {"x_post_route", "company_news", "macro_news"}
            return [{"work_key": name, "lease_token": name, "pipeline_id": name} for name in pipelines]
        def begin(self, key, token):
            return True
        def settle(self, key, token, success, error_code=None):
            assert success and error_code is None
            return {"status": "done"}

    seen = []
    results = process_pending(WorkInbox(), handler=lambda item: seen.append(item["pipeline_id"]))
    assert set(seen) == {"x_post_route", "company_news", "macro_news"}
    assert all(item["status"] == "done" for item in results)


@pytest.mark.parametrize("outcome", ["suppressed_ineligible", "analysis_failed"])
def test_owner_handler_acknowledges_previously_terminal_group_work(monkeypatch, outcome):
    calls = []
    def fake_run(argv, **kwargs):
        calls.append(kwargs["input"])
        return SimpleNamespace(returncode=0, stdout=json.dumps({"outcome": outcome}))
    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    runner._owner_handler({"pipeline_id": "x_post_route"})
    assert len(calls) == 1


def test_route_group_handoff_is_acknowledged_once_with_fake_owner(monkeypatch):
    class WorkInbox:
        def __init__(self):
            self.begins = []
            self.settles = []

        def claim(self, pipelines, limit):
            assert set(pipelines) == {"x_post_route", "company_news", "macro_news"}
            assert limit == 20
            return [{
                "work_key": "stable-work-key",
                "effect_key": "stable-work-key",
                "lease_token": "fake-lease",
                "pipeline_id": "x_post_route",
                "dispatch_context": {
                    "dispatch_group": "x_post_route",
                    "subscriptions": [
                        {"capability_id": "company_news"},
                        {"capability_id": "macro_news"},
                        {"capability_id": "swing_chart_context"},
                    ],
                },
            }]

        def begin(self, key, token):
            self.begins.append((key, token))
            return True

        def settle(self, key, token, success, error_code=None):
            self.settles.append((key, token, success, error_code))
            return {"status": "done"}

    owner_inputs = []

    def fake_run(argv, **kwargs):
        owner_inputs.append(json.loads(kwargs["input"]))
        return SimpleNamespace(returncode=0, stdout='{"outcome":"accepted"}')

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    inbox = WorkInbox()
    results = process_pending(inbox, handler=runner._owner_handler)

    assert results == [{"work_key": "stable-work-key", "status": "done"}]
    assert inbox.begins == [("stable-work-key", "fake-lease")]
    assert inbox.settles == [("stable-work-key", "fake-lease", True, None)]
    assert len(owner_inputs) == 1
    assert owner_inputs[0]["pipeline_id"] == "x_post_route"


class Inbox:
    def __init__(self, capabilities=("company_news",)):
        self.events = []
        self.revisions = []
        self.capabilities = capabilities
        self.work_status = "pending"
    def accept(self, event):
        self.events.append(event)
        identity = [event[key] for key in ("platform", "endpoint_id", "provider_event_id")]
        return {"event_key": hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest(), "version": 1, "duplicate": False, "work_keys": []}
    def revise(self, event_key, event, kind, revision_id, reason, *, expected_pending_version=None):
        for index, (key, saved, saved_kind, identity, _) in enumerate(self.revisions):
            if key == event_key and identity == revision_id:
                assert saved == event and saved_kind == kind
                return {"event_key":event_key,"version":index+2,"duplicate":True,"work_keys":[]}
        self.revisions.append((event_key, event, kind, revision_id, reason))
        return {"event_key": event_key, "version": 1+sum(row[0] == event_key for row in self.revisions), "duplicate": False, "work_keys": []}
    def inspect(self, event_key):
        event = next(event for event in self.events if hashlib.sha256(json.dumps([event[field] for field in ("platform","endpoint_id","provider_event_id")], separators=(",",":")).encode()).hexdigest() == event_key)
        versions = [{"version":1,"kind":"original","envelope":event}]
        for key, revised, kind, revision_id, reason in self.revisions:
            if key == event_key:
                versions.append({"version":len(versions)+1,"kind":kind,"revision_id":revision_id,"envelope":revised})
        return {"event": {"event_key": event_key,"versions":versions}, "work": [{"version":len(versions),"status":self.work_status,"capability_id":capability} for capability in self.capabilities]}


class MediaStore:
    def __init__(self):
        self.uploads = []
    def upload(self, key, data, *, kind, content_type, filename):
        self.uploads.append((key, data, kind, content_type, filename))
        return {"ref": "20000000-0000-4000-8000-000000000001", "sha256": hashlib.sha256(data).hexdigest(), "kind": kind, "content_type": content_type, "size_bytes": len(data), "filename": filename, "durable": True}
    def download(self, ref):
        assert ref == "20000000-0000-4000-8000-000000000001"
        data = self.uploads[-1][1]
        return SimpleNamespace(data=data, content_type="image/jpeg", kind="image", sha256=hashlib.sha256(data).hexdigest())


def fake_image_prepare(post, root):
    from vision_media import VisionAsset, VisionBundle
    directory = root / post.profile_id / post.post_id
    directory.mkdir(parents=True)
    assets = []
    media = [("tweet", item) for item in post.media] + [("quoted_tweet", item) for item in post.quoted_media]
    seen = set()
    for role, source in media:
        if source.url in seen:
            continue
        seen.add(source.url)
        path = directory / f"{len(assets)}.jpg"
        path.write_bytes(b"\xff\xd8\xffimage")
        assets.append(VisionAsset(role, post.post_id, source.index, path))
    return VisionBundle(directory, tuple(assets), 0)


def test_x_parser_identity_and_future_only_ingest(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    row = {"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}
    snapshot = {"revision": 3, "subscriptions": [row]}
    post = lambda identity: SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, "<p>Market</p>", PostKind.NORMAL, None, None, (), ())
    posts = [post("10")]
    inbox = Inbox()
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]["status"] == "bootstrapped"
    posts.append(post("11"))
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]["accepted"] == 1
    assert inbox.events[0]["payload"]["post"]["content_html"] == "<p>Market</p>"
    assert inbox.events[0]["provider_event_id"] == "11"


def test_direct_x_bootstrap_records_profile_head_without_fetching_visible_posts(tmp_path):
    profile = replace(
        load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0],
        enabled=True,
        source="direct_x",
    )
    endpoint_id = f"x:{profile.handle.casefold()}"
    row = {
        "platform": "x",
        "endpoint_id": endpoint_id,
        "publisher_id": REVIEWED_PUBLISHERS[profile.id],
        "address": profile.handle,
        "provider_id": None,
        "capability_id": "company_news",
        "verification_status": "verified",
        "enabled": True,
    }
    snapshot = {"revision": 3, "subscriptions": [row]}
    fetched_after = []
    head_reads = []
    post = lambda identity: SourcePost(
        profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}",
        NOW, "Market", PostKind.NORMAL, None, None, (), (),
    )

    def fetch_profile(_profile, *, after_id):
        fetched_after.append(after_id)
        return [post("100"), post("101")] if after_id == "99" else [post("101")]

    def fetch_head(_profile):
        head_reads.append(_profile.id)
        return "100"

    inbox = Inbox()
    first = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=fetch_profile, fetch_direct_x_head=fetch_head)
    cursor = json.loads((tmp_path / endpoint_id.replace(":", "-") / "cursor.json").read_text())
    assert first == [{"endpoint_id": endpoint_id, "status": "bootstrapped", "accepted": 0}]
    assert cursor["anchor"] == "100"
    assert fetched_after == []

    second = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=fetch_profile, fetch_direct_x_head=fetch_head)
    assert second[0]["accepted"] == 1
    assert head_reads == [profile.id]
    assert fetched_after == ["100"]
    assert [event["provider_event_id"] for event in inbox.events] == ["101"]


def test_hybrid_source_passes_prior_anchor_to_shared_fetcher(tmp_path):
    profile = replace(
        load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0],
        enabled=True, source="hybrid",
    )
    endpoint_id = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{
        "platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians",
        "address": profile.handle, "provider_id": None, "capability_id": "company_news",
        "verification_status": "verified", "enabled": True,
    }]}
    calls = []
    post = lambda identity: SourcePost(
        profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}",
        NOW, "Market", PostKind.NORMAL, None, None, (), (),
    )
    def fetch(_profile, *, after_id):
        calls.append(after_id)
        return [post("10")] if after_id is None else [post("10"), post("11")]

    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=fetch)
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=fetch)

    assert calls == [None, "10"]
    assert [event["provider_event_id"] for event in inbox.events] == ["11"]


def test_x_legacy_seed_proves_numeric_boundary_even_when_anchor_left_page(tmp_path, monkeypatch):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    endpoint = {"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "catalog_revision": 3}
    legacy_path = tmp_path / "synthetic-snapshot" / "x.json"
    legacy_path.parent.mkdir()
    legacy_path.write_text(json.dumps({"profiles": {profile.id: {"cursor": "10"}}, "outbox": [], "deliveries": []}))
    state_root = tmp_path / "synthetic-snapshot" / "new"
    with pytest.raises(Exception, match="selected legacy profile"):
        plan_legacy_cursor_seed(legacy_path, state_root, {**endpoint, "address": "wrong"}, profile, 3)
    preview = plan_legacy_cursor_seed(legacy_path, state_root, endpoint, profile, 3)
    assert preview["status"] == "preview"
    monkeypatch.setenv("BURSAWATCH_ALLOW_LEGACY_CURSOR_SEED_APPLY", "1")
    plan = plan_legacy_cursor_seed(legacy_path, state_root, endpoint, profile, 3, apply=True, expected_plan=preview)
    row = {"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}
    snapshot = {"revision": 3, "subscriptions": [row]}
    post = lambda identity: SourcePost(profile.id, str(identity), f"https://x.com/{profile.handle}/status/{identity}", NOW, "text", PostKind.NORMAL, None, None, (), ())
    inbox = Inbox()
    result = run_once(snapshot, (profile,), state_root, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: [post(9), post(11)])[0]
    assert result["accepted"] == 1
    assert [event["provider_event_id"] for event in inbox.events] == ["11"]
    cursor = json.loads((state_root / endpoint_id.replace(":", "-") / "cursor.json").read_text())
    assert cursor["legacy_seed"]["legacy_state_sha256"] == plan["legacy_state_sha256"]


@pytest.mark.parametrize("profile_id", ["rickyho1989", "insidertracker"])
def test_x_legacy_seed_uses_stable_profile_id_when_handle_differs(tmp_path, profile_id):
    profile = replace(
        next(item for item in load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles if item.id == profile_id),
        enabled=True,
    )
    endpoint_id = f"x:{profile.handle.casefold()}"
    publisher_id = REVIEWED_PUBLISHERS[profile.id]
    endpoint = {
        "platform": "x",
        "endpoint_id": endpoint_id,
        "publisher_id": publisher_id,
        "address": profile.handle,
        "provider_id": None,
        "catalog_revision": 3,
    }
    row = {
        **{key: value for key, value in endpoint.items() if key != "catalog_revision"},
        "capability_id": "company_news",
        "verification_status": "verified",
        "enabled": True,
    }
    selected, _ = endpoints({"revision": 3, "subscriptions": [row]}, (profile,))
    assert endpoint_id in selected

    legacy_path = tmp_path / profile.id / "legacy.json"
    legacy_path.parent.mkdir()
    legacy_path.write_text(json.dumps({"profiles": {profile.id: {"cursor": "10"}}, "outbox": [], "deliveries": []}))
    preview = plan_legacy_cursor_seed(legacy_path, tmp_path / profile.id / "new", endpoint, profile, 3)
    assert preview["status"] == "preview"


def test_x_rejects_unverified_catalog(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    row = {"platform": "x", "endpoint_id": f"x:{profile.handle.casefold()}", "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "pending", "enabled": True}
    with pytest.raises(Exception):
        endpoints({"revision": 3, "subscriptions": [row]}, (profile,))


def test_full_rsshub_page_without_old_anchor_blocks_unseen_gap(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    row = {"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}
    snapshot = {"revision": 3, "subscriptions": [row]}
    post = lambda identity: SourcePost(profile.id, str(identity), f"https://x.com/{profile.handle}/status/{identity}", NOW, "text", PostKind.NORMAL, None, None, (), ())
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: [post(10)])
    # The old anchor has already fallen off a saturated RSSHub page. Treat
    # the missing interval as unknown even though all returned IDs are newer.
    full_page = [post(identity) for identity in range(11, 11 + profile.max_items_per_poll)]
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: full_page)
    assert result == [{"endpoint_id": endpoint_id, "status": "blocked", "reason": "page_truncated"}]
    cursor = json.loads((tmp_path / endpoint_id.replace(":", "-") / "cursor.json").read_text())
    assert cursor["anchor"] == "10"
    assert inbox.events == []


def test_x_media_upload_is_durable_and_payload_keeps_no_media_locator(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    row = {"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}
    snapshot = {"revision": 3, "subscriptions": [row]}
    url = "https://pbs.twimg.com/media/chart.jpg"
    make_post = lambda identity, media=(): SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, f"<p>Market</p><img src='{url}'>" if media else "<p>Market</p>", PostKind.NORMAL, None, None, tuple(media), ())
    posts = [make_post("10", (SourceMedia(url, 0),))]
    inbox = Inbox()
    store = MediaStore()
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts, media_store=store, media_preparer=fake_image_prepare)[0]["status"] == "bootstrapped"
    assert store.uploads == []
    posts.append(make_post("11", (SourceMedia(url, 0),)))
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts, media_store=store, media_preparer=fake_image_prepare)[0]
    assert result["accepted"] == 1
    assert store.uploads[0][0] == f"x:{endpoint_id}:11:attachment:0"
    event = inbox.events[0]
    assert event["provider_event_id"] == "11"
    assert event["media_refs"][0]["ref"] == "20000000-0000-4000-8000-000000000001"
    assert "pbs.twimg.com" not in json.dumps(event["payload"])
    assert event["payload"]["post"]["media"][0]["media_ref_id"] == event["media_refs"][0]["ref"]


@pytest.mark.parametrize("failure", ["video", "fetch", "upload", "no_store"])
def test_news_media_failure_accepts_text_and_unblocks_later_posts(tmp_path, failure):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    row = {"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}
    snapshot = {"revision": 3, "subscriptions": [row]}
    post = lambda identity, media=(): SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, "Video post", PostKind.NORMAL, None, None, tuple(media), ())
    posts = [post("10")]
    inbox = Inbox()
    store = MediaStore()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    media_url = "https://video.twimg.com/ext_tw_video/11/pu/vid/avc1/480x270/video.mp4" if failure == "video" else "https://pbs.twimg.com/media/image.jpg"
    posts.append(post("11", (SourceMedia(media_url, 0),)))
    posts.append(post("12"))
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("unavailable")
    if failure == "upload":
        store.upload = unavailable
    prepare = unavailable if failure == "fetch" else fake_image_prepare
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts, media_store=None if failure == "no_store" else store, media_preparer=prepare)[0]
    assert result["accepted"] == 2
    cursor = json.loads((tmp_path / endpoint_id.replace(":", "-") / "cursor.json").read_text())
    assert cursor["anchor"] == "12"
    assert store.uploads == []
    event = inbox.events[0]
    assert event["media_required"] is False
    assert event["media_refs"] == []
    assert event["payload"]["post"]["media"] == []
    assert media_url not in json.dumps(event)
    converted, refs = pipeline_owner._posts(profile, event)
    assert converted[-1].content_html == "Video post"
    assert refs == {}


@pytest.mark.parametrize("settings", [
    {"BURSAWATCH_SOURCE_MEDIA_URL": "http://127.0.0.1:9130"},
    {"BURSAWATCH_SOURCE_MEDIA_UPLOAD_TOKEN_FILE": "/unavailable/token"},
    {"BURSAWATCH_SOURCE_MEDIA_URL": "invalid-url", "BURSAWATCH_SOURCE_MEDIA_UPLOAD_TOKEN_FILE": "/unavailable/token"},
])
def test_unavailable_media_configuration_does_not_abort_text_intake(monkeypatch, settings):
    for name in ("BURSAWATCH_SOURCE_MEDIA_URL", "BURSAWATCH_SOURCE_MEDIA_UPLOAD_TOKEN_FILE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert runner._media_client() is None


@pytest.mark.parametrize("source_text", ["KPIG: support 100, target 120", "BBCA buy area 8000, TP 9000, SL 7800"])
def test_swing_media_failure_still_holds_cursor(tmp_path, source_text):
    profile = replace(next(p for p in load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles if p.id == "writingtorch"), enabled=True)
    profile = replace(profile, discord_channels=profile.discord_channels + (DiscordChannel("id_stocks_swing", "123", "Swing"),))
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": "x:writingtorch", "publisher_id": "x-writingtorch", "address": profile.handle, "provider_id": None, "capability_id": "swing_chart_context", "verification_status": "verified", "enabled": True}]}
    post = lambda identity, media=(): SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, source_text, PostKind.NORMAL, None, None, tuple(media), ())
    posts = [post("10")]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(post("11", (SourceMedia("https://pbs.twimg.com/media/chart.jpg", 0),)))
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]
    assert result["reason"] == "media_blocked"
    assert inbox.events == []
    assert json.loads((tmp_path / "x-writingtorch/cursor.json").read_text())["anchor"] == "10"


@pytest.mark.parametrize("swing_enabled", [False, True])
@pytest.mark.parametrize("source_text, known_news", [("BBCA buy area 8000, TP 9000, SL 7800", False), ("IHSG technical chart shows broad market support", True)])
def test_mixed_profile_fallback_uses_effective_swing_subscription(tmp_path, swing_enabled, source_text, known_news):
    profile = replace(next(p for p in load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles if p.id == "doktermarket"), enabled=True)
    endpoint = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [
        {"platform": "x", "endpoint_id": endpoint, "publisher_id": REVIEWED_PUBLISHERS[profile.id],
         "address": profile.handle, "provider_id": None, "capability_id": capability,
         "verification_status": "verified", "enabled": capability != "swing_chart_context" or swing_enabled}
        for capability in ("company_news", "macro_news", "swing_chart_context")
    ]}
    posts = [SourcePost(profile.id, "10", f"https://x.com/{profile.handle}/status/10", NOW, "Boundary", PostKind.NORMAL, None, None, (), ())]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(replace(posts[0], post_id="11", url=f"https://x.com/{profile.handle}/status/11",
                         content_html=source_text,
                         media=(SourceMedia("https://pbs.twimg.com/media/chart.jpg", 0),)))
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]
    if swing_enabled and not known_news:
        assert result["reason"] == "media_blocked"
        assert inbox.events == []
    else:
        assert result["accepted"] == 1
        assert inbox.events[0]["media_required"] is False


@pytest.mark.parametrize("failure", ["fetch", "upload", "unsupported", "invalid_asset"])
@pytest.mark.parametrize("failed_index", [0, 1])
@pytest.mark.parametrize("optional", [False, True])
def test_partial_media_preserves_healthy_source_identity_and_order(failure, failed_index, optional):
    profile = load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles[0]
    media = tuple(SourceMedia(f"https://pbs.twimg.com/media/{index}.jpg", index) for index in range(3))
    if failure == "unsupported":
        media = tuple(replace(item, url="https://video.twimg.com/clip.mp4") if item.index == failed_index else item for item in media)
    post = SourcePost(profile.id, "101", f"https://x.com/{profile.handle}/status/101", NOW, "MYOR earnings increased", PostKind.NORMAL, None, None, media, ())
    def prepare(source_post, root):
        bundle = fake_image_prepare(source_post, root)
        if failure == "fetch":
            bundle = replace(bundle, assets=tuple(asset for asset in bundle.assets if asset.index != failed_index), unavailable_count=1)
        if failure == "invalid_asset":
            next(asset for asset in bundle.assets if asset.index == failed_index).path.write_bytes(b"")
        return bundle
    class Store(MediaStore):
        def upload(self, key, data, **kwargs):
            if failure == "upload" and key.endswith(f":{failed_index}"):
                raise RuntimeError("isolated upload failure")
            result = super().upload(key, data, **kwargs)
            result["ref"] = f"20000000-0000-4000-8000-{int(key.rsplit(':', 1)[1]) + 1:012d}"
            return result
    store = Store()
    item = _item(post, f"x:{profile.handle.casefold()}", store, upload_media=True,
                 media_preparer=prepare, optional_media=optional)
    if not optional:
        assert item["media_refs"] == []
        assert item["media_required"] is True
        return
    healthy = [index for index in range(3) if index != failed_index]
    assert [ref["ref"] for ref in item["media_refs"]] == [f"20000000-0000-4000-8000-{index + 1:012d}" for index in healthy]
    assert [item["index"] for item in item["payload"]["post"]["media"]] == healthy
    assert item["payload"]["media_degraded"] is True
    assert item["media_required"] is False
    assert "pbs.twimg.com" not in json.dumps(item["payload"])


def test_partial_news_images_stay_frozen_when_failed_upload_recovers(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles[0], enabled=True)
    endpoint = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint,
        "publisher_id": REVIEWED_PUBLISHERS[profile.id], "address": profile.handle, "provider_id": None,
        "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    posts = [SourcePost(profile.id, "10", f"https://x.com/{profile.handle}/status/10", NOW, "Boundary", PostKind.NORMAL, None, None, (), ())]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(replace(posts[0], post_id="11", url=f"https://x.com/{profile.handle}/status/11", content_html="MYOR earnings increased",
                         media=(SourceMedia("https://pbs.twimg.com/media/a.jpg", 0),),
                         quoted_media=(SourceMedia("https://pbs.twimg.com/media/b.jpg", 0), SourceMedia("https://pbs.twimg.com/media/c.jpg", 1))))
    class Store(MediaStore):
        recovered = False
        def upload(self, key, data, **kwargs):
            if key.endswith(":1") and not self.recovered:
                raise RuntimeError("isolated upload failure")
            result = super().upload(key, data, **kwargs)
            result["ref"] = f"20000000-0000-4000-8000-{int(key.rsplit(':', 1)[1]) + 1:012d}"
            return result
    store = Store()
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts,
                    media_store=store, media_preparer=fake_image_prepare)[0]["accepted"] == 1
    event = inbox.events[0]
    assert len(event["media_refs"]) == 2
    assert event["payload"]["post"]["media"][0]["media_ref_id"].endswith("000000000001")
    assert event["payload"]["post"]["quoted_media"] == [{"index": 1, "media_ref_id": "20000000-0000-4000-8000-000000000003"}]
    assert event["payload"]["media_degraded"] is True
    frozen = json.dumps(event, sort_keys=True)
    uploads = list(store.uploads)
    store.recovered = True
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts,
                    media_store=store, media_preparer=fake_image_prepare)[0]["accepted"] == 0
    assert store.uploads == uploads
    assert inbox.revisions == []
    assert json.dumps(event, sort_keys=True) == frozen


def test_image_only_source_cannot_use_news_fallback(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles[0], enabled=True)
    endpoint = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    post = lambda identity, text, media=(): SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, text, PostKind.NORMAL, None, None, tuple(media), ())
    posts = [post("10", "Boundary")]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(post("11", "<br> ", (SourceMedia("https://pbs.twimg.com/media/image.jpg", 0),)))
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]
    assert result["reason"] == "media_blocked"
    assert inbox.events == []
    assert json.loads((tmp_path / endpoint.replace(":", "-") / "cursor.json").read_text())["anchor"] == "10"


def test_news_text_fallback_stays_frozen_when_media_recovers(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles[0], enabled=True)
    endpoint = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    post = lambda identity, text, media=(): SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, text, PostKind.NORMAL, None, None, tuple(media), ())
    posts = [post("10", "Boundary")]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(post("11", "MYOR earnings increased", (SourceMedia("https://pbs.twimg.com/media/image.jpg", 0),)))
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]["accepted"] == 1
    frozen = json.dumps(inbox.events[0], sort_keys=True)
    store = MediaStore()
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts, media_store=store, media_preparer=fake_image_prepare)[0]
    assert result["status"] == "accepted"
    assert result["accepted"] == 0
    assert inbox.revisions == []
    assert store.uploads == []
    assert json.dumps(inbox.events[0], sort_keys=True) == frozen
    # A genuine text edit still uses the existing correction handoff.
    posts[-1] = replace(posts[-1], content_html="MYOR earnings doubled")
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    assert len(inbox.revisions) == 1


def test_two_x_images_are_accepted_in_source_order(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    post = lambda identity, media=(): SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, "Two charts", PostKind.NORMAL, None, None, tuple(media), ())
    posts = [post("100")]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(post("101", (SourceMedia("https://pbs.twimg.com/media/a.jpg", 0), SourceMedia("https://pbs.twimg.com/media/b.jpg", 1))))
    class OrderedMediaStore(MediaStore):
        def upload(self, key, data, *, kind, content_type, filename):
            result = super().upload(key, data, kind=kind, content_type=content_type, filename=filename)
            result["ref"] = f"20000000-0000-4000-8000-{len(self.uploads):012d}"
            return result

    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts,
                      media_store=OrderedMediaStore(), media_preparer=fake_image_prepare)
    assert result[0]["status"] == "accepted"
    assert [item["media_ref_id"] for item in inbox.events[0]["payload"]["thread_posts"][-1]["media"]] == [item["ref"] for item in inbox.events[0]["media_refs"]]
    assert len(inbox.events[0]["media_refs"]) == 2
    assert json.loads((tmp_path / endpoint_id.replace(":", "-") / "cursor.json").read_text())["anchor"] == "101"


def test_self_chain_images_keep_post_and_authored_quoted_order():
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    url = lambda identity: f"https://x.com/{profile.handle}/status/{identity}"
    root = SourcePost(profile.id, "100", url("100"), NOW, "Root", PostKind.NORMAL, None, None,
                      (SourceMedia("https://pbs.twimg.com/media/root.jpg", 0),), ())
    child = SourcePost(profile.id, "101", url("101"), NOW, "Child", PostKind.REPLY, None, None,
                       (SourceMedia("https://pbs.twimg.com/media/child.jpg", 0),),
                       (SourceMedia("https://pbs.twimg.com/media/quoted.jpg", 0),), root.url)

    class OrderedMediaStore(MediaStore):
        def upload(self, key, data, *, kind, content_type, filename):
            result = super().upload(key, data, kind=kind, content_type=content_type, filename=filename)
            result["ref"] = f"20000000-0000-4000-8000-{len(self.uploads):012d}"
            return result

    item = _item(child, f"x:{profile.handle.casefold()}", OrderedMediaStore(), upload_media=True,
                 media_preparer=fake_image_prepare, thread_posts=(root, child))
    refs = [metadata["ref"] for metadata in item["media_refs"]]
    assert len(refs) == 3
    assert item["payload"]["thread_posts"][0]["media"][0]["media_ref_id"] == refs[0]
    assert item["payload"]["thread_posts"][1]["media"][0]["media_ref_id"] == refs[1]
    assert item["payload"]["thread_posts"][1]["quoted_media"][0]["media_ref_id"] == refs[2]


def test_repeated_source_image_url_uses_one_ref_and_one_thread_entry():
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    media = SourceMedia("https://pbs.twimg.com/media/chart.jpg", 0)
    post = SourcePost(profile.id, "101", f"https://x.com/{profile.handle}/status/101", NOW,
                      "One chart", PostKind.NORMAL, None, None, (media,), (media,))
    item = _item(post, f"x:{profile.handle.casefold()}", MediaStore(), upload_media=True,
                 media_preparer=fake_image_prepare)
    assert len(item["media_refs"]) == 1
    assert len(item["payload"]["thread_posts"][0]["media"]) == 1
    assert item["payload"]["thread_posts"][0]["quoted_media"] == []


def test_same_provider_post_edit_becomes_durable_source_revision(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    posts = [SourcePost(profile.id, "100", f"https://x.com/{profile.handle}/status/100", NOW, "Bootstrap", PostKind.NORMAL, None, None, (), ())]
    inbox = Inbox()
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]["status"] == "bootstrapped"
    posts.append(SourcePost(profile.id, "101", f"https://x.com/{profile.handle}/status/101", NOW, "First text", PostKind.NORMAL, None, None, (), ()))
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]["accepted"] == 1
    posts[-1] = replace(posts[-1], content_html="Corrected text")
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]["status"] != "blocked"
    assert len(inbox.revisions) == 1
    assert inbox.revisions[0][2] == "correction"
    assert inbox.revisions[0][1]["provider_event_id"] == "101"
    assert inbox.revisions[0][1]["payload"]["post"]["content_html"] == "Corrected text"
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    assert len(inbox.revisions) == 1


def test_x_correction_after_original_work_claim_stays_at_source_boundary(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    posts = [SourcePost(profile.id, "100", f"https://x.com/{profile.handle}/status/100", NOW, "Bootstrap", PostKind.NORMAL, None, None, (), ())]

    class CompletedInbox(Inbox):
        def inspect(self, event_key):
            result = super().inspect(event_key)
            for row in result["work"]:
                row["status"] = "done"
            return result

    inbox = CompletedInbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(SourcePost(profile.id, "101", f"https://x.com/{profile.handle}/status/101", NOW, "Original", PostKind.NORMAL, None, None, (), ()))
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts[-1] = replace(posts[-1], content_html="Edited")
    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    assert result[0]["status"] == "accepted"
    assert result[0]["corrections"] == [{"provider_event_id":"101","status":"deferred_frozen"}]
    assert inbox.revisions == []


@pytest.mark.parametrize("legacy", [False, True])
def test_media_outage_preserves_frozen_news_without_reuploading_legacy_media(tmp_path, legacy):
    from vision_media import VisionBundle

    profile = replace(load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    url = lambda identity: f"https://x.com/{profile.handle}/status/{identity}"
    posts = [SourcePost(profile.id, "100", url("100"), NOW, "Boundary", PostKind.NORMAL, None, None, (), ())]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(SourcePost(profile.id, "101", url("101"), NOW, "Original", PostKind.NORMAL, None, None, (SourceMedia("https://pbs.twimg.com/media/image.jpg", 0),), ()))
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts,
             media_store=MediaStore(), media_preparer=fake_image_prepare)
    cursor_path = tmp_path / endpoint_id.replace(":", "-") / "cursor.json"
    before = cursor_path.read_bytes()
    if legacy:
        index = cursor_path.parent / "accepted-events.json"
        records = json.loads(index.read_text())
        records["101"].pop("source_observation_hash")
        index.write_text(json.dumps(records))

    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts,
                      media_store=MediaStore(), media_preparer=lambda _post, root: VisionBundle(root, (), 1))

    assert result[0]["status"] == "accepted"
    assert result[0]["accepted"] == 0
    if legacy:
        assert result[0]["corrections"] == [{"provider_event_id":"101","status":"text_unchanged_media_unverified"}]
        assert "source_observation_hash" not in json.loads(index.read_text())["101"]
    assert cursor_path.read_bytes() == before
    assert inbox.revisions == []
    assert len(inbox.events) == 1


def _legacy_news_fixture(root, inbox=None):
    profile = replace(next(p for p in load_watch_config(ROOT / 'cron-x-account-watch/config/watches.json').profiles if p.id == 'writingtorch'),enabled=True)
    endpoint = f'x:{profile.handle.casefold()}'
    snapshot = {'revision':3,'subscriptions':[dict(platform='x',endpoint_id=endpoint,
        publisher_id=REVIEWED_PUBLISHERS[profile.id],address=profile.handle,provider_id=None,
        capability_id='company_news',verification_status='verified',enabled=True)]}
    posts = [SourcePost(profile.id,'100',f'https://x.com/{profile.handle}/status/100',NOW,'Boundary',PostKind.NORMAL,None,None,(),())]
    inbox = inbox or Inbox()
    run = lambda **kwargs: run_once(snapshot,(profile,),root,inbox,NOW,
        fetch_profile=lambda *_args,**_kwargs: posts,**kwargs)[0]
    run()
    posts.append(replace(posts[0],post_id='101',url=f'https://x.com/{profile.handle}/status/101',content_html='MYOR earnings increased',
                         media=(SourceMedia('https://pbs.twimg.com/media/image.jpg',0),)))
    run(media_store=MediaStore(),media_preparer=fake_image_prepare)
    index = root / endpoint.replace(':','-') / 'accepted-events.json'
    records = json.loads(index.read_text())
    records['101'].pop('source_observation_hash')
    index.write_text(json.dumps(records))
    return profile, snapshot, posts, inbox, index, run


def test_pending_legacy_news_edit_accepts_text_when_images_fail(tmp_path):
    from vision_media import VisionBundle
    _, _, posts, inbox, index, run = _legacy_news_fixture(tmp_path)
    original = json.dumps(inbox.events[0],sort_keys=True)
    posts[-1] = replace(posts[-1],content_html='MYOR earnings doubled')
    result = run(media_store=MediaStore(),media_preparer=lambda _post,root: VisionBundle(root,(),1))
    assert result['status'] == 'accepted'
    revised = inbox.revisions[0][1]
    assert revised['media_required'] is False and revised['media_refs'] == []
    assert revised['payload']['source_media_policy'] == 'optional_news'
    assert revised['payload']['post']['content_html'] == 'MYOR earnings doubled'
    assert 'pbs.twimg.com' not in json.dumps(revised['payload'])
    assert json.dumps(inbox.events[0],sort_keys=True) == original
    assert json.loads(index.read_text())['101']['version'] == 2


@pytest.mark.parametrize('status',['leased','executing','done','dead_letter','suppressed'])
def test_completed_legacy_news_skips_media_and_keeps_new_intake_running(tmp_path,status):
    _, _, posts, inbox, index, run = _legacy_news_fixture(tmp_path)
    before = index.read_bytes()
    inbox.work_status = status
    posts[-1] = replace(posts[-1],content_html='MYOR earnings doubled')
    posts.append(replace(posts[0],post_id='102',url=posts[0].url.replace('/100','/102'),content_html='New company announcement'))
    result = run(media_preparer=lambda *_: pytest.fail('Frozen correction downloaded media'))
    assert result['status'] == 'accepted' and result['accepted'] == 1
    assert any(row['status'] == 'deferred_frozen' for row in result['corrections'])
    assert inbox.revisions == []
    assert json.loads(index.read_text())['101'] == json.loads(before)['101']


@pytest.mark.parametrize('original_swing,configured_swing',[(False,True),(True,True),(True,False)])
def test_legacy_correction_uses_frozen_capabilities_not_current_catalog(tmp_path,original_swing,configured_swing):
    from vision_media import VisionBundle
    inbox = Inbox(('company_news','swing_chart_context') if original_swing else ('company_news',))
    profile,snapshot,posts,inbox,_,_ = _legacy_news_fixture(tmp_path,inbox)
    if configured_swing:
        profile = replace(profile,discord_channels=profile.discord_channels + (DiscordChannel('id_stocks_swing','123','Swing'),))
    snapshot['subscriptions'].append({**snapshot['subscriptions'][0],'capability_id':'swing_chart_context','enabled':not original_swing})
    posts[-1] = replace(posts[-1],content_html='MYOR operating results updated')
    result = run_once(snapshot,(profile,),tmp_path,inbox,NOW,fetch_profile=lambda *_args,**_kwargs:posts,
                      media_store=MediaStore(),media_preparer=lambda _post,root:VisionBundle(root,(),1))[0]
    if original_swing:
        assert result['correction_error_code'] == 'correction_media_unavailable'
        assert inbox.revisions == []
    else:
        assert result['status'] == 'accepted'
        assert inbox.revisions[0][1]['media_required'] is False


def test_raced_claim_retires_saved_unsent_correction_without_rewriting_source(tmp_path):
    class RacingInbox(Inbox):
        def revise(self,*args,**kwargs):
            assert kwargs['expected_pending_version'] == 1
            self.work_status = 'done'
            raise RuntimeError('Simulated authoritative pending-version conflict')
    _,_,posts,inbox,index,run = _legacy_news_fixture(tmp_path,RacingInbox())
    before = index.read_bytes()
    posts[-1] = replace(posts[-1],content_html='MYOR earnings doubled')
    assert run()['correction_error_code'] == 'revision_flush_failed'
    result = run()
    assert result['status'] == 'accepted'
    assert any(row['status'] == 'deferred_frozen' for row in result['corrections'])
    assert inbox.revisions == [] and index.read_bytes() == before
    assert not list(index.parent.joinpath('revisions').glob('**/*.json'))


def test_older_saved_correction_gets_atomic_guard_without_changing_request(tmp_path):
    from adapter import _flush_corrections
    from source_event_client import SourceEventHandoff, _event_key

    class RacingInbox(Inbox):
        def revise(self, *args, **kwargs):
            assert kwargs['expected_pending_version'] == 1
            self.work_status = 'done'
            raise RuntimeError('Concurrent completion rejects this correction')

    _, _, _, inbox, index, _ = _legacy_news_fixture(tmp_path, RacingInbox())
    handoff = SourceEventHandoff(index.parent / 'revisions', inbox)
    event = inbox.events[0]
    path = handoff.stage_revision(_event_key(event), event, 'correction', 'legacy-revision', 'Observed edit')
    before = path.read_bytes()
    retry_outcomes = []
    assert _flush_corrections(handoff, inbox, retry_outcomes) == {_event_key(event)}
    assert retry_outcomes == [{'provider_event_id':'101', 'status':'retry', 'error_code':'revision_flush_failed'}]
    assert path.read_bytes() == before
    outcomes = []
    _flush_corrections(handoff, inbox, outcomes)
    assert outcomes == [{'provider_event_id':'101', 'status':'deferred_frozen'}]
    assert inbox.revisions == [] and not path.exists()


def test_lost_revision_ack_reconciles_same_identity_even_after_work_done(tmp_path):
    class LostAckInbox(Inbox):
        failed = False
        def revise(self,*args,**kwargs):
            receipt = super().revise(*args,**kwargs)
            if not self.failed:
                self.failed = True
                self.work_status = 'done'
                raise OSError('Lost acknowledgement')
            return receipt
    _,_,posts,inbox,index,run = _legacy_news_fixture(tmp_path,LostAckInbox())
    posts[-1] = replace(posts[-1],content_html='MYOR earnings doubled')
    assert run()['correction_error_code'] == 'revision_flush_failed'
    assert run()['status'] == 'accepted'
    assert len(inbox.revisions) == 1
    assert json.loads(index.read_text())['101']['version'] == 2


def test_failed_correction_does_not_stop_another_pending_news_edit(tmp_path):
    profile,snapshot,posts,inbox,_,run = _legacy_news_fixture(tmp_path)
    posts.append(replace(posts[-1],post_id='102',url=posts[-1].url.replace('/101','/102'),media=(),content_html='MYOR distribution expanded'))
    run()
    posts[-2] = replace(posts[-2],kind=PostKind.REPLY,related_url=posts[-2].url.replace('/101','/90'),content_html='Updated reply')
    posts[-1] = replace(posts[-1],content_html='MYOR distribution doubled')
    result = run()
    assert result['status'] == 'blocked'
    assert any(row['provider_event_id'] == '101' and row['status'] == 'retry' for row in result['corrections'])
    assert any(row['provider_event_id'] == '102' and row['status'] == 'revised' for row in result['corrections'])
    assert inbox.revisions[0][1]['provider_event_id'] == '102'


@pytest.mark.parametrize('failed_stage', ['inspect', 'revise'])
def test_saved_correction_failure_preserves_retry_and_continues_other_posts(tmp_path, failed_stage):
    class FailingInbox(Inbox):
        blocked_ids = {'101', '102'}
        inspect_failure = False

        def inspect(self, event_key):
            result = super().inspect(event_key)
            if self.inspect_failure and result['event']['versions'][0]['envelope']['provider_event_id'] == '101':
                raise OSError('Source inspection unavailable')
            return result

        def revise(self, event_key, event, *args, **kwargs):
            if event['provider_event_id'] in self.blocked_ids:
                raise OSError('Revision unavailable')
            return super().revise(event_key, event, *args, **kwargs)

    _, _, posts, inbox, index, run = _legacy_news_fixture(tmp_path, FailingInbox())
    for identity in ('102', '103'):
        posts.append(replace(posts[1], post_id=identity, url=posts[1].url.replace('/101', '/' + identity),
                             media=(), content_html='MYOR distribution expanded'))
    run()
    for position in (1, 2):
        posts[position] = replace(posts[position], content_html='MYOR earnings updated')
    assert run()['status'] == 'blocked'
    from source_event_client import SourceEventHandoff
    pending = SourceEventHandoff(index.parent / 'revisions', inbox).spool.pending()
    assert {request.payload['envelope']['provider_event_id'] for request in pending} == {'101', '102'}
    failed = next(request for request in pending if request.payload['envelope']['provider_event_id'] == '101')
    saved_bytes = failed.path.read_bytes()

    inbox.blocked_ids = {'101'}
    inbox.inspect_failure = failed_stage == 'inspect'
    posts[3] = replace(posts[3], content_html='MYOR distribution doubled')
    posts.append(replace(posts[3], post_id='104', url=posts[3].url.replace('/103', '/104'),
                         content_html='MYOR opened a factory'))
    result = run()

    assert result['status'] == 'blocked' and result['accepted'] == 1
    assert result['correction_error_code'] == 'revision_flush_failed'
    assert {event['provider_event_id'] for event in inbox.events} == {'101', '102', '103', '104'}
    assert [revision[1]['provider_event_id'] for revision in inbox.revisions] == ['102', '103']
    assert failed.path.read_bytes() == saved_bytes
    assert [request.path for request in SourceEventHandoff(index.parent / 'revisions', inbox).spool.pending()] == [failed.path]
    assert result['corrections'] == [
        {'provider_event_id':'101', 'status':'retry', 'error_code':'revision_flush_failed'},
        {'provider_event_id':'102', 'status':'revised'},
        {'provider_event_id':'103', 'status':'revised'},
    ]
    records = json.loads(index.read_text())
    assert records['101']['version'] == 1
    assert records['102']['version'] == records['103']['version'] == 2


def test_self_chain_source_event_carries_ordered_post_context(tmp_path):
    profile = replace(next(item for item in load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles if item.id == "writingtorch"), enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-writingtorch", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    root = SourcePost(profile.id, "100", f"https://x.com/{profile.handle}/status/100", NOW, "Root", PostKind.NORMAL, None, None, (), ())
    posts = [root]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    child = SourcePost(profile.id, "101", f"https://x.com/{profile.handle}/status/101", NOW, "Child", PostKind.REPLY, None, None, (), (), root.url)
    posts.append(child)
    assert run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)[0]["accepted"] == 1
    assert [item["post_id"] for item in inbox.events[0]["payload"]["thread_posts"]] == ["100", "101"]
    assert inbox.events[0]["provider_event_id"] == "101"


@pytest.mark.parametrize("parent_visible", [False, True])
def test_self_quote_keeps_inline_context_when_original_is_outside_thread_window(tmp_path, parent_visible):
    from datetime import timedelta

    profile = replace(next(item for item in load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles if item.id == "writingtorch"), enabled=True)
    endpoint_id = "x:writingtorch"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-writingtorch", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    url = lambda identity: f"https://x.com/{profile.handle}/status/{identity}"
    boundary = SourcePost(profile.id, "100", url("100"), NOW, "Boundary", PostKind.NORMAL, None, None, (), ())
    original = SourcePost(profile.id, "90", url("90"), NOW - timedelta(days=30), "Original rights issue", PostKind.NORMAL, None, None, (), ())
    quote = SourcePost(profile.id, "101", url("101"), NOW, "Updated rights issue date", PostKind.QUOTE, original.url, "Original rights issue", (), (), original.url)
    posts = [boundary]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts = ([original] if parent_visible else []) + [boundary, quote]

    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)

    assert result[0]["status"] == "accepted"
    assert result[0]["accepted"] == 1
    event = inbox.events[0]
    assert [post["post_id"] for post in event["payload"]["thread_posts"]] == ["101"]
    assert event["payload"]["post"]["quoted_content_html"] == "Original rights issue"
    assert event["payload"]["post"]["quoted_url"] == url("90")
    # The real owner must accept the same frozen single-post quote context.
    posts, refs = pipeline_owner._posts(profile, event)
    assert posts[0].quoted_content_html == "Original rights issue"
    assert refs == {}
    assert json.loads((tmp_path / "x-writingtorch/cursor.json").read_text())["anchor"] == "101"


@pytest.mark.parametrize("kind,quoted_text", [
    (PostKind.REPLY, None),
    (PostKind.QUOTE, None),
    (PostKind.QUOTE, " \n\t"),
    (PostKind.QUOTE, "<br> \n"),
    (PostKind.QUOTE, "&nbsp;<p> </p>"),
])
def test_self_continuation_without_parent_or_inline_context_holds_cursor(tmp_path, kind, quoted_text):
    profile = replace(next(item for item in load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles if item.id == "writingtorch"), enabled=True)
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": "x:writingtorch", "publisher_id": "x-writingtorch", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    url = lambda identity: f"https://x.com/{profile.handle}/status/{identity}"
    posts = [SourcePost(profile.id, "100", url("100"), NOW, "Boundary", PostKind.NORMAL, None, None, (), ())]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(SourcePost(profile.id, "101", url("101"), NOW, "Continuation", kind, url("90") if kind is PostKind.QUOTE else None, quoted_text, (), (), url("90")))

    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)

    assert result[0]["status"] == "blocked"
    assert inbox.events == []
    assert json.loads((tmp_path / "x-writingtorch/cursor.json").read_text())["anchor"] == "100"


def test_self_quote_keeps_durable_quoted_image_when_parent_is_absent(tmp_path):
    profile = replace(next(item for item in load_watch_config(ROOT / "cron-x-account-watch/config/watches.json").profiles if item.id == "writingtorch"), enabled=True)
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": "x:writingtorch", "publisher_id": "x-writingtorch", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    url = lambda identity: f"https://x.com/{profile.handle}/status/{identity}"
    posts = [SourcePost(profile.id, "100", url("100"), NOW, "Boundary", PostKind.NORMAL, None, None, (), ())]
    inbox = Inbox()
    run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(SourcePost(profile.id, "101", url("101"), NOW, "New date", PostKind.QUOTE, url("90"), "Original rights issue", (), (SourceMedia("https://pbs.twimg.com/media/original.jpg", 0),), url("90")))

    result = run_once(snapshot, (profile,), tmp_path, inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts,
                      media_store=MediaStore(), media_preparer=fake_image_prepare)

    assert result[0]["status"] == "accepted"
    event = inbox.events[0]
    assert event["media_required"] is False
    assert len(event["media_refs"]) == 1
    converted, refs = pipeline_owner._posts(profile, event)
    assert len(converted[0].quoted_media) == 1
    assert converted[0].quoted_content_html == "Original rights issue"
    assert len(refs) == 1


def test_x_subscriptions_settle_independently_through_pipeline_runtime():
    class WorkInbox:
        def __init__(self):
            self.work = [{"work_key": "company", "lease_token": "a", "pipeline_id": "company_news"},
                         {"work_key": "macro", "lease_token": "b", "pipeline_id": "macro_news"}]
            self.settled = {}
        def claim(self, pipelines, limit):
            assert set(pipelines) == {"x_post_route", "company_news", "macro_news"}
            return self.work[:limit]
        def begin(self, key, token):
            return True
        def settle(self, key, token, success, error_code=None):
            self.settled[key] = (success, error_code)
            return {"status": "done" if success else "pending"}

    inbox = WorkInbox()
    def handler(item):
        if item["pipeline_id"] == "company_news":
            raise RuntimeError("fake owner rejection")
    results = process_pending(inbox, handler=handler)
    assert results == [{"work_key": "company", "status": "retry"}, {"work_key": "macro", "status": "done"}]
    assert inbox.settled == {"company": (False, "handler_failed"), "macro": (True, None)}


def test_adapter_to_existing_owner_queue_uses_same_event_and_opaque_image(tmp_path):
    profile = replace(load_watch_config(ROOT / "cron-x-account-watch" / "config" / "watches.json").profiles[0], enabled=True)
    endpoint_id = f"x:{profile.handle.casefold()}"
    snapshot = {"revision": 3, "subscriptions": [{"platform": "x", "endpoint_id": endpoint_id, "publisher_id": "x-kutekians", "address": profile.handle, "provider_id": None, "capability_id": "company_news", "verification_status": "verified", "enabled": True}]}
    image_url = "https://pbs.twimg.com/media/chart.jpg"
    post = lambda identity, media=(): SourcePost(profile.id, identity, f"https://x.com/{profile.handle}/status/{identity}", NOW, "KPIG: Chart setup", PostKind.NORMAL, None, None, tuple(media), ())
    posts = [post("100")]
    inbox = Inbox()
    media = MediaStore()
    run_once(snapshot, (profile,), tmp_path / "source", inbox, NOW, fetch_profile=lambda *_args, **_kwargs: posts)
    posts.append(post("101", (SourceMedia(image_url, 0),)))
    assert run_once(snapshot, (profile,), tmp_path / "source", inbox, NOW,
                    fetch_profile=lambda *_args, **_kwargs: posts, media_store=media,
                    media_preparer=fake_image_prepare)[0]["accepted"] == 1
    event = inbox.events[0]
    source_key = hashlib.sha256(json.dumps(["x", endpoint_id, "101"], separators=(",", ":")).encode()).hexdigest()
    work_key = hashlib.sha256(f"{source_key}:1:company_news".encode()).hexdigest()
    work = {"event_key": source_key, "work_key": work_key, "effect_key": work_key,
            "pipeline_id": "company_news", "capability_id": "company_news", "version": 1,
            "event_kind": "original", "envelope": event}
    owner_path = tmp_path / "owner.json"
    assert pipeline_owner.accept_source_work(work, profiles=(profile,), storage=owner_path,
                                             media_client=media, no_post=True) == {"outcome": "accepted"}
    queued = state.load_state(owner_path)["outbox"]
    assert len(queued) == 1
    assert queued[0]["source_event_key"] == source_key
    assert queued[0]["post"]["media"][0]["url"] == "source-media-ref:20000000-0000-4000-8000-000000000001"
    assert image_url not in json.dumps(queued)


@pytest.mark.parametrize("final_status", ["delivered", "pending", "rejected", "blocked", "ambiguous"])
def test_heartbeat_uses_shared_observation_but_requires_delivery(final_status):
    from bursawatch_discord_delivery import DELIVERY_RECEIPT_WAIT_SECONDS, OperationReceipt

    class FakeDelivery:
        def __init__(self):
            self.operation = None
            self.waited = []

        def status(self, key):
            return None

        def submit(self, operation):
            self.operation = operation
            return OperationReceipt("heartbeat", operation.key, operation.digest, "pending")

        def wait(self, key, timeout):
            self.waited.append((key, timeout))
            details = {"message_id": "123"} if final_status == "delivered" else None
            return OperationReceipt("heartbeat", key, self.operation.digest, final_status, details)

    delivery = FakeDelivery()
    content = format_heartbeat(NOW, {"source": [], "work": []})
    if final_status == "delivered":
        runner.post_heartbeat(content, NOW, delivery_client=delivery)
    else:
        with pytest.raises(RuntimeError, match="heartbeat delivery is incomplete"):
            runner.post_heartbeat(content, NOW, delivery_client=delivery)
    assert delivery.operation.key == f"{runner.WATCHER}:heartbeat:20260924T000000000000"
    assert delivery.operation.target == {"channel_id": runner.HEARTBEAT_CHANNEL_ID}
    assert delivery.operation.payload == {"content": content, "allowed_mentions": {"parse": []}}
    assert delivery.waited == [(delivery.operation.key, DELIVERY_RECEIPT_WAIT_SECONDS)]


# --- Reviewed generation edge: catalog revision 8 to 9 (Serenity) -----------------

SERENITY = "x:aleabitoreddit"
BASE_ENABLED = {"kutekians", "rickyho1989", "writingtorch", "arvinhonami", "doktermarket", "txthariansaham", "aldotjahjadi8", "kobeissiletter"}


def _generation_world(monkeypatch):
    configured = load_watch_config(ROOT / "cron-x-account-watch/config/watches.json")
    profiles = tuple(replace(p, enabled=p.id in BASE_ENABLED, source="rsshub") for p in configured.profiles)
    profiles9 = tuple(replace(p, enabled=True) if p.id == "aleabitoreddit" else p for p in profiles)

    def route_rows(profile, enabled_routes):
        return [{
            "platform": "x", "endpoint_id": f"x:{profile.handle.casefold()}", "publisher_id": REVIEWED_PUBLISHERS[profile.id],
            "address": profile.handle, "provider_id": None, "capability_id": capability, "verification_status": "verified",
            "enabled": capability in enabled_routes,
        } for capability in ("company_news", "macro_news", "swing_chart_context")]

    prior_rows, serenity_rows, jukan_rows, wse_rows = [], [], [], []
    for profile in profiles:
        if profile.id == "aleabitoreddit":
            serenity_rows = route_rows(profile, {"company_news", "macro_news"})
        elif profile.id == "jukan05":
            jukan_rows = route_rows(profile, {"company_news", "macro_news"})
        elif profile.id == "wallstengine":
            wse_rows = route_rows(profile, {"company_news", "macro_news"})
        else:
            prior_rows += route_rows(profile, {"company_news", "macro_news"} if profile.id in BASE_ENABLED else set())
    key = lambda row: (row["endpoint_id"], row["capability_id"])
    prior_rows.sort(key=key)
    target_rows = sorted(prior_rows + serenity_rows, key=key)
    rows10 = sorted(target_rows + jukan_rows, key=key)
    rows11 = sorted(rows10 + wse_rows, key=key)
    sha = lambda rows: hashlib.sha256(x_transition._canonical(rows)).hexdigest()
    monkeypatch.setattr(x_transition, "REVIEWED_PROJECTION_SHA256", sha(prior_rows))
    monkeypatch.setattr(x_transition, "REVIEWED_PROJECTION_SHA256_REV9", sha(target_rows))
    monkeypatch.setattr(x_transition, "REVIEWED_PROJECTION_SHA256_REV10", sha(rows10))
    monkeypatch.setattr(x_transition, "REVIEWED_PROJECTION_SHA256_REV11", sha(rows11))
    monkeypatch.setattr(x_transition, "load_watch_config_for_run",
                        lambda: SimpleNamespace(revision=17, config=SimpleNamespace(profiles=profiles)))
    _generation_world.rev10 = ({"revision": 10, "subscriptions": rows10},
                               tuple(replace(p, enabled=True) if p.id == "jukan05" else p for p in profiles9))
    profiles11 = tuple(replace(p, enabled=True) if p.id == "wallstengine" else p for p in _generation_world.rev10[1])
    _generation_world.rev11 = ({"revision": 11, "subscriptions": rows11}, profiles11)
    return profiles, profiles9, {"revision": 8, "subscriptions": prior_rows}, {"revision": 9, "subscriptions": target_rows}


def _fetch_one(profile, **_kwargs):
    return [SourcePost(profile.id, "10", f"https://x.com/{profile.handle}/status/10", NOW,
                       "<p>Market</p>", PostKind.NORMAL, None, None, (), ())]


def _bootstrapped_generation_root(tmp_path, profiles, prior):
    root = tmp_path / "source"
    inbox = Inbox()
    run_once(prior, profiles, root, inbox, NOW, fetch_profile=_fetch_one)
    assert inbox.events == []
    return root


def _cursor_bytes(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("cursor.json")}


def test_generation_edge_moves_revision_8_to_9_without_touching_cursors(tmp_path, monkeypatch):
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    before = _cursor_bytes(root)
    assert len(before) == 8

    plan = x_transition.preview(prior, target, root)
    assert (plan["from_revision"], plan["to_revision"], plan["added_endpoint"]) == (8, 9, SERENITY)
    assert _cursor_bytes(root) == before
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.apply(plan, prior, target, root)  # guard variable absent
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 8

    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    assert x_transition.apply(plan, prior, target, root)["to_revision"] == 9
    marker = root / "catalog-revision.json"
    record = json.loads(marker.read_text())
    assert record["revision"] == 9 and record["generation"]["projection_sha256"] == x_transition.REVIEWED_PROJECTION_SHA256_REV9
    assert oct(marker.stat().st_mode & 0o777) == "0o600"
    journal = json.loads((root / "catalog-transitions" / x_transition.GENERATION_EDGES[9]["journal"]).read_text())
    assert journal["status"] == "complete" and journal["plan"]["target_marker"] == record
    assert _cursor_bytes(root) == before
    assert x_transition.apply(plan, prior, target, root)["status"] == "applied"  # re-apply is idempotent

    x_transition.require_catalog_revision(root, 9, lambda *_a: None, snapshot=target, profiles=profiles9)
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 8, lambda *_a: None, snapshot=prior, profiles=profiles)


def test_generation_edge_new_endpoint_bootstraps_future_only_after_enable(tmp_path, monkeypatch):
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    x_transition.apply(x_transition.preview(prior, target, root), prior, target, root)
    inbox = Inbox()
    outcomes = run_once(target, profiles9, root, inbox, NOW, fetch_profile=_fetch_one)
    by_endpoint = {row["endpoint_id"]: row for row in outcomes}
    assert len(outcomes) == 9
    assert by_endpoint[SERENITY]["status"] == "bootstrapped" and by_endpoint[SERENITY]["accepted"] == 0
    assert all(row["accepted"] == 0 for row in outcomes) and inbox.events == []
    assert (root / "x-aleabitoreddit" / "cursor.json").is_file()


def test_generation_edge_apply_resumes_after_interruption(tmp_path, monkeypatch):
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    plan = x_transition.preview(prior, target, root)
    real = x_transition._write_private_json
    marker = root / "catalog-revision.json"

    def crash_on_marker(path, value):
        if path == marker:
            raise OSError("simulated crash before the marker is replaced")
        return real(path, value)

    monkeypatch.setattr(x_transition, "_write_private_json", crash_on_marker)
    with pytest.raises(OSError):
        x_transition.apply(plan, prior, target, root)
    assert json.loads(marker.read_text())["revision"] == 8
    journal = root / "catalog-transitions" / x_transition.GENERATION_EDGES[9]["journal"]
    assert json.loads(journal.read_text())["status"] == "applying"
    with pytest.raises(IntakeBlocked):  # a half-applied root never serves intake at revision 9
        x_transition.require_catalog_revision(root, 9, lambda *_a: None, snapshot=target, profiles=profiles9)
    monkeypatch.setattr(x_transition, "_write_private_json", real)
    resumed = x_transition.preview(prior, target, root)
    assert resumed == plan
    assert x_transition.apply(resumed, prior, target, root)["status"] == "applied"
    x_transition.require_catalog_revision(root, 9, lambda *_a: None, snapshot=target, profiles=profiles9)


@pytest.mark.parametrize("change", ["extra_row_changed", "other_endpoint_added", "prior_row_missing", "wrong_revision"])
def test_generation_edge_rejects_anything_but_the_reviewed_serenity_rows(tmp_path, monkeypatch, change):
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    bad = json.loads(json.dumps(target))
    if change == "extra_row_changed":
        bad["subscriptions"][0]["settings"] = {"changed": True}
    elif change == "other_endpoint_added":
        bad["subscriptions"].append(dict(bad["subscriptions"][0], endpoint_id="x:someoneelse"))
    elif change == "prior_row_missing":
        bad["subscriptions"].pop(0)
    else:
        bad["revision"] = 10
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.preview(prior, bad, root)
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 8


def test_generation_edge_rejects_changed_state_between_preview_and_apply(tmp_path, monkeypatch):
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    plan = x_transition.preview(prior, target, root)
    cursor = next(root.rglob("cursor.json"))
    cursor.write_bytes(cursor.read_bytes() + b" ")
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.apply(plan, prior, target, root)
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 8
    assert not (root / "catalog-transitions").exists()


@pytest.mark.parametrize("tamper", ["status", "extra_entry", "journal_marker", "permission", "symlink"])
def test_generation_edge_runtime_rejects_tampered_journal(tmp_path, monkeypatch, tamper):
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    x_transition.apply(x_transition.preview(prior, target, root), prior, target, root)
    directory = root / "catalog-transitions"
    journal = directory / x_transition.GENERATION_EDGES[9]["journal"]
    data = json.loads(journal.read_text())
    if tamper == "status":
        data["status"] = "applying"
        journal.write_text(json.dumps(data))
    elif tamper == "journal_marker":
        data["plan"]["target_marker"]["generation"]["projection_sha256"] = "0" * 64
        journal.write_text(json.dumps(data))
    elif tamper == "extra_entry":
        (directory / "unexpected.json").write_text("{}")
    elif tamper == "permission":
        journal.chmod(0o644)
    else:
        moved = root / "elsewhere"
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 9, lambda *_a: None, snapshot=target, profiles=profiles9)


def test_generation_edge_fresh_generation_may_start_at_reviewed_revision_9(tmp_path, monkeypatch):
    profiles, profiles9, _prior, target = _generation_world(monkeypatch)
    root = tmp_path / "fresh9"
    outcomes = run_once(target, profiles9, root, Inbox(), NOW, fetch_profile=_fetch_one)
    assert len(outcomes) == 9 and all(row["status"] == "bootstrapped" for row in outcomes)
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 9
    assert not (root / "catalog-transitions").exists()


def test_generation_edge_revision_9_fails_closed_unless_serenity_profile_and_catalog_agree(tmp_path, monkeypatch):
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    x_transition.apply(x_transition.preview(prior, target, root), prior, target, root)
    before = _cursor_bytes(root)
    # catalog enables Serenity but the watcher profile is still off
    with pytest.raises(IntakeBlocked):
        run_once(target, profiles, root, Inbox(), NOW, fetch_profile=_fetch_one)
    # watcher profile on, catalog subscription still absent
    with pytest.raises(IntakeBlocked):
        run_once(prior, profiles9, root, Inbox(), NOW, fetch_profile=_fetch_one)
    assert _cursor_bytes(root) == before


def test_generation_edge_runtime_requires_the_journal_even_if_the_directory_is_removed(tmp_path, monkeypatch):
    import shutil
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    x_transition.apply(x_transition.preview(prior, target, root), prior, target, root)
    marker = json.loads((root / "catalog-revision.json").read_text())
    assert marker["generation"]["edge"] == "8-to-9"
    shutil.rmtree(root / "catalog-transitions")
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 9, lambda *_a: None, snapshot=target, profiles=profiles9)
    # a genuine fresh revision 9 generation (no origin) still needs no journal and rejects one
    fresh = tmp_path / "fresh9"
    run_once(target, profiles9, fresh, Inbox(), NOW, fetch_profile=_fetch_one)
    assert "edge" not in json.loads((fresh / "catalog-revision.json").read_text())["generation"]


# --- Reviewed generation edge: catalog revision 9 to 10 (Jukan) ------------------

JUKAN = "x:jukan05"


def _rev9_root(tmp_path, monkeypatch):
    """A root that went through the real 8 to 9 edge, exactly like production."""
    profiles, profiles9, prior, target = _generation_world(monkeypatch)
    snapshot10, profiles10 = _generation_world.rev10
    root = _bootstrapped_generation_root(tmp_path, profiles, prior)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    x_transition.apply(x_transition.preview(prior, target, root), prior, target, root)
    run_once(target, profiles9, root, Inbox(), NOW, fetch_profile=_fetch_one)  # Serenity bootstraps future-only
    return root, profiles9, target, profiles10, snapshot10


def test_generation_edge_9_to_10_moves_without_touching_cursors_and_keeps_both_journals(tmp_path, monkeypatch):
    root, profiles9, target, profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    before = _cursor_bytes(root)
    assert len(before) == 9
    plan = x_transition.preview(target, snapshot10, root)
    assert (plan["from_revision"], plan["to_revision"], plan["added_endpoint"]) == (9, 10, JUKAN)
    assert _cursor_bytes(root) == before
    monkeypatch.delenv(x_transition.APPLY_ENV)
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.apply(plan, target, snapshot10, root)  # guard variable absent
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    assert x_transition.apply(plan, target, snapshot10, root)["to_revision"] == 10
    record = json.loads((root / "catalog-revision.json").read_text())
    assert record["revision"] == 10 and record["generation"]["edge"] == "9-to-10"
    assert record["generation"]["projection_sha256"] == x_transition.REVIEWED_PROJECTION_SHA256_REV10
    assert {p.name for p in (root / "catalog-transitions").iterdir()} == {"generation-8-to-9.json", "generation-9-to-10.json"}
    assert _cursor_bytes(root) == before
    assert x_transition.apply(plan, target, snapshot10, root)["status"] == "applied"  # idempotent
    x_transition.require_catalog_revision(root, 10, lambda *_a: None, snapshot=snapshot10, profiles=profiles10)
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 9, lambda *_a: None, snapshot=target, profiles=profiles9)


def test_generation_edge_9_to_10_new_endpoint_bootstraps_future_only(tmp_path, monkeypatch):
    root, _profiles9, target, profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    x_transition.apply(x_transition.preview(target, snapshot10, root), target, snapshot10, root)
    inbox = Inbox()
    outcomes = run_once(snapshot10, profiles10, root, inbox, NOW, fetch_profile=_fetch_one)
    by_endpoint = {row["endpoint_id"]: row for row in outcomes}
    assert len(outcomes) == 10 and inbox.events == []
    assert by_endpoint[JUKAN]["status"] == "bootstrapped" and by_endpoint[JUKAN]["accepted"] == 0
    assert all(row["accepted"] == 0 for row in outcomes)
    assert (root / "x-jukan05" / "cursor.json").is_file()


def test_generation_edge_9_to_10_resumes_after_interruption(tmp_path, monkeypatch):
    root, profiles9, target, profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    plan = x_transition.preview(target, snapshot10, root)
    real = x_transition._write_private_json
    marker = root / "catalog-revision.json"

    def crash_on_marker(path, value):
        if path == marker:
            raise OSError("simulated crash before the marker is replaced")
        return real(path, value)

    monkeypatch.setattr(x_transition, "_write_private_json", crash_on_marker)
    with pytest.raises(OSError):
        x_transition.apply(plan, target, snapshot10, root)
    assert json.loads(marker.read_text())["revision"] == 9
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 10, lambda *_a: None, snapshot=snapshot10, profiles=profiles10)
    monkeypatch.setattr(x_transition, "_write_private_json", real)
    resumed = x_transition.preview(target, snapshot10, root)
    assert resumed == plan
    assert x_transition.apply(resumed, target, snapshot10, root)["status"] == "applied"
    x_transition.require_catalog_revision(root, 10, lambda *_a: None, snapshot=snapshot10, profiles=profiles10)


@pytest.mark.parametrize("change", ["extra_row_changed", "other_endpoint_added", "prior_row_missing", "wrong_revision"])
def test_generation_edge_9_to_10_rejects_anything_but_the_reviewed_jukan_rows(tmp_path, monkeypatch, change):
    root, _profiles9, target, _profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    bad = json.loads(json.dumps(snapshot10))
    if change == "extra_row_changed":
        bad["subscriptions"][0]["settings"] = {"changed": True}
    elif change == "other_endpoint_added":
        bad["subscriptions"].append(dict(bad["subscriptions"][0], endpoint_id="x:someoneelse"))
    elif change == "prior_row_missing":
        bad["subscriptions"].pop(0)
    else:
        bad["revision"] = 11
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.preview(target, bad, root)
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 9


def test_generation_edge_9_to_10_rejects_a_root_that_skipped_the_8_to_9_journal(tmp_path, monkeypatch):
    import shutil
    root, _profiles9, target, _profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    shutil.rmtree(root / "catalog-transitions")
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.preview(target, snapshot10, root)


@pytest.mark.parametrize("tamper", ["status", "extra_entry", "journal_marker", "permission", "missing_prior_journal", "missing_edge_journal"])
def test_generation_edge_9_to_10_runtime_rejects_tampered_journals(tmp_path, monkeypatch, tamper):
    root, _profiles9, target, profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    x_transition.apply(x_transition.preview(target, snapshot10, root), target, snapshot10, root)
    directory = root / "catalog-transitions"
    edge, earlier = directory / "generation-9-to-10.json", directory / "generation-8-to-9.json"
    data = json.loads(edge.read_text())
    if tamper == "status":
        data["status"] = "applying"
        edge.write_text(json.dumps(data))
    elif tamper == "journal_marker":
        earlier_data = json.loads(earlier.read_text())
        earlier_data["plan"]["target_marker"]["generation"]["projection_sha256"] = "0" * 64
        earlier.write_text(json.dumps(earlier_data))
    elif tamper == "extra_entry":
        (directory / "unexpected.json").write_text("{}")
    elif tamper == "permission":
        edge.chmod(0o644)
    elif tamper == "missing_edge_journal":
        edge.unlink()
    else:
        earlier.chmod(0o644)
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 10, lambda *_a: None, snapshot=snapshot10, profiles=profiles10)


def test_generation_edge_fresh_generation_may_start_at_reviewed_revision_10(tmp_path, monkeypatch):
    _generation_world(monkeypatch)
    snapshot10, profiles10 = _generation_world.rev10
    root = tmp_path / "fresh10"
    outcomes = run_once(snapshot10, profiles10, root, Inbox(), NOW, fetch_profile=_fetch_one)
    assert len(outcomes) == 10 and all(row["status"] == "bootstrapped" for row in outcomes)
    marker = json.loads((root / "catalog-revision.json").read_text())
    assert marker["revision"] == 10 and "edge" not in marker["generation"]
    assert not (root / "catalog-transitions").exists()


def test_generation_edge_revision_10_fails_closed_unless_jukan_profile_and_catalog_agree(tmp_path, monkeypatch):
    root, profiles9, target, profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    x_transition.apply(x_transition.preview(target, snapshot10, root), target, snapshot10, root)
    before = _cursor_bytes(root)
    with pytest.raises(IntakeBlocked):  # catalog enables Jukan but the watcher profile is still off
        run_once(snapshot10, profiles9, root, Inbox(), NOW, fetch_profile=_fetch_one)
    with pytest.raises(IntakeBlocked):  # watcher profile on, catalog subscription still absent
        run_once(target, profiles10, root, Inbox(), NOW, fetch_profile=_fetch_one)
    assert _cursor_bytes(root) == before


# --- Reviewed generation edge: catalog revision 10 to 11 (Wall St Engine) ---------

WSE = "x:wallstengine"


def _rev10_root(tmp_path, monkeypatch):
    """A root that went through the real 8 to 9 and 9 to 10 edges, exactly like production."""
    root, _profiles9, target, profiles10, snapshot10 = _rev9_root(tmp_path, monkeypatch)
    x_transition.apply(x_transition.preview(target, snapshot10, root), target, snapshot10, root)
    run_once(snapshot10, profiles10, root, Inbox(), NOW, fetch_profile=_fetch_one)  # Jukan bootstraps future-only
    snapshot11, profiles11 = _generation_world.rev11
    return root, snapshot10, profiles10, snapshot11, profiles11


def test_generation_edge_10_to_11_keeps_every_journal_and_bootstraps_future_only(tmp_path, monkeypatch):
    root, snapshot10, profiles10, snapshot11, profiles11 = _rev10_root(tmp_path, monkeypatch)
    before = _cursor_bytes(root)
    assert len(before) == 10
    plan = x_transition.preview(snapshot10, snapshot11, root)
    assert (plan["from_revision"], plan["to_revision"], plan["added_endpoint"]) == (10, 11, WSE)
    assert x_transition.apply(plan, snapshot10, snapshot11, root)["to_revision"] == 11
    record = json.loads((root / "catalog-revision.json").read_text())
    assert record["revision"] == 11 and record["generation"]["edge"] == "10-to-11"
    assert record["generation"]["projection_sha256"] == x_transition.REVIEWED_PROJECTION_SHA256_REV11
    assert {p.name for p in (root / "catalog-transitions").iterdir()} == {
        "generation-8-to-9.json", "generation-9-to-10.json", "generation-10-to-11.json"}
    assert _cursor_bytes(root) == before
    assert x_transition.apply(plan, snapshot10, snapshot11, root)["status"] == "applied"  # idempotent
    inbox = Inbox()
    outcomes = run_once(snapshot11, profiles11, root, inbox, NOW, fetch_profile=_fetch_one)
    by_endpoint = {row["endpoint_id"]: row for row in outcomes}
    assert len(outcomes) == 11 and inbox.events == []
    assert by_endpoint[WSE]["status"] == "bootstrapped" and all(row["accepted"] == 0 for row in outcomes)
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 10, lambda *_a: None, snapshot=snapshot10, profiles=profiles10)


def test_generation_edge_10_to_11_resumes_after_interruption(tmp_path, monkeypatch):
    root, snapshot10, _profiles10, snapshot11, profiles11 = _rev10_root(tmp_path, monkeypatch)
    plan = x_transition.preview(snapshot10, snapshot11, root)
    real = x_transition._write_private_json
    marker = root / "catalog-revision.json"

    def crash_on_marker(path, value):
        if path == marker:
            raise OSError("simulated crash before the marker is replaced")
        return real(path, value)

    monkeypatch.setattr(x_transition, "_write_private_json", crash_on_marker)
    with pytest.raises(OSError):
        x_transition.apply(plan, snapshot10, snapshot11, root)
    assert json.loads(marker.read_text())["revision"] == 10
    monkeypatch.setattr(x_transition, "_write_private_json", real)
    resumed = x_transition.preview(snapshot10, snapshot11, root)
    assert resumed == plan
    assert x_transition.apply(resumed, snapshot10, snapshot11, root)["status"] == "applied"
    x_transition.require_catalog_revision(root, 11, lambda *_a: None, snapshot=snapshot11, profiles=profiles11)


@pytest.mark.parametrize("change", ["extra_row_changed", "other_endpoint_added", "prior_row_missing", "wrong_revision"])
def test_generation_edge_10_to_11_rejects_anything_but_the_reviewed_wall_st_engine_rows(tmp_path, monkeypatch, change):
    root, snapshot10, _profiles10, snapshot11, _profiles11 = _rev10_root(tmp_path, monkeypatch)
    bad = json.loads(json.dumps(snapshot11))
    if change == "extra_row_changed":
        bad["subscriptions"][0]["settings"] = {"changed": True}
    elif change == "other_endpoint_added":
        bad["subscriptions"].append(dict(bad["subscriptions"][0], endpoint_id="x:someoneelse"))
    elif change == "prior_row_missing":
        bad["subscriptions"].pop(0)
    else:
        bad["revision"] = 12
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.preview(snapshot10, bad, root)
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 10


@pytest.mark.parametrize("tamper", ["extra_entry", "missing_edge_journal", "missing_intermediate_journal", "earlier_journal_permission", "earlier_journal_marker"])
def test_generation_edge_10_to_11_runtime_rejects_tampered_journals(tmp_path, monkeypatch, tamper):
    root, snapshot10, _profiles10, snapshot11, profiles11 = _rev10_root(tmp_path, monkeypatch)
    x_transition.apply(x_transition.preview(snapshot10, snapshot11, root), snapshot10, snapshot11, root)
    directory = root / "catalog-transitions"
    if tamper == "extra_entry":
        (directory / "unexpected.json").write_text("{}")
    elif tamper == "missing_edge_journal":
        (directory / "generation-10-to-11.json").unlink()
    elif tamper == "missing_intermediate_journal":
        (directory / "generation-9-to-10.json").unlink()  # 8-to-9 and 10-to-11 remain, with a gap between them
    elif tamper == "earlier_journal_permission":
        (directory / "generation-9-to-10.json").chmod(0o644)
    else:
        earlier = directory / "generation-9-to-10.json"
        data = json.loads(earlier.read_text())
        data["plan"]["target_marker"]["generation"]["projection_sha256"] = "0" * 64
        earlier.write_text(json.dumps(data))
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 11, lambda *_a: None, snapshot=snapshot11, profiles=profiles11)


def test_generation_edge_revision_11_fails_closed_unless_profile_and_catalog_agree(tmp_path, monkeypatch):
    root, snapshot10, profiles10, snapshot11, profiles11 = _rev10_root(tmp_path, monkeypatch)
    x_transition.apply(x_transition.preview(snapshot10, snapshot11, root), snapshot10, snapshot11, root)
    before = _cursor_bytes(root)
    with pytest.raises(IntakeBlocked):
        run_once(snapshot11, profiles10, root, Inbox(), NOW, fetch_profile=_fetch_one)
    with pytest.raises(IntakeBlocked):
        run_once(snapshot10, profiles11, root, Inbox(), NOW, fetch_profile=_fetch_one)
    assert _cursor_bytes(root) == before


def test_generation_edge_fresh_generation_may_start_at_reviewed_revision_11(tmp_path, monkeypatch):
    _generation_world(monkeypatch)
    snapshot11, profiles11 = _generation_world.rev11
    root = tmp_path / "fresh11"
    outcomes = run_once(snapshot11, profiles11, root, Inbox(), NOW, fetch_profile=_fetch_one)
    assert len(outcomes) == 11 and all(row["status"] == "bootstrapped" for row in outcomes)
    marker = json.loads((root / "catalog-revision.json").read_text())
    assert marker["revision"] == 11 and "edge" not in marker["generation"]


# --- Reviewed retire edge: catalog revision 11 to 12 (Wall St Engine paused/removed) ----

def _retired_snapshot(snapshot11, endpoint=WSE, **row_changes):
    """Revision 12 is revision 11 with the endpoint's subscription rows disabled, whatever the catalog does to source/settings."""
    rows = []
    for row in snapshot11["subscriptions"]:
        row = dict(row)
        if row["endpoint_id"] == endpoint:
            row.update(enabled=False, source="endpoint_override", settings={}, **row_changes)
        rows.append(row)
    return {"revision": 12, "subscriptions": rows}


def _rev11_root(tmp_path, monkeypatch):
    """A root that went through every real edge up to 11, exactly like production, with Wall St Engine bootstrapped."""
    root, snapshot10, _profiles10, snapshot11, profiles11 = _rev10_root(tmp_path, monkeypatch)
    x_transition.apply(x_transition.preview(snapshot10, snapshot11, root), snapshot10, snapshot11, root)
    run_once(snapshot11, profiles11, root, Inbox(), NOW, fetch_profile=_fetch_one)  # Wall St Engine bootstraps future-only
    snapshot12 = _retired_snapshot(snapshot11)
    profiles12 = tuple(replace(p, enabled=False) if p.id == "wallstengine" else p for p in profiles11)
    return root, snapshot11, profiles11, snapshot12, profiles12


def _sha_rows(snapshot):
    rows = sorted([r for r in snapshot["subscriptions"] if r["platform"] == "x"], key=lambda r: (r["endpoint_id"], r["capability_id"]))
    return hashlib.sha256(x_transition._canonical(rows)).hexdigest()


def test_retire_edge_11_to_12_pauses_one_account_without_touching_any_cursor(tmp_path, monkeypatch):
    root, snapshot11, profiles11, snapshot12, profiles12 = _rev11_root(tmp_path, monkeypatch)
    before = _cursor_bytes(root)
    assert len(before) == 11
    plan = x_transition.preview(snapshot11, snapshot12, root)
    assert (plan["from_revision"], plan["to_revision"], plan["retired_endpoint"]) == (11, 12, WSE)
    assert "added_endpoint" not in plan and plan["projection_sha256"]["target"] == _sha_rows(snapshot12)
    monkeypatch.delenv(x_transition.APPLY_ENV)
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.apply(plan, snapshot11, snapshot12, root)  # guard variable absent
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 11
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    assert x_transition.apply(plan, snapshot11, snapshot12, root)["to_revision"] == 12
    record = json.loads((root / "catalog-revision.json").read_text())
    assert record["revision"] == 12 and record["generation"]["edge"] == "11-to-12"
    assert record["generation"]["projection_sha256"] == _sha_rows(snapshot12)
    assert {p.name for p in (root / "catalog-transitions").iterdir()} == {
        "generation-8-to-9.json", "generation-9-to-10.json", "generation-10-to-11.json", "generation-11-to-12.json"}
    assert _cursor_bytes(root) == before  # the paused account's cursor stays in place, inert
    assert x_transition.apply(plan, snapshot11, snapshot12, root)["status"] == "applied"  # idempotent
    inbox = Inbox()
    fetched = []
    outcomes = run_once(snapshot12, profiles12, root, inbox, NOW, fetch_profile=lambda profile, **kw: fetched.append(profile.id) or _fetch_one(profile, **kw))
    assert len(outcomes) == 10 and "wallstengine" not in fetched and WSE not in {row["endpoint_id"] for row in outcomes}
    assert inbox.events == [] and _cursor_bytes(root) == before
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 11, lambda *_a: None, snapshot=snapshot11, profiles=profiles11)


def test_retire_edge_apply_resumes_after_interruption(tmp_path, monkeypatch):
    root, snapshot11, _profiles11, snapshot12, profiles12 = _rev11_root(tmp_path, monkeypatch)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    plan = x_transition.preview(snapshot11, snapshot12, root)
    real = x_transition._write_private_json
    marker = root / "catalog-revision.json"

    def crash_on_marker(path, value):
        if path == marker:
            raise OSError("simulated crash before the marker is replaced")
        return real(path, value)

    monkeypatch.setattr(x_transition, "_write_private_json", crash_on_marker)
    with pytest.raises(OSError):
        x_transition.apply(plan, snapshot11, snapshot12, root)
    assert json.loads(marker.read_text())["revision"] == 11
    monkeypatch.setattr(x_transition, "_write_private_json", real)
    assert x_transition.preview(snapshot11, snapshot12, root) == plan
    assert x_transition.apply(plan, snapshot11, snapshot12, root)["status"] == "applied"
    x_transition.require_catalog_revision(root, 12, lambda *_a: None, snapshot=snapshot12, profiles=profiles12)


@pytest.mark.parametrize("change", [
    "other_endpoint_row_changed", "retired_row_still_enabled", "retired_identity_changed", "row_added", "row_missing", "nothing_retired", "wrong_revision"])
def test_retire_edge_rejects_anything_but_disabling_the_reviewed_endpoint(tmp_path, monkeypatch, change):
    root, snapshot11, _profiles11, snapshot12, _profiles12 = _rev11_root(tmp_path, monkeypatch)
    bad = json.loads(json.dumps(snapshot12))
    wse = [r for r in bad["subscriptions"] if r["endpoint_id"] == WSE]
    other = next(r for r in bad["subscriptions"] if r["endpoint_id"] != WSE)
    if change == "other_endpoint_row_changed":
        other["settings"] = {"changed": True}
    elif change == "retired_row_still_enabled":
        wse[0]["enabled"] = True
    elif change == "retired_identity_changed":
        wse[0]["publisher_id"] = "x-someoneelse"
    elif change == "row_added":
        bad["subscriptions"].append(dict(other, endpoint_id="x:someoneelse"))
    elif change == "row_missing":
        bad["subscriptions"].remove(wse[0])
    elif change == "nothing_retired":
        bad = json.loads(json.dumps(snapshot11)); bad["revision"] = 12
    else:
        bad["revision"] = 13
    with pytest.raises(x_transition.TransitionBlocked):
        x_transition.preview(snapshot11, bad, root)
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 11


@pytest.mark.parametrize("tamper", ["marker_digest", "marker_without_edge", "journal_target_digest", "journal_removed", "extra_entry", "earlier_journal_marker"])
def test_retire_edge_runtime_rejects_tampered_state(tmp_path, monkeypatch, tamper):
    root, snapshot11, _profiles11, snapshot12, profiles12 = _rev11_root(tmp_path, monkeypatch)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    x_transition.apply(x_transition.preview(snapshot11, snapshot12, root), snapshot11, snapshot12, root)
    marker, directory = root / "catalog-revision.json", root / "catalog-transitions"
    record = json.loads(marker.read_text())
    if tamper == "marker_digest":
        record["generation"]["projection_sha256"] = "0" * 64
        marker.write_text(json.dumps(record))
    elif tamper == "marker_without_edge":
        del record["generation"]["edge"]  # a hand-written marker must never self-certify a retire revision
        marker.write_text(json.dumps(record))
        for journal in directory.iterdir():
            journal.unlink()
        directory.rmdir()
    elif tamper == "journal_target_digest":
        journal = directory / "generation-11-to-12.json"
        data = json.loads(journal.read_text())
        data["plan"]["projection_sha256"]["target"] = "0" * 64
        journal.write_text(json.dumps(data))
    elif tamper == "journal_removed":
        (directory / "generation-11-to-12.json").unlink()
    elif tamper == "extra_entry":
        (directory / "unexpected.json").write_text("{}")
    else:
        earlier = directory / "generation-10-to-11.json"
        data = json.loads(earlier.read_text())
        data["plan"]["projection_sha256"]["target"] = "0" * 64
        earlier.write_text(json.dumps(data))
    for path in (marker, *directory.glob("*.json")) if directory.exists() else (marker,):
        path.chmod(0o600)
    with pytest.raises(IntakeBlocked):
        x_transition.require_catalog_revision(root, 12, lambda *_a: None, snapshot=snapshot12, profiles=profiles12)


def test_retire_edge_revision_12_fails_closed_unless_profile_and_catalog_agree(tmp_path, monkeypatch):
    root, snapshot11, profiles11, snapshot12, profiles12 = _rev11_root(tmp_path, monkeypatch)
    monkeypatch.setenv(x_transition.APPLY_ENV, "1")
    x_transition.apply(x_transition.preview(snapshot11, snapshot12, root), snapshot11, snapshot12, root)
    before = _cursor_bytes(root)
    with pytest.raises(IntakeBlocked):  # profile still enabled while its subscription is retired
        run_once(snapshot12, profiles11, root, Inbox(), NOW, fetch_profile=_fetch_one)
    with pytest.raises(IntakeBlocked):  # profile disabled while its subscription is still enabled
        run_once(snapshot11, profiles12, root, Inbox(), NOW, fetch_profile=_fetch_one)
    assert _cursor_bytes(root) == before


def test_retire_edge_has_no_fresh_generation_without_its_journaled_proof(tmp_path, monkeypatch):
    _root, _snapshot11, _profiles11, snapshot12, profiles12 = _rev11_root(tmp_path, monkeypatch)
    with pytest.raises(IntakeBlocked):
        run_once(snapshot12, profiles12, tmp_path / "fresh12", Inbox(), NOW, fetch_profile=_fetch_one)


def test_retire_edge_is_the_only_reason_the_enabled_count_may_drop(tmp_path, monkeypatch):
    root, snapshot11, profiles11, _snapshot12, _profiles12 = _rev11_root(tmp_path, monkeypatch)
    paused = tuple(replace(p, enabled=False) if p.id == "wallstengine" else p for p in profiles11)
    with pytest.raises(IntakeBlocked):  # the old behavior this feature exists to replace: a revision 11 pause fails closed
        run_once(snapshot11, paused, root, Inbox(), NOW, fetch_profile=_fetch_one)


def test_fatal_run_logs_only_the_exception_type_for_diagnosis(monkeypatch, capsys):
    # Fatal runs were undiagnosable: the cause was discarded with `from None`.
    posted = []
    monkeypatch.setattr(sys, "argv", ["runner.py"])
    monkeypatch.delenv("BURSAWATCH_X_SOURCE_NO_POST", raising=False)
    monkeypatch.setattr(runner, "load_watch_config_for_run", lambda: (_ for _ in ()).throw(TimeoutError("secret-detail https://x")))
    monkeypatch.setattr(runner, "post_heartbeat", lambda content, now: posted.append(content))

    with pytest.raises(RuntimeError, match="source processing failed"):
        runner.main()

    err = capsys.readouterr().err
    assert "fatal error_type=TimeoutError" in err
    assert "secret-detail" not in err and "https://x" not in err
    assert posted and posted[0].endswith("failed: source processing failed")
