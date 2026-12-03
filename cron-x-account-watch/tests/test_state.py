import json

import state


def test_analysis_failure_retains_evidence_and_does_not_mark_item_ineligible(tmp_path):
    value = state.new_state()
    event = {"profile_id": "example", "post_id": "42", "source_event_key": "event-42", "post": {"text": "company news"}}
    value["outbox"].append(event)
    value["source_events"]["event-42"] = {"outcome": "accepted"}
    state.quarantine_analysis_failure(value, event)
    path = tmp_path / "state.json"
    state.save_state(path, value)
    saved = state.load_state(path)
    assert saved["outbox"] == []
    assert saved["analysis_failures"][0]["post"]["text"] == "company news"
    assert saved["source_events"]["event-42"]["outcome"] == "analysis_failed"
from datetime import UTC, datetime, timedelta
from models import PostKind, SourceMedia, SourcePost


def test_load_state_migrates_legacy_ready_summary_to_pending_agent_task(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "version": 1,
        "profiles": {"rickyho1989": {"cursor": "102"}},
        "outbox": [{
            "profile_id": "rickyho1989",
            "post_id": "102",
            "text_index": 0,
            "media_index": 0,
            "post": {},
            "summary": "*(Ringkasan)* Legacy output.",
            "summary_phase": "ready",
            "summary_lease_until": None,
        }],
    }), encoding="utf-8")

    value = state.load_state(path)

    event = value["outbox"][0]
    assert event["agent_phase"] == "pending"
    assert event["agent_lease_until"] is None
    assert event["title"] is None
    assert event["summary"] is None
    assert "summary_phase" not in event


def test_load_state_adds_filtered_counter_to_existing_live_state(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"version": 1, "profiles": {}, "outbox": []}), encoding="utf-8")

    value = state.load_state(path)

    assert state.take_filtered_since_last_heartbeat(value) == 0
    assert value["filtered_since_last_heartbeat"] == 0


def test_load_state_migrates_legacy_profile_cooldown_to_global_three_hours(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "version": 2,
        "profiles": {"kutekians": {"cursor": "101", "source_retry_until": "2026-08-24T11:31:00+07:00"}},
        "outbox": [],
    }), encoding="utf-8")
    before = datetime.now(UTC)

    value = state.load_state(path)

    retry_until = datetime.fromisoformat(value["source_retry_until"])
    assert retry_until >= before + timedelta(seconds=state.SOURCE_RATE_LIMIT_COOLDOWN_SECONDS - 1)
    assert retry_until <= datetime.now(UTC) + timedelta(seconds=state.SOURCE_RATE_LIMIT_COOLDOWN_SECONDS + 1)
    assert "source_retry_until" not in value["profiles"]["kutekians"]


def test_new_state_contains_delivery_ledger_and_cleanup_queue():
    value = state.new_state()

    assert value["version"] == state.STATE_VERSION
    assert value["deliveries"] == []
    assert value["cleanup"] == []


def test_ineligible_group_event_suppression_is_durable(tmp_path):
    value = state.new_state()
    event = {"profile_id": "wavetiga", "post_id": "101", "source_event_key": "source-101",
             "enabled_capabilities": ["company_news"], "route": "id_stocks_swing"}
    value["outbox"].append(event)
    value["source_events"]["source-101"] = {"version": 1, "outcome": "accepted", "enabled_capabilities": ["company_news"]}
    state.suppress_ineligible(value, event)
    path = tmp_path / "x.json"
    state.save_state(path, value)

    loaded = state.load_state(path)
    assert loaded["outbox"] == []
    assert loaded["source_events"]["source-101"]["outcome"] == "suppressed_ineligible"
    assert loaded["source_events"]["source-101"]["enabled_capabilities"] == ["company_news"]


