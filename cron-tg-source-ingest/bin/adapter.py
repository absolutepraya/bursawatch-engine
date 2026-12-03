"""Future-only Telegram intake for the source event inbox.

This module has no Discord or Board credentials.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for package in ("lib-bursawatch-control", "lib-bursawatch-source-ingest"):
    candidate = ROOT / package / "bin"
    if not candidate.exists():
        candidate = Path.home() / ".agents" / "skills" / package / "bin"
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from legacy_cursor_seed import LegacySeedBlocked, plan_catalog_revision_transition, plan_seed, read_legacy_snapshot
from source_ingest import bind_catalog_revision
from source_event_client import SourceEventHandoff


def _rich_text(node: Any) -> str:
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, (list, tuple)):
        return "".join(_rich_text(item) for item in node)
    for field in ("texts", "text", "alt", "source"):
        value = getattr(node, field, None)
        if value is not None:
            return _rich_text(value)
    return ""


def _rich_page_lines(node: Any) -> list[str]:
    if node is None:
        return []
    if isinstance(node, (list, tuple)):
        return [line for item in node for line in _rich_page_lines(item)]
    if type(node).__name__.startswith("Text"):
        text = _rich_text(node).strip()
        return [text] if text else []
    cells = getattr(node, "cells", None)
    if cells is not None:
        row = " | ".join(line for cell in cells for line in _rich_page_lines(cell))
        return [row] if row else []
    return [line for field in ("title", "subtitle", "author", "text", "caption", "credit", "items", "blocks", "rows", "articles")
            for line in _rich_page_lines(getattr(node, field, None))]


def _message_text(message: Any) -> str:
    ordinary = getattr(message, "raw_text", None) or getattr(message, "message", None)
    if ordinary:
        return ordinary
    blocks = getattr(getattr(message, "rich_message", None), "blocks", None) or ()
    paragraphs = ("\n".join(_rich_page_lines(block)) for block in blocks)
    return "\n\n".join(paragraph for paragraph in paragraphs if paragraph)


PILOT = {
    "telegram:phintraprofits": ("1444713822", "phintraco", frozenset({"trading_plans"})),
    "telegram:phintasprofits": (None, "phintraco", frozenset({"company_news", "macro_news", "stock_status", "trading_plans"})),
    "telegram:kelasinvestasiid": ("2142109618", "kelas-investasi", frozenset({"swing_support"})),
    "telegram:tuntunsekuritas": (None, "tuntun", frozenset({"company_news", "macro_news"})),
}
PHINTRACO_TELEGRAM_ENDPOINTS = frozenset({"telegram:phintraprofits", "telegram:phintasprofits"})
MARKET_NEWS_PHASES = frozenset({
    "pending_analysis", "awaiting_agent", "pending_selection", "pending_delivery",
    "suppressed_rank", "suppressed_duplicate", "suppressed_ineligible",
    "delivered", "delivery_failed", "abandoned",
})
MARKET_NEWS_CUTOVER_CAPABILITIES = {
    "telegram:phintasprofits": frozenset({"company_news", "macro_news", "stock_status"}),
    "telegram:tuntunsekuritas": frozenset({"company_news", "macro_news"}),
}
ACTIVE_MARKET_NEWS_PHASES = frozenset({
    "pending_analysis", "awaiting_agent", "pending_selection", "pending_delivery",
})
MAX_BATCH = 20
MAX_MEDIA_OBJECT_BYTES = 15 * 1024 * 1024


class IntakeBlocked(RuntimeError):
    """A source message needs an operator-reviewed migration or durable media."""


def _legacy_cursor_seed_spec(legacy_state_path: Path, endpoint: dict[str, Any], catalog_revision: int) -> dict[str, Any]:
    """Validate a Telegram legacy boundary and return immutable seed inputs."""
    if endpoint.get("endpoint_id") == "telegram:phintraprofits":
        field = "observed_message_id"
        pending_key = "outbox"
    elif endpoint.get("endpoint_id") in {"telegram:phintasprofits", "telegram:tuntunsekuritas"}:
        provider_name = "phintraco" if endpoint["endpoint_id"] == "telegram:phintasprofits" else "tuntun"
        field = f"providers.{provider_name}.observed_message_id"
        pending_key = None
    elif endpoint.get("endpoint_id") == "telegram:kelasinvestasiid":
        field = "cursor"
        pending_key = "pending"
    else:
        raise LegacySeedBlocked("Telegram endpoint has no reviewed legacy cursor mapping")
    expected_provider, expected_publisher, _ = PILOT[endpoint["endpoint_id"]]
    expected = ("telegram", endpoint["endpoint_id"], expected_publisher, endpoint["endpoint_id"].split(":", 1)[1], expected_provider)
    observed = tuple(endpoint.get(key) for key in ("platform", "endpoint_id", "publisher_id", "address", "provider_id"))
    if observed != expected or endpoint.get("catalog_revision") != catalog_revision:
        raise LegacySeedBlocked("Telegram endpoint identity or catalog revision differs from the reviewed binding")
    raw, legacy = read_legacy_snapshot(legacy_state_path)
    if endpoint["endpoint_id"] in {"telegram:phintasprofits", "telegram:tuntunsekuritas"}:
        if legacy.get("version") != 1:
            raise LegacySeedBlocked("Market News state version is unsupported for News cursor seeding")
        providers = legacy.get("providers")
        provider_name = "phintraco" if endpoint["endpoint_id"] == "telegram:phintasprofits" else "tuntun"
        lane = providers.get(provider_name) if type(providers) is dict else None
        boundary = lane.get("observed_message_id") if type(lane) is dict else None
        candidates = legacy.get("candidates")
        if type(candidates) is not dict:
            raise LegacySeedBlocked("Market News candidate state is unavailable for News cursor seeding")
        for record in candidates.values():
            candidate = record.get("candidate") if type(record) is dict else None
            if type(candidate) is not dict or type(record.get("phase")) is not str:
                raise LegacySeedBlocked("Market News candidate state is malformed")
            if candidate.get("provider") not in {"phintraco", "tuntun"} or record["phase"] not in MARKET_NEWS_PHASES:
                raise LegacySeedBlocked("Market News candidate state contains an unsupported outcome")
            if candidate.get("provider") == provider_name and record["phase"] in ACTIVE_MARKET_NEWS_PHASES:
                raise LegacySeedBlocked(f"pending {provider_name.title()} Market News candidates must be reconciled before cursor seeding")
        if provider_name == "phintraco":
            stats = legacy.get("stats")
            status_events = stats.get("stock_status_events", {}) if type(stats) is dict else None
            if type(status_events) is not dict:
                raise LegacySeedBlocked("Market News stock-status state is unavailable for Phintraco cursor seeding")
            for event in status_events.values():
                if type(event) is not dict or type(event.get("phase")) is not str:
                    raise LegacySeedBlocked("Market News stock-status state is malformed")
                if event["phase"] not in {"pending_delivery", "delivered", "rejected"}:
                    raise LegacySeedBlocked("Market News stock-status state contains an unsupported outcome")
                if event["phase"] == "pending_delivery":
                    raise LegacySeedBlocked("pending Phintraco stock-status deliveries must be reconciled before cursor seeding")
    else:
        boundary = legacy.get(field)
    if type(boundary) is not int or boundary < 0:
        raise LegacySeedBlocked(f"Telegram legacy {field} boundary is invalid")
    pending = legacy.get(pending_key) if pending_key is not None else None
    if pending:
        raise LegacySeedBlocked(f"Telegram legacy {pending_key} work must be reconciled before cursor seeding")
    if endpoint["endpoint_id"] == "telegram:kelasinvestasiid" and legacy.get("outbox"):
        raise LegacySeedBlocked("Kelas legacy outbox work must be reconciled before cursor seeding")
    return {
        "legacy_state_path": legacy_state_path,
        "endpoint": endpoint,
        "snapshot_bytes": raw,
        "anchor": str(boundary),
        "cursor_shape": "telegram",
        "bootstrap_anchor": str(boundary) if endpoint["endpoint_id"] == "telegram:kelasinvestasiid" else None,
    }


def plan_legacy_cursor_seed(
    legacy_state_path: Path,
    state_root: Path,
    endpoint: dict[str, Any],
    catalog_revision: int,
    *,
    transition_from_revision: int | None = None,
    allow_existing_matching_cursor: bool = False,
    allow_target_revision_during_resume: bool = False,
    apply: bool = False,
    expected_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preview or seed the exact Telegram message boundary from a snapshot."""
    spec = _legacy_cursor_seed_spec(legacy_state_path, endpoint, catalog_revision)
    return plan_seed(
        **spec,
        state_root=state_root,
        catalog_revision=catalog_revision,
        expected_current_catalog_revision=transition_from_revision,
        allowed_current_catalog_revisions=(transition_from_revision, catalog_revision) if transition_from_revision is not None and allow_target_revision_during_resume else None,
        allow_existing_matching_cursor=allow_existing_matching_cursor,
        apply=apply,
        expected_plan=expected_plan,
    )


