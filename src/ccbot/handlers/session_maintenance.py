"""Schedule archive and retention work outside the terminal status pass."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
import logging
import time

from telegram import Bot

logger = logging.getLogger(__name__)


async def run_maintenance(
    bot: Bot,
    *,
    users: Iterable[int],
    archive: Callable[[Bot, int], Awaitable[int]],
    checkpoint: Callable[[], None],
    sweeps: tuple[Callable[[], object], ...],
    archive_interval: float,
    purge_interval: float,
    poll_interval: float,
) -> None:
    last_archive = last_purge = float("-inf")
    while True:
        now = time.monotonic()
        if now - last_archive >= archive_interval:
            last_archive = now
            for user_id in sorted(users):
                try:
                    await archive(bot, user_id)
                except Exception as exc:
                    logger.debug("idle_archive_sweep error: %s", exc)
            try:
                checkpoint()
            except Exception as exc:
                logger.warning("session maintenance checkpoint failed: %s", exc)
        if now - last_purge >= purge_interval:
            last_purge = now
            for sweep in sweeps:
                try:
                    sweep()
                except Exception as exc:
                    logger.debug("session retention sweep failed: %s", exc)
        await asyncio.sleep(poll_interval)
