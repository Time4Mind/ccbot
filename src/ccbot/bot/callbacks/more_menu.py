"""Menu screen actions (CB_MM_*) - Sessions / Archive / New / Settings / Back.

Sessions is not a separate rendering — it lands on the active session's
live card. The card already has the switcher row in its footer, so it
doubles as a session-list surface.

The quota table lives directly in Menu and refreshes in the background on
each explicit Menu entry.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram import CallbackQuery
from telegram.ext import ContextTypes

from ...handlers.archive import DEFAULT_LOOKBACK_SECONDS, build_archive_page
from ...handlers.callback_data import (
    CB_MM_ARCHIVE,
    CB_MM_BACK,
    CB_MM_LIST,
    CB_MM_NEW,
    CB_MM_NODES,
    CB_MM_SETTINGS,
    CB_MM_STATUS,
)
from ...handlers.menu import (
    build_footer_keyboard,
    render_more_text,
    render_settings_text,
)
from ...handlers.message_sender import safe_edit, safe_send
from ...handlers.nodes import NODES_ORIGIN_KEY
from ...handlers.notifications import get_card_state, pause_card_view
from ...session import session_manager
from .._common import open_sessions_in_place, set_view
from .._usage_window import (
    fetch_live_usage,
    get_cached_live_usage,
    get_cached_live_usage_age_seconds,
)

logger = logging.getLogger(__name__)

_menu_refresh_tasks: dict[int, asyncio.Task[None]] = {}
_menu_views: dict[int, Any] = {}


def render_menu_text(user_id: int, *, refreshing: bool = False) -> str:
    """Render the menu header plus the latest cached quota table."""
    from ...usage import format_usage_breakdown_compact

    status = format_usage_breakdown_compact(
        user_id,
        get_cached_live_usage(),
        age_seconds=get_cached_live_usage_age_seconds(),
        refreshing=refreshing,
    )
    return f"{render_more_text(user_id)}\n\n{status}"


def begin_menu_refresh(target: Any, user_id: int) -> None:
    """Track the visible menu and ensure one background quota refresh."""
    _menu_views[user_id] = target
    task = _menu_refresh_tasks.get(user_id)
    if task is None or task.done():
        task = asyncio.create_task(_refresh_menu_usage(user_id))
        _menu_refresh_tasks[user_id] = task


async def _refresh_menu_usage(user_id: int) -> None:
    """Refresh quota once while menu navigation remains non-blocking."""
    current = asyncio.current_task()
    try:
        await fetch_live_usage()
        target = _menu_views.get(user_id)
        if _menu_refresh_tasks.get(user_id) is current and target is not None:
            await safe_edit(
                target,
                render_menu_text(user_id),
                reply_markup=build_footer_keyboard(user_id, screen="more"),
            )
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.debug("menu usage refresh failed: %s", exc)
    finally:
        if _menu_refresh_tasks.get(user_id) is current:
            _menu_refresh_tasks.pop(user_id, None)


async def _emit_new_flow(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, user: Any
) -> None:
    """Open the directory browser from the Menu screen."""
    from ...startup_queue import begin_startup_queue

    begin_startup_queue(user.id)
    from .dir_browser import open_new_session_flow

    try:
        await open_new_session_flow(query, context, user.id, origin="menu")
    except Exception:
        logger.exception("Could not open new-session flow")
        await safe_send(context.bot, user.id, "Could not open new-session flow")


async def handle(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, user: Any
) -> bool:
    data = query.data or ""

    # Any button in the menu leaves its top-level surface. The already-started
    # quota probe may still refresh the cache, but must not repaint the next
    # screen.
    _menu_views.pop(user.id, None)

    if data == CB_MM_BACK:
        from ...handlers.directory_browser import leave_instruction_editor

        leave_instruction_editor(getattr(context, "user_data", None))
        text = render_menu_text(user.id)
        keyboard = build_footer_keyboard(user.id, screen="more")
        await set_view(query, context.bot, user.id, text, keyboard)
        await query.answer()
        return True

    if data == CB_MM_LIST:
        await query.answer()
        try:
            await open_sessions_in_place(query, context.bot, user.id)
        except Exception as e:
            logger.debug("mm sessions paint failed: %s", e)
        return True

    if data == CB_MM_NODES:
        from ...handlers.nodes import build_nodes_keyboard, render_nodes_text

        message = getattr(query, "message", None)
        message_id = getattr(message, "message_id", None)
        origin: dict[str, Any] = {"kind": "menu", "message_id": message_id}
        active = session_manager.get_active_session(user.id)
        if active is not None and message_id is not None:
            state = get_card_state(user.id, active)
            if state.msg_id == message_id and not state.in_menu_view:
                pause_card_view(user.id, active.id)
                origin = {
                    "kind": "session",
                    "session_id": active.id,
                    "message_id": message_id,
                }
        if context.user_data is not None:
            context.user_data[NODES_ORIGIN_KEY] = origin
        await query.answer()
        await safe_edit(
            query,
            render_nodes_text(user.id),
            reply_markup=build_nodes_keyboard(user.id),
        )
        if query.message:
            session_manager.set_last_switcher_msg(user.id, query.message.message_id)
        return True

    if data == CB_MM_STATUS:
        # Compatibility for an old Telegram keyboard: Status now returns to
        # the top-level menu and refreshes its embedded quota table.
        await query.answer()
        await safe_edit(
            query,
            render_menu_text(user.id, refreshing=True),
            reply_markup=build_footer_keyboard(user.id, screen="more"),
        )
        begin_menu_refresh(query, user.id)
        return True

    if data == CB_MM_NEW:
        await query.answer()

        await _emit_new_flow(query, context, user)
        return True

    if data == CB_MM_ARCHIVE:
        await query.answer()

        text, kb = await build_archive_page(
            page=0,
            lookback_seconds=DEFAULT_LOOKBACK_SECONDS,
            show_all=False,
            user_id=user.id,
            back_callback=CB_MM_BACK,
        )
        await set_view(query, context.bot, user.id, text, kb)
        return True

    if data == CB_MM_SETTINGS:
        text = render_settings_text(user.id)
        keyboard = build_footer_keyboard(user.id, screen="settings")
        await safe_edit(query, text, reply_markup=keyboard)
        if query.message and keyboard is not None:
            session_manager.set_last_switcher_msg(user.id, query.message.message_id)
        await query.answer()
        return True

    return False
