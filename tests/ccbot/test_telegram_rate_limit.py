from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, RetryAfter

from ccbot.telegram_rate_limit import (
    PersistentEndpointRateLimiter,
    background_telegram_request,
)


async def test_auto_edits_match_complete_confirmed_payload(tmp_path):
    limiter = PersistentEndpointRateLimiter(
        token="test", cooldown_path=tmp_path / "cooldowns"
    )
    sent = []

    async def edit(button, fail=False):
        async def submit():
            sent.append(button)
            if fail:
                raise TimeoutError
            return True

        data = {
            "chat_id": 42,
            "message_id": 9,
            "text": "same",
            "reply_markup": {
                "inline_keyboard": [[{"text": "action", "callback_data": button}]]
            },
        }
        return await limiter.process_request(
            submit, (), {}, "editMessageText", data, None
        )

    with background_telegram_request():
        await edit("a")
        await edit("a")
        await edit("b")
        with pytest.raises(TimeoutError):
            await edit("c", True)
        await edit("b")
    await edit("b")
    assert sent == ["a", "b", "c", "b", "b"]


async def _request(
    limiter: PersistentEndpointRateLimiter,
    callback: AsyncMock,
    *,
    endpoint: str = "editMessageText",
    chat_id: int = 42,
    message_id: int = 9,
):
    return await limiter.process_request(
        callback,
        (),
        {},
        endpoint,
        {"chat_id": chat_id, "message_id": message_id},
        None,
    )


@pytest.mark.asyncio
async def test_retry_after_persists_and_only_blocks_the_offending_operation(
    tmp_path,
) -> None:
    state_file = tmp_path / "telegram-rate-limits.json"
    limiter = PersistentEndpointRateLimiter(token="token-a", cooldown_path=state_file)
    limited = AsyncMock(side_effect=RetryAfter(120))

    with background_telegram_request(), pytest.raises(RetryAfter):
        await _request(limiter, limited)

    assert limited.await_count == 1
    stored = json.loads(state_file.read_text())
    assert len(stored["cooldowns"]) == 1

    same_operation = AsyncMock(return_value=True)
    with background_telegram_request(), pytest.raises(RetryAfter):
        await _request(limiter, same_operation)
    same_operation.assert_not_awaited()

    other_message = AsyncMock(return_value=True)
    with background_telegram_request():
        assert await _request(limiter, other_message, message_id=10) is True
    other_message.assert_awaited_once()

    other_endpoint = AsyncMock(return_value=True)
    with background_telegram_request():
        assert (
            await _request(limiter, other_endpoint, endpoint="answerCallbackQuery")
            is True
        )
    other_endpoint.assert_awaited_once()

    # An explicit user action is never held behind a background cooldown.
    foreground = AsyncMock(return_value=True)
    assert await _request(limiter, foreground) is True
    foreground.assert_awaited_once()


@pytest.mark.asyncio
async def test_cooldown_survives_restart_but_is_scoped_to_token(tmp_path) -> None:
    state_file = tmp_path / "telegram-rate-limits.json"
    first = PersistentEndpointRateLimiter(token="token-a", cooldown_path=state_file)
    with background_telegram_request(), pytest.raises(RetryAfter):
        await _request(first, AsyncMock(side_effect=RetryAfter(120)))

    restarted = PersistentEndpointRateLimiter(token="token-a", cooldown_path=state_file)
    blocked = AsyncMock(return_value=True)
    with background_telegram_request(), pytest.raises(RetryAfter):
        await _request(restarted, blocked)
    blocked.assert_not_awaited()

    replacement_token = PersistentEndpointRateLimiter(
        token="token-b", cooldown_path=state_file
    )
    allowed = AsyncMock(return_value=True)
    with background_telegram_request():
        assert await _request(replacement_token, allowed) is True
    allowed.assert_awaited_once()


@pytest.mark.asyncio
async def test_transport_logs_endpoint_outcome_and_latency_without_body(
    tmp_path, caplog
):
    limiter = PersistentEndpointRateLimiter(
        token="secret-token", cooldown_path=tmp_path / "limit.json"
    )
    caplog.set_level("INFO")
    await limiter.process_request(
        AsyncMock(return_value=True),
        (),
        {},
        "sendMessage",
        {"chat_id": 42, "text": "private message"},
        None,
    )
    assert "telegram_request" in caplog.text
    assert "endpoint=sendMessage" in caplog.text
    assert "outcome=ok" in caplog.text
    assert "elapsed_ms=" in caplog.text
    assert "private message" not in caplog.text
    assert "secret-token" not in caplog.text


@pytest.mark.asyncio
async def test_transport_distinguishes_unchanged_message_from_other_bad_requests(
    tmp_path, caplog
):
    limiter = PersistentEndpointRateLimiter(
        token="token-a", cooldown_path=tmp_path / "limit.json"
    )
    caplog.set_level("INFO")
    with pytest.raises(BadRequest):
        await _request(
            limiter, AsyncMock(side_effect=BadRequest("Message is not modified"))
        )
    assert "outcome=BadRequest reason=not_modified" in caplog.text
