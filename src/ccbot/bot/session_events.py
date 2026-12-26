"""Outbound routing — dispatch claude → TG events to live session cards.

A single ``handle_new_message`` is registered with ``SessionMonitor``;
each emitted ``NewMessage`` resolves the owning Session, updates that
session's live card, and on terminal-text turns calls
``finalize_task`` for the completion summary.

Also handles:
  - empty-content filter (Claude sometimes emits placeholder text/thinking
    chunks after /model or /clear; they'd ghost-edit the card without this).
  - ``INTERACTIVE_TOOL_NAMES`` short-circuit — those tools render their own
    prompt UI in TG instead of going through the live card.
  - G6 quota crossings — separate push, not card-merged.
"""

from __future__ import annotations

import asyncio
import logging

from telegram import Bot
from telegram.error import RetryAfter

from ..claude_auth import is_auth_failure_event
from ..config import config
from ..handlers import bg_status
from ..handlers.interactive_ui import INTERACTIVE_TOOL_NAMES
from ..handlers.notifications import (
    finalize_task,
    is_active_for_user,
    refresh_panel,
    refresh_session_keyboard,
    update_session_card,
)
from ..handlers.typing import fire_typing
from ..session import session_manager
from ..session_monitor import NewMessage
from ..telegram_rate_limit import background_telegram_request
from ..terminal_parser import extract_interactive_content
from ..tmux_manager import tmux_manager
from ..usage import context_pct_for_session
from .commands.auth import (
    notify_auth_expired,
    notify_zcode_auth_failure,
    clear_zcode_auth_failure,
)

logger = logging.getLogger(__name__)
_opencode_auth_notified: set[int] = set()


