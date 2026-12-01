from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cron-tg-source-ingest" / "bin"))
from compatible_catalog_transition import TransitionBlocked, apply_plan, build_plan, main


def _telegram_rows():
    rows = []
    profiles = [
        ("telegram:phintraprofits", "phintraco", "phintraprofits", "1444713822", ["trading_plans"]),
        ("telegram:phintasprofits", "phintraco", "phintasprofits", None, ["company_news", "macro_news", "stock_status"]),
        ("telegram:kelasinvestasiid", "kelas-investasi", "kelasinvestasiid", "2142109618", ["swing_support"]),
        ("telegram:tuntunsekuritas", "tuntun", "tuntunsekuritas", None, ["company_news", "macro_news"]),
    ]
    for endpoint, publisher, address, provider, capabilities in profiles:
        for capability in capabilities:
            rows.append({
                "endpoint_id": endpoint,
                "publisher_id": publisher,
                "platform": "telegram",
                "address": address,
                "provider_id": provider,
                "credential_ref": "credential:telegram",
                "capability_id": capability,
                "pipeline": capability,
                "dispatch_group": capability,
                "enabled": True,
                "verification_status": "verified",
                "settings": {"language": "id"},
                "source": "endpoint_override",
            })
    return rows


def _catalogs():
    rows = _telegram_rows()
    prior = {"revision": 3, "updated_at": "2026-09-27T00:00:00Z", "selected_securities": ["BBRI", "BMRI"], "subscriptions": rows}
    target = {"revision": 4, "updated_at": "2026-09-28T00:00:00Z", "selected_securities": ["BBRI", "BMRI"], "subscriptions": copy.deepcopy(rows) + [{
        "endpoint_id": "x:writingtorch",
        "publisher_id": "writingtorch",
        "platform": "x",
        "address": "writingtorch",
        "provider_id": None,
        "credential_ref": None,
        "capability_id": "company_news",
        "pipeline": "company_news",
        "dispatch_group": "news",
        "enabled": True,
        "verification_status": "verified",
        "settings": {},
        "source": "endpoint_override",
    }]}
    return prior, target


def _state(tmp_path: Path) -> Path:
    root = tmp_path / "state"
    root.mkdir()
    os.chmod(root, 0o700)
    (root / "catalog-revision.json").write_text('{"revision":3}\n')
    for endpoint in ("phintraprofits", "phintasprofits", "kelasinvestasiid", "tuntunsekuritas"):
        directory = root / f"telegram-{endpoint}"
        directory.mkdir()
        (directory / "cursor.json").write_text('{"cursor":35467}\n')
    (root / "telegram-phintraprofits" / "handoff-0001.json").write_text('{"event":"durable"}\n')
    return root


