"""Cross-screen routing with real Telegram handlers and isolated transports."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram import Update

from ccbot import startup_queue
from ccbot.bot import inbound
from ccbot.bot.callbacks import archive, callback_handler, confirm
from ccbot.handlers import callback_data as cb, notifications
from ccbot.handlers.card_surface import shutdown_card_surface_tasks
from ccbot.inbound_queue import pending_inbound_count, shutdown_inbound_queues
from ccbot.session import session_manager as sm
from harness import (
    USER_ID,
    FakeCallbackQuery,
    FakeReplyMessage,
    FakeUpdate,
    FakeUser,
    seed_session,
)


@pytest.fixture
async def chat(fake_tmux, fake_bot, monkeypatch):
    startup_queue.reset_startup_queues_for_test()
    user = FakeUser(USER_ID)
    ctx = NS(bot=fake_bot, user_data={})
    sm.update_user_setting(USER_ID, "language", "ru")

    def seed(sid, wid, active=False):
        fake_tmux.add_window(wid, name=sid, cwd="/tmp")
        return seed_session(
            sm,
            sid=sid,
            name=sid,
            window_id=wid,
            workdir="/tmp",
            active_for=USER_ID if active else None,
        )

    a = seed("current", "@100", True)
    b = seed("archived", "@200")
    b.state, b.archived_at, b.window_id = "archived", 11.0, ""
    notifications._register_msg(USER_ID, 700, b.id)

    def message(text, mid=901, quote=False):
        msg = FakeReplyMessage(
            message_id=mid,
            chat_id=USER_ID,
            bot=fake_bot,
            text=text,
            reply_to_message=NS(message_id=700) if quote else None,
        )
        msg.voice = msg.photo = msg.document = None
        return FakeUpdate(user=user, message=msg)

    async def tap(data, mid=1001):
        query = FakeCallbackQuery(
            data=data, user=user, message_id=mid, chat_id=USER_ID, bot=fake_bot
        )
        await callback_handler(FakeUpdate(user=user, callback_query=query), ctx)
        return query

    monkeypatch.setattr(confirm, "open_more_in_place", AsyncMock())
    yield NS(
        a=a, b=b, bot=fake_bot, tmux=fake_tmux, ctx=ctx, msg=message, tap=tap, seed=seed
    )
    await shutdown_inbound_queues()
    await shutdown_card_surface_tasks()
    startup_queue.reset_startup_queues_for_test()


@pytest.mark.parametrize("choice", ["current", "restore", "cancel"])
async def test_archive_quote_needs_one_explicit_destination(chat, choice, monkeypatch):
    async def restore(bot, uid, sess, *, activate=True):
        sess.state, sess.window_id = "active", "@200"
        if activate:
            sm.select_session(uid, sess.id)
        return True, "ok"

    monkeypatch.setattr(archive, "restore_session", restore)
    monkeypatch.setattr(sm, "wait_for_window_ready", AsyncMock(return_value=True))
    await inbound.text_intake_handler(chat.msg("original", quote=True), chat.ctx)
    assert not pending_inbound_count(USER_ID, "@100") and not chat.tmux.sent
    prompt = chat.bot.sent_messages[-1]
    buttons = [b for row in prompt.reply_markup.inline_keyboard for b in row]
    assert len(buttons) == 3 and chat.b.name in prompt.text
    button = buttons[{"restore": 0, "current": 1, "cancel": 2}[choice]]
    chat.seed("third", "@300", True)
    await chat.tap(button.callback_data, prompt.message_id)
    await chat.tap(button.callback_data, prompt.message_id)
    async with asyncio.timeout(3):
        while (
            archive._restore_tasks
            or startup_queue.has_startup_queue(USER_ID)
            or any(pending_inbound_count(USER_ID, w) for w in ("@100", "@200", "@300"))
        ):
            await asyncio.sleep(0.01)
    expected = {
        "restore": [("@200", "original")],
        "current": [("@100", "original")],
        "cancel": [],
    }
    assert [(w, key) for w, key, *_ in chat.tmux.sent] == expected[choice]
    assert sm.get_active_session(USER_ID).id == "third"


async def test_unanswered_quote_survives_restart(chat, monkeypatch, tmp_path):
    from ccbot.bot import quoted_reply

    monkeypatch.setenv("CCBOT_DIR", str(tmp_path))
    original = Update.de_json(
        {
            "update_id": 55,
            "message": {
                "date": 1,
                "message_id": 918,
                "chat": {"id": USER_ID, "type": "private"},
                "from": {"id": USER_ID, "first_name": "Test", "is_bot": False},
                "text": "keep this",
            },
        },
        chat.bot,
    )
    reply = AsyncMock()
    monkeypatch.setattr(quoted_reply, "safe_reply", reply)
    await quoted_reply.offer(original, USER_ID, chat.b.id)
    action = reply.await_args.kwargs["reply_markup"].inline_keyboard[1][0].callback_data
    queued = []
    monkeypatch.setattr(
        inbound,
        "enqueue_transferred",
        lambda update, ctx, wid: queued.append((update.message.text, wid)) or True,
    )
    quoted_reply._pending.clear()
    await chat.tap(action)
    quoted_reply._pending.clear()
    await chat.tap(action)
    assert queued == [("keep this", "@100")]


async def test_quote_restore_does_not_capture_next_text_or_lose_to_new(
    chat, monkeypatch
):
    started, release = asyncio.Event(), asyncio.Event()

    async def restore(bot, uid, sess, *, activate=True):
        started.set()
        await release.wait()
        sess.state, sess.window_id = "active", "@200"
        if activate:
            sm.select_session(uid, sess.id)
        return True, "ok"

    monkeypatch.setattr(archive, "restore_session", restore)
    monkeypatch.setattr(sm, "wait_for_window_ready", AsyncMock(return_value=True))
    await chat.tap(cb.CB_ARC_DELETE + chat.b.id)
    old = chat.bot.edits[-1]["reply_markup"].inline_keyboard[0][0].callback_data
    await inbound.text_intake_handler(chat.msg("original", quote=True), chat.ctx)
    prompt = chat.bot.sent_messages[-1]
    await chat.tap(
        prompt.reply_markup.inline_keyboard[0][0].callback_data, prompt.message_id
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        await chat.tap(old)
        assert sm.get_session(chat.b.id) is chat.b
        other = chat.seed("third", "@300", True)
        await startup_queue.capture_startup_message(chat.msg("next", 905), chat.ctx)
        new_flow = startup_queue.begin_startup_queue(USER_ID)
    finally:
        release.set()
        await asyncio.gather(*archive._restore_tasks.values())
    assert sm.get_active_session(USER_ID) is other
    assert startup_queue.current_startup_flow(USER_ID) is new_flow
    assert [(w, key) for w, key, *_ in chat.tmux.sent] == [("@200", "original")]


async def test_delete_is_bound_to_archive_episode(chat):
    async def ask():
        await chat.tap(cb.CB_ARC_DELETE + chat.b.id)
        return chat.bot.edits[-1]["reply_markup"].inline_keyboard[0][0].callback_data

    old = await ask()
    chat.b.state = "active"
    await chat.tap(old)
    assert sm.get_session(chat.b.id) is chat.b
    chat.b.state, chat.b.archived_at = "archived", 12.0
    await chat.tap(old)
    await chat.tap(cb.CB_CONF_DEL_YES + chat.b.id)
    assert sm.get_session(chat.b.id) is chat.b
    await chat.tap(await ask())
    assert sm.get_session(chat.b.id) is None


async def test_old_stop_does_not_leave_instruction_editor(chat):
    await chat.tap(cb.CB_ST_PREPROCESS_INSTRUCTION + "edit")
    await chat.tap(cb.CB_FT_STOP + ":old")
    await inbound.text_intake_handler(chat.msg("instruction"), chat.ctx)
    assert sm.get_user_settings(USER_ID)["preprocessing_instruction"] == "instruction"
    assert not chat.tmux.sent


@pytest.mark.parametrize("multiple", [False, True])
async def test_new_replaces_default_folder_picker(chat, monkeypatch, multiple):
    from ccbot.bot.callbacks import dir_browser as db
    from ccbot.bot.commands.lifecycle import new_command

    enabled = ["codex", "opencode"] if multiple else ["opencode"]
    monkeypatch.setattr(sm, "get_effective_backends", lambda *a, **k: enabled)
    monkeypatch.setattr(
        db,
        "_load_directory_browser",
        AsyncMock(return_value=("folder", None, [], "/newproject")),
    )
    monkeypatch.setattr(db, "create_and_activate_session", AsyncMock())
    monkeypatch.setattr("ccbot.default_session.ensure_default_session", AsyncMock())
    sm.update_user_setting(USER_ID, "default_session_directory", "/reserve")
    await chat.tap(cb.CB_ST_DEFAULT_DIR + "pick", 811)
    await new_command(chat.msg("/new"), chat.ctx)
    current = chat.bot.sent_messages[-1].message_id
    if multiple:
        await chat.tap(cb.CB_NEW_BACKEND + "opencode", current)
    await chat.tap(cb.CB_DIR_CONFIRM, 811)
    assert sm.get_user_settings(USER_ID)["default_session_directory"] == "/reserve"
    db.create_and_activate_session.assert_not_awaited()
    await chat.tap(cb.CB_DIR_CONFIRM, current)
    assert db.create_and_activate_session.await_args.args[-1] == "/newproject"


async def test_default_picker_cancel_cannot_be_revived_by_old_confirm(
    chat, monkeypatch
):
    from ccbot.bot.callbacks import dir_browser as db

    monkeypatch.setattr(
        db,
        "_load_directory_browser",
        AsyncMock(return_value=("folder", None, [], "/reserve")),
    )
    monkeypatch.setattr(db, "create_and_activate_session", AsyncMock())
    await chat.tap(cb.CB_ST_DEFAULT_DIR + "pick", 811)
    await chat.tap(cb.CB_DIR_CANCEL, 811)
    await chat.tap(cb.CB_DIR_CONFIRM, 811)
    await chat.tap(cb.CB_DIR_CONFIRM, 811)
    db.create_and_activate_session.assert_not_awaited()


@pytest.mark.parametrize("inline", [True, False])
async def test_leave_instruction_via_menu_routes_next_message(
    chat, monkeypatch, inline
):
    from ccbot.bot.commands.lifecycle import menu_command

    monkeypatch.setattr(
        "ccbot.bot.callbacks.more_menu.begin_menu_refresh", lambda *args: None
    )
    monkeypatch.setattr(
        "ccbot.bot.callbacks.more_menu.render_menu_text", lambda *args, **kw: "menu"
    )
    sm.update_user_setting(USER_ID, "preprocessing_instruction", "keep")
    await chat.tap(cb.CB_ST_PREPROCESS_INSTRUCTION + "edit")
    if inline:
        await chat.tap(cb.CB_FT_MORE)
    else:
        await menu_command(chat.msg("/menu"), chat.ctx)
    await inbound.text_intake_handler(chat.msg("agenttext", 902), chat.ctx)
    async with asyncio.timeout(2):
        while pending_inbound_count(USER_ID, "@100"):
            await asyncio.sleep(0.01)
    assert sm.get_user_settings(USER_ID)["preprocessing_instruction"] == "keep"
    assert [(w, key) for w, key, *_ in chat.tmux.sent] == [("@100", "agenttext")]


async def test_auth_failure_releases_intake_and_reports_waiting_message(
    chat, monkeypatch
):
    from ccbot.bot.commands.lifecycle import new_command

    async def denied(*a, **kw):
        assert kw.get("backend") == "codex"
        startup_queue.enqueue_startup_message(chat.msg("notdelivered", 904), chat.ctx)
        return False

    monkeypatch.setattr(sm, "get_effective_backends", lambda *a: ["codex"])
    monkeypatch.setattr("ccbot.bot.commands.auth.ensure_codex_authenticated", denied)
    await new_command(chat.msg("/new example /tmp"), chat.ctx)
    assert not startup_queue.has_startup_queue(USER_ID)
    assert any("notdelivered" in m.text for m in chat.bot.sent_messages)
    next_message = chat.msg("next", 905)
    await startup_queue.capture_startup_message(next_message, chat.ctx)
    await inbound.text_intake_handler(next_message, chat.ctx)
    async with asyncio.timeout(2):
        while pending_inbound_count(USER_ID, "@100"):
            await asyncio.sleep(0.01)
    assert [(w, key) for w, key, *_ in chat.tmux.sent] == [("@100", "next")]


@pytest.mark.parametrize(
    "command", ["/delivery", "/requests", "/requests@my_bot retry 12"]
)
async def test_recovery_commands_escape_startup(chat, command):
    startup_queue.begin_startup_queue(USER_ID)
    await startup_queue.capture_startup_message(chat.msg(command), chat.ctx)
    assert startup_queue.pending_startup_count(USER_ID) == 0
