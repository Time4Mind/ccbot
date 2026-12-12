"""Send a file selected through an inline Rich Markdown button."""

from __future__ import annotations

import logging
from typing import Any

from telegram import CallbackQuery
from telegram.constants import MessageLimit
from telegram.ext import ContextTypes

from ...file_actions import (
    FILE_CALLBACK_PREFIX,
    PATH_CALLBACK_PREFIX,
    RemoteFileReference,
    resolve_file_reference,
)
from ...file_delivery import SubmitResult, file_delivery_manager

logger = logging.getLogger(__name__)


async def handle(
    query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, user: Any
) -> bool:
    data = query.data or ""
    if not data.startswith((FILE_CALLBACK_PREFIX, PATH_CALLBACK_PREFIX)):
        return False

    reference = resolve_file_reference(data.partition(":")[2])
    if reference is None:
        await query.answer("Файл больше недоступен", show_alert=True)
        return True

    try:
        await query.answer()
        if data.startswith(PATH_CALLBACK_PREFIX):
            path = (
                reference.path
                if isinstance(reference, RemoteFileReference)
                else str(reference)
            )
            if len(path.encode("utf-16-le")) // 2 > MessageLimit.MAX_TEXT_LENGTH:
                await context.bot.send_document(
                    chat_id=user.id, document=path.encode("utf-8"), filename="path.txt"
                )
            else:
                await context.bot.send_message(
                    chat_id=user.id, text=path, parse_mode=None
                )
            return True
        result = file_delivery_manager.submit(
            bot=context.bot,
            user_id=user.id,
            delivery_key=data[len(FILE_CALLBACK_PREFIX) :],
            reference=reference,
        )
        if result in (SubmitResult.USER_BUSY, SubmitResult.STOPPED):
            logger.info(
                "file delivery not scheduled user=%s reason=%s", user.id, result
            )
            if result is SubmitResult.USER_BUSY:
                file_delivery_manager.notify_user(
                    bot=context.bot,
                    user_id=user.id,
                    text="Другой файл уже отправляется. Дождитесь его завершения.",
                )
    except Exception as exc:
        logger.warning(
            "file button scheduling failed user=%s error_type=%s",
            user.id,
            type(exc).__name__,
        )
    return True
