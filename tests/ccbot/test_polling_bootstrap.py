"""Exercise the installed Telegram bootstrap loop with no network or tmux."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import InvalidToken, NetworkError
from telegram.ext import Application


@pytest.mark.parametrize("case", ["recover", "offline", "invalid"])
def test_telegram_bootstrap(monkeypatch, tmp_path, case):
    from ccbot import main

    bot = SimpleNamespace(
        initialize=AsyncMock(
            side_effect=[NetworkError("dns"), NetworkError("dns"), None]
        )
    )
    delays = []
    if case == "offline":
        bot.initialize.side_effect = NetworkError("dns")
    if case == "invalid":
        bot.initialize.side_effect = InvalidToken()

    async def sleep(seconds):
        delays.append(seconds)

    def run_polling(*, allowed_updates, bootstrap_retries=0):
        assert set(allowed_updates) == {"message", "callback_query"}
        asyncio.run(Application._bootstrap_initialize(bot, bootstrap_retries))

    bot.run_polling = run_polling
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr("ccbot.bot.create_bot", lambda: bot)
    monkeypatch.setattr("ccbot.utils.ccbot_dir", lambda: tmp_path)
    monkeypatch.setattr("ccbot.logging_setup.configure_logging", lambda: None)
    monkeypatch.setattr(
        "ccbot.tmux_manager.tmux_manager.get_or_create_session",
        lambda: SimpleNamespace(session_name="test"),
    )
    for name in ("", "ccbot", "telegram.ext.AIORateLimiter"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)
    if case == "recover":
        main.main()
        assert len(delays) == 2 and 0 < delays[0] < delays[1]
    elif case == "invalid":
        with pytest.raises(InvalidToken):
            main.main()
        assert not delays
    else:
        with pytest.raises(NetworkError):
            main.main()
        assert len(delays) == 5
    assert main._singleton_lock_handle is None
