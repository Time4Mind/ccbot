"""Fast Telegram intake handlers backed by the per-session FIFO.

Each callback pins the active tmux window before its first await, enqueues the
update, and returns. The real handlers run in a background lane, so a slow
voice transcription never blocks session-switch callbacks.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram import Update
from telegram.ext import ContextTypes

from ..codex_auth import get_flow
from ..default_session import claim_default_session
from ..handlers.notifications import (
    get_card_state,
    lookup_session_for_message,
    refresh_session_keyboard,
    schedule_card_after_message,
)
from ..handlers import bg_status
from ..handlers.card_types import PendingPrompt
from ..handlers.directory_browser import (
    STATE_KEY,
    STATE_NAMING_DIRECTORY,
    STATE_PREPROCESSING_INSTRUCTION,
)
from ..inbound_queue import InboundProcessor, enqueue_inbound, has_pending_inbound
from ..session import session_manager
from ..transfer_queue import capture_transfer_message
from ._common import active_window, is_user_allowed
from ._messages_shared import is_native_picker_command
from .messages import (
    document_handler,
    forward_command_handler,
    photo_handler,
    text_handler,
    unsupported_content_handler,
    voice_handler,
)

logger = logging.getLogger(__name__)


async def _run_text(update: Update, context: Any, wid: str) -> bool:
    return await text_handler(update, context, pinned_wid=wid)


async def _run_literal_dot(update: Update, context: Any, wid: str) -> bool:
    return await text_handler(update, context, pinned_wid=wid, confirm_dot=False)


async def _run_command(update: Update, context: Any, wid: str) -> bool:
    return await forward_command_handler(update, context, pinned_wid=wid)


async def _run_photo(update: Update, context: Any, wid: str) -> bool:
    return await photo_handler(update, context, pinned_wid=wid)


async def _run_document(update: Update, context: Any, wid: str) -> bool:
    return await document_handler(update, context, pinned_wid=wid)


async def _run_voice(update: Update, context: Any, wid: str) -> bool:
    return await voice_handler(
        update,
        context,
        pinned_wid=wid,
        ordered=True,
        surface_pending=False,
    )


async def _run_unsupported(update: Update, context: Any, wid: str) -> bool:
    return await unsupported_content_handler(update, context, pinned_wid=wid)


def _enqueue(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    kind: str,
    processor: InboundProcessor,
    target_window_id: str | None = None,
    card_already_surfaced: bool = False,
) -> bool:
    user = update.effective_user
    if user is None or update.message is None or not is_user_allowed(user.id):
        return False
    from ..input_recovery import input_recovery

    if input_recovery.duplicate(update):
        return True
    wid = target_window_id or active_window(user.id)
    if wid is None:
        return False
    sess = session_manager.find_session_by_window(wid)
    if sess is not None:
        session_manager.touch_session(sess.id)
        # Promotion is deliberately synchronous and happens before the FIFO
        # owns the update. A session switch immediately after this point can
        # never redirect the request or make a second message claim it.
        if kind in ("text", "voice", "photo", "document"):
            claim_default_session(context.bot, user.id, sess)
    recovery = input_recovery.admit(update, kind, sess) if sess is not None else None
    receipt = enqueue_inbound(
        user.id,
        wid,
        update,
        context,
        kind=kind,
        processor=processor,
        **({"recovery_id": recovery.id} if recovery is not None else {}),
    )
    if sess is not None:
        # Queue admission is the user-visible start of a new turn. Mark the
        # immutable target session working now, before FIFO delivery or the
        # first agent event, so a completed-session badge flips to 🔶 at once.
        manual_acknowledged = bg_status.acknowledge_manual_check(user.id, sess.id)
        if manual_acknowledged:
            session_manager.save_state()
        status_changed = kind in (
            "text",
            "photo",
            "document",
            "voice",
        ) and bg_status.update_status(user.id, sess.id, "working", force=True)
        if manual_acknowledged or status_changed:
            asyncio.create_task(
                refresh_session_keyboard(context.bot, user.id),
                name=f"inbound-status:{user.id}:{sess.id}",
            )
        # A new Telegram request owns the move to the latest page. Do it now,
        # before async queue work: a later pagination tap must stay authoritative
        # even if this request's transcript event arrives after that tap.
        state = get_card_state(user.id, sess)
        message_id = update.message.message_id
        if kind != "command":
            # Slash commands are control-plane input. Claude records commands
            # such as /model as ``local_command`` rather than ``user_msg``, so
            # they must not reserve a conversational receipt that the next
            # real prompt would consume.
            pending_sequences = getattr(state, "pending_request_sequences", None)
            if pending_sequences is None:
                pending_sequences = []
                state.pending_request_sequences = pending_sequences
            existing = next(
                (
                    sequence
                    for queued_message_id, sequence in pending_sequences
                    if queued_message_id == message_id
                ),
                None,
            )
            if existing is None:
                state.next_request_sequence = (
                    getattr(state, "next_request_sequence", 0) + 1
                )
                request_sequence = state.next_request_sequence
                pending_sequences.append((message_id, request_sequence))
            else:
                request_sequence = existing

            def _discard_failed_request(done: object) -> None:
                try:
                    delivered = bool(done.result())  # type: ignore[attr-defined]
                except Exception:
                    delivered = False
                if delivered:
                    return
                state.pending_request_sequences = [
                    item
                    for item in state.pending_request_sequences
                    if item != (message_id, request_sequence)
                ]
                pending_prompts = getattr(state, "pending_prompts", [])
                state.pending_prompts = [
                    row for row in pending_prompts if row.request_id != str(message_id)
                ]
                if kind == "voice":
                    state.voice_requests.pop(message_id, None)

            completion = getattr(receipt, "completion", None)
            if completion is not None:
                completion.add_done_callback(_discard_failed_request)
        prompt_text = (
            update.message.text
            if kind == "text"
            else update.message.caption
            if kind in ("photo", "document")
            else None
        )
        if prompt_text or kind in ("photo", "document"):
            request_id = str(message_id)
            pending_prompts = getattr(state, "pending_prompts", None)
            if pending_prompts is None:
                pending_prompts = []
                state.pending_prompts = pending_prompts
            if not any(row.request_id == request_id for row in pending_prompts):
                pending_prompts.append(
                    PendingPrompt(
                        request_id=request_id,
                        text=prompt_text or "",
                        user_icon="👤",
                        inbox_attachment=kind in ("photo", "document"),
                    )
                )
        state.current_page_idx = None
        if kind == "voice":
            state.voice_requests.setdefault(message_id, "downloading")
        if not card_already_surfaced:
            if kind == "command" and is_native_picker_command(
                sess, update.message.text or ""
            ):
                schedule_card_after_message(
                    context.bot,
                    user.id,
                    sess,
                    message_id,
                    fast=True,
                    preserve_turn=True,
                )
            elif kind in ("voice", "text"):
                schedule_card_after_message(
                    context.bot, user.id, sess, update.message.message_id, fast=True
                )
            else:
                schedule_card_after_message(
                    context.bot, user.id, sess, update.message.message_id
                )
    return True


def enqueue_transferred(update: Update, context: Any, window_id: str) -> bool:
    """Admit original Telegram updates into the destination's normal FIFO."""
    if not window_id or not update.message:
        return False
    handlers: dict[str, InboundProcessor] = {
        "voice": _run_voice,
        "document": _run_document,
        "photo": _run_photo,
        "text": _run_text,
    }
    for kind, processor in handlers.items():
        if getattr(update.message, kind, None):
            if kind == "text" and (update.message.text or "").startswith("/"):
                kind, processor = "command", _run_command
            return _enqueue(
                update,
                context,
                kind=kind,
                processor=processor,
                target_window_id=window_id,
            )
    return False


