"""Route the single-dot shortcut to a native terminal confirmation."""

from __future__ import annotations

from typing import Any

from ..handlers.message_sender import safe_reply
from ..handlers.kb_mode import parse_picker_menu
from ..terminal_parser import extract_interactive_content
from ..terminal_runtime import PaneCaptureError, capture_window_pane
from .callbacks.interactive_ui import confirm_interactive_selection


async def route_dot(
    message: Any,
    bot: Any,
    user_id: int,
    window_id: str,
    *,
    manager: Any,
    tmux: Any = None,
    runtime_getter: Any = None,
) -> bool | None:
    """Confirm a visible picker; return None to send the dot as regular text."""
    session = manager.find_session_by_window(window_id)
    try:
        pane = await capture_window_pane(
            window_id,
            manager=manager,
            tmux=tmux,
            runtime_getter=runtime_getter,
        )
    except PaneCaptureError as exc:
        await safe_reply(
            message,
            f"❌ Could not verify the session terminal: {exc}. Your message wasn't sent.",
        )
        return False
    content = extract_interactive_content(pane)
    if content is None:
        return None
    if not (
        parse_picker_menu(content.content, content.name)
        or content.name == "OpenCodeVariant"
        or (
            content.name == "Settings"
            and "Select model" in content.content
            and "ctrl+a" in content.content
        )
    ):
        await safe_reply(message, "Для этого диалога используйте кнопки на карточке.")
        return False
    if session is None or not await confirm_interactive_selection(
        bot, user_id, window_id, expected=(session.id, content)
    ):
        await safe_reply(
            message, "Не удалось подтвердить выбор. Проверьте текущую карточку."
        )
        return False
    return True
