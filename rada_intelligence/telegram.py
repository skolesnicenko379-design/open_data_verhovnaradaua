"""Telegram delivery for RADA Intelligence events."""
from __future__ import annotations

import logging
import os
from html import escape
from typing import Any

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter

from .state import mark_notification_delivered

logger = logging.getLogger(__name__)


def _safe(value: Any, limit: int = 700) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return escape(text)


def render_notification(notification: dict[str, Any]) -> str:
    event = notification.get("event", {})
    change = notification.get("change_type", "new")
    heading = "НОВА ПОДІЯ У ВРУ" if change == "new" else "ОНОВЛЕННЯ ДАНИХ ВРУ"
    lines = [f"<b>{heading}</b>", f"<b>{_safe(event.get('title'), 900)}</b>"]

    occurred_at = event.get("occurred_at")
    if occurred_at:
        lines.append(f"<b>Дата в джерелі:</b> {_safe(occurred_at, 100)}")

    kind = event.get("kind")
    if kind in ("bill_registration", "document_registration"):
        number = event.get("number")
        if number:
            lines.append(f"<b>Реєстраційний номер:</b> {_safe(number, 50)}")
        authors = event.get("authors") or []
        if authors:
            lines.append("<b>Ініціатори:</b> " + _safe("; ".join(map(str, authors)), 900))
        if event.get("sponsor"):
            lines.append("<b>Суб'єкт ініціативи:</b> " + _safe(event["sponsor"], 300))
        action = (
            "зареєстровано законопроєкт."
            if kind == "bill_registration"
            else "виявлено новий документ у переліку надходжень ВРУ."
        )
        lines.append(f"<b>Дія:</b> {action}")
    elif kind == "plenary_event":
        if event.get("question_id"):
            lines.append(f"<b>ID питання:</b> {_safe(event['question_id'], 60)}")
        if event.get("raw_event_type"):
            lines.append(
                "<b>Тип події у джерелі:</b> "
                + _safe(event["raw_event_type"], 40)
            )
        if event.get("description"):
            lines.append("<b>Учасник / запис:</b> " + _safe(event["description"], 400))
        for result in event.get("results", [])[:2]:
            fields = [
                f"{key}: {value}"
                for key, value in result.items()
                if key not in ("result_by_name_count", "result_by_name_hash")
            ]
            if result.get("result_by_name_count"):
                fields.append(f"поіменних записів: {result['result_by_name_count']}")
            if fields:
                lines.append("<b>Результат у джерелі:</b> " + _safe("; ".join(fields), 500))
            if result.get("result_by_name_hash"):
                lines.append(
                    "<b>Контрольний відбиток поіменних результатів:</b> "
                    + _safe(result["result_by_name_hash"], 30)
                )
    elif event.get("description"):
        lines.append(_safe(event["description"], 800))

    if change == "updated":
        lines.append(
            "Змінилися дані раніше зафіксованого запису. "
            "Перевір актуальну версію у першоджерелі."
        )

    source_url = event.get("source_url")
    if source_url:
        lines.append(f'Джерело: <a href="{_safe(source_url, 1500)}">офіційний ресурс ВРУ</a>')

    return "\n\n".join(part for part in lines if part)[:3900]


async def deliver_pending(state: dict[str, Any], max_per_run: int = 20) -> int:
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    channel_id = os.getenv("CHANNEL_ID", "").strip()
    if not token or not channel_id:
        if state.get("pending_notifications"):
            logger.warning(
                "Telegram delivery skipped: set TELEGRAM_TOKEN and CHANNEL_ID; "
                "%d notifications remain queued.",
                len(state["pending_notifications"]),
            )
        return 0

    bot = Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    delivered = 0
    try:
        for notification in list(state.get("pending_notifications", []))[:max_per_run]:
            try:
                await bot.send_message(
                    chat_id=channel_id,
                    text=render_notification(notification),
                    disable_web_page_preview=True,
                )
                mark_notification_delivered(
                    state,
                    notification["notification_id"],
                )
                delivered += 1
            except TelegramRetryAfter as exc:
                logger.warning("Telegram rate limit; retry after %s seconds", exc.retry_after)
                break
            except TelegramAPIError:
                logger.exception(
                    "Telegram delivery failed for %s",
                    notification.get("notification_id"),
                )
                break
    finally:
        await bot.session.close()
    return delivered