def _capture_pending_transfer(
    update: Update, context: ContextTypes.DEFAULT_TYPE, session_id: str | None = None
) -> bool:
    """Keep requests off the source session while a target is starting."""
    from ..input_recovery import input_recovery

    if input_recovery.duplicate(update):
        return True
    user = update.effective_user
    if user is None:
        return False
    if session_id is None:
        active = session_manager.get_active_session(user.id)
        if active is None:
            return False
        session_id = active.id
    return capture_transfer_message(update, context, session_id=session_id)


def quoted_session_id(user_id: int, message: Any) -> str | None:
    reply = getattr(message, "reply_to_message", None)
    mid = getattr(reply, "message_id", None)
    if not isinstance(mid, int):
        return None
    owner = lookup_session_for_message(user_id, mid)
    if owner:
        return owner
    from ..keyboard_cleanup import cleanup_queue

    cleanup_queue.load()
    return cleanup_queue.final_sessions.get((user_id, mid))


async def text_intake_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    user = update.effective_user
    is_dot = bool(update.message and (update.message.text or "").strip() == ".")
    state = context.user_data.get(STATE_KEY) if context.user_data else None
    if not is_dot and state in (
        STATE_NAMING_DIRECTORY,
        STATE_PREPROCESSING_INSTRUCTION,
    ):
        # Folder names are control-plane input. Do not pin them to the active
        # session or schedule its card below the directory browser.
        return await text_handler(update, context)
    if user is not None and get_flow(user.id) is not None:
        return await text_handler(update, context)
    target_wid = None
    processor = _run_text
    if is_dot and user is not None and is_user_allowed(user.id):
        target_wid = active_window(user.id)
        if target_wid and has_pending_inbound(target_wid):
            from ._messages_dot import route_dot

            # A prompt already in this FIFO may be waiting for this picker.
            # Decide now; a literal dot must not confirm a later dialog.
            result = await route_dot(
                update.message,
                context.bot,
                user.id,
                target_wid,
                manager=session_manager,
            )
            if result is not None:
                return result
            processor = _run_literal_dot
    if not is_dot and user is not None and update.message is not None:
        target_sid = quoted_session_id(user.id, update.message)
        target = session_manager.get_session(target_sid) if target_sid else None
        if (
            target is not None
            and target.window_id
            and target.state in ("active", "idle")
        ):
            target_wid = target.window_id
        elif target_sid:
            from .quoted_reply import offer

            if not is_user_allowed(user.id):
                return False
            await offer(update, user.id, target_sid)
            return True
        if _capture_pending_transfer(
            update, context, target.id if target_wid and target else None
        ):
            return True
    if _enqueue(
        update,
        context,
        kind="command" if is_dot else "text",
        processor=processor,
        target_window_id=target_wid,
    ):
        return True
    return await text_handler(update, context)


