"""Archive callbacks: cyclic pagination, restore, inspect and delete."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from ...handlers.archive import (
    DEFAULT_LOOKBACK_SECONDS,
    build_archive_page,
    restore_session,
)
from ...handlers.callback_data import (
    CB_ARC_BACK,
    CB_ARC_DELETE,
    CB_ARC_INSPECT,
    CB_ARC_PAGE,
    CB_ARC_RESTORE,
    CB_CONF_DEL_NO,
    CB_CONF_DEL_YES,
    CB_MM_BACK,
)
from ...handlers.history import render_archived_card_preview
from ...handlers.menu import build_footer_keyboard
from ...handlers.message_sender import safe_edit
from ...handlers.notifications import paint_card_on_carrier, reset_card
from ...i18n import t
from ...session import Session, session_manager
from ...startup_queue import (
    StartupFlow,
    begin_startup_queue,
    bind_startup_queue,
    bind_startup_session,
    current_startup_flow,
    is_current_startup_flow,
)
from .._common import render_session_preview

logger = logging.getLogger(__name__)
_restore_tasks: dict[tuple[int, str], asyncio.Task[None]] = {}


def restoring(session_id: str) -> bool:
    return any(
        sid == session_id and not task.done()
        for (_, sid), task in _restore_tasks.items()
    )


def delete_action(sess: Session) -> str:
    """A restored and re-archived session has the same ID but a new entry."""
    return f"{CB_CONF_DEL_YES}{sess.id}:{sess.state[0]}:{sess.archive_entry_at!r}"


def start_restore(
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    user: Any,
    sess: Session,
    *,
    quoted_update: Any = None,
) -> None:
    """Claim the session and its startup queue before yielding to Telegram."""
    from ...startup_queue import QueuedInbound

    owned_flow = None
    if quoted_update is not None:
        # A reply belongs to exactly one session. Never install this flow as
        # the user's /new capture queue or let another /new replace it.
        from ...input_startup import admit_entry

        owned_flow = StartupFlow(user.id, session_id=sess.id, context=context)
        entry = QueuedInbound(quoted_update, context, 1)
        admit_entry(entry, sess)
        owned_flow.entries.append(entry)
    elif current_startup_flow(user.id) is None:
        owned_flow = begin_startup_queue(user.id)
        owned_flow.restore_pending = True
        bind_startup_session(user.id, sess.id)
    key = (user.id, sess.id)
    task = asyncio.create_task(
        _restore_and_update(
            query,
            context,
            user,
            sess,
            owned_flow=owned_flow,
            quoted=quoted_update is not None,
        )
    )
    _restore_tasks[key] = task
    task.add_done_callback(lambda done: _restore_done(key, done))


async def _restore_and_update(
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    user: Any,
    sess: Session,
    *,
    owned_flow: StartupFlow | None = None,
    quoted: bool = False,
) -> None:
    """Restore outside Telegram's callback deadline, then converge the surface."""
    # A message received without an active session opens the directory picker.
    # Restoring an archive is another way to finish that same selection flow.
    # Only adopt its unbound queue; a separate creation already owns bound ones.
    startup_flow = owned_flow or current_startup_flow(user.id)
    if (
        startup_flow is not None
        and startup_flow is not owned_flow
        and (startup_flow.session_id is not None or startup_flow.window_id is not None)
    ):
        startup_flow = None
    try:
        if quoted:
            ok, msg = await restore_session(context.bot, user.id, sess, activate=False)
        else:
            ok, msg = await restore_session(context.bot, user.id, sess)
    except Exception as exc:
        logger.exception(
            "Archive restore task failed user_id=%s session_id=%s category=%s",
            user.id,
            sess.id,
            type(exc).__name__,
        )
        ok = False
        msg = str(exc).strip() or type(exc).__name__

    if ok and quoted and owned_flow is not None:
        drain = bind_startup_queue(user.id, sess.window_id, flow=owned_flow)
        if drain is not None:
            await drain
        await safe_edit(
            query,
            f"Восстановление «{sess.name or sess.id}». Статус запроса: /requests",
        )
        return

    if ok:
        if query.message is not None:
            reset_card(user.id, sess.id)
        if (
            startup_flow is not None
            and is_current_startup_flow(user.id, startup_flow)
            and startup_flow.session_id in (None, sess.id)
            and startup_flow.window_id is None
        ):
            startup_flow.context = context
            bind_startup_session(user.id, sess.id)
            bind_startup_queue(user.id, sess.window_id, flow=startup_flow)
        if query.message is not None:
            await paint_card_on_carrier(
                context.bot, user.id, sess, query.message.message_id
            )
            session_manager.set_last_switcher_msg(user.id, query.message.message_id)
        else:
            preview = await render_session_preview(sess)
            keyboard = build_footer_keyboard(user.id, screen="main")
            await safe_edit(query, preview, reply_markup=keyboard)
        return

    if startup_flow is not None and startup_flow is owned_flow:
        from ...startup_queue import fail_startup_queue, report_failed_startup_entries

        entries = fail_startup_queue(user.id, flow=startup_flow)
        await report_failed_startup_entries(entries)
    from ...input_startup import defer_session, notify_restore_failure

    defer_session(sess.id)
    await notify_restore_failure(context.bot, user.id, sess, msg)
    await safe_edit(query, t(user.id, "toast.restore_failed", msg=msg))


