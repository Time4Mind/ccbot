"""Send and edit text or photo-backed live cards through Telegram."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import time

from telegram import Bot, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, RetryAfter

from ..config import config
from ..file_actions import file_button_context_for_session
from ..session import Session, session_manager
from ..telegram_rate_limit import background_telegram_request
from .card_binding import bind_carrier, carrier_kind, clear_carrier, snapshot_carrier
from .card_model import (
    CardState,
    _card_is_busy,
)
from .card_types import CarrierKind
from .card_rich_media import (
    edit_rich_media_card,
    persist_session_screenshot,
    remember_rich_photo,
    send_rich_media_card,
)
from .kb_mode import _capture_pane_png
from .card_registry import (
    _card_lock,
    _carrier_edit_lock,
    _user_send_lock,
    _strip_stale_switchers,
    _register_msg,
    _inline_screens_enabled,
    _legacy,
    lookup_session_for_message,
    owns_live_card,
    mark_switcher_active,
    retain_final_session_link,
)

logger = logging.getLogger(__name__)


def _has_pane_target(sess: object | None) -> bool:
    return bool(
        sess is not None
        and getattr(sess, "window_id", "")
        and (
            getattr(sess, "node_id", "local") == "local"
            or getattr(sess, "worker_session_id", "")
            or getattr(sess, "claude_session_id", "")
        )
    )


__all__ = [
    "_send_card",
    "_send_card_locked",
    "_edit_card",
    "_edit_card_unlocked",
    "_PHOTO_EDIT_MIN_INTERVAL",
    "_deferred_edit",
]


async def _send_card(
    bot: Bot,
    user_id: int,
    sess: Session,
    state: CardState,
    *,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Send a brand-new card message and remember it as the live card.

    Serialized per user (``_user_send_lock``) so concurrent spawns from
    two different sessions can't interleave the send / strip / pointer
    update and desync which message carries the live switcher.
    """
    async with _user_send_lock(user_id):
        try:
            return await _send_card_locked(
                bot,
                user_id,
                sess,
                state,
                text=text,
                reply_markup=reply_markup,
            )
        except (NetworkError, TimeoutError) as exc:
            if not state.delivery_id:
                from ..input_recovery import input_recovery

                input_recovery.ui_error(user_id, sess.id, exc)
            raise


