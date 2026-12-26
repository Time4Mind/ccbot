"""Explicit acknowledgement reconciliation never bypasses ownership or flood waits."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ccbot.bot.commands.delivery import delivery_callback, delivery_command


def update_for(user_id=12345, data=""):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=user_id),
        message=SimpleNamespace(reply_text=AsyncMock()),
        callback_query=SimpleNamespace(
            data=data, answer=AsyncMock(), edit_message_text=AsyncMock()
        ),
    )


@pytest.mark.asyncio
async def test_retry_requires_explicit_owner_and_retains_cooldown(
    isolated_final_deliveries,
):
    q = isolated_final_deliveries
    item = q.enqueue(12345, "session", {"text": "answer"})
    item.status = "unknown"
    item.cooldown_until = 10**12
    q.save()
    foreign = update_for(42, f"delivery:retry:{item.id}")
    await delivery_callback(foreign, SimpleNamespace())
    assert item.status == "unknown"
    foreign.callback_query.answer.assert_not_awaited()
    owner = update_for(data=f"delivery:retry:{item.id}")
    await delivery_callback(owner, SimpleNamespace())
    assert item.status == "pending"
    assert item.cooldown_until == 10**12
    driver = AsyncMock(return_value=True)
    assert not await q.attempt(item, driver)
    driver.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_received_removes_ambiguous_obligation(
    isolated_final_deliveries,
):
    q = isolated_final_deliveries
    item = q.enqueue(12345, "session", {"text": "answer"})
    item.status = "unknown"
    update = update_for(data=f"delivery:ack:{item.id}")
    await delivery_callback(update, SimpleNamespace())
    assert not q.pending(12345)
    result = update.callback_query.edit_message_text.call_args
    assert "Получение подтверждено" in result.args[0]
    assert result.kwargs["reply_markup"] is None


@pytest.mark.asyncio
async def test_pending_status_warns_before_explicit_replay(
    isolated_final_deliveries, monkeypatch
):
    from ccbot.bot.commands import delivery

    q = isolated_final_deliveries
    item = q.enqueue(12345, "session", {"text": "answer"})
    item.status = "unknown"
    reply = AsyncMock()
    monkeypatch.setattr(delivery, "safe_reply", reply)
    await delivery_command(update_for(), SimpleNamespace())
    assert "Проверьте чат перед повтором" in reply.call_args.args[1]
    keyboard = reply.call_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][1].callback_data == f"delivery:retry:{item.id}"


@pytest.mark.asyncio
async def test_history_cannot_bury_decisions_or_trigger_replay(
    isolated_final_deliveries, monkeypatch
):
    from ccbot.bot.commands import delivery

    q = isolated_final_deliveries
    for _ in range(12):
        q.enqueue(12345, "old", {"text": "old answer"})
    q.defer_to_history(12345, "old")
    older = q.enqueue(12345, "older", {"text": "first"})
    older.status = "unknown"
    q.defer_to_history(12345, "older")
    newest = q.enqueue(12345, "latest", {"text": "second"})
    newest.status = "unknown"
    q.enqueue(12345, "running", {"text": "queued"})
    reply = AsyncMock()
    monkeypatch.setattr(delivery, "safe_reply", reply)
    await delivery_command(update_for(), SimpleNamespace())
    assert reply.await_count == 1
    assert "latest" in reply.call_args.args[1]
    keyboard = reply.call_args.kwargs["reply_markup"].inline_keyboard
    assert keyboard[0][1].callback_data == f"delivery:retry:{newest.id}"
    next_page = next(b for row in keyboard for b in row if "→" in b.text)
    update = update_for(data=next_page.callback_data)
    edit = update.callback_query.edit_message_text = AsyncMock()
    await delivery_callback(update, SimpleNamespace())
    assert "older" in edit.call_args.args[0]
    buttons = edit.call_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].callback_data == f"delivery:ack:{older.id}"
    assert older.history_only and older.status == newest.status == "unknown"
    update.callback_query.data = buttons[0][0].callback_data
    await delivery_callback(update, SimpleNamespace())
    assert "latest" in edit.call_args.args[0]
    assert newest.status == "unknown" and older not in q.records


@pytest.mark.asyncio
async def test_deleted_session_browses_exact_saved_answer_in_place(
    isolated_final_deliveries, monkeypatch
):
    from ccbot.bot.commands import delivery
    from ccbot.handlers.card_final_delivery import start_final_deliveries
    from ccbot.handlers.card_types import CardState, Event
    from ccbot.handlers.final_snapshot import final_payload

    queue = isolated_final_deliveries
    first = Event(type="final_text", text="firstpage", started_at=2)
    second = Event(type="final_text", text="lastpage", started_at=2)
    before = Event(type="final_text", text="otherturn", started_at=1)
    state = CardState(events=[before, first, second])
    item = queue.enqueue(12345, "gone", final_payload(state, second, None))
    start_final_deliveries(AsyncMock())
    reply = AsyncMock()
    monkeypatch.setattr(delivery, "safe_reply", reply)
    await delivery_command(update_for(), SimpleNamespace())
    assert "История" in reply.call_args.args[1]

    def button(call, label):
        rows = call.kwargs["reply_markup"].inline_keyboard
        return next(b.callback_data for row in rows for b in row if label in b.text)

    action = button(reply.call_args, "Открыть ответ")
    queue.enqueue(12345, "another", {"text": "unrelated"})
    update = update_for(data=action)
    edit = update.callback_query.edit_message_text
    await delivery_callback(update, SimpleNamespace())
    assert "firstpage" in edit.call_args.args[0]
    assert "otherturn" not in edit.call_args.args[0]
    update.callback_query.data = button(edit.call_args, "▶")
    await delivery_callback(update, SimpleNamespace())
    assert "lastpage" in edit.call_args.args[0]
    update.callback_query.data = button(edit.call_args, "Назад")
    await delivery_callback(update, SimpleNamespace())
    assert "gone" in edit.call_args.args[0]
    assert item in queue.records and item.status == "pending"
    assert reply.await_count == 1 and not queue.tasks
    update.effective_chat.id = -100
    update.callback_query.data = action
    edit.reset_mock()
    await delivery_callback(update, SimpleNamespace())
    edit.assert_not_awaited()
