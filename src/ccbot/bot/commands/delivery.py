"""Inspect pending final answers and explicitly reconcile lost acknowledgements."""

from __future__ import annotations

from datetime import datetime
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ...handlers.final_snapshot import answer_pages
from ...handlers.message_sender import safe_edit, safe_reply
from .._common import is_user_allowed


def _page(
    user_id: int, section: str = "", index: int = 0
) -> tuple[str, InlineKeyboardMarkup | None]:
    from ...final_delivery import final_delivery_queue

    labels = {
        "check": "Нужно решение",
        "queue": "Ожидают доставки",
        "history": "История",
    }
    groups = final_delivery_queue.review_groups(user_id)
    if not groups:
        return "Нет ответов, ожидающих доставки.", None
    if section not in groups:
        section = next(iter(groups))
        index = 0
    items = groups[section]
    index = min(index, len(items) - 1)
    item = items[index]
    rows: list[list[InlineKeyboardButton]] = []
    if section == "check":
        status = "Telegram не подтвердил доставку. Проверьте чат перед повтором: возможен дубль."
        rows.append(
            [
                InlineKeyboardButton(
                    "Ответ получен", callback_data=f"delivery:ack:{item.id}"
                ),
                InlineKeyboardButton(
                    "Повторить отправку", callback_data=f"delivery:retry:{item.id}"
                ),
            ]
        )
    elif section == "history":
        status = (
            "Сессии больше нет. Сохранённый ответ доступен для просмотра."
            if final_delivery_queue.missing_session(item)
            else "Ответ сохранён. Просмотр истории не запускает повторную отправку."
        )
    else:
        status = "Ответ сохранён и ожидает доставки."
    if section != "queue":
        rows.append(
            [
                InlineKeyboardButton(
                    "Открыть ответ", callback_data=f"delivery:open:{item.id}:0"
                )
            ]
        )
    stamp = datetime.fromtimestamp(item.created_at).strftime("%d.%m.%Y %H:%M:%S")
    text = f"{labels[section]} · {index + 1}/{len(items)}\nСессия: {item.session_id} · {stamp}\n{status}"
    navigation = [
        InlineKeyboardButton(label, callback_data=f"delivery:{section}:{target}")
        for label, target in (("← Назад", index - 1), ("Далее →", index + 1))
        if 0 <= target < len(items)
    ]
    if navigation:
        rows.append(navigation)
    for key, group in groups.items():
        if key != section:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{labels[key]} · {len(group)}",
                        callback_data=f"delivery:{key}:0",
                    )
                ]
            )
    return text, InlineKeyboardMarkup(rows) if rows else None


async def delivery_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show delivery state without mistaking model completion for receipt."""
    user = update.effective_user
    if not user or not is_user_allowed(user.id) or not update.message:
        return
    if not update.effective_chat or update.effective_chat.id != user.id:
        return
    text, keyboard = _page(user.id)
    await safe_reply(update.message, text, reply_markup=keyboard)


async def delivery_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Only an explicit user choice may replay an ambiguous new-message send."""
    user = update.effective_user
    query = update.callback_query
    if not user or not is_user_allowed(user.id) or query is None:
        return
    await query.answer()
    if not update.effective_chat or update.effective_chat.id != user.id:
        return
    from ...final_delivery import final_delivery_queue

    parts = (query.data or "").split(":")
    if len(parts) == 4 and parts[1] == "open" and parts[3].isdecimal():
        text, keyboard = _answer(user.id, parts[2], int(parts[3]))
        await safe_edit(query, text, reply_markup=keyboard)
        return
    if len(parts) != 3:
        return
    if parts[1] == "back":
        text, keyboard = _answer(user.id, parts[2], None)
        await safe_edit(query, text, reply_markup=keyboard)
        return
    if parts[1] in ("check", "queue", "history") and parts[2].isdecimal():
        text, keyboard = _page(user.id, parts[1], int(parts[2]))
        await safe_edit(query, text, reply_markup=keyboard)
        return
    item = next(
        (
            r
            for r in final_delivery_queue.pending(user.id, include_history=True)
            if r.id == parts[2]
        ),
        None,
    )
    if item is None or item.status != "unknown":
        return
    if final_delivery_queue.missing_session(item):
        text, keyboard = _answer(user.id, item.id, None)
        await safe_edit(query, text, reply_markup=keyboard)
        return
    if parts[1] == "ack":
        final_delivery_queue.resolve(item)
        notice = "Получение подтверждено."
    elif parts[1] == "retry":
        item.payload.pop("delivery_mode", None)
        item.status = "pending"
        item.retry_at = time.time()
        final_delivery_queue.save()
        notice = "Ответ поставлен в очередь на повторную отправку."
    else:
        return
    final_delivery_queue.kick()
    text, keyboard = _page(user.id)
    await safe_edit(query, f"{notice}\n\n{text}", reply_markup=keyboard)


def _answer(
    user_id: int, delivery_id: str, page: int | None
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Resolve by owner and stable ID even if the list changed during reading."""
    from ...final_delivery import final_delivery_queue

    for section, items in final_delivery_queue.review_groups(user_id).items():
        for index, item in enumerate(items):
            if item.id != delivery_id:
                continue
            if page is None or section == "queue":
                return _page(user_id, section, index)
            pages = answer_pages(item.payload)
            back = InlineKeyboardButton(
                "← Назад", callback_data=f"delivery:back:{item.id}"
            )
            if not pages:
                return "Текст ответа недоступен.", InlineKeyboardMarkup([[back]])
            page = min(page, len(pages) - 1)
            nav = [
                InlineKeyboardButton(
                    label, callback_data=f"delivery:open:{item.id}:{n}"
                )
                for label, n in (("◀", page - 1), ("▶", page + 1))
                if 0 <= n < len(pages)
            ]
            text = f"Ответ · {page + 1}/{len(pages)}\n\n{pages[page]}"
            return text, InlineKeyboardMarkup([[*nav, back]])
    text, keyboard = _page(user_id)
    return f"Запись уже закрыта.\n\n{text}", keyboard