def test_load_state_adds_pending_board_handoff_to_existing_outbox_event(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "version": 2,
        "profiles": {},
        "outbox": [{"profile_id": "marketwriter", "post_id": "101"}],
    }), encoding="utf-8")

    event = state.load_state(path)["outbox"][0]

    assert event["board_phase"] == "pending"
    assert event["board_attempts"] == 0
    assert event["board_next_attempt_at"] is None
    assert event["board_last_error"] is None


def test_source_retry_cooldown_expires_without_touching_cursor():
    now = datetime(2026, 8, 24, 10, 0, tzinfo=UTC)
    value = state.new_state()
    value["profiles"]["kutekians"] = {"cursor": "101"}

    state.set_source_retry(value, now, 60)

    assert state.source_retry_active(value, now + timedelta(seconds=59)) is True
    assert value["profiles"]["kutekians"]["cursor"] == "101"
    assert state.source_retry_active(value, now + timedelta(seconds=60)) is False
    assert "source_retry_until" not in value


def test_delivery_ledger_keeps_message_ids_and_queues_old_bundle_cleanup():
    value = state.new_state()
    event = {
        "profile_id": "kutekians",
        "post_id": "101",
        "thread_root_id": "101",
        "post": {"post_id": "101", "published_at": "2026-08-21T10:00:00+00:00", "url": "https://x.com/Kutekians/status/101"},
        "thread_posts": [{"post_id": "101", "published_at": "2026-08-21T10:00:00+00:00", "url": "https://x.com/Kutekians/status/101"}],
        "text_message_ids": ["old-text"],
        "media_message_ids": ["old-media"],
    }
    old = state.record_delivery(value, event, "channel", datetime(2026, 8, 21, tzinfo=UTC), False)
    replacement = dict(event, post_id="102", thread_root_id="102", post={**event["post"], "post_id": "102"}, thread_posts=[{**event["thread_posts"][0], "post_id": "102"}], text_message_ids=["new-text"], media_message_ids=[], replacement_of=[old["delivery_id"]])

    new = state.record_delivery(value, replacement, "channel", datetime(2026, 8, 21, 1, tzinfo=UTC), False)
    state.queue_replacement_cleanup(value, new)

    assert new["text_message_ids"] == ["new-text"]
    assert value["cleanup"][0]["message_ids"] == ["old-text", "old-media"]
    assert old["replacement_pending"] is True


def test_empty_first_poll_then_first_post_initializes_without_backfill(config_path):
    profile = __import__("config").load_watch_config(config_path).profiles[0]
    first_poll = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    first_post = SourcePost(profile.id, "101", "https://x.com/Kutekians/status/101", first_poll + timedelta(minutes=5), "First observed post", PostKind.NORMAL, None, None, (), ())
    newer_post = SourcePost(profile.id, "102", "https://x.com/Kutekians/status/102", first_poll + timedelta(minutes=15), "Genuinely newer post", PostKind.NORMAL, None, None, (), ())
    value = state.new_state()

    assert state.observe_posts(value, profile, [], lambda post: post.kind is PostKind.NORMAL, now=first_poll) == (0, None)
    assert value["profiles"][profile.id]["cursor"] is None

    assert state.observe_posts(value, profile, [first_post], lambda post: post.kind is PostKind.NORMAL, now=first_poll + timedelta(minutes=10)) == (0, None)
    assert value["profiles"][profile.id]["cursor"] == "101"
    assert value["outbox"] == []

    assert state.observe_posts(value, profile, [first_post, newer_post], lambda post: post.kind is PostKind.NORMAL, now=first_poll + timedelta(minutes=20)) == (1, None)
    assert [event["post_id"] for event in value["outbox"]] == ["102"]