async def _send_card_locked(
    bot: Bot,
    user_id: int,
    sess: Session,
    state: CardState,
    *,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Body of :func:`_send_card`; call only with the user send-lock held.

    ``reply_markup`` overrides the default footer keyboard. Used by
    ``finalize_task`` to attach the idle-state Kill row to a completed
    result instead of the busy-state Stop row.
    """
    if state.in_kb_mode and state.kb_prompt:
        from .kb_mode import build_kb_mode_keyboard

        reply_markup = build_kb_mode_keyboard(
            user_id,
            sess.window_id,
            ui_name=state.kb_ui_name,
            prompt_content=state.kb_prompt,
        )
    elif reply_markup is None:
        # Default: a fresh card is being sent because a turn is in
        # flight (update_session_card, repost_card, continuation
        # overflow). ``_card_is_busy`` keys off ``state.msg_id`` which
        # is still None at this point — the right signal here is
        # "we're sending a card", which by definition means Stop is
        # the user's intent. ``finalize_task`` overrides ``reply_markup``
        # explicitly with the Kill keyboard when a turn completes.
        reply_markup = _legacy("build_footer_keyboard")(
            user_id, screen="main", is_busy=True
        )
    selected = session_manager.get_active_session(user_id)
    keyboard = reply_markup
    sent_kind = CarrierKind.TEXT
    sent_file_id = ""
    sent_pane_hash = ""
    sent_photo_ts = 0.0
    file_button_context = await file_button_context_for_session(sess, text)

    # Inline screenshots ON: prefer a Rich Markdown card whose media block
    # sits before the service tail. The latest image remains after completion.
    sent = None
    if _inline_screens_enabled(user_id) and _has_pane_target(sess):
        png, pane_hash = await _capture_pane_png(sess.window_id, user_id=user_id)
        if png is not None:
            rich_sent = await send_rich_media_card(
                bot,
                user_id,
                state,
                text,
                png,
                reply_markup=keyboard,
                file_base_dir=file_button_context,
            )
            if rich_sent is not None:
                sent = rich_sent.message
                sent_kind = CarrierKind.RICH_MEDIA
                sent_file_id = rich_sent.photo_file_id
                sent_pane_hash = pane_hash
                sent_photo_ts = time.monotonic()

    # Text-mode card OR photo path failed → text fallback.
    if sent is None:
        from .message_sender import send_with_fallback

        try:
            sent = await send_with_fallback(
                bot,
                user_id,
                text,
                file_base_dir=file_button_context,
                reply_markup=keyboard,
                disable_notification=True,
            )
        except RetryAfter:
            raise
        except Exception as e:
            if state.delivery_id:
                raise
            from ..input_recovery import input_recovery

            input_recovery.ui_error(user_id, sess.id, e)
            logger.debug("card send failed: %s", e)
            return False
        if sent is None:
            return False
    # Exactly one message in the chat may carry a live switcher, and it is
    # this one — strip every other card's keyboard, not just the pointer's.
    if state.delivery_id:
        from ..final_delivery import final_delivery_queue

        bind_carrier(
            state,
            sent.message_id,
            sent_kind,
            rich_media_file_id=sent_file_id,
            pane_hash=sent_pane_hash,
            photo_edit_ts=sent_photo_ts,
        )
        final_delivery_queue.bind_ack(state.delivery_id, sent.message_id)
        from .card_registry import _cards

        live = _cards.get((user_id, sess.id))
        active = session_manager.get_active_session(user_id)
        superseded = (
            active is None
            or active.id != sess.id
            or live is not None
            and (
                live.in_menu_view
                or live.next_request_sequence != state.next_request_sequence
            )
        )
        if superseded:
            # Routing can advance during the network await. The result is
            # delivered, but it must not take controls from the newer owner.
            await retain_final_session_link(bot, user_id, sent.message_id, sess.id)
            _register_msg(user_id, sent.message_id, sess.id)
            logger.info(
                "card_sent_superseded user=%s session=%s message_id=%s delivery=%s",
                user_id,
                sess.id,
                sent.message_id,
                state.delivery_id,
            )
            return True

    def route_changed() -> bool:
        current = session_manager.get_active_session(user_id)
        return (
            selected is not None
            and selected.id == sess.id
            and (current is None or current.id != sess.id)
        )

    if not route_changed():
        await _strip_stale_switchers(bot, user_id, sent.message_id, sess.id)
    if route_changed():
        from .card_registry import retire_card_keyboard

        await retire_card_keyboard(bot, user_id, sent.message_id)
        _register_msg(user_id, sent.message_id, sess.id)
        return bool(state.delivery_id)
    if not state.delivery_id:
        bind_carrier(
            state,
            sent.message_id,
            sent_kind,
            rich_media_file_id=sent_file_id,
            pane_hash=sent_pane_hash,
            photo_edit_ts=sent_photo_ts,
        )
    remember_rich_photo(state, sent_pane_hash, sent_file_id)
    persist_session_screenshot(sess, user_id, sent_pane_hash, sent_file_id)
    if keyboard is not None:
        session_manager.set_last_switcher_msg(user_id, sent.message_id)
    state.last_rendered = text
    _register_msg(user_id, sent.message_id, sess.id)
    session_manager.set_card_msg(user_id, sent.message_id)
    logger.info(
        "card_sent user=%s session=%s message_id=%s delivery=%s kind=%s keyboard=%s",
        user_id,
        sess.id,
        sent.message_id,
        state.delivery_id or None,
        sent_kind.value,
        keyboard is not None,
    )
    from .card_delivery_receipts import observe_card_receipt

    observe_card_receipt(user_id, state, text)
    return True


async def _edit_card(
    bot: Bot,
    user_id: int,
    state: CardState,
    *,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    refresh_pane: bool = True,
    expected_session_id: str | None = None,
) -> bool:
    """Serialize Telegram edits with cross-session carrier hand-offs."""
    message_id = state.msg_id
    async with _carrier_edit_lock(user_id):
        if expected_session_id is not None and not owns_live_card(
            user_id, expected_session_id, state, message_id
        ):
            return False
        return await _edit_card_unlocked(
            bot,
            user_id,
            state,
            text=text,
            reply_markup=reply_markup,
            refresh_pane=refresh_pane,
        )


async def _edit_card_unlocked(
    bot: Bot,
    user_id: int,
    state: CardState,
    *,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    refresh_pane: bool = True,
) -> bool:
    """Record exact visible-final receipts before releasing the edit barrier."""
    message_id = state.msg_id
    if message_id is not None:
        mark_switcher_active(user_id, message_id)
    edited = await _edit_card_content(
        bot,
        user_id,
        state,
        text=text,
        reply_markup=reply_markup,
        refresh_pane=refresh_pane,
    )
    if edited and message_id is not None and state.msg_id == message_id:
        from ..keyboard_cleanup import cleanup_queue

        cleanup_queue.rebind_final(
            user_id, message_id, lookup_session_for_message(user_id, message_id)
        )
        if state.edit_retry_message_id == message_id:
            state.edit_retry_after = 0.0
            state.edit_retry_message_id = None
        from .card_delivery_receipts import observe_card_receipt

        observe_card_receipt(user_id, state, text)
        from .saved_answers import observe_page

        observe_page(user_id, state)
    return edited


async def _edit_card_content(
    bot: Bot,
    user_id: int,
    state: CardState,
    *,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    refresh_pane: bool = True,
) -> bool:
    """Edit the live card. Returns False if the edit failed permanently.

    Always sends a keyboard along with the text — relying on Telegram's
    "preserve keyboard when reply_markup is omitted" semantics turned out
    flaky (the buttons flickered between edits). Caller may pass an
    explicit `reply_markup`; otherwise we rebuild from current busy state.
    """
    if state.msg_id is None:
        return False
    sess_id = lookup_session_for_message(user_id, state.msg_id)
    sess = session_manager.get_session(sess_id) if sess_id else None
    file_base_dir = (
        await file_button_context_for_session(sess, text) if sess is not None else None
    )
    # User is currently looking at a Menu / sub-screen on this card's
    # message. Don't repaint — would clobber whatever they're navigating.
    # State.lines keeps accumulating; resume_card_view will catch up.
    if state.in_menu_view:
        return True
    if state.in_kb_mode and state.kb_prompt and sess is not None:
        from .kb_mode import build_kb_mode_keyboard

        reply_markup = build_kb_mode_keyboard(
            user_id,
            sess.window_id,
            ui_name=state.kb_ui_name,
            prompt_content=state.kb_prompt,
        )
    elif reply_markup is None:
        reply_markup = _legacy("build_footer_keyboard")(
            user_id, screen="main", is_busy=_card_is_busy(state)
        )
    from ..markdown_v2 import convert_markdown
    from .message_sender import (
        NO_LINK_PREVIEW,
        PARSE_MODE,
        strip_sentinels,
        try_rich_edit,
    )

    kind = carrier_kind(state)
    media_action = _plan_card_media_edit(
        kind,
        screenshots=_inline_screens_enabled(user_id),
        can_promote=config.rich_messages and _has_pane_target(sess),
    )
    rich_media_failed = False
    removing_rich_pane = media_action == "remove"

    # Rich-media card persists through IDLE. Only the explicit Screenshot
    # toggle removes it from the same carrier.
    if kind is CarrierKind.RICH_MEDIA:
        if removing_rich_pane:
            removed = await try_rich_edit(
                bot,
                user_id,
                state.msg_id,
                text,
                reply_markup=reply_markup,
                file_base_dir=file_base_dir,
            )
            if removed:
                bind_carrier(state, state.msg_id, CarrierKind.TEXT)
                return True
            # Continue through the normal rich → MarkdownV2 → plain pipeline.
            # A temporary rich failure must not leave the final answer stale.
        else:
            updated = await edit_rich_media_card(
                bot,
                user_id,
                state,
                text=text,
                reply_markup=reply_markup,
                min_photo_interval=_PHOTO_EDIT_MIN_INTERVAL,
                refresh_pane=refresh_pane,
                file_base_dir=file_base_dir,
            )
            if updated:
                return True
            # The rich editor may clear the mutable carrier after a lost-message
            # response; getattr avoids retaining the pre-call type narrowing.
            if getattr(state, "msg_id") is None:
                return False
            rich_media_failed = True

    # A text carrier left by finalization is promoted back to rich media on
    # the next running turn. If capture/rich delivery is temporarily
    # unavailable, retain the text carrier and continue with text editing.
    if media_action == "promote":
        promoted = await edit_rich_media_card(
            bot,
            user_id,
            state,
            text=text,
            reply_markup=reply_markup,
            min_photo_interval=_PHOTO_EDIT_MIN_INTERVAL,
            refresh_pane=refresh_pane,
            file_base_dir=file_base_dir,
        )
        if promoted:
            bind_carrier(
                state,
                state.msg_id,
                CarrierKind.RICH_MEDIA,
                rich_media_file_id=state.rich_media_file_id,
                pane_hash=state.last_pane_hash,
                photo_edit_ts=state.last_photo_edit_ts,
            )
            return True
        if snapshot_carrier(state).msg_id is None:
            return False

    # Rich-first (Bot API 10.1): keeps the card's native rendering (GFM
    # tables, headings, <details>) consistent with the rich _send_card
    # path — otherwise the first edit would visibly downgrade the card
    # to MarkdownV2. On failure (rich off, API error, lost carrier) fall
    # through to the MarkdownV2 pipeline below, which also owns the
    # lost-carrier detection.
    if await try_rich_edit(
        bot,
        user_id,
        state.msg_id,
        text,
        reply_markup=reply_markup,
        file_base_dir=file_base_dir,
    ):
        if removing_rich_pane or rich_media_failed:
            bind_carrier(state, state.msg_id, CarrierKind.TEXT)
        return True

    formatted = convert_markdown(text)

    try:
        await bot.edit_message_text(
            chat_id=user_id,
            message_id=state.msg_id,
            text=formatted,
            parse_mode=PARSE_MODE,
            reply_markup=reply_markup,
            link_preview_options=NO_LINK_PREVIEW,
        )
        if removing_rich_pane or rich_media_failed:
            bind_carrier(state, state.msg_id, CarrierKind.TEXT)
        return True
    except BadRequest as e:
        err = str(e)
        if "Message is not modified" in err:
            return True
        if (
            "Message to edit not found" in err
            or "message can't be edited" in err.lower()
            or "MESSAGE_ID_INVALID" in err
        ):
            # Carrier is genuinely gone — reset msg_id so the next event
            # opens a fresh card.
            logger.info("card edit lost-carrier msg_id=%s err=%s", state.msg_id, err)
            clear_carrier(state)
            return False
        # Parse error / can't render — fall back to stripped plain text
        # on the SAME carrier. Keep the card alive.
        logger.warning("card edit MarkdownV2 failed msg=%s err=%s", state.msg_id, err)
        try:
            await bot.edit_message_text(
                chat_id=user_id,
                message_id=state.msg_id,
                text=strip_sentinels(text),
                reply_markup=reply_markup,
                link_preview_options=NO_LINK_PREVIEW,
            )
            if removing_rich_pane or rich_media_failed:
                bind_carrier(state, state.msg_id, CarrierKind.TEXT)
            return True
        except BadRequest as e2:
            err2 = str(e2)
            if "Message is not modified" in err2:
                return True
            logger.warning(
                "card edit plain fallback failed msg=%s err=%s", state.msg_id, err2
            )
        except RetryAfter:
            raise
        except Exception as e2:
            logger.warning(
                "card edit plain fallback exc msg=%s err=%s", state.msg_id, e2
            )
    except RetryAfter:
        raise
    except Exception as e:
        logger.warning("card edit failed (other): %s", e)
    return False


_PHOTO_EDIT_MIN_INTERVAL = 2.5  # seconds — per-session throttle on editMessageMedia


def _plan_card_media_edit(
    kind: CarrierKind, *, screenshots: bool, can_promote: bool
) -> str:
    """Choose the media operation from one carrier/setting snapshot."""
    if kind is CarrierKind.RICH_MEDIA:
        return "refresh" if screenshots else "remove"
    return "promote" if screenshots and can_promote else "text"


async def _deferred_edit(
    bot: Bot,
    user_id: int,
    sess: Session,
    state: CardState,
    delay: float,
    *,
    min_interval: float = 0.0,
    force: bool = False,
    refresh_pane: bool = True,
    retry_delays: tuple[float, ...] = (),
) -> None:
    """Sleep `delay` then render the latest card state and edit once.

    The deferred task always picks up the latest `state.events`, so multiple
    events arriving during the sleep collapse into a single edit.
    """
    try:
        remaining = delay
        retries = iter(retry_delays)
        while True:
            await asyncio.sleep(remaining)
            async with _card_lock(user_id, sess.id):
                # An immediate user action may have edited the same carrier
                # while this automatic repaint slept. Re-check the shared
                # minimum inside the card lock instead of emitting a burst.
                elapsed = (
                    time.monotonic() - state.last_edit_ts
                    if state.last_edit_ts
                    else min_interval
                )
                remaining = max(0.0, min_interval - elapsed)
                if state.edit_retry_message_id == state.msg_id:
                    remaining = max(
                        remaining, state.edit_retry_after - time.monotonic()
                    )
                if remaining > 0.01:
                    continue
                # Stale guard: card may have been reset while we slept.
                if state.msg_id is None:
                    return
                text = _legacy("_render_card")(sess, state, user_id=user_id)
                if text == state.last_rendered and not force:
                    return
                state.pending_edit_in_flight = True
                try:
                    with background_telegram_request():
                        delivered = await _legacy("_edit_card")(
                            bot,
                            user_id,
                            state,
                            text=text,
                            refresh_pane=refresh_pane,
                            expected_session_id=sess.id,
                        )
                except RetryAfter as exc:
                    wait = exc.retry_after
                    seconds = (
                        wait.total_seconds()
                        if isinstance(wait, timedelta)
                        else float(wait)
                    )
                    remaining = max(1.0, seconds)
                    state.edit_retry_message_id = state.msg_id
                    state.edit_retry_after = time.monotonic() + remaining
                    continue
                except (NetworkError, TimeoutError) as exc:
                    logger.debug("rich card delivery pending: %s", type(exc).__name__)
                    delivered = False
                finally:
                    state.pending_edit_in_flight = False
                if delivered:
                    state.last_rendered = text
                    state.last_edit_ts = time.monotonic()
                    return
                try:
                    remaining = next(retries)
                except StopIteration:
                    return
                force = True
    except asyncio.CancelledError:
        return
    except Exception as e:
        logger.debug("deferred card edit failed: %s", e)
    finally:
        state.pending_edit_in_flight = False
        state.pending_edit = None