async def handle_new_message(msg: NewMessage, bot: Bot) -> None:
    """Route one assistant turn (or streaming chunk) into the right live card."""
    logger.info(
        "claude_message",
        extra={
            "event": "claude_message",
            "session_id": msg.session_id,
            "status": "complete" if msg.is_complete else "streaming",
            "role": msg.role,
            "content_type": msg.content_type,
            "text_len": len(msg.text),
        },
    )

    targets = session_manager.all_user_sessions_with_claude_id(msg.session_id)
    if not targets:
        # Try to bind via the session_map (claude_session_id -> window_id) when a
        # Session exists for the matching window without a claude_session_id yet.
        await session_manager.load_session_map()
        targets = session_manager.all_user_sessions_with_claude_id(msg.session_id)

    if targets and msg.opencode_message_id:
        from ..opencode_tls_retry import tls_retries

        if await tls_retries.event(targets[0][1], msg, bot):
            return

    # A dead OAuth login makes every session fail identically. Surface it once
    # with the /login affordance instead of letting the raw CLI error scroll by
    # in each card — the bot itself needs no Claude auth, so it can fix this.
    # Gated on the JSONL's own ``isApiErrorMessage`` flag: keying off the error
    # wording alone fires on any session that merely writes about the failure.
    if is_auth_failure_event(msg.api_error, msg.text or ""):
        for user_id in sorted(config.allowed_users):
            try:
                if any(sess.backend == "opencode" for _owner, sess in targets):
                    if (
                        any(owner == user_id for owner, _sess in targets)
                        and user_id not in _opencode_auth_notified
                    ):
                        from ..handlers.message_sender import safe_send

                        await safe_send(
                            bot,
                            user_id,
                            "OpenCode: проверьте подключение OpenAI через `opencode auth login --provider openai`.",
                        )
                        _opencode_auth_notified.add(user_id)
                elif any(sess.backend == "zcode" for _owner, sess in targets):
                    if any(owner == user_id for owner, _sess in targets):
                        await notify_zcode_auth_failure(bot, user_id)
                elif any(sess.backend == "codex" for _owner, sess in targets):
                    if any(owner == user_id for owner, _sess in targets):
                        await notify_auth_expired(bot, user_id, backend="codex")
                else:
                    await notify_auth_expired(bot, user_id)
            except Exception as exc:  # noqa: BLE001 — never break event dispatch
                logger.debug("auth-expired notice failed for %s: %s", user_id, exc)
    if msg.is_complete and not msg.api_error:
        for owner, owned in targets:
            if owned.backend == "opencode":
                _opencode_auth_notified.discard(owner)
            if owned.backend == "zcode":
                clear_zcode_auth_failure(owner)
    if not targets:
        logger.info("No session record for claude session %s", msg.session_id)
        return

    # Drop empty assistant placeholder turns (Claude sometimes emits them
    # right after /model or /clear) — they'd ghost-edit the card.
    if (
        msg.role == "assistant"
        and msg.content_type in ("text", "thinking")
        and not (msg.text or "").strip()
    ):
        logger.debug(
            "Dropping empty assistant %s for session=%s",
            msg.content_type,
            msg.session_id,
        )
        return

    for user_id, sess in targets:
        wid = sess.window_id
        if not wid:
            continue
        session_manager.touch_session(sess.id)
        is_active = is_active_for_user(user_id, sess)

        # Drive Telegram's "typing…" indicator from real claude activity.
        # Telegram refreshes the indicator every ~5s, so as long as the
        # active session keeps emitting events, the user sees "typing"
        # in the chat header; the indicator naturally fades within ~5s
        # once events stop. Bg sessions skip — they don't surface in
        # the chat header.
        if is_active:
            await fire_typing(
                bot,
                user_id,
                "session_events",
                session_id=sess.id,
                content_type=msg.content_type,
            )

        # Button markers describe every live session, including the active
        # one.  Set the lifecycle state before rendering so the same card edit
        # already contains the new glyph. Routine tool failures stay working;
        # only a terminal backend/API failure becomes a sticky error.
        is_terminal_text = (
            msg.role == "assistant"
            and msg.content_type == "text"
            and msg.stop_reason in ("end_turn", "stop_sequence", "max_tokens")
        )
        newer_request_pending = False
        if is_terminal_text:
            from ..handlers.notifications import get_card_state

            card = get_card_state(user_id, sess)
            newer_request_pending = any(
                sequence > card.active_turn_sequence
                for _message_id, sequence in card.pending_request_sequences
            )
        new_status: bg_status.Status = (
            "error"
            if msg.api_error
            else "finished"
            if is_terminal_text and not newer_request_pending
            else "working"
        )
        status_changed = bg_status.update_status(
            user_id,
            sess.id,
            new_status,
            # Successful completion proves that a prior backend error has
            # recovered, including retries without a new user request.
            force=is_terminal_text and not msg.api_error,
        )
        if not is_active and status_changed:
            await refresh_session_keyboard(bot, user_id)

        # A sticky backend failure is actionable even when it arrives outside
        # a normal terminal-text turn.  Notify once on the state transition;
        # routine working/seen states remain card-only.
        if not is_active and status_changed and new_status == "error":
            if session_manager.get_user_settings(user_id).get("bg_notify_error", True):
                from ..handlers.notifications import push_event

                try:
                    await push_event(bot, user_id, sess, status="error", text="error")
                except Exception as e:
                    logger.debug("bg error push failed: %s", e)

        if not config.show_tool_calls and msg.content_type in (
            "tool_use",
            "tool_result",
        ):
            continue

        # Tools that render their own UI go through the interactive-UI surface.
        if msg.tool_name in INTERACTIVE_TOOL_NAMES and msg.content_type == "tool_use":
            if not is_active:
                # Background session: never show the UI in chat — instead
                # snapshot the prompt and flip the bg-status badge to ❓.
                # The switcher-tap handler renders the snapshot when the
                # user opens the session.
                await asyncio.sleep(0.3)
                ui_tuple: tuple[str, str] | None = None
                if sess.node_id != "local":
                    from .callbacks.interactive_ui import capture_window

                    pane_text = await capture_window(wid)
                else:
                    w = await tmux_manager.find_window_by_id(wid)
                    pane_text = (
                        await tmux_manager.capture_pane(w.window_id) if w else None
                    )
                if pane_text:
                    ui = extract_interactive_content(pane_text)
                    if ui is not None:
                        ui_tuple = (ui.content, ui.name)
                if bg_status.update_status(
                    user_id, sess.id, "needs_action", interactive_ui=ui_tuple
                ):
                    await refresh_session_keyboard(bot, user_id)
                    # Bg push notification (Task #42): only on TRANSITION
                    # into needs_action (update_status returned True). The
                    # user-setting toggles this — default on.
                    if session_manager.get_user_settings(user_id).get(
                        "bg_notify_needs_action", True
                    ):
                        from ..handlers.notifications import push_event

                        try:
                            await push_event(
                                bot,
                                user_id,
                                sess,
                                status="needs_action",
                                text="needs your attention",
                            )
                        except Exception as e:
                            logger.debug("bg needs_action push failed: %s", e)
                continue

            # Active session needs_action: card msg edits to kb-mode
            # view (no separate push). Task #41 / Pivot kb-mode v2.
            from ..handlers.notifications import enter_kb_mode

            await asyncio.sleep(0.3)
            if sess.node_id != "local":
                from .callbacks.interactive_ui import capture_window

                pane_text = await capture_window(wid)
            else:
                w = await tmux_manager.find_window_by_id(wid)
                pane_text = await tmux_manager.capture_pane(w.window_id) if w else None
            if pane_text:
                ui = extract_interactive_content(pane_text)
                if ui is not None:
                    bg_status.update_status(
                        user_id,
                        sess.id,
                        "needs_action",
                        interactive_ui=(ui.content, ui.name),
                    )
                    await enter_kb_mode(bot, user_id, sess, ui.content, ui.name)
                    continue
            # Pane parse failed — fall through to regular card update.

        # Transcript growth does not prove that the terminal prompt is gone:
        # Codex may emit status/tool events while the native selector remains
        # open.  The pane poller owns interactive-surface reconciliation and
        # clears it only after the terminal itself no longer shows that UI.

        if msg.is_complete:
            # Real end-of-turn assistant text → "task complete".  Mid-stream
            # text blocks (stop_reason=tool_use) are intermediate narration —
            # those belong on the live card, not the completion summary.
            # The live-card calls below silently buffer (in_menu_view=True
            # is already set on bg sessions by the carrier-transfer path)
            # so a switch-back later renders the full tool history. The
            # bg-status badge below is the chat-visible signal while bg.
            if is_terminal_text:
                if msg.timestamp:
                    import hashlib

                    key = hashlib.sha256(
                        f"{user_id}:{sess.id}:{msg.session_id}:{msg.timestamp}:{msg.text}".encode()
                    ).hexdigest()
                    await finalize_task(
                        bot,
                        user_id,
                        sess,
                        msg.text or "",
                        event_key=key,
                        source_timestamp=msg.timestamp,
                    )
                else:
                    await finalize_task(bot, user_id, sess, msg.text or "")
            else:
                await update_session_card(bot, user_id, sess, msg)

            if not is_active:
                if status_changed:
                    # Bg push (Task #42): only on TRANSITION into finished.
                    # ``update_status`` returns True only on actual change
                    # — natural dedup, won't spam if same state re-affirms.
                    if new_status == "finished" and session_manager.get_user_settings(
                        user_id
                    ).get("bg_notify_finished", True):
                        from ..handlers.notifications import push_event

                        try:
                            await push_event(
                                bot,
                                user_id,
                                sess,
                                status="finished",
                                text="task complete",
                            )
                        except Exception as e:
                            logger.debug("bg finished push failed: %s", e)

            # Context-pct refresh from JSONL on every end-of-turn
            # assistant text. The /context-command-based poller was
            # disabled because it pollutes the session's JSONL (modal
            # output gets written back as a fake user turn). JSONL math
            # is non-invasive — see ``usage.context_pct_for_session``.
            if is_terminal_text:
                try:
                    pct = await context_pct_for_session(sess)
                except Exception as e:
                    logger.debug("context pct fetch failed: %s", e)
                    pct = None
                if pct is not None:
                    from ..handlers.bg_status import set_context_pct
                    from ..handlers.notifications import set_card_context_pct

                    set_card_context_pct(user_id, sess.id, pct)
                    set_context_pct(user_id, sess.id, pct)
                    try:
                        with background_telegram_request():
                            await refresh_panel(bot, user_id)
                    except RetryAfter:
                        logger.info("context_refresh_rate_limited session=%s", sess.id)
        else:
            # Streaming chunk — best-effort card update.
            await update_session_card(bot, user_id, sess, msg)
