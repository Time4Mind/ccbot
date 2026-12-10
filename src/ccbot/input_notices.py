"""Render, deliver and correct input notices for their original session."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from telegram import ReplyParameters
from telegram.error import BadRequest, NetworkError

from .final_delivery import before_submission
from .request_commands import clickable_actions
from .telegram_rate_limit import background_telegram_request

if TYPE_CHECKING:
    from .input_recovery import InputRecovery, InputRequest

logger = logging.getLogger(__name__)


def session_name(request: InputRequest) -> str:
    from .session import session_manager

    source = session_manager.get_session(request.session_id)
    if source is not None and source.name:
        request.session_name = source.name
    return request.session_name or request.session_id


def notice_text(request: InputRequest) -> str:
    header = f"Сессия «{session_name(request)}» · запрос №{request.message_id}"
    message = request.update.get("message", {})
    original = message.get("text") or message.get("caption") or request.recognized
    preview = " ".join(str(original or "").split())
    if len(preview) > 160:
        preview = preview[:157] + "…"
    parts = [header]
    if preview:
        parts.append(f"Запрос: «{preview}»")
    parts.append(clickable_actions(request.notice))
    retry = f"/requests_retry_{request.message_id}"
    if request.state in ("unknown", "failed") and retry not in parts[-1]:
        parts.append(f"Повторить: {retry}")
    return "\n".join(parts)


def resolved_text(item: dict[str, Any]) -> str:
    from .session import session_manager

    source = session_manager.get_session(item.get("session_id", ""))
    name = (
        (source.name if source is not None else "")
        or item.get("session_name")
        or item.get("session_id")
        or "неизвестная сессия"
    )
    text = f"Сессия «{name}» · запрос №{item['message_id']}: получение агентом подтверждено."
    if item.get("retryable"):
        text += f"\nОтправить ещё раз: /requests_retry_{item['message_id']}"
    return text


def resolution(request: InputRequest) -> dict[str, Any]:
    return {
        "user_id": request.user_id,
        "notice_id": request.notice_id,
        "retryable": request.state == "unknown"
        and (request.checkpoint or {}).get("backend")
        not in ("opencode", "remote_opencode"),
        "message_id": request.message_id,
        "session_id": request.session_id,
        "session_name": session_name(request),
    }


async def deliver_notice(recovery: InputRecovery, request: InputRequest) -> None:
    if (
        request.id not in recovery.records
        or recovery.bot is None
        or not request.notice
        or request.notice_unknown
        or request.notice_retry_at > recovery.clock()
        or (request.media_deferred or request.startup_deferred)
        and request.notice_id is not None
    ):
        return

    rendered = notice_text(request)
    recovery.save()
    try:
        with background_telegram_request():
            if request.notice_id is not None:
                await recovery.bot.edit_message_text(
                    chat_id=request.user_id,
                    message_id=request.notice_id,
                    text=rendered,
                )
            else:
                request.notice_unknown = True
                recovery.save()
                message = await recovery.bot.send_message(
                    chat_id=request.user_id,
                    text=rendered,
                    reply_parameters=ReplyParameters(
                        message_id=request.message_id,
                        allow_sending_without_reply=True,
                    ),
                    disable_notification=True,
                )
                request.notice_id = message.message_id
                if request.state == "delivered" and request.confirmed:
                    recovery.resolved_notices.append(resolution(request))
                request.notice_unknown = False
                recovery.save()
    except Exception as exc:
        already_rendered = (
            request.notice_id is not None
            and isinstance(exc, BadRequest)
            and "message is not modified" in str(exc).lower()
        )
        if not already_rendered:
            request.notice_unknown = request.notice_id is None and (
                isinstance(exc, (NetworkError, TimeoutError))
                and not isinstance(exc, BadRequest)
                and not before_submission(exc)
            )
            request.notice_retry_at = recovery.clock() + recovery.retry_delay(
                request.notice_attempts, exc
            )
            request.notice_attempts += 1
            recovery.changed(request)
            return
    if recovery.records.get(request.id) is not request:
        return
    if request.state == "failed" and not (
        request.media_deferred or request.startup_deferred
    ):
        recovery.complete(request, confirmed=False)
    elif request.media_deferred or request.startup_deferred:
        recovery.save()
    else:
        request.notice = ""
        recovery.save()


async def resolve_next_notice(recovery: InputRecovery, retry_at: float) -> float:
    """Edit one previously sent notice once its request has been confirmed."""
    if (
        not recovery.resolved_notices
        or recovery.bot is None
        or recovery.clock() < retry_at
    ):
        return retry_at

    item = recovery.resolved_notices[0]
    try:
        with background_telegram_request():
            await recovery.bot.edit_message_text(
                chat_id=item["user_id"],
                message_id=item["notice_id"],
                text=resolved_text(item),
            )
    except BadRequest as exc:
        error = str(exc).lower()
        if (
            "message is not modified" not in error
            and "message to edit not found" not in error
        ):
            logger.warning("input_notice_resolution_retry error=%s", type(exc).__name__)
            return recovery.clock() + 300.0
    except Exception as exc:
        logger.warning("input_notice_resolution_retry error=%s", type(exc).__name__)
        return recovery.clock() + max(60.0, recovery.retry_delay(0, exc))

    recovery.resolved_notices.pop(0)
    recovery.save()
    return retry_at
