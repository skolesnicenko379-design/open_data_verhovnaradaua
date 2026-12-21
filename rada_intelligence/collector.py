"""Scheduled collector for official Verkhovna Rada sources."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any

from .events import build_bill_registration_event, extract_plenary_events
from .open_data import OpenDataClient
from .state import apply_observations, load_state, save_state
from .telegram import deliver_pending

logger = logging.getLogger(__name__)

STATE_PATH = Path(os.getenv("RADA_STATE_PATH", "rada_intelligence_state.json"))
LOOKBACK_DAYS = max(0, min(int(os.getenv("RADA_LOOKBACK_DAYS", "4")), 14))
MAX_NEW_BILLS_PER_RUN = max(1, int(os.getenv("RADA_MAX_NEW_BILLS_PER_RUN", "30")))


def _source_health(
    state: dict[str, Any],
    name: str,
    *,
    status: str,
    details: str = "",
) -> None:
    new_health = {"status": status, "details": details[:500]}
    if state.setdefault("source_health", {}).get(name) != new_health:
        state["source_health"][name] = new_health


def _update_validators(
    state: dict[str, Any],
    url: str,
    last_modified: str | None,
    etag: str | None,
) -> None:
    existing = state.setdefault("source_validators", {}).get(url, {})
    if last_modified:
        existing["last_modified"] = last_modified
    if etag:
        existing["etag"] = etag
    state["source_validators"][url] = existing


def _discover_chronology(client: OpenDataClient) -> dict[str, Any]:
    """Resolve the current IX-convocation chronology through the official registry."""
    return client.get_dataset_meta("zal", "ppz-skl9")


def _collect_plenary(
    client: OpenDataClient,
    state: dict[str, Any],
    today: date,
) -> tuple[list[dict[str, Any]], bool]:
    observations: list[dict[str, Any]] = []
    successful = False

    try:
        metadata = _discover_chronology(client)
        chron_item = client.find_data_item(metadata, item_name="chron")
        logger.info(
            "Resolved official chronology dataset: %s (last build: %s)",
            chron_item.get("id"),
            metadata.get("lastBuildDate", "unknown"),
        )
    except Exception as exc:
        logger.exception("Could not resolve the official plenary chronology: %s", exc)
        _source_health(state, "plenary_chronology", status="error", details=str(exc))
        return observations, successful

    for offset in range(LOOKBACK_DAYS, -1, -1):
        day = today - timedelta(days=offset)
        try:
            url = client.chronology_file_url(metadata, day)
            validators = state.setdefault("source_validators", {}).get(url, {})
            result = client.fetch_json(url, validators)
            _update_validators(state, url, result.last_modified, result.etag)

            if result.status_code == 404:
                logger.debug("No chronology file published for %s", day.isoformat())
                continue
            if result.status_code == 304:
                successful = True
                continue
            if not isinstance(result.data, dict):
                logger.warning("Unexpected chronology payload for %s", day.isoformat())
                continue

            successful = True
            day_events = extract_plenary_events(result.data, result.url)
            observations.extend(day_events)
            logger.info(
                "Chronology %s: extracted %d events",
                day.isoformat(),
                len(day_events),
            )
        except Exception as exc:
            logger.exception("Failed to collect chronology for %s: %s", day, exc)

    _source_health(
        state,
        "plenary_chronology",
        status="ok" if successful else "unavailable",
        details=f"lookback_days={LOOKBACK_DAYS}",
    )
    return observations, successful


def _collect_bill_registrations(
    state: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """Collect new records from the official bill register.

    The HTML card parser is retained for this first iteration because the ZPR bulk
    JSON schema needs a verified field mapping before it can safely replace it.
    """
    observations: list[dict[str, Any]] = []
    try:
        from vru_api import get_bill_details, list_recent_bills

        items = list_recent_bills()
    except Exception as exc:
        logger.exception("Could not read the official bill register: %s", exc)
        _source_health(state, "bill_registrations", status="error", details=str(exc))
        return observations, False

    records = state.setdefault("records", {})
    known_ids = set(records)
    first_run = not state.get("initialized", False)
    detailed_count = 0

    # Bootstrap the full currently listed period without sending historical alerts.
    # On subsequent runs, detail-fetch new cards up to a bounded per-run limit.
    for item in items:
        number = str(item.get("number", "")).strip()
        if not number:
            continue

        event_id = f"zpr:bill-registration:{number}"
        if event_id in known_ids:
            continue

        bill = None
        if not first_run and detailed_count < MAX_NEW_BILLS_PER_RUN:
            try:
                bill = get_bill_details(item)
            except Exception:
                logger.exception("Could not read document card %s", number)
            detailed_count += 1

        event = build_bill_registration_event(item, bill)
        if event:
            observations.append(event)

    _source_health(
        state,
        "bill_registrations",
        status="ok",
        details=f"listed={len(items)}",
    )
    return observations, True


def _check_catalogs(client: OpenDataClient, state: dict[str, Any]) -> None:
    """Check reachability and publication metadata of the ZPR, ZAL and MPS registries."""
    for registry_id in ("zpr", "zal", "mps"):
        try:
            result = client.fetch_json(f"/ogd/{registry_id}/list.json")
            if result.status_code == 404 or not isinstance(result.data, dict):
                raise RuntimeError(f"registry returned HTTP {result.status_code}")
            _source_health(
                state,
                f"catalog_{registry_id}",
                status="ok",
                details=(
                    f"title={result.data.get('title', '')}; "
                    f"lastBuildDate={result.data.get('lastBuildDate', '')}"
                ),
            )
        except Exception as exc:
            logger.exception("Official %s catalogue unavailable: %s", registry_id, exc)
            _source_health(
                state,
                f"catalog_{registry_id}",
                status="error",
                details=str(exc),
            )


async def run() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )

    state = load_state(STATE_PATH)
    baseline = not state.get("initialized", False)
    today = datetime.now(ZoneInfo("Europe/Kyiv")).date()
    all_observations: list[dict[str, Any]] = []
    collection_ok = False

    client = OpenDataClient()
    try:
        _check_catalogs(client, state)

        plenary, plenary_ok = _collect_plenary(client, state, today)
        all_observations.extend(plenary)
        collection_ok = collection_ok or plenary_ok

        bills, bills_ok = _collect_bill_registrations(state)
        all_observations.extend(bills)
        collection_ok = collection_ok or bills_ok
    finally:
        client.close()

    new_count, changed_count = apply_observations(
        state,
        all_observations,
        emit_notifications=not baseline,
    )

    if collection_ok and baseline:
        state["initialized"] = True
        logger.info(
            "Initial baseline created: %d records; notifications intentionally suppressed.",
            len(state.get("records", {})),
        )

    delivered = await deliver_pending(state)
    logger.info(
        "Run complete: observations=%d, new=%d, changed=%d, delivered=%d, queued=%d",
        len(all_observations),
        new_count,
        changed_count,
        delivered,
        len(state.get("pending_notifications", [])),
    )
    save_state(STATE_PATH, state)


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
