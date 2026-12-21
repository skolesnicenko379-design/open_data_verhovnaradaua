"""Normalization and change detection for parliamentary observations."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any


def _clean(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value).strip()


def _result_summary(result_items: Any) -> list[dict[str, str]]:
    summaries: list[dict[str, str]] = []
    if not isinstance(result_items, list):
        return summaries

    visible_fields = (
        "voting_result",
        "for",
        "against",
        "abstain",
        "not_voting",
        "absent",
        "presence",
        "total",
    )
    for item in result_items:
        if not isinstance(item, dict):
            continue
        summary = {
            key: _clean(item.get(key))
            for key in visible_fields
            if _clean(item.get(key))
        }
        names = item.get("result_by_name")
        if isinstance(names, list):
            names_json = json.dumps(names, ensure_ascii=False, sort_keys=True)
            summary["result_by_name_count"] = str(len(names))
            summary["result_by_name_hash"] = hashlib.sha256(
                names_json.encode("utf-8")
            ).hexdigest()[:16]
        if summary:
            summaries.append(summary)
    return summaries


def extract_plenary_events(
    document: dict[str, Any],
    source_url: str,
) -> list[dict[str, Any]]:
    """Flatten question/event_question records from daily plenary chronology JSON.

    Unknown numeric event types are deliberately preserved as source values rather
    than guessed or translated into a political interpretation.
    """
    observations: list[dict[str, Any]] = []
    questions = document.get("question", [])
    if not isinstance(questions, list):
        return observations

    for question_index, question in enumerate(questions):
        if not isinstance(question, dict):
            continue

        question_id = _clean(question.get("id_question")) or f"row-{question_index}"
        question_date = _clean(question.get("date_question"))
        events = question.get("event_question", [])
        if not isinstance(events, list):
            continue

        duplicate_counts: dict[tuple[str, str, str], int] = {}
        for event in events:
            if not isinstance(event, dict):
                continue
            event_date = _clean(event.get("date_event")) or question_date
            event_name = _clean(event.get("name_event"))
            event_type = _clean(event.get("type_event"))
            signature = (event_date, event_type, event_name)
            occurrence = duplicate_counts.get(signature, 0)
            duplicate_counts[signature] = occurrence + 1

            results = _result_summary(event.get("result_event"))
            has_vote = any(
                any(key in result for key in ("voting_result", "for", "against", "abstain"))
                for result in results
            )
            title = (
                "Результат голосування / розгляду"
                if has_vote
                else "Подія пленарного засідання"
            )

            stable_parts = (
                question_id,
                event_date,
                event_type,
                event_name,
                str(occurrence),
            )
            event_id = "zal:" + hashlib.sha256(
                "|".join(stable_parts).encode("utf-8")
            ).hexdigest()[:24]

            observations.append(
                {
                    "event_id": event_id,
                    "kind": "plenary_event",
                    "title": title,
                    "occurred_at": event_date,
                    "description": event_name,
                    "question_id": question_id,
                    "question_date": question_date,
                    "raw_event_type": event_type,
                    "results": results,
                    "source_name": "Хронологія розгляду порядку денного ВРУ, IX скликання",
                    "source_url": source_url,
                    "payload": {
                        "question_id": question_id,
                        "question_date": question_date,
                        "event_date": event_date,
                        "name_event": event_name,
                        "type_event": event_type,
                        "result_summary": results,
                    },
                }
            )
    return observations


def build_bill_registration_event(
    item: dict[str, Any],
    bill: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Create a registration observation from the official bill list/card."""
    number = _clean((bill or {}).get("number") or item.get("number"))
    if not number:
        return None

    details = bill or {}
    title = _clean(details.get("title") or item.get("list_title"))
    authors = details.get("authors", [])
    if not isinstance(authors, list):
        authors = []

    source_url = _clean(details.get("card_url") or item.get("card_url"))
    registration_date = _clean(details.get("date"))
    detail_title = _clean(details.get("title")).casefold()
    is_bill = detail_title.startswith(("проєкт закону", "проект закону"))
    kind = "bill_registration" if is_bill else "document_registration"
    event_id = f"zpr:bill-registration:{number}"

    return {
        "event_id": event_id,
        "kind": kind,
        "title": title or f"Новий документ у реєстрі ВРУ №{number}",
        "occurred_at": registration_date,
        "description": _clean(item.get("list_title")),
        "number": number,
        "authors": authors,
        "sponsor": _clean(details.get("sponsor")),
        "source_name": "Офіційний реєстр документів ВРУ",
        "source_url": source_url,
        "payload": {
            "number": number,
            "title": title,
            "registration_date": registration_date,
            "authors": authors,
            "sponsor": _clean(details.get("sponsor")),
            "source_url": source_url,
        },
    }


def event_digest(event: dict[str, Any]) -> str:
    """Stable digest excluding collection-time metadata."""
    canonical = {
        key: event.get(key)
        for key in (
            "kind",
            "title",
            "occurred_at",
            "description",
            "number",
            "authors",
            "sponsor",
            "question_id",
            "question_date",
            "raw_event_type",
            "results",
            "payload",
            "source_url",
        )
    }
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