def test_self_chain_continuation_keeps_first_observation_settle_deadline(config_path):
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["profiles"][0]["thread_handling"]["settle_minutes"] = 15
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    profile = __import__("config").load_watch_config(config_path).profiles[0]
    started = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    root = SourcePost(profile.id, "101", "https://x.com/Kutekians/status/101", started, "Root context", PostKind.NORMAL, None, None, (SourceMedia("https://img.example/root.jpg", 0),), ())
    child = SourcePost(profile.id, "102", "https://x.com/Kutekians/status/102", started + timedelta(minutes=1), "Continuation", PostKind.QUOTE, "https://x.com/Kutekians/status/101", "Root context", (SourceMedia("https://img.example/child.jpg", 0),), (), "https://x.com/Kutekians/status/101")
    value = state.new_state()
    value["profiles"][profile.id] = {"cursor": "100"}
    state.observe_posts(value, profile, [root], lambda post: post.kind is PostKind.NORMAL, lambda post: post.related_url is not None, started)
    assert state.is_ready(value["outbox"][0], started + timedelta(minutes=14)) is False
    assert state.is_ready(value["outbox"][0], started + timedelta(minutes=15)) is True
    state.observe_posts(value, profile, [root, child], lambda post: post.kind is PostKind.NORMAL, lambda post: post.related_url is not None, started + timedelta(minutes=1))
    event = value["outbox"][0]
    assert len(value["outbox"]) == 1
    assert [post["post_id"] for post in event["thread_posts"]] == ["101", "102"]
    assert state.is_ready(event, started + timedelta(minutes=14)) is False
    assert state.is_ready(event, started + timedelta(minutes=15)) is True


def test_same_poll_root_and_continuation_use_the_newest_complete_thread(config_path):
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["profiles"][0]["thread_handling"]["settle_minutes"] = 15
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    profile = __import__("config").load_watch_config(config_path).profiles[0]
    now = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    root = SourcePost(profile.id, "101", "https://x.com/Kutekians/status/101", now, "Root", PostKind.NORMAL, None, None, (), ())
    child = SourcePost(profile.id, "102", "https://x.com/Kutekians/status/102", now + timedelta(minutes=2), "Child", PostKind.QUOTE, "https://x.com/Kutekians/status/101", "Root", (), (), "https://x.com/Kutekians/status/101")
    value = state.new_state()
    value["profiles"][profile.id] = {"cursor": "100"}
    state.observe_posts(value, profile, [root, child], lambda post: post.kind is PostKind.NORMAL, lambda post: post.related_url is not None, now)
    event = value["outbox"][0]
    assert len(value["outbox"]) == 1
    assert event["post_id"] == "102"
    assert [post["post_id"] for post in event["thread_posts"]] == ["101", "102"]
    assert state.is_ready(event, now) is False
    assert state.is_ready(event, now + timedelta(minutes=15)) is True


def test_disabled_thread_handling_delivers_without_a_quiet_window(config_path, profile_payload):
    profile_payload["thread_handling"]["mode"] = "disabled"
    config_path.write_text(json.dumps({"version": 1, "profiles": [profile_payload]}), encoding="utf-8")
    profile = __import__("config").load_watch_config(config_path).profiles[0]
    now = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    post = SourcePost(profile.id, "101", "https://x.com/Kutekians/status/101", now, "Immediate", PostKind.NORMAL, None, None, (), ())
    value = state.new_state()
    value["profiles"][profile.id] = {"cursor": "100"}

    state.observe_posts(value, profile, [post], lambda candidate: candidate.kind is PostKind.NORMAL, now=now)

    assert state.is_ready(value["outbox"][0], now) is True


def test_split_news_cleanup_tracks_each_actual_destination():
    value=state.new_state()
    old={'delivery_id':'writer:101','channel_id':'123','text_message_ids':['1001','1002'],'text_destinations':['123','456'],'media_message_ids':['1003'],'superseded_by':None}
    value['deliveries'].append(old)
    state.queue_replacement_cleanup(value,{'delivery_id':'writer:102','replacement_of':['writer:101']})
    assert {r['channel_id']:r['message_ids'] for r in value['cleanup']}=={'123':['1001','1003'],'456':['1002']}
    state.finish_cleanup(value,value['cleanup'][0])
    assert old.get('superseded_by') is None and old['replacement_pending']
    state.finish_cleanup(value,value['cleanup'][0])
    assert old['superseded_by']=='writer:102' and not old['replacement_pending']