async def command_intake_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    if _capture_pending_transfer(update, context):
        return True
    if _enqueue(update, context, kind="command", processor=_run_command):
        return True
    return await forward_command_handler(update, context)


async def photo_intake_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    if _capture_pending_transfer(update, context):
        return True
    if _enqueue(update, context, kind="photo", processor=_run_photo):
        return True
    return await photo_handler(update, context)


async def document_intake_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    if _capture_pending_transfer(update, context):
        return True
    if _enqueue(update, context, kind="document", processor=_run_document):
        return True
    return await document_handler(update, context)


async def voice_intake_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    if _capture_pending_transfer(update, context):
        return True
    # _enqueue pins the window and marks the voice receipt synchronously. Telegram
    # receipt work belongs to the background lane, never the update dispatcher.
    if _enqueue(update, context, kind="voice", processor=_run_voice):
        return True
    return await voice_handler(update, context)


async def unsupported_intake_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> bool:
    if _capture_pending_transfer(update, context):
        return True
    if _enqueue(update, context, kind="unsupported", processor=_run_unsupported):
        return True
    return await unsupported_content_handler(update, context)


__all__ = [
    "enqueue_transferred",
    "command_intake_handler",
    "document_intake_handler",
    "photo_intake_handler",
    "text_intake_handler",
    "unsupported_intake_handler",
    "voice_intake_handler",
]
