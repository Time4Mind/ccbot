"""Answer-mode navigation repaints user requests and the latest card page."""

from __future__ import annotations

import pytest

from ccbot.bot.callbacks import callback_handler
from ccbot.handlers import menu, notifications
from ccbot.handlers.callback_data import CB_PG_JUMP, CB_PG_NEXT
from ccbot.handlers.card_model import Event
from ccbot.session import session_manager

from harness import USER_ID, FakeCallbackQuery, FakeUpdate, FakeUser, seed_session


@pytest.mark.parametrize("column", [0, 1, 2])
async def test_old_arrow_cannot_change_reused_card_or_acknowledge_result(
    fake_tmux, fake_bot, column
):
    user = FakeUser(USER_ID)
    for sid, wid in (("aaaaaaaa", "@100"), ("bbbbbbbb", "@200")):
        fake_tmux.add_window(wid, name=sid, cwd="/tmp")
        session = seed_session(
            session_manager,
            sid=sid,
            name=sid,
            window_id=wid,
            workdir="/tmp",
            active_for=USER_ID,
        )
        state = notifications.get_card_state(USER_ID, session)
        state.msg_id = 8000
        notifications._register_msg(USER_ID, 8000, sid)
        state.events = [
            Event("final_text", str(i), i, is_page_break=True) for i in (1, 2, 3)
        ]
        state.current_page_idx = 1
        state.completion_marker_pending = True
        if wid == "@100":
            keyboard = menu.build_footer_keyboard(USER_ID)
            old = keyboard.inline_keyboard[0][column].callback_data
    query = FakeCallbackQuery(
        data=old, user=user, message_id=8000, chat_id=USER_ID, bot=fake_bot
    )
    await callback_handler(
        FakeUpdate(user=user, callback_query=query),
        type("Context", (), {"bot": fake_bot, "user_data": {}})(),
    )
    assert state.current_page_idx == 1 and state.completion_marker_pending
    assert query.answers and not fake_bot.edits


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback", "has_tool", "visible_text"),
    [
        (CB_PG_JUMP, True, "TailTool"),
        (CB_PG_NEXT, False, "LatestRequest"),
    ],
)
async def test_answer_mode_navigation_paints_latest_request_page(
    fake_tmux, fake_bot, callback: str, has_tool: bool, visible_text: str
):
    fake_tmux.add_window("@100", name="active", cwd="/tmp/active", pane="idle\n")
    sess = seed_session(
        session_manager,
        sid="abcd1234",
        name="active",
        window_id="@100",
        workdir="/tmp/active",
        claude_session_id="11111111-1111-1111-1111-111111111111",
        active_for=USER_ID,
    )
    session_manager.update_user_setting(USER_ID, "answer_pagination_only", True)
    state = notifications.get_card_state(USER_ID, sess)
    state.events = [
        Event(type="user_msg", text="FirstRequest", started_at=1, is_page_break=True),
        Event(type="final_text", text="AnswerPage", started_at=2),
        Event(type="user_msg", text="LatestRequest", started_at=3, is_page_break=True),
    ]
    if has_tool:
        state.events.append(
            Event(type="tool_use", text="TailTool", started_at=4, tool_name="Read")
        )
    state.msg_id = 8000
    state.current_page_idx = 1
    state.last_rendered = notifications._render_card(sess, state, user_id=USER_ID)
    notifications._register_msg(USER_ID, 8000, sess.id)

    user = FakeUser(USER_ID)
    query = FakeCallbackQuery(
        data=f"{callback}:{sess.id}",
        user=user,
        message_id=8000,
        chat_id=USER_ID,
        bot=fake_bot,
    )
    await callback_handler(
        FakeUpdate(user=user, callback_query=query),
        type("Context", (), {"bot": fake_bot, "user_data": {}})(),
    )

    assert query.answers
    assert fake_bot.edits
    edit = fake_bot.edits[-1]
    assert edit["message_id"] == 8000
    assert visible_text in edit["text"]
    assert "AnswerPage" not in edit["text"]
    assert edit["reply_markup"].inline_keyboard[0][1].text == "3/3"