def test_compatible_transition_preserves_all_cursors_and_state(tmp_path, monkeypatch):
    prior, target = _catalogs()
    root = _state(tmp_path)
    before = {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    plan = build_plan(prior, target, root)
    monkeypatch.setenv("BURSAWATCH_ALLOW_COMPATIBLE_CATALOG_TRANSITION_APPLY", "1")

    result = apply_plan(plan, prior, target, root)

    after = {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert result["status"] == "applied"
    assert result["preserved_cursor_count"] == 4
    assert json.loads((root / "catalog-revision.json").read_text()) == {"revision": 4}
    for path, content in before.items():
        if path != "catalog-revision.json":
            assert after[path] == content
    journal = json.loads((root / "catalog-transitions" / "compatible-3-to-4.json").read_text())
    assert journal["status"] == "complete"


@pytest.mark.parametrize("change", ["capability", "settings", "identity", "enabled"])
def test_transition_blocks_any_enabled_telegram_row_change(tmp_path, change):
    prior, target = _catalogs()
    changed = target["subscriptions"][0]
    if change == "capability":
        changed["capability_id"] = "macro_news"
    elif change == "settings":
        changed["settings"] = {"language": "en"}
    elif change == "identity":
        changed["provider_id"] = "999"
    else:
        changed["enabled"] = False

    with pytest.raises(TransitionBlocked, match="enabled Telegram"):
        build_plan(prior, target, _state(tmp_path))


def test_transition_blocks_changed_securities_or_revision_gap(tmp_path):
    prior, target = _catalogs()
    root = _state(tmp_path)
    target["selected_securities"] = ["BBRI"]
    with pytest.raises(TransitionBlocked, match="selected securities changed"):
        build_plan(prior, target, root)
    target["selected_securities"] = prior["selected_securities"]
    target["revision"] = 5
    with pytest.raises(TransitionBlocked, match="consecutive"):
        build_plan(prior, target, root)


def test_transition_blocks_missing_or_changed_cursor_after_preview(tmp_path, monkeypatch):
    prior, target = _catalogs()
    root = _state(tmp_path)
    plan = build_plan(prior, target, root)
    (root / "telegram-phintraprofits" / "cursor.json").write_text('{"cursor":35468}\n')
    monkeypatch.setenv("BURSAWATCH_ALLOW_COMPATIBLE_CATALOG_TRANSITION_APPLY", "1")
    with pytest.raises(TransitionBlocked, match="changed after preview"):
        apply_plan(plan, prior, target, root)

    (root / "telegram-phintraprofits" / "cursor.json").unlink()
    with pytest.raises(TransitionBlocked, match="cursor is missing"):
        build_plan(prior, target, root)


def test_transition_resumes_after_marker_write_before_journal_completion(tmp_path, monkeypatch):
    prior, target = _catalogs()
    root = _state(tmp_path)
    plan = build_plan(prior, target, root)
    journal_path = root / "catalog-transitions" / "compatible-3-to-4.json"
    journal_path.parent.mkdir(mode=0o700)
    journal_path.write_text(json.dumps({"version": 1, "status": "applying", "plan": plan}))
    os.chmod(journal_path, 0o600)
    (root / "catalog-revision.json").write_text('{"revision":4}\n')
    monkeypatch.setenv("BURSAWATCH_ALLOW_COMPATIBLE_CATALOG_TRANSITION_APPLY", "1")

    result = apply_plan(plan, prior, target, root)

    assert result["status"] == "applied"
    assert json.loads(journal_path.read_text())["status"] == "complete"


def test_transition_cli_requires_private_plan_and_explicit_apply(tmp_path, monkeypatch, capsys):
    prior, target = _catalogs()
    root = _state(tmp_path)
    prior_path = tmp_path / "prior.json"
    target_path = tmp_path / "target.json"
    prior_path.write_text(json.dumps(prior))
    target_path.write_text(json.dumps(target))
    plan_path = tmp_path / "private" / "plan.json"
    args = ["--prior-catalog", str(prior_path), "--target-catalog", str(target_path), "--state-root", str(root), "--plan-file", str(plan_path)]

    assert main(["preview", *args]) == 0
    assert plan_path.stat().st_mode & 0o777 == 0o600
    assert json.loads(capsys.readouterr().out)["status"] == "preview"
    assert main(["apply", *args]) == 2
    assert json.loads((root / "catalog-revision.json").read_text())["revision"] == 3
    capsys.readouterr()

    monkeypatch.setenv("BURSAWATCH_ALLOW_COMPATIBLE_CATALOG_TRANSITION_APPLY", "1")
    assert main(["apply", *args]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "applied"


# --- Retire mode: pause or remove one Telegram subscription without a hand-written transition ---

def _retire_catalogs(endpoint: str | None = None, capability: str | None = None):
    prior, _ = _catalogs()
    target = {"revision": 4, "updated_at": "2026-09-28T00:00:00Z", "selected_securities": list(prior["selected_securities"]), "subscriptions": copy.deepcopy(prior["subscriptions"])}
    for row in target["subscriptions"]:
        if row["endpoint_id"] == endpoint and capability in (None, row["capability_id"]):
            row["enabled"] = False
            row["source"] = "unset"
    return prior, target


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_retire_removes_one_endpoint_and_leaves_every_cursor_in_place(tmp_path, monkeypatch):
    prior, target = _retire_catalogs("telegram:tuntunsekuritas")
    root = _state(tmp_path)
    before = _snapshot(root)
    plan = build_plan(prior, target, root, retire=True)
    assert plan["retire"] is True and plan["retired_endpoints"] == ["telegram:tuntunsekuritas"]
    assert plan["enabled_telegram_endpoints"] == ["telegram:kelasinvestasiid", "telegram:phintasprofits", "telegram:phintraprofits"]
    assert len(plan["cursor_sha256"]) == 3  # only retained endpoints are required to have a cursor
    monkeypatch.setenv("BURSAWATCH_ALLOW_COMPATIBLE_CATALOG_TRANSITION_APPLY", "1")

    result = apply_plan(plan, prior, target, root, retire=True)

    after = _snapshot(root)
    assert result["status"] == "applied" and result["preserved_cursor_count"] == 3
    assert json.loads((root / "catalog-revision.json").read_text()) == {"revision": 4}
    assert {path: content for path, content in after.items() if not path.startswith("catalog-")} == {path: content for path, content in before.items() if not path.startswith("catalog-")}
    assert json.loads((root / "catalog-transitions" / "compatible-3-to-4.json").read_text())["plan"]["retired_endpoints"] == ["telegram:tuntunsekuritas"]
    assert apply_plan(plan, prior, target, root, retire=True)["status"] == "applied"  # idempotent


def test_retire_of_one_capability_keeps_the_endpoint_and_its_cursor(tmp_path):
    prior, target = _retire_catalogs("telegram:phintasprofits", "stock_status")
    plan = build_plan(prior, target, _state(tmp_path), retire=True)
    assert plan["retired_endpoints"] == [] and "telegram:phintasprofits" in plan["enabled_telegram_endpoints"]


def test_retire_is_opt_in_and_strict_mode_still_blocks_removal(tmp_path):
    prior, target = _retire_catalogs("telegram:tuntunsekuritas")
    with pytest.raises(TransitionBlocked, match="enabled Telegram"):
        build_plan(prior, target, _state(tmp_path))


@pytest.mark.parametrize("change", ["retained_row_changed", "row_enabled", "nothing_removed"])
def test_retire_refuses_anything_but_removal(tmp_path, change):
    prior, target = _retire_catalogs("telegram:tuntunsekuritas")
    if change == "retained_row_changed":
        target["subscriptions"][0]["settings"] = {"language": "en"}
    elif change == "row_enabled":
        extra = copy.deepcopy(prior["subscriptions"][0])
        extra.update(endpoint_id="telegram:phintasprofits", capability_id="stock_status", settings={"language": "en"})
        target["subscriptions"].append(dict(extra, endpoint_id="telegram:phintasprofits", address="phintasprofits"))
        target["subscriptions"][0]["capability_id"] = "macro_news"
    else:
        prior, target = _catalogs()
        target["subscriptions"] = [row for row in target["subscriptions"] if row["platform"] == "telegram"]
    with pytest.raises(TransitionBlocked):
        build_plan(prior, target, _state(tmp_path), retire=True)


def test_retire_apply_must_repeat_the_previewed_mode(tmp_path, monkeypatch):
    prior, target = _retire_catalogs("telegram:tuntunsekuritas")
    root = _state(tmp_path)
    plan = build_plan(prior, target, root, retire=True)
    monkeypatch.setenv("BURSAWATCH_ALLOW_COMPATIBLE_CATALOG_TRANSITION_APPLY", "1")
    with pytest.raises(TransitionBlocked):
        apply_plan(plan, prior, target, root)  # strict apply of a retire preview
    assert json.loads((root / "catalog-revision.json").read_text()) == {"revision": 3}


def test_retire_command_line_requires_the_flag(tmp_path, monkeypatch, capsys):
    prior, target = _retire_catalogs("telegram:tuntunsekuritas")
    root = _state(tmp_path)
    paths = {name: tmp_path / f"{name}.json" for name in ("prior", "target")}
    for name, value in (("prior", prior), ("target", target)):
        paths[name].write_text(json.dumps(value))
    plan_file = tmp_path / "plans" / "plan.json"
    base = ["--prior-catalog", str(paths["prior"]), "--target-catalog", str(paths["target"]), "--state-root", str(root), "--plan-file", str(plan_file)]
    assert main(["preview", *base]) == 2
    assert main(["preview", *base, "--retire"]) == 0
    monkeypatch.setenv("BURSAWATCH_ALLOW_COMPATIBLE_CATALOG_TRANSITION_APPLY", "1")
    assert main(["apply", *base]) == 2
    assert main(["apply", *base, "--retire"]) == 0
    assert json.loads((root / "catalog-revision.json").read_text()) == {"revision": 4}
