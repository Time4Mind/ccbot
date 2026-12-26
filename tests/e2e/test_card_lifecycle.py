"""Exercise real card ownership and delivery decisions with local transports."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import TimedOut

from ccbot import final_delivery
from ccbot.bot.callbacks import callback_handler
from ccbot.bot.callbacks.switcher import session_switch_intake_handler
from ccbot.bot.commands import delivery, info
from ccbot.handlers import card_registry, card_transport, menu, notifications
from ccbot.handlers.callback_data import CB_FT_STOP
from ccbot.handlers.card_types import TurnPhase
from ccbot.i18n import t
from ccbot.session import session_manager
from harness import (
    USER_ID,
    FakeCallbackQuery,
    FakeReplyMessage,
    FakeUpdate,
    FakeUser,
    seed_session,
)


def session(fake_tmux, sid, wid, active=False):
    fake_tmux.add_window(wid, name=sid, cwd="/tmp")
    return seed_session(
        session_manager,
        sid=sid,
        name=sid,
        window_id=wid,
        workdir="/tmp",
        active_for=USER_ID if active else None,
    )


async def tap(bot, data, mid):
    user = FakeUser(USER_ID)
    query = FakeCallbackQuery(
        data=data, user=user, message_id=mid, chat_id=USER_ID, bot=bot
    )
    update = FakeUpdate(user=user, callback_query=query)
    context = SimpleNamespace(bot=bot, user_data={})
    if data.startswith("sw:"):
        tasks = []
        context.application = SimpleNamespace(
            create_task=lambda coro, **kw: tasks.append(asyncio.create_task(coro))
        )
        await session_switch_intake_handler(update, context)
        await asyncio.gather(*tasks)
    else:
        await callback_handler(update, context)
    return query


def stop_button():
    keyboard = menu.build_footer_keyboard(USER_ID, is_busy=True)
    return next(
        b.callback_data
        for row in keyboard.inline_keyboard
        for b in row
        if (b.callback_data or "").startswith(CB_FT_STOP)
    )


async def test_old_stop_cannot_interrupt_new_owner_of_same_message(fake_tmux, fake_bot):
    a = session(fake_tmux, "aaaaaaaa", "@100", True)
    b = session(fake_tmux, "bbbbbbbb", "@200")
    first = notifications.get_card_state(USER_ID, a)
    first.msg_id = 8000
    first.turn_phase = TurnPhase.RUNNING
    card_registry._register_msg(USER_ID, 8000, a.id)
    old_stop = stop_button()
    await tap(fake_bot, "sw:" + b.id, 8000)
    current = notifications.get_card_state(USER_ID, b)
    assert session_manager.get_active_session(USER_ID) is b and current.msg_id == 8000
    current.turn_phase = TurnPhase.RUNNING
    current.pane_busy = True
    current.completion_marker_pending = True
    stale = await tap(fake_bot, old_stop, 8000)
    assert not fake_tmux.sent and stale.answers
    assert current.completion_marker_pending and not current.user_stopped
    legacy = await tap(fake_bot, CB_FT_STOP, 8000)
    assert legacy.answers and not fake_tmux.sent
    assert any(
        button.callback_data == stop_button()
        for row in fake_bot.edits[-1]["reply_markup"].inline_keyboard
        for button in row
    )
    await tap(fake_bot, stop_button(), 8000)
    assert [(wid, key) for wid, key, *_ in fake_tmux.sent] == [("@200", "Escape")]
    assert current.user_stopped
    assert not current.completion_marker_pending


async def test_old_scheduled_edit_cannot_overwrite_rebound_message(fake_tmux, fake_bot):
    a = session(fake_tmux, "aaaaaaaa", "@100", True)
    b = session(fake_tmux, "bbbbbbbb", "@200")
    state = notifications.get_card_state(USER_ID, a)
    state.msg_id = 8000
    card_registry._register_msg(USER_ID, 8000, a.id)
    async with card_registry._carrier_edit_lock(USER_ID):
        delayed = asyncio.create_task(
            card_transport._deferred_edit(fake_bot, USER_ID, a, state, 0, force=True)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        session_manager.select_session(USER_ID, b.id)
        card_registry._register_msg(USER_ID, 8000, b.id)
    await asyncio.wait_for(delayed, 1)
    assert not fake_bot.edits and not state.last_rendered


async def test_voice_then_text_stay_in_order_while_switching_away_and_back(
    fake_tmux, fake_bot, monkeypatch, no_card_lag
):
    from ccbot.bot import inbound, messages
    from ccbot.handlers.card_surface import shutdown_card_surface_tasks
    from ccbot.inbound_queue import pending_inbound_count, shutdown_inbound_queues

    a = session(fake_tmux, "aaaaaaaa", "@100", True)
    b = session(fake_tmux, "bbbbbbbb", "@200")
    user = FakeUser(USER_ID)
    context = SimpleNamespace(bot=fake_bot, user_data={})
    started, release = asyncio.Event(), asyncio.Event()

    async def transcribe(*args, **kwargs):
        started.set()
        await release.wait()
        return "voiceone"

    def message(mid, text):
        msg = FakeReplyMessage(message_id=mid, chat_id=USER_ID, bot=fake_bot, text=text)
        return FakeUpdate(user=user, message=msg)

    async def until(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)

    monkeypatch.setattr(messages, "resolve_voice_backend", lambda uid: "whisper")
    monkeypatch.setattr(messages, "transcribe_voice", transcribe)
    voice = message(901, "")
    audio = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=b"ogg"))
    voice.message.voice = SimpleNamespace(get_file=AsyncMock(return_value=audio))
    try:
        assert await inbound.voice_intake_handler(voice, context)
        await asyncio.wait_for(started.wait(), 2)
        await until(lambda: fake_bot.sent_messages)
        assert fake_bot.sent_messages[-1].message_id > 901
        receipt = fake_bot.sent_messages[-1].text.replace("\\", "")
        assert any(
            t(USER_ID, f"voice.{stage}") in receipt
            for stage in ("downloading", "transcribing")
        ), receipt
        assert await inbound.text_intake_handler(message(902, "texttwo"), context)
        await tap(fake_bot, "sw:" + b.id, fake_bot.sent_messages[-1].message_id)
        assert await inbound.text_intake_handler(message(903, "other"), context)
        await until(lambda: not pending_inbound_count(USER_ID, b.window_id))
        assert [(w, key) for w, key, *_ in fake_tmux.sent] == [("@200", "other")]
        release.set()
        await until(lambda: not pending_inbound_count(USER_ID, a.window_id))
        assert [key for w, key, *_ in fake_tmux.sent if w == "@100"] == [
            "voiceone",
            "texttwo",
        ]
        assert session_manager.get_active_session(USER_ID) is b
        await tap(fake_bot, "sw:" + a.id, fake_bot.sent_messages[-1].message_id)
        assert session_manager.get_active_session(USER_ID) is a
    finally:
        release.set()
        await shutdown_inbound_queues()
        await shutdown_card_surface_tasks()


async def test_restart_unknown_delivery_health_and_manual_ack(
    fake_tmux, fake_bot, tmp_path, monkeypatch
):
    active = session(fake_tmux, "aaaaaaaa", "@100", True)
    path = tmp_path / "deliveries.json"
    q = final_delivery.FinalDeliveryQueue(path)
    for sid in ("gone1", "gone2", "gone3", active.id, active.id):
        q.enqueue(USER_ID, sid, {"text": sid})
    other = session(fake_tmux, "bbbbbbbb", "@200")
    item = q.enqueue(USER_ID, other.id, {"text": "uncertain"})
    await q.attempt(item, AsyncMock(side_effect=TimedOut()))
    q.defer_to_history(USER_ID, other.id)
    restarted = final_delivery.FinalDeliveryQueue(path)
    monkeypatch.setattr(final_delivery, "final_delivery_queue", restarted)
    sender = AsyncMock(return_value=True)
    restarted.start(
        sender,
        ready=lambda row: row.session_id == other.id,
        session_exists=lambda sid: session_manager.get_session(sid) is not None,
    )
    update = SimpleNamespace(
        effective_user=FakeUser(USER_ID),
        effective_chat=SimpleNamespace(id=USER_ID),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    context = SimpleNamespace(bot=fake_bot)
    try:
        await delivery.delivery_command(update, context)
        reply = update.message.reply_text.call_args
        assert "Нужно решение" in reply.args[0]
        keyboard = reply.kwargs["reply_markup"].inline_keyboard
        assert any("Ожидают доставки · 2" in b.text for row in keyboard for b in row)
        await info.health_command(update, context)
        report = update.message.reply_text.call_args.args[0]
        assert "Ответов в очереди: 2" in report and "Нужно решение: 1" in report
        update.callback_query = FakeCallbackQuery(
            data=keyboard[0][0].callback_data,
            user=update.effective_user,
            message_id=8001,
            chat_id=USER_ID,
            bot=fake_bot,
        )
        await delivery.delivery_callback(update, context)
        await info.health_command(update, context)
        assert "Нужно решение: 0" in update.message.reply_text.call_args.args[0]
        assert not final_delivery.FinalDeliveryQueue(path).pending(
            USER_ID, other.id, include_history=True
        )
        sender.assert_not_awaited()
    finally:
        await restarted.shutdown()


async def test_restart_retries_only_unsent_answer_then_stops_after_receipt(
    fake_tmux, fake_bot, tmp_path, monkeypatch
):
    from ccbot.handlers import card_final_delivery, card_updates

    active = session(fake_tmux, "aaaaaaaa", "@100", True)
    path = tmp_path / "restart.json"
    q = final_delivery.FinalDeliveryQueue(path)
    monkeypatch.setattr(final_delivery, "final_delivery_queue", q)
    sent = []

    async def offline(endpoint, data):
        import httpx
        from telegram.error import NetworkError

        raise NetworkError("offline") from httpx.ConnectError("offline")

    async def online(endpoint, data):
        sent.append(data["rich_message"]["markdown"])
        return {
            "message_id": 1008,
            "date": 1,
            "chat": {"id": USER_ID, "type": "private"},
        }

    from ccbot.config import config

    monkeypatch.setattr(config, "rich_messages", True)
    fake_bot._post = offline
    await card_updates.finalize_task(fake_bot, USER_ID, active, "recoverme")
    assert q.pending(USER_ID)[0].status == "pending"
    card_registry._cards.clear()
    fake_bot._post = online
    for _ in range(2):
        restarted = final_delivery.FinalDeliveryQueue(path)
        monkeypatch.setattr(final_delivery, "final_delivery_queue", restarted)
        card_final_delivery.start_final_deliveries(fake_bot)
        try:
            await asyncio.wait_for(asyncio.gather(*restarted.tasks.values()), 4)
            assert not restarted.pending(USER_ID)
            assert len(sent) == 1 and "recoverme" in sent[0]
        finally:
            await restarted.shutdown()


async def test_late_final_does_not_replace_next_request(
    fake_tmux, fake_bot, tmp_path, monkeypatch
):
    from ccbot.handlers import card_updates

    active = session(fake_tmux, "aaaaaaaa", "@100", True)
    q = final_delivery.FinalDeliveryQueue(tmp_path / "late.json")
    monkeypatch.setattr(final_delivery, "final_delivery_queue", q)
    state = notifications.get_card_state(USER_ID, active)
    state.msg_id = 8000
    state.active_turn_sequence = 1
    state.next_request_sequence = 2
    state.pending_request_sequences = [(902, 2)]
    state.turn_phase = TurnPhase.RUNNING
    await card_updates.finalize_task(fake_bot, USER_ID, active, "firstresult")
    assert state.msg_id == 8000 and state.turn_phase is TurnPhase.RUNNING
    assert not fake_bot.edits and not fake_bot.sent_messages
    assert len(q.pending(USER_ID)) == 1
    assert state.events[-1].text == "firstresult"


async def test_restart_after_send_before_receipt_requires_decision(
    fake_tmux, fake_bot, tmp_path, monkeypatch
):
    from ccbot.handlers import card_final_delivery

    active = session(fake_tmux, "aaaaaaaa", "@100", True)
    path = tmp_path / "in-flight.json"
    q = final_delivery.FinalDeliveryQueue(path)
    item = q.enqueue(USER_ID, active.id, {"text": "uncertain"})
    submitted = asyncio.Event()

    async def delayed_ack(entry):
        await fake_bot.send_message(chat_id=USER_ID, text=entry.payload["text"])
        submitted.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(q.attempt(item, delayed_ack))
    try:
        await asyncio.wait_for(submitted.wait(), 1)
        crash = tmp_path / "crash.json"
        crash.write_bytes(path.read_bytes())
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    restarted = final_delivery.FinalDeliveryQueue(crash)
    monkeypatch.setattr(final_delivery, "final_delivery_queue", restarted)
    card_final_delivery.start_final_deliveries(fake_bot)
    try:
        await asyncio.wait_for(asyncio.gather(*restarted.tasks.values()), 1)
        assert [m.text for m in fake_bot.sent_messages] == ["uncertain"]
        assert restarted.review_groups(USER_ID)["check"][0].id == item.id
    finally:
        await restarted.shutdown()
