"""One-shot routing decisions for replies whose original session is unavailable."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import json
import secrets
from typing import Any

from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Update

from ..handlers.message_sender import safe_edit, safe_reply
from ..session import session_manager
from ..startup_queue import current_startup_flow
from ..utils import atomic_write_json, ccbot_dir


@dataclass(frozen=True)
class Choice:
    update: Update
    source_id: str
    current_id: str | None


# Keep the original Telegram update, not a second copy of its text in callback data.
_pending: OrderedDict[tuple[int, str], Choice] = OrderedDict()


def _saved(user_id: int) -> dict[str, Any]:
    try:
        return json.loads((ccbot_dir() / f"quote-choices-{user_id}.json").read_text())
    except FileNotFoundError:
        return {}


def _remember(key: tuple[int, str], choice: Choice) -> None:
    uid, token = key
    message_obj = choice.update.message
    if message_obj and callable(getattr(message_obj, "to_dict", None)):
        # The quoted card can contain an entire answer. Persist only the
        # incoming text and envelope needed by the normal intake journal.
        message = message_obj.to_dict()
        fields = ("date", "from", "chat", "message_id", "text", "entities")
        rows = _saved(uid)
        rows[token] = {
            "source": choice.source_id,
            "current": choice.current_id,
            "update_id": choice.update.update_id,
            "message": {k: message[k] for k in fields if k in message},
        }
        atomic_write_json(ccbot_dir() / f"quote-choices-{uid}.json", rows)
    _pending[key] = choice
    if len(_pending) > 128:
        _pending.popitem(last=False)


def _lookup(key: tuple[int, str], bot: Any) -> Choice | None:
    if key in _pending:
        return _pending[key]
    uid, token = key
    row = _saved(uid).get(token)
    if not row:
        return None
    raw = {"update_id": row["update_id"], "message": row["message"]}
    update = Update.de_json(raw, bot)
    if not update or not update.effective_user or update.effective_user.id != uid:
        return None
    return Choice(update, row["source"], row["current"])


def _forget(key: tuple[int, str]) -> None:
    uid, token = key
    rows = _saved(uid)
    if token in rows:
        del rows[token]
        atomic_write_json(ccbot_dir() / f"quote-choices-{uid}.json", rows)
    _pending.pop(key, None)


async def offer(update: Update, user_id: int, source_id: str) -> None:
    if not update.message:
        return
    source = session_manager.get_session(source_id)
    active = session_manager.get_active_session(user_id)
    token = secrets.token_hex(8)
    rows = []
    if source and source.state in ("archived", "lost", "completed"):
        rows.append(
            [
                InlineKeyboardButton(
                    "Восстановить и отправить", callback_data=f"quote:restore:{token}"
                )
            ]
        )
    current_id = None
    if (
        active
        and active.id != source_id
        and active.window_id
        and active.state in ("active", "idle")
    ):
        current_id = active.id
        rows.append(
            [
                InlineKeyboardButton(
                    f"Отправить в «{active.name or active.id}»"[:64],
                    callback_data=f"quote:current:{token}",
                )
            ]
        )
    rows.append([InlineKeyboardButton("Отмена", callback_data=f"quote:cancel:{token}")])
    name = source.name if source and source.name else source_id
    key = user_id, token
    _remember(key, Choice(update, source_id, current_id))
    await safe_reply(
        update.message,
        f"Сессия «{name}» недоступна. Запрос №{update.message.message_id} не отправлен. Куда его направить?",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def handle(query: CallbackQuery, context: Any, user: Any) -> None:
    from ..input_recovery import input_recovery
    from .callbacks import archive
    from .inbound import enqueue_transferred

    action, _, token = (query.data or "").removeprefix("quote:").partition(":")
    key = user.id, token
    choice = _lookup(key, context.bot)
    if not choice or not query.message or query.message.chat.id != user.id:
        await query.answer(
            "Выбор уже закрыт. Если запрос не отправлен, ответьте на карточку заново."
        )
        return
    if input_recovery.duplicate(choice.update):
        _forget(key)
        await query.answer("Запрос уже принят. Проверить: /requests")
        return
    if action == "cancel":
        _forget(key)
        await query.answer()
        await safe_edit(query, "Отменено. Запрос не отправлен.")
        return
    if action not in ("restore", "current"):
        await query.answer()
        return
    sid = choice.source_id if action == "restore" else choice.current_id
    target = session_manager.get_session(sid) if sid else None
    if not target:
        await query.answer("Сессия недоступна. Запрос не отправлен.", show_alert=True)
        return
    if current_startup_flow(user.id) or archive.restoring(target.id):
        await query.answer(
            "Дождитесь завершения запуска и нажмите ещё раз.", show_alert=True
        )
        return
    # Claim synchronously: a second tap cannot admit or restore the same input.
    if action == "restore" and target.state in ("archived", "lost", "completed"):
        archive.start_restore(query, context, user, target, quoted_update=choice.update)
        _forget(key)
        await query.answer("Восстанавливаю сессию…")
        return
    if (
        target.state not in ("active", "idle")
        or not target.window_id
        or session_manager.find_session_by_window(target.window_id) is not target
    ):
        await query.answer("Сессия недоступна. Запрос не отправлен.", show_alert=True)
        return
    if not enqueue_transferred(choice.update, context, target.window_id):
        await query.answer("Не удалось поставить запрос в очередь.", show_alert=True)
        return
    _forget(key)
    await query.answer()
    await safe_edit(query, f"Запрос в очереди сессии «{target.name or target.id}».")
