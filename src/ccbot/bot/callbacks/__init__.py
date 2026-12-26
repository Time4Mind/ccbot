"""Inline-keyboard callback dispatcher.

``callback_handler`` reads ``query.data`` and tries each per-prefix
sub-module in turn — the first to claim the data wins. Adding a new
callback prefix means dropping a new function in the right sub-module
and including it in this dispatcher's chain.
"""

from __future__ import annotations

import logging

from telegram import Bot, Update
from telegram.ext import ContextTypes

from .._common import is_user_allowed
from ...handlers import bg_status
from ...handlers.callback_data import CB_FT_STOP, CB_SW_USE
from ...handlers.notifications import (
    get_card_state,
    refresh_panel,
    refresh_session_keyboard,
)
from ...session import session_manager
from ...user_activity import record as record_user_activity
from . import (
    archive,
    auth as auth_callbacks,
    confirm,
    dir_browser,
    file_buttons,
    footer,
    help as help_callbacks,
    interactive_ui,
    more_menu,
    nodes,
    settings as settings_callbacks,
    saved_answer,
    switcher,
    transfer,
    window_picker,
)

logger = logging.getLogger(__name__)


def _acknowledge_completion_marker(user_id: int) -> tuple[str, int] | None:
    """Acknowledge the active header after any allowed button action."""
    active = session_manager.get_active_session(user_id)
    if active is None:
        return None
    state = get_card_state(user_id, active)
    if state.msg_id is None or not state.completion_marker_pending:
        return None
    state.completion_marker_pending = False
    return active.id, state.msg_id


async def _repaint_acknowledged_marker(
    bot: Bot,
    user_id: int,
    acknowledged: tuple[str, int] | None,
    manual_acknowledged: bool = False,
) -> None:
    """Remove the marker visually if the tap left its live card in place."""
    if manual_acknowledged:
        await refresh_session_keyboard(bot, user_id)
    if acknowledged is None:
        return
    session_id, message_id = acknowledged
    active = session_manager.get_active_session(user_id)
    if active is None or active.id != session_id:
        return
    state = get_card_state(user_id, active)
    if state.msg_id != message_id or state.in_menu_view:
        return
    await refresh_panel(bot, user_id, immediate=True)


# Order matters only for prefix overlap; in practice the prefixes are disjoint.
_HANDLERS = (
    auth_callbacks.handle,
    dir_browser.handle,
    file_buttons.handle,
    window_picker.handle,
    switcher.handle,
    nodes.handle,
    transfer.handle,
    archive.handle,
    footer.handle,
    more_menu.handle,
    settings_callbacks.handle,
    confirm.handle,
    interactive_ui.handle,
    help_callbacks.handle,
)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Top-level dispatcher invoked by ``CallbackQueryHandler``."""
    query = update.callback_query
    if not query or not query.data:
        return

    user = update.effective_user
    if not user or not is_user_allowed(user.id):
        # Silently dismiss the spinner — no "Not authorized" toast. The
        # allowlist is private; unauthorized users should see the bot as
        # inert (a callback that just goes nowhere) instead of getting
        # a "you found the bot, just not the user" signal.
        try:
            await query.answer()
        except Exception:
            pass
        return

    # Callback payloads can contain paths or opaque tokens: log only an
    # allowlisted action family and the message/session routing metadata.
    family = query.data.partition(":")[0]
    if family not in {
        "ft",
        "pg",
        "cn",
        "mm",
        "st",
        "ar",
        "aq",
        "kb",
        "nd",
        "tr",
        "db",
        "rs",
        "file",
        "retry",
        "fa",
        "au",
        "sw",
    }:
        family = "other"
    active = session_manager.get_active_session(user.id)
    logger.info(
        "callback_received user=%s family=%s source_message=%s active_session=%s",
        user.id,
        family,
        getattr(getattr(query, "message", None), "message_id", None),
        active.id if active else None,
    )

    if query.data.startswith("quote:"):
        from .. import quoted_reply

        await quoted_reply.handle(query, context, user)
        return

    if family == "retry":
        from ...input_manual_retry import manual_retry
        from ...input_recovery import input_recovery

        input_recovery.load()
        record_user_activity(user.id)
        outcome = manual_retry(
            input_recovery,
            user.id,
            query.data.removeprefix("retry:"),
            query.id,
            context.application,
        )
        await query.answer(
            {
                "queued": "Запрос поставлен на повтор.",
                "confirmed": "Агент уже получил запрос. Повтор не отправлен.",
                "unavailable": "Повтор недоступен для этой сессии.",
            }[outcome]
        )
        return

    if query.data.startswith("fa:"):
        record_user_activity(user.id)
        await saved_answer.handle(query, context, user)
        return

    # Every allowed button tap is an explicit user action, including noop
    # buttons that only dismiss Telegram's spinner.
    record_user_activity(user.id)
    # Stop validates its own carrier before acting. An obsolete button must
    # not acknowledge the current session's completion or manual check.
    if family == "pg" and not footer.current_page_button(query, user.id):
        await footer.handle(query, context, user)
        return
    if (
        query.data == CB_FT_STOP or query.data.startswith(CB_FT_STOP + ":")
    ) and not footer.current_stop(query, user.id):
        await footer.handle(query, context, user)
        return
    manual_acknowledged = False
    # Session selection acknowledges its explicit target in the switcher;
    # consuming it here would make the same tap immediately enable it again.
    if not query.data.startswith(CB_SW_USE):
        active = session_manager.get_active_session(user.id)
        if active is not None:
            manual_acknowledged = bg_status.acknowledge_manual_check(user.id, active.id)
            if manual_acknowledged:
                session_manager.save_state()
    acknowledged = _acknowledge_completion_marker(user.id)

    if query.data == "noop":
        await query.answer()
        await _repaint_acknowledged_marker(
            context.bot, user.id, acknowledged, manual_acknowledged
        )
        return

    for h in _HANDLERS:
        if await h(query, context, user):
            logger.info(
                "callback_handled user=%s family=%s handler=%s",
                user.id,
                family,
                h.__module__.rsplit(".", 1)[-1],
            )
            await _repaint_acknowledged_marker(
                context.bot, user.id, acknowledged, manual_acknowledged
            )
            return

    logger.debug("unhandled callback data: %s", query.data)
    await query.answer()
    await _repaint_acknowledged_marker(
        context.bot, user.id, acknowledged, manual_acknowledged
    )