def _validate_market_news_catalog_transition(prior: dict[str, Any], target: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Allow only activation of the reviewed legacy Market News endpoints."""
    if (
        type(prior) is not dict
        or type(target) is not dict
        or type(prior.get("revision")) is not int
        or type(target.get("revision")) is not int
        or target["revision"] != prior["revision"] + 1
        or type(prior.get("subscriptions")) is not list
        or type(target.get("subscriptions")) is not list
        or prior.get("selected_securities") != target.get("selected_securities")
    ):
        raise LegacySeedBlocked("catalog snapshots do not describe one consecutive revision")

    def keyed(snapshot: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
        result = {}
        for row in snapshot["subscriptions"]:
            if type(row) is not dict or type(row.get("endpoint_id")) is not str or type(row.get("capability_id")) is not str:
                raise LegacySeedBlocked("catalog subscription identity is invalid")
            key = (row["endpoint_id"], row["capability_id"])
            if key in result:
                raise LegacySeedBlocked("catalog contains duplicate endpoint capabilities")
            result[key] = row
        return result

    old_rows, new_rows = keyed(prior), keyed(target)
    if set(old_rows) != set(new_rows):
        raise LegacySeedBlocked("catalog transition cannot add or remove endpoint capabilities")
    allowed = {
        (endpoint_id, capability)
        for endpoint_id, capabilities in MARKET_NEWS_CUTOVER_CAPABILITIES.items()
        for capability in capabilities
    }
    if not allowed <= set(old_rows):
        raise LegacySeedBlocked("catalog is missing a reviewed Market News capability")
    changed = set()
    for key, old in old_rows.items():
        new = new_rows[key]
        if old == new:
            continue
        if key not in allowed or old.get("enabled") is not False or new.get("enabled") is not True:
            raise LegacySeedBlocked("catalog transition changes work outside the approved News activation")
        stable_old = {name: value for name, value in old.items() if name not in {"enabled", "source"}}
        stable_new = {name: value for name, value in new.items() if name not in {"enabled", "source"}}
        if stable_old != stable_new or new.get("verification_status") != "verified" or new.get("source") != "endpoint_override":
            raise LegacySeedBlocked("Market News activation changes source identity or settings")
        changed.add(key)
    if changed != allowed:
        raise LegacySeedBlocked("catalog transition must activate the complete legacy News scope")

    result: dict[str, dict[str, Any]] = {}
    for endpoint_id, capabilities in MARKET_NEWS_CUTOVER_CAPABILITIES.items():
        rows = [new_rows[(endpoint_id, capability)] for capability in sorted(capabilities)]
        if any(row.get("enabled") is not True or row.get("verification_status") != "verified" for row in rows):
            raise LegacySeedBlocked("target Market News endpoint is not enabled and verified")
        first = rows[0]
        identity = (first.get("platform"), first.get("publisher_id"), first.get("address"), first.get("provider_id"))
        if identity != ("telegram", PILOT[endpoint_id][1], endpoint_id.split(":", 1)[1], PILOT[endpoint_id][0]):
            raise LegacySeedBlocked("target Market News endpoint identity differs from the adapter binding")
        if any((row.get("platform"), row.get("publisher_id"), row.get("address"), row.get("provider_id")) != identity for row in rows):
            raise LegacySeedBlocked("target Market News endpoint identity differs across capabilities")
        result[endpoint_id] = {
            "platform": "telegram",
            "endpoint_id": endpoint_id,
            "publisher_id": first["publisher_id"],
            "address": first["address"],
            "provider_id": first["provider_id"],
            "catalog_revision": target["revision"],
            "capabilities": set(capabilities),
        }
    return result


def plan_market_news_catalog_transition(
    prior_catalog: dict[str, Any],
    target_catalog: dict[str, Any],
    legacy_state_path: Path,
    state_root: Path,
    *,
    apply: bool = False,
    expected_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preview or apply the paired Phintraco News and Tuntun cutover seeds."""
    targets = _validate_market_news_catalog_transition(prior_catalog, target_catalog)
    seed_specs = [
        _legacy_cursor_seed_spec(legacy_state_path, targets[endpoint_id], target_catalog["revision"])
        for endpoint_id in sorted(MARKET_NEWS_CUTOVER_CAPABILITIES)
    ]
    prior_digest = hashlib.sha256(json.dumps(prior_catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    target_digest = hashlib.sha256(json.dumps(target_catalog, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return plan_catalog_revision_transition(
        state_root=state_root,
        from_revision=prior_catalog["revision"],
        to_revision=target_catalog["revision"],
        seeds=seed_specs,
        metadata={"prior_effective_catalog_sha256": prior_digest, "target_effective_catalog_sha256": target_digest},
        apply=apply,
        expected_plan=expected_plan,
    )


PHINTAS_SWING_CATALOG_APPLY_GUARD = "BURSAWATCH_ALLOW_PHINTAS_SWING_CATALOG_TRANSITION_APPLY"


def _phintas_swing_catalog_rows(snapshot: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    if type(snapshot) is not dict or type(snapshot.get("subscriptions")) is not list:
        raise LegacySeedBlocked("effective catalog subscriptions are invalid")
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for row in snapshot["subscriptions"]:
        if (type(row) is not dict or type(row.get("endpoint_id")) is not str
                or type(row.get("capability_id")) is not str):
            raise LegacySeedBlocked("effective catalog subscription identity is invalid")
        key = (row["endpoint_id"], row["capability_id"])
        if key in result:
            raise LegacySeedBlocked("effective catalog contains duplicate subscriptions")
        result[key] = row
    return result


def plan_phintas_swing_catalog_transition(
    prior_catalog: dict[str, Any],
    target_catalog: dict[str, Any],
    state_root: Path,
    *,
    apply: bool = False,
    expected_plan: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move swing intake to the canonical Phintas handle without changing cursors."""
    if (type(prior_catalog) is not dict or type(target_catalog) is not dict
            or type(prior_catalog.get("revision")) is not int
            or type(target_catalog.get("revision")) is not int
            or target_catalog["revision"] != prior_catalog["revision"] + 1):
        raise LegacySeedBlocked("Phintas swing transition requires consecutive catalog revisions")
    securities = prior_catalog.get("selected_securities")
    if (type(securities) is not list or any(type(value) is not str for value in securities)
            or target_catalog.get("selected_securities") != securities):
        raise LegacySeedBlocked("selected securities changed or are invalid")
    try:
        endpoints(prior_catalog)
        endpoints(target_catalog)
    except (IntakeBlocked, KeyError, TypeError, ValueError) as error:
        raise LegacySeedBlocked("catalog snapshot is outside the reviewed Telegram pilot") from error

    old_key = ("telegram:phintraprofits", "trading_plans")
    new_key = ("telegram:phintasprofits", "trading_plans")
    old_rows = _phintas_swing_catalog_rows(prior_catalog)
    new_rows = _phintas_swing_catalog_rows(target_catalog)
    if set(old_rows) != set(new_rows):
        raise LegacySeedBlocked("catalog compatibility changed; capture both snapshots after the compatibility release")
    changed = {key for key in old_rows if old_rows[key] != new_rows[key]}
    if changed != {old_key, new_key}:
        raise LegacySeedBlocked("catalog transition must change only the legacy and canonical trading_plans rows")

    legacy_before, legacy_after = old_rows[old_key], new_rows[old_key]
    canonical_before, canonical_after = old_rows[new_key], new_rows[new_key]
    expected_legacy_identity = {
        "platform": "telegram", "endpoint_id": old_key[0], "publisher_id": "phintraco",
        "address": "phintraprofits", "provider_id": "1444713822",
        "capability_id": "trading_plans", "pipeline": "swing_plan",
        "verification_status": "verified", "settings": {},
    }
    expected_canonical_identity = {
        "platform": "telegram", "endpoint_id": new_key[0], "publisher_id": "phintraco",
        "address": "phintasprofits", "provider_id": None,
        "capability_id": "trading_plans", "pipeline": "swing_plan",
        "verification_status": "verified", "settings": {},
    }
    for label, row, identity in (
        ("legacy prior", legacy_before, expected_legacy_identity),
        ("legacy target", legacy_after, expected_legacy_identity),
        ("canonical prior", canonical_before, expected_canonical_identity),
        ("canonical target", canonical_after, expected_canonical_identity),
    ):
        if any(row.get(field) != value for field, value in identity.items()):
            raise LegacySeedBlocked(f"{label} trading_plans identity or settings changed")
    if (legacy_before.get("enabled") is not True or legacy_after.get("enabled") is not False
            or legacy_before.get("source") != "endpoint_override"
            or legacy_after.get("source") != "endpoint_override"):
        raise LegacySeedBlocked("legacy trading_plans subscription must be disabled by its explicit endpoint override")
    if (canonical_before.get("enabled") is not False or canonical_before.get("source") not in {"unset", "endpoint_override"}
            or canonical_after.get("enabled") is not True
            or canonical_after.get("source") != "endpoint_override"):
        raise LegacySeedBlocked("canonical trading_plans subscription must be enabled by an explicit endpoint override")

    target_capabilities = {
        key[1] for key, row in new_rows.items()
        if key[0] == "telegram:phintasprofits" and row.get("platform") == "telegram" and row.get("enabled") is True
    }
    if target_capabilities != {"company_news", "macro_news", "stock_status", "trading_plans"}:
        raise LegacySeedBlocked("target Phintas subscriptions differ from the reviewed source scope")

    state = Path(state_root).expanduser()
    if state.is_symlink():
        raise LegacySeedBlocked("source state root cannot be a symlink")
    try:
        root = state.resolve(strict=True)
        root_info = root.stat()
    except OSError as error:
        raise LegacySeedBlocked("source state root is unavailable") from error
    if not root.is_dir() or stat.S_IMODE(root_info.st_mode) & 0o077:
        raise LegacySeedBlocked("source state root must be a private directory")
    cursor_path = root / "telegram-phintasprofits" / "cursor.json"
    if cursor_path.is_symlink() or not cursor_path.is_file():
        raise LegacySeedBlocked("the initialized Phintas cursor is required; cursor seeding is not allowed")
    if stat.S_IMODE(cursor_path.stat().st_mode) != 0o600:
        raise LegacySeedBlocked("the Phintas cursor must have mode 0600")
    try:
        cursor = json.loads(cursor_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise LegacySeedBlocked("the initialized Phintas cursor is invalid") from error
    if (type(cursor) is not dict or type(cursor.get("cursor")) is not int or cursor["cursor"] < 0
            or ("bootstrap_cursor" in cursor and (type(cursor["bootstrap_cursor"]) is not int
                                                    or not 0 <= cursor["bootstrap_cursor"] <= cursor["cursor"]))):
        raise LegacySeedBlocked("the initialized Phintas cursor is invalid")

    def catalog_digest(value: dict[str, Any]) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    metadata = {
        "reason": "Move trading_plans from the stale Phintraprofits alias to the canonical Phintas endpoint without changing cursors or replaying backlog.",
        "prior_effective_catalog_sha256": catalog_digest(prior_catalog),
        "target_effective_catalog_sha256": catalog_digest(target_catalog),
        "subscription_move": {
            "disabled": {"endpoint_id": old_key[0], "capability_id": old_key[1]},
            "enabled": {"endpoint_id": new_key[0], "capability_id": new_key[1]},
        },
        "preserved_cursor": {
            "endpoint_id": "telegram:phintasprofits",
            "path": str(cursor_path),
            "message_id": cursor["cursor"],
            "sha256": hashlib.sha256(cursor_path.read_bytes()).hexdigest(),
        },
    }
    return plan_catalog_revision_transition(
        state_root=root,
        from_revision=prior_catalog["revision"],
        to_revision=target_catalog["revision"],
        seeds=[],
        metadata=metadata,
        allow_empty_seeds=True,
        apply=apply,
        expected_plan=expected_plan,
        apply_guard_env=PHINTAS_SWING_CATALOG_APPLY_GUARD,
    )


def endpoints(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Accept one effective catalog snapshot, rejecting unknown enabled work."""
    if type(snapshot) is not dict or type(snapshot.get("subscriptions")) is not list or type(snapshot.get("revision")) is not int or snapshot["revision"] < 1:
        raise ValueError("effective source catalog is invalid")
    grouped: dict[str, dict[str, Any]] = {}
    for row in snapshot["subscriptions"]:
        if row.get("platform") != "telegram" or row.get("enabled") is not True:
            continue
        endpoint_id = row.get("endpoint_id")
        expected = PILOT.get(endpoint_id)
        if expected is None or row.get("capability_id") not in expected[2]:
            raise IntakeBlocked("enabled Telegram endpoint or capability is not onboarded")
        if row.get("verification_status") != "verified" or row.get("provider_id") != expected[0] or row.get("address") != endpoint_id.split(":", 1)[1] or row.get("publisher_id") != expected[1]:
            raise IntakeBlocked("Telegram endpoint identity is not verified")
        current = grouped.setdefault(endpoint_id, {"platform": "telegram", "endpoint_id": endpoint_id, "publisher_id": row["publisher_id"], "address": row["address"], "provider_id": row["provider_id"], "catalog_revision": snapshot["revision"], "capabilities": set()})
        if (current["publisher_id"], current["address"], current["provider_id"]) != (row["publisher_id"], row["address"], row["provider_id"]):
            raise IntakeBlocked("Telegram endpoint identity changed within snapshot")
        current["capabilities"].add(row["capability_id"])
    return grouped


def _read_cursor(path: Path) -> dict[str, int] | None:
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if type(data) is not dict or type(data.get("cursor")) is not int or data["cursor"] < 0:
        raise IntakeBlocked("Telegram cursor is invalid")
    if "bootstrap_cursor" in data and (type(data["bootstrap_cursor"]) is not int or not 0 <= data["bootstrap_cursor"] <= data["cursor"]):
        raise IntakeBlocked("Telegram bootstrap cursor is invalid")
    return data


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp = tempfile.mkstemp(prefix=".cursor-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _save_cursor(path: Path, value: int, *, bootstrap_cursor: int | None = None, published_at: str | None = None) -> None:
    record = {"cursor": value}
    if bootstrap_cursor is not None:
        record["bootstrap_cursor"] = bootstrap_cursor
    if path.exists():
        try:
            previous = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise IntakeBlocked("Telegram cursor is invalid") from error
        if type(previous) is dict and isinstance(previous.get("legacy_seed"), dict):
            record["legacy_seed"] = previous["legacy_seed"]
    if published_at is not None:
        record["boundary_published_at"] = published_at
    _write_json(path, record)


async def _resolve_entity(client: Any, endpoint: dict[str, Any]) -> Any:
    # Phintraco's private channel is reliably present in authenticated dialogs,
    # while Telethon username lookup can fail even when the account can read it.
    if endpoint["endpoint_id"] == "telegram:phintraprofits":
        expected_id = endpoint["provider_id"]
        for dialog in await client.get_dialogs():
            entity = getattr(dialog, "entity", None)
            if str(getattr(entity, "id", "")) == expected_id:
                return entity
        raise IntakeBlocked("Telegram configured source is not present in accessible dialogs")
    return await client.get_entity(endpoint["address"])


def _stamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise IntakeBlocked("Telegram source timestamp is missing")
    return value.astimezone(timezone.utc).isoformat()


def _message_topic_id(message: Any) -> int | None:
    direct = getattr(message, "reply_to_top_id", None)
    if type(direct) is int and direct > 0:
        return direct
    reply_to = getattr(message, "reply_to", None)
    nested = getattr(reply_to, "reply_to_top_id", None)
    if type(nested) is int and nested > 0:
        return nested
    if getattr(reply_to, "forum_topic", False):
        root = getattr(reply_to, "reply_to_msg_id", None)
        if type(root) is int and root > 0:
            return root
    return None


async def _upload_message_media(client: Any, endpoint: dict[str, Any], message: Any, state_root: Path, media_store: Any) -> list[dict[str, Any]]:
    photo = getattr(message, "photo", None)
    document = getattr(message, "document", None)
    if photo is not None:
        kind, content_type, filename = "image", "image/jpeg", f"telegram-{message.id}.jpg"
    elif document is not None:
        content_type = getattr(document, "mime_type", None)
        if type(content_type) is not str or "/" not in content_type:
            raise IntakeBlocked("Telegram media content type is unavailable")
        major = content_type.split("/", 1)[0]
        kind = major if major in {"image", "video", "audio"} else "document"
        source_file = getattr(message, "file", None)
        filename = getattr(source_file, "name", None) or f"telegram-{message.id}"
    else:
        raise IntakeBlocked("Telegram media type is unsupported")
    if media_store is None:
        raise IntakeBlocked("Telegram media requires the Source Media Owner")
    size_hint = getattr(document, "size", None) if document is not None else None
    if type(size_hint) is int and size_hint > MAX_MEDIA_OBJECT_BYTES:
        raise IntakeBlocked("Telegram media exceeds the 15 MiB object bound")
    staging_root = state_root / "media-staging"
    staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(staging_root, 0o700)
    temporary_dir = Path(tempfile.mkdtemp(prefix="telegram-", dir=staging_root))
    os.chmod(temporary_dir, 0o700)
    temporary_path = temporary_dir / "attachment.bin"
    try:
        def enforce_download_limit(downloaded: int, _total: int) -> None:
            if downloaded > MAX_MEDIA_OBJECT_BYTES:
                raise IntakeBlocked("Telegram media exceeds the 15 MiB object bound")

        await client.download_media(
            message,
            file=str(temporary_path),
            progress_callback=enforce_download_limit,
        )
        if not temporary_path.is_file():
            raise IntakeBlocked("Telegram media download did not produce a file")
        size = temporary_path.stat().st_size
        if not 1 <= size <= MAX_MEDIA_OBJECT_BYTES:
            raise IntakeBlocked("Telegram media size is outside the 15 MiB object bound")
        data = temporary_path.read_bytes()
    finally:
        shutil.rmtree(temporary_dir, ignore_errors=True)
    try:
        reference = media_store.upload(
            f"telegram:{endpoint['endpoint_id']}:{message.id}:attachment:0",
            data,
            kind=kind,
            content_type=content_type,
            filename=filename,
        )
    except Exception:
        raise IntakeBlocked("Telegram media upload to the Source Media Owner failed") from None
    if type(reference) is not dict or reference.get("durable") is not True or reference.get("kind") != kind or reference.get("content_type") != content_type or reference.get("size_bytes") != size:
        raise IntakeBlocked("Source Media Owner returned invalid media metadata")
    return [reference]


def _has_media_attachment(message: Any) -> bool:
    return getattr(message, "photo", None) is not None or getattr(message, "document", None) is not None


def _attachment_outside_news_scope(endpoint: dict[str, Any], message: Any) -> bool:
    # Tuntun News already accepts only forum topic 3743 in the domain owner.
    # Preserve the source identity/text for that owner's irrelevant receipt,
    # but do not fetch customer-service files from other topics first.
    return endpoint["endpoint_id"] == "telegram:tuntunsekuritas" and _message_topic_id(message) != 3743


def _oversized_non_image_attachment(message: Any) -> bool:
    # A promotional video or large file must not halt the endpoint: the
    # bound is known from Telegram metadata before any download. Photos and
    # image documents (plan charts) keep failing closed.
    if getattr(message, "photo", None) is not None:
        return False
    document = getattr(message, "document", None)
    if document is None:
        return False
    content_type = getattr(document, "mime_type", None)
    if type(content_type) is str and content_type.split("/", 1)[0] == "image":
        return False
    size = getattr(document, "size", None)
    return type(size) is int and size > MAX_MEDIA_OBJECT_BYTES


def envelope(endpoint: dict[str, Any], message: Any, observed_at: datetime, *, reply_parent: Any = None, media_refs: list[dict[str, Any]] | None = None, previous_message_id: int | None = None, bootstrap_message_id: int | None = None) -> dict[str, Any]:
    message_id = getattr(message, "id", None)
    if type(message_id) is not int or message_id <= 0:
        raise IntakeBlocked("Telegram message identity is invalid")
    text = _message_text(message)
    if type(text) is not str:
        raise IntakeBlocked("Telegram message text is invalid")
    media_refs = list(media_refs or [])
    outside_scope = _has_media_attachment(message) and _attachment_outside_news_scope(endpoint, message)
    oversized = _has_media_attachment(message) and not outside_scope and _oversized_non_image_attachment(message)
    omitted_attachment = outside_scope or oversized
    if _has_media_attachment(message) and not media_refs and not omitted_attachment:
        raise IntakeBlocked("Telegram media requires a durable media reference")
    reply = getattr(message, "reply_to_msg_id", None)
    if reply is not None and (type(reply) is not int or reply <= 0):
        raise IntakeBlocked("Telegram reply identity is invalid")
    body = {"text": text, "reply_to_message_id": reply}
    if omitted_attachment and not media_refs:
        body["attachment_omitted_reason"] = "outside_subscribed_topic" if outside_scope else "exceeds_media_bound"
    if endpoint["endpoint_id"] == "telegram:tuntunsekuritas":
        body["topic_id"] = _message_topic_id(message)
    if endpoint["endpoint_id"] == "telegram:kelasinvestasiid":
        if type(previous_message_id) is not int or previous_message_id < 0 or previous_message_id >= message_id:
            raise IntakeBlocked("Kelas source predecessor is invalid")
        if type(bootstrap_message_id) is not int or not 0 <= bootstrap_message_id <= previous_message_id:
            raise IntakeBlocked("Kelas bootstrap identity is invalid")
        body["previous_provider_event_id"] = previous_message_id
        body["bootstrap_provider_event_id"] = bootstrap_message_id
    image_refs = [ref["ref"] for ref in media_refs if getattr(message, "photo", None) is not None and ref.get("kind") == "image"]
    if image_refs:
        body["media_ref_ids"] = image_refs
    if reply_parent is not None:
        if getattr(reply_parent, "id", None) != reply:
            raise IntakeBlocked("Telegram reply parent identity is invalid")
        body["reply_parent"] = {"message_id": reply, "text": _message_text(reply_parent), "published_at": _stamp(reply_parent.date), "has_photo": getattr(reply_parent, "photo", None) is not None}
    identity = {"payload": body, "media_refs": media_refs}
    content_hash = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    parser_version = "telegram-tuntun-1" if endpoint["endpoint_id"] == "telegram:tuntunsekuritas" else "telegram-pilot-1"
    return {"version": 1, "endpoint_id": endpoint["endpoint_id"], "publisher_id": endpoint["publisher_id"], "platform": "telegram", "provider_event_id": str(message_id), "published_at": _stamp(message.date), "observed_at": _stamp(observed_at), "source_url": f"https://t.me/{endpoint['address']}/{message_id}", "parser_version": parser_version, "content_hash": content_hash, "payload": body, "media_refs": media_refs, "media_required": bool(media_refs)}


async def ingest_endpoint(client: Any, endpoint: dict[str, Any], state_root: Path, inbox: Any, observed_at: datetime, *, batch: int = MAX_BATCH, media_store: Any = None, stage_callback: Any = None) -> dict[str, Any]:
    if type(batch) is not int or not 1 <= batch <= MAX_BATCH:
        raise ValueError("Telegram batch must be between 1 and 20")
    def set_stage(value: str) -> None:
        if stage_callback is not None:
            stage_callback(value)

    set_stage("load_cursor")
    root = state_root / endpoint["endpoint_id"].replace(":", "-")
    cursor_path = root / "cursor.json"
    cursor_record = _read_cursor(cursor_path)
    cursor = cursor_record["cursor"] if cursor_record is not None else None
    bootstrap_cursor = cursor_record.get("bootstrap_cursor") if cursor_record is not None else None
    if endpoint["endpoint_id"] == "telegram:kelasinvestasiid" and cursor_record is not None and bootstrap_cursor is None:
        raise IntakeBlocked("Kelas adapter bootstrap cursor is unavailable")
    set_stage("resolve_entity")
    entity = await _resolve_entity(client, endpoint)
    set_stage("validate_identity")
    if endpoint["provider_id"] is not None and str(getattr(entity, "id", "")) != endpoint["provider_id"]:
        raise IntakeBlocked("Telegram resolved identity does not match catalog")
    if endpoint["provider_id"] is None and str(getattr(entity, "username", "")).casefold() != endpoint["address"].casefold():
        raise IntakeBlocked("Telegram resolved handle does not match catalog")
    if cursor is None:
        set_stage("bootstrap_cursor")
        newest = await client.get_messages(entity, limit=1)
        first = newest[0] if isinstance(newest, list) and newest else newest
        high = getattr(first, "id", 0) if first is not None else 0
        if type(high) is not int or high < 0:
            raise IntakeBlocked("Telegram bootstrap identity is invalid")
        if endpoint["endpoint_id"] == "telegram:kelasinvestasiid":
            bootstrap_cursor = high
        _save_cursor(cursor_path, high, bootstrap_cursor=bootstrap_cursor)
        return {"endpoint_id": endpoint["endpoint_id"], "bootstrapped": True, "cursor": high, "accepted": 0}
    accepted = 0
    handoff = SourceEventHandoff(root / "handoff", inbox)
    # A previously staged request must be acknowledged before this endpoint
    # reads further. Each endpoint has its own durable spool and cursor.
    set_stage("reconcile_handoff")
    pending = handoff.spool.pending()
    if pending:
        if len(pending) != 1 or pending[0].endpoint != "/v1/source-events":
            raise IntakeBlocked("Telegram endpoint handoff is inconsistent")
        staged = pending[0].payload["envelope"]
        staged_id = int(staged["provider_event_id"])
        if staged["endpoint_id"] != endpoint["endpoint_id"] or staged_id <= cursor:
            raise IntakeBlocked("Telegram endpoint handoff identity is inconsistent")
        if endpoint["endpoint_id"] == "telegram:kelasinvestasiid" and (
            staged.get("payload", {}).get("bootstrap_provider_event_id") != bootstrap_cursor
            or staged.get("payload", {}).get("previous_provider_event_id") != cursor
        ):
            raise IntakeBlocked("Kelas endpoint handoff sequence is inconsistent")
        set_stage("accept_staged_event")
        receipts = handoff.flush(limit=1)
        if len(receipts) != 1:
            raise IntakeBlocked("Telegram endpoint handoff was not acknowledged")
        _save_cursor(cursor_path, staged_id, bootstrap_cursor=bootstrap_cursor, published_at=staged["published_at"])
        blocked_path = root / "blocked-media.json"
        if blocked_path.exists():
            try:
                blocked = json.loads(blocked_path.read_text())
            except (OSError, ValueError):
                blocked = None
            if type(blocked) is dict and blocked.get("message_id") == staged_id:
                blocked_path.unlink(missing_ok=True)
        cursor = staged_id
    set_stage("read_messages")
    messages = [message async for message in client.iter_messages(entity, min_id=cursor, reverse=True, limit=batch)]
    for message in sorted(messages, key=lambda item: item.id):
        if message.id <= cursor:
            continue
        media_refs: list[dict[str, Any]] = []
        if _has_media_attachment(message) and not _attachment_outside_news_scope(endpoint, message) and not _oversized_non_image_attachment(message):
            set_stage("upload_media")
            _write_json(root / "blocked-media.json", {"endpoint_id": endpoint["endpoint_id"], "message_id": message.id, "published_at": _stamp(message.date), "media_type": type(getattr(message, "media", None)).__name__})
            try:
                media_refs = await _upload_message_media(client, endpoint, message, root, media_store)
            except IntakeBlocked:
                raise
            except Exception:
                raise IntakeBlocked("Telegram media upload to the Source Media Owner failed") from None
        reply_id = getattr(message, "reply_to_msg_id", None)
        if reply_id is not None and endpoint["endpoint_id"] in PHINTRACO_TELEGRAM_ENDPOINTS:
            set_stage("resolve_reply_parent")
        parent = await client.get_messages(entity, ids=reply_id) if reply_id is not None and endpoint["endpoint_id"] in PHINTRACO_TELEGRAM_ENDPOINTS else None
        if reply_id is not None and endpoint["endpoint_id"] in PHINTRACO_TELEGRAM_ENDPOINTS and parent is None:
            raise IntakeBlocked("Telegram reply parent is unavailable")
        set_stage("build_envelope")
        item = envelope(endpoint, message, observed_at, reply_parent=parent, media_refs=media_refs, previous_message_id=cursor, bootstrap_message_id=bootstrap_cursor)
        set_stage("stage_handoff")
        handoff.stage(item)
        set_stage("accept_event")
        receipts = handoff.flush(limit=1)
        if len(receipts) != 1:
            raise IntakeBlocked("Telegram source handoff was not acknowledged")
        set_stage("advance_cursor")
        _save_cursor(cursor_path, message.id, bootstrap_cursor=bootstrap_cursor)
        (root / "blocked-media.json").unlink(missing_ok=True)
        cursor = message.id
        accepted += 1
    return {"endpoint_id": endpoint["endpoint_id"], "bootstrapped": False, "cursor": cursor, "accepted": accepted}


async def ingest_all(client: Any, snapshot: dict[str, Any], state_root: Path, inbox: Any, observed_at: datetime, *, media_store: Any = None) -> list[dict[str, Any]]:
    """Pin the catalog revision, then poll each known endpoint independently."""
    selected = endpoints(snapshot)
    bind_catalog_revision(state_root, snapshot["revision"])
    outcomes = []
    for endpoint in selected.values():
        diagnostic = {"stage": "start"}
        try:
            outcomes.append(await ingest_endpoint(
                client,
                endpoint,
                state_root,
                inbox,
                observed_at,
                media_store=media_store,
                stage_callback=lambda value: diagnostic.__setitem__("stage", value),
            ))
        except Exception as error:
            # Keep source text and raw provider exception details out of summaries.
            error_type = type(error).__name__
            if not error_type.isascii() or not error_type.isidentifier():
                error_type = "Error"
            outcomes.append({
                "endpoint_id": endpoint["endpoint_id"],
                "status": "blocked",
                "stage": diagnostic["stage"],
                "error_type": error_type,
            })
    return outcomes
