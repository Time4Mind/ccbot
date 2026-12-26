"""E2E regression (touches bug A6): switcher tap → active flip + history render.

Tapping a session button (callback data ``sw:<sid>``) must:
  * flip ``active_sessions`` to the tapped session, and
  * repaint the carrier as that session's live card seeded from JSONL.

The A6 angle: the seeded card's footer page counter must reflect the real
multi-turn transcript (``card_page_info`` total > 1), NOT collapse to ``1/1``.
We seed a 3-turn JSONL for the target session and assert both the flip and the
multi-page count after the tap goes through the real ``callback_handler`` →
``switcher.handle`` → ``paint_card_on_carrier`` chain.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from ccbot.bot.callbacks import callback_handler
from ccbot.bot.callbacks import switcher as switcher_callback
from ccbot.handlers import notifications
from ccbot.handlers.notifications import card_page_info
from ccbot.node_models import Node
from ccbot.session import session_manager
from ccbot.startup_queue import (
    begin_startup_queue,
    has_startup_queue,
    reset_startup_queues_for_test,
)

from harness import (
    USER_ID,
    FakeCallbackQuery,
    FakeUpdate,
    FakeUser,
    append_jsonl,
    assistant_turn,
    make_jsonl_path,
    seed_session,
    user_turn,
    write_session_map,
)

WORKDIR_A = "/tmp/sessA"
WORKDIR_B = "/tmp/sessB"
SID_A = "55555555-5555-5555-5555-555555555555"
SID_B = "66666666-6666-6666-6666-666666666666"


def _ctx(fake_bot):
    class _Ctx:
        bot = fake_bot
        user_data: dict = {}

    return _Ctx()


@pytest.fixture(autouse=True)
def _clean_startup_queue() -> None:
    reset_startup_queues_for_test()
    yield
    reset_startup_queues_for_test()


@pytest.mark.asyncio
async def test_switcher_tap_flips_active_and_renders_multipage(
    fake_tmux, fake_bot, projects_path, no_card_lag
):
    from ccbot.config import config
    from ccbot.handlers import bg_status

    # Session A active on @100; session B background on @200.
    fake_tmux.add_window("@100", name="sessA", cwd=WORKDIR_A, pane="idle\n")
    fake_tmux.add_window("@200", name="sessB", cwd=WORKDIR_B, pane="idle\n")
    seed_session(
        session_manager,
        sid="aaaaaaaa",
        name="sessA",
        window_id="@100",
        workdir=WORKDIR_A,
        claude_session_id=SID_A,
        active_for=USER_ID,
    )
    seed_session(
        session_manager,
        sid="bbbbbbbb",
        name="sessB",
        window_id="@200",
        workdir=WORKDIR_B,
        claude_session_id=SID_B,
    )
    # session_map so _seed_events_from_jsonl resolves B's transcript path.
    write_session_map(
        config.session_map_file,
        window_id="@200",
        claude_session_id=SID_B,
        cwd=WORKDIR_B,
    )

    # Seed B's JSONL with THREE completed turns → three turn-based pages.
    jsonl_b = make_jsonl_path(projects_path, WORKDIR_B, SID_B)
    append_jsonl(jsonl_b, user_turn("q1", cwd=WORKDIR_B))
    append_jsonl(jsonl_b, assistant_turn("answer one"))
    append_jsonl(jsonl_b, user_turn("q2", cwd=WORKDIR_B))
    append_jsonl(jsonl_b, assistant_turn("answer two"))
    append_jsonl(jsonl_b, user_turn("q3", cwd=WORKDIR_B))
    append_jsonl(jsonl_b, assistant_turn("answer three"))
    bg_status.update_status(USER_ID, "bbbbbbbb", "finished")

    # The carrier is the message the switcher button lives on (msg 8000).
    user = FakeUser(USER_ID)
    query = FakeCallbackQuery(
        data="sw:bbbbbbbb",
        user=user,
        message_id=8000,
        chat_id=USER_ID,
        bot=fake_bot,
    )
    update = FakeUpdate(user=user, callback_query=query)

    await callback_handler(update, _ctx(fake_bot))

    # Active session flipped to B.
    active = session_manager.get_active_session(USER_ID)
    assert active is not None and active.id == "bbbbbbbb"
    assert bg_status.status_emoji(USER_ID, "bbbbbbbb") == "✅"

    # The carrier (msg 8000) was claimed + painted as B's live card.
    assert fake_bot.edit_message_text.call_count >= 1
    assert any(e["message_id"] == 8000 for e in fake_bot.edits)

    # A6: the seeded card's page counter must NOT collapse to 1/1 — the
    # 3-turn transcript yields >1 turn-based pages.
    state = notifications._cards[(USER_ID, "bbbbbbbb")]
    _idx, total = card_page_info(state, USER_ID)
    assert total > 1, f"page counter collapsed to {total}/1 after switcher tap"

    # The query was acknowledged.
    assert query.answers, "switcher tap did not answer the callback query"

    # Leaving after the first presentation does not acknowledge completion.
    await callback_handler(
        FakeUpdate(
            user=user,
            callback_query=FakeCallbackQuery(
                data="sw:aaaaaaaa",
                user=user,
                message_id=8000,
                chat_id=USER_ID,
                bot=fake_bot,
            ),
        ),
        _ctx(fake_bot),
    )
    assert bg_status.status_emoji(USER_ID, "bbbbbbbb") == "✅"

    # Entering the same completed session a second time acknowledges it.
    await callback_handler(
        FakeUpdate(
            user=user,
            callback_query=FakeCallbackQuery(
                data="sw:bbbbbbbb",
                user=user,
                message_id=8000,
                chat_id=USER_ID,
                bot=fake_bot,
            ),
        ),
        _ctx(fake_bot),
    )
    assert bg_status.status_emoji(USER_ID, "bbbbbbbb") == ""


@pytest.mark.asyncio
async def test_new_link_moves_card_without_switching_sessions(
    fake_tmux, fake_bot, projects_path, no_card_lag
):
    from ccbot.config import config

    session_id = "aaaaaaaa"
    fake_tmux.add_window("@100", name="sessA", cwd=WORKDIR_A, pane="idle\n")
    seed_session(
        session_manager,
        sid=session_id,
        name="sessA",
        window_id="@100",
        workdir=WORKDIR_A,
        claude_session_id=SID_A,
        active_for=USER_ID,
    )
    write_session_map(
        config.session_map_file,
        window_id="@100",
        claude_session_id=SID_A,
        cwd=WORKDIR_A,
    )
    transcript = make_jsonl_path(projects_path, WORKDIR_A, SID_A)
    append_jsonl(transcript, user_turn("show me the result", cwd=WORKDIR_A))
    append_jsonl(transcript, assistant_turn("the complete result"))

    user = FakeUser(USER_ID)

    async def tap(message_id):
        query = FakeCallbackQuery(
            data=f"sw:{session_id}",
            user=user,
            message_id=message_id,
            chat_id=USER_ID,
            bot=fake_bot,
        )
        await callback_handler(
            FakeUpdate(user=user, callback_query=query), _ctx(fake_bot)
        )
        assert query.answers

    await tap(28328)
    assert session_manager.get_card_msg(USER_ID) == 28328
    await tap(28329)

    assert session_manager.active_sessions[USER_ID] == session_id
    assert session_manager.get_card_msg(USER_ID) == 28329
    assert any(
        edit["message_id"] == 28329
        and "the complete result" in edit["text"]
        and len(edit["reply_markup"].inline_keyboard) > 1
        for edit in fake_bot.edits
    )
    assert any(
        call.kwargs["message_id"] == 28328 and call.kwargs["reply_markup"] is None
        for call in fake_bot.edit_message_reply_markup.await_args_list
    )

    await tap(28328)
    assert session_manager.get_card_msg(USER_ID) == 28329
    assert fake_bot.edits[-1]["message_id"] == 28329


@pytest.mark.asyncio
async def test_switcher_tap_on_dead_session_alerts(fake_tmux, fake_bot):
    # Tapping a session that has been archived must alert + not flip active.
    fake_tmux.add_window("@100", name="sessA", cwd=WORKDIR_A, pane="idle\n")
    seed_session(
        session_manager,
        sid="aaaaaaaa",
        name="sessA",
        window_id="@100",
        workdir=WORKDIR_A,
        claude_session_id=SID_A,
        active_for=USER_ID,
    )
    seed_session(
        session_manager,
        sid="bbbbbbbb",
        name="sessB",
        window_id="",
        workdir=WORKDIR_B,
        claude_session_id=SID_B,
        state="archived",
    )

    user = FakeUser(USER_ID)
    query = FakeCallbackQuery(
        data="sw:bbbbbbbb",
        user=user,
        message_id=8000,
        chat_id=USER_ID,
        bot=fake_bot,
    )
    update = FakeUpdate(user=user, callback_query=query)

    await callback_handler(update, _ctx(fake_bot))

    # Active stays A; alert shown.
    active = session_manager.get_active_session(USER_ID)
    assert active is not None and active.id == "aaaaaaaa"
    assert query.answers and query.answers[-1][1] is True  # show_alert=True


@pytest.mark.asyncio
async def test_switcher_tap_cancels_new_session_flow(
    fake_tmux, fake_bot, projects_path, no_card_lag
):
    fake_tmux.add_window("@100", name="sessA", cwd=WORKDIR_A, pane="idle\n")
    fake_tmux.add_window("@200", name="sessB", cwd=WORKDIR_B, pane="idle\n")
    seed_session(
        session_manager,
        sid="aaaaaaaa",
        name="sessA",
        window_id="@100",
        workdir=WORKDIR_A,
        claude_session_id=SID_A,
        active_for=USER_ID,
    )
    seed_session(
        session_manager,
        sid="bbbbbbbb",
        name="sessB",
        window_id="@200",
        workdir=WORKDIR_B,
        claude_session_id=SID_B,
    )
    begin_startup_queue(USER_ID)
    user = FakeUser(USER_ID)
    query = FakeCallbackQuery(
        data="sw:bbbbbbbb",
        user=user,
        message_id=8000,
        chat_id=USER_ID,
        bot=fake_bot,
    )

    await callback_handler(FakeUpdate(user=user, callback_query=query), _ctx(fake_bot))

    assert not has_startup_queue(USER_ID)
    assert session_manager.get_active_session(USER_ID).id == "bbbbbbbb"


@pytest.mark.asyncio
async def test_switcher_keeps_footer_when_live_card_paint_fails(
    fake_tmux, fake_bot, monkeypatch
):
    fake_tmux.add_window("@100", name="sessA", cwd=WORKDIR_A, pane="idle\n")
    fake_tmux.add_window("@200", name="sessB", cwd=WORKDIR_B, pane="idle\n")
    seed_session(
        session_manager,
        sid="aaaaaaaa",
        name="sessA",
        window_id="@100",
        workdir=WORKDIR_A,
        claude_session_id=SID_A,
        active_for=USER_ID,
    )
    seed_session(
        session_manager,
        sid="bbbbbbbb",
        name="sessB",
        window_id="@200",
        workdir=WORKDIR_B,
        claude_session_id=SID_B,
    )
    monkeypatch.setattr(
        switcher_callback,
        "paint_card_on_carrier",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        switcher_callback,
        "render_session_preview",
        AsyncMock(return_value="session preview"),
    )
    user = FakeUser(USER_ID)
    query = FakeCallbackQuery(
        data="sw:bbbbbbbb",
        user=user,
        message_id=8000,
        chat_id=USER_ID,
        bot=fake_bot,
    )

    await callback_handler(FakeUpdate(user=user, callback_query=query), _ctx(fake_bot))

    assert fake_bot.edits[-1]["message_id"] == 8000
    assert fake_bot.edits[-1]["reply_markup"] is not None


@pytest.mark.asyncio
async def test_notification_jump_selects_remote_node_before_card_paint(
    fake_tmux, fake_bot, monkeypatch
):
    session_manager.register_node(
        Node(id="worker-b", display_name="Worker B", state="ready")
    )
    local = seed_session(
        session_manager,
        sid="local-session",
        name="local",
        window_id="@100",
        workdir=WORKDIR_A,
        claude_session_id=SID_A,
        active_for=USER_ID,
    )
    remote = seed_session(
        session_manager,
        sid="remote-session",
        name="remote",
        window_id="worker-b::@200",
        workdir="/srv/project",
        claude_session_id=SID_B,
    )
    remote.node_id = "worker-b"
    session_manager.save_state()
    assert session_manager.get_active_session(USER_ID) is local

    painted: list[str] = []

    async def assert_route_before_paint(_bot, user_id, sess, _message_id, **_kwargs):
        assert session_manager.get_selected_node_id(user_id) == "worker-b"
        assert session_manager.get_active_session(user_id) is remote
        painted.append(sess.id)

    monkeypatch.setattr(
        switcher_callback, "paint_card_on_carrier", assert_route_before_paint
    )
    user = FakeUser(USER_ID)
    query = FakeCallbackQuery(
        data=f"sw:{remote.id}",
        user=user,
        message_id=8000,
        chat_id=USER_ID,
        bot=fake_bot,
    )

    await callback_handler(FakeUpdate(user=user, callback_query=query), _ctx(fake_bot))

    assert painted == [remote.id]
    assert session_manager.get_selected_node_id(USER_ID) == "worker-b"
    assert session_manager.get_active_session(USER_ID) is remote


@pytest.mark.asyncio
async def test_switch_preserves_accepted_card_after_local_write_error(
    fake_tmux, fake_bot, projects_path, no_card_lag, monkeypatch
):
    import errno

    from ccbot.config import config

    fake_tmux.add_window("@200", name="target", cwd=WORKDIR_B, pane="idle\n")
    target = seed_session(
        session_manager,
        sid="bbbbbbbb",
        name="target",
        window_id="@200",
        workdir=WORKDIR_B,
        claude_session_id=SID_B,
    )
    write_session_map(
        config.session_map_file,
        window_id="@200",
        claude_session_id=SID_B,
        cwd=WORKDIR_B,
    )
    transcript = make_jsonl_path(projects_path, WORKDIR_B, SID_B)
    for request, answer in [
        ("first request", "older answer"),
        ("second request", "latest answer"),
    ]:
        append_jsonl(transcript, user_turn(request, cwd=WORKDIR_B))
        append_jsonl(transcript, assistant_turn(answer))

    user = FakeUser(USER_ID)

    async def tap(data):
        query = FakeCallbackQuery(
            data=data, user=user, message_id=8000, chat_id=USER_ID, bot=fake_bot
        )
        await callback_handler(
            FakeUpdate(user=user, callback_query=query), _ctx(fake_bot)
        )
        return fake_bot.edits[-1]["text"]

    def full_disk(*args):
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as fault:
        fault.setattr(session_manager, "set_last_switcher_msg", full_disk)
        first = await tap(f"sw:{target.id}")
    assert "latest answer" in first
    assert "second request" in await tap(f"pg:prev:{target.id}")
    assert first == await tap(f"pg:next:{target.id}")