def _restore_done(key: tuple[int, str], task: asyncio.Task[None]) -> None:
    if _restore_tasks.get(key) is task:
        _restore_tasks.pop(key, None)
    if not task.cancelled() and task.exception() is not None:
        logger.error(
            "Archive restore surface update failed user_id=%s session_id=%s",
            *key,
            exc_info=task.exception(),
        )


async def _build_inspect_text(sess: Session, user_id: int | None = None) -> str:
    """Render the body of the Archive → Inspect view.

    Surfaces the actual transcript (most recent page) via the live-card
    renderer, so thinking / tool bodies collapse into ``<details>``
    spoilers exactly like the active session card instead of dumping as
    an unreadable inline wall. Falls back to the short preview when there
    is no resolvable transcript (very old archives, glob miss, corrupt
    JSONL).

    Only the LAST page is shown — archived JSONLs can be huge and the
    Inspect keyboard carries no pagination controls. A bounded tail read
    supplies that page without processing the entire archive. The header
    notes when earlier turns were omitted so the user knows to /restore
    for the full picture. ``user_id`` drives the per-user card line budget.
    """
    preview = await render_archived_card_preview(sess, user_id)
    if preview is None:
        text = await render_session_preview(sess)
    else:
        text, has_older = preview
        if has_older:
            text = "_… earlier history omitted - restore to read fully_\n\n" + text
    if sess.node_id != "local":
        node = session_manager.get_node(sess.node_id)
        node_name = node.display_name if node is not None else sess.node_id
        text = f"{t(user_id or 0, 'nodes.table.node')}: *{node_name}*\n\n{text}"
    return text


def _inspect_target(data: str) -> tuple[int, str]:
    """Parse new ``<page>:<sid>`` and legacy ``<sid>`` inspect payloads."""
    payload = data[len(CB_ARC_INSPECT) :]
    page_text, sep, sid = payload.partition(":")
    if not sep:
        return 0, payload
    try:
        page = max(0, int(page_text))
    except ValueError:
        return 0, payload
    return page, sid


def _back_page(data: str) -> int:
    """Parse ``ar:back:<page>``; old bare ``ar:back`` returns page zero."""
    suffix = data[len(CB_ARC_BACK) :]
    if not suffix.startswith(":"):
        return 0
    try:
        return max(0, int(suffix[1:]))
    except ValueError:
        return 0


async def handle(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, user: Any
) -> bool:
    data = query.data or ""

    if data.startswith(CB_ARC_PAGE):
        try:
            page = int(data[len(CB_ARC_PAGE) :])
        except ValueError:
            await query.answer(t(user.id, "toast.invalid_page"))
            return True
        text, keyboard = await build_archive_page(
            page=page,
            lookback_seconds=DEFAULT_LOOKBACK_SECONDS,
            show_all=False,
            user_id=user.id,
            back_callback=CB_MM_BACK,
        )
        await safe_edit(query, text, reply_markup=keyboard)
        await query.answer()
        return True

    if data.startswith(CB_ARC_RESTORE):
        sid = data[len(CB_ARC_RESTORE) :]
        sess = session_manager.get_session(sid)
        if sess is None:
            await query.answer(t(user.id, "toast.session_not_found"), show_alert=True)
            return True
        if restoring(sess.id):
            await query.answer(t(user.id, "toast.restoring"))
            return True

        # Capture prompts before acknowledging Restore: window creation runs
        # in the background while another session may still be selected.
        start_restore(query, context, user, sess)
        await query.answer(t(user.id, "toast.restoring"))
        return True

    if data.startswith(CB_ARC_INSPECT):
        origin_page, sid = _inspect_target(data)
        sess = session_manager.get_session(sid)
        if sess is None:
            await query.answer(t(user.id, "toast.session_not_found"), show_alert=True)
            return True
        await query.answer()
        text = await _build_inspect_text(sess, user.id)
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t(user.id, "btn.restore"),
                        callback_data=f"{CB_ARC_RESTORE}{sess.id}"[:64],
                    ),
                    InlineKeyboardButton(
                        t(user.id, "btn.delete"),
                        callback_data=f"{CB_ARC_DELETE}{sess.id}"[:64],
                    ),
                    InlineKeyboardButton(
                        t(user.id, "btn.back"),
                        callback_data=f"{CB_ARC_BACK}:{origin_page}",
                    ),
                ]
            ]
        )
        await safe_edit(query, text, reply_markup=kb)
        return True

    if data.startswith(CB_ARC_BACK):
        text, keyboard = await build_archive_page(
            page=_back_page(data),
            lookback_seconds=DEFAULT_LOOKBACK_SECONDS,
            show_all=False,
            user_id=user.id,
            back_callback=CB_MM_BACK,
        )
        await safe_edit(query, text, reply_markup=keyboard)
        await query.answer()
        return True

    if data.startswith(CB_ARC_DELETE):
        sid = data[len(CB_ARC_DELETE) :]
        sess = session_manager.get_session(sid)
        if (
            sess is None
            or sess.state not in ("archived", "lost", "completed")
            or restoring(sid)
        ):
            await query.answer(t(user.id, "toast.already_gone"), show_alert=False)
            return True
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        t(user.id, "btn.yes_delete"),
                        callback_data=delete_action(sess),
                    ),
                    InlineKeyboardButton(
                        t(user.id, "btn.no"), callback_data=CB_CONF_DEL_NO
                    ),
                ]
            ]
        )
        await safe_edit(
            query, t(user.id, "conf.delete", name=sess.name), reply_markup=kb
        )
        await query.answer()
        return True

    return False
