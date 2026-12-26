from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from ccbot.bot.callbacks import auth as callback
from ccbot.bot.commands import auth


@pytest.mark.parametrize("provider,active", [("claude", "codex"), ("codex", "claude")])
async def test_login_button_keeps_notice_provider_after_switch(
    monkeypatch, provider, active
):
    user = NS(id=42)
    context = NS(bot=object())
    current = NS(backend=provider)
    monkeypatch.setattr(auth.session_manager, "get_active_session", lambda _: current)
    monkeypatch.setattr(auth, "credentials_state", lambda: NS(refresh_expires_at=1))
    monkeypatch.setattr(auth, "_notified_walls", set())
    send = AsyncMock()
    monkeypatch.setattr(auth, "safe_send", send)
    claude = AsyncMock(return_value=None)
    codex = AsyncMock(return_value=None)
    monkeypatch.setattr(auth, "start_flow", claude)
    monkeypatch.setattr(auth.codex_auth, "start_flow", codex)
    if provider == "claude":
        await auth.notify_auth_expired(context.bot, user.id)
    else:
        await auth.notify_auth_expired(context.bot, user.id, backend=provider)
    button = send.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    current.backend = active
    query = NS(data=button.callback_data, answer=AsyncMock())
    assert await callback.handle(query, context, user)
    intended, wrong = (claude, codex) if provider == "claude" else (codex, claude)
    intended.assert_awaited_once()
    wrong.assert_not_awaited()
    monkeypatch.setattr(auth, "is_user_allowed", lambda _: True)
    await auth.login_command(NS(effective_user=user), context)
    wrong.assert_awaited_once()
