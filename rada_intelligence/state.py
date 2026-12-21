"""Persistent, non-sensitive state for the scheduled collector."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from .events import event_digest, utc_now

logger = logging.getLogger(__name__)

DEFAULT_STATE: dict[str, Any] = {
    "schema_version": 1,
    "initialized": False,
    "source_validators": {},
    "source_health": {},
    "records": {},
    "pending_notifications": [],
    "recent_changes": [],
}


def load_state(path: str | Path) -> dict[str, Any]:
    state_path = Path(path)
    if not state_path.exists():
        return json.loads(json.dumps(DEFAULT_STATE))
    try:
        with state_path.open("r", encoding="utf-8") as file:
            loaded = json.load(file)
        if not isinstance(loaded, dict):
            raise ValueError("State root must be a JSON object")
        for key, value in DEFAULT_STATE.items():
            loaded.setdefault(key, json.loads(json.dumps(value)))
        for key, expected_type in (
            ("records", dict),
            ("pending_notifications", list),
            ("source_validators", dict),
            ("source_health", dict),
            ("recent_changes", list),
        ):
            if not isinstance(loaded.get(key), expected_type):
                loaded[key] = expected_type()
        return loaded
    except (OSError, ValueError, json.JSONDecodeError):
        logger.exception("Could not load state file %s; starting with empty state", state_path)
        return json.loads(json.dumps(DEFAULT_STATE))


def save_state(path: str | Path, state: dict[str, Any]) -> None:
    state_path = Path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, indent=2)
        file.write("\n")
    os.replace(temp_path, state_path)


def apply_observations(
    state: dict[str, Any],
    observations: list[dict[str, Any]],
    *,
    emit_notifications: bool,
    max_records: int = 30000,
    max_recent_changes: int = 2000,
) -> tuple[int, int]:
    """Upsert observations and queue notifications only for new/changed records."""
    new_count = 0
    changed_count = 0
    pending_ids = {
        item.get("notification_id")
        for item in state.get("pending_notifications", [])
        if isinstance(item, dict)
    }

    for event in observations:
        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            continue
        digest = event_digest(event)
        old_record = state["records"].get(event_id)
        if old_record and old_record.get("digest") == digest:
            # Unchanged records must not mutate the persisted state on every run.
            continue

        change_type = "updated" if old_record else "new"
        if old_record:
            changed_count += 1
        else:
            new_count += 1

        now = utc_now()
        state["records"][event_id] = {
            "digest": digest,
            "first_seen": old_record.get("first_seen", now) if old_record else now,
            "last_changed": now,
            "event": event,
            "last_notified_digest": old_record.get("last_notified_digest") if old_record else None,
        }

        notification_id = f"{event_id}:{digest[:16]}"
        if emit_notifications and notification_id not in pending_ids:
            state["pending_notifications"].append(
                {
                    "notification_id": notification_id,
                    "change_type": change_type,
                    "queued_at": now,
                    "event": event,
                    "previous": old_record.get("event") if old_record else None,
                }
            )
            pending_ids.add(notification_id)

        state["recent_changes"].append(
            {
                "change_type": change_type if emit_notifications else "baseline",
                "observed_at": now,
                "event_id": event_id,
                "title": event.get("title", ""),
                "source_url": event.get("source_url", ""),
            }
        )

    if len(state["records"]) > max_records:
        ordered = sorted(
            state["records"].items(),
            key=lambda pair: pair[1].get("last_changed", ""),
        )
        for event_id, _ in ordered[: len(state["records"]) - max_records]:
            state["records"].pop(event_id, None)

    state["recent_changes"] = state["recent_changes"][-max_recent_changes:]
    return new_count, changed_count


def mark_notification_delivered(
    state: dict[str, Any],
    notification_id: str,
) -> None:
    remaining = []
    for item in state.get("pending_notifications", []):
        if item.get("notification_id") != notification_id:
            remaining.append(item)
            continue
        event = item.get("event", {})
        event_id = event.get("event_id")
        record = state["records"].get(event_id)
        if record:
            record["last_notified_digest"] = record.get("digest")
    state["pending_notifications"] = remaining
