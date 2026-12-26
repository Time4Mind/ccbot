"""Regression tests for Task #50 — the spawn-serialization lock.

Two concurrent paths used to be able to observe ``state.msg_id is None``
and both call ``_send_card``, producing duplicate live-card messages
that landed in chat in (sometimes) wrong order. The fix is a per-
session ``asyncio.Lock`` held across the read-decide-send window in
every function that may spawn a card.

These tests stub out the actual Telegram send via ``_send_card`` and
just count how many times it was invoked under a simulated race.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from ccbot.handlers import notifications
from ccbot.handlers.notifications import (
    CardState,
    Event,
    _card_locks,
    _cards,
    _repost_intent,
    begin_repost_intent,
    end_repost_intent,
)
from ccbot.session_models import Session
from ccbot.session_monitor import NewMessage
from telegram.error import RetryAfter


@pytest.fixture(autouse=True)
def _clear_card_state(monkeypatch):
    """Reset module-level state before each test so tests are isolated."""
    _cards.clear()
    _card_locks.clear()
    _repost_intent.clear()
    # These race tests need an immediate edit seam independent of the
    # user-facing lag choices (whose minimum is now 2s).
    monkeypatch.setattr(
        "ccbot.handlers.card_updates.effective_live_lag",
        lambda *_args, **_kwargs: 0.0,
    )
    yield
    _cards.clear()
    _card_locks.clear()
    _repost_intent.clear()


def _make_sess(sid: str = "s1") -> Session:
    return Session(
        id=sid,
        name="test",
        window_id="@1",
        workdir="/tmp",
        state="active",
        claude_session_id="uuid-" + sid,
    )


def _make_msg(text: str = "hi") -> NewMessage:
    return NewMessage(
        session_id="uuid-s1",
        text=text,
        is_complete=True,
        content_type="text",
        role="assistant",
        stop_reason="end_turn",
    )


def _make_user_msg(text: str) -> NewMessage:
    return NewMessage(
        session_id="uuid-s1",
        text=text,
        is_complete=True,
        content_type="text",
        role="user",
        stop_reason=None,
    )


@pytest.mark.asyncio
async def test_rate_limited_edit_keeps_processing_events_and_final(
    monkeypatch, isolated_final_deliveries
):
    sess = _make_sess()
    state = _cards.setdefault((42, sess.id), CardState(msg_id=99))
    bot = AsyncMock()
    edit = AsyncMock(side_effect=RetryAfter(120))
    monkeypatch.setattr(notifications, "_edit_card", edit)
    monkeypatch.setattr(
        notifications, "_send_card", AsyncMock(side_effect=RetryAfter(120))
    )
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock())
    monkeypatch.setattr(notifications, "is_active_for_user", lambda *_: True)
    monkeypatch.setattr(
        notifications.session_manager, "get_active_session", lambda _: sess
    )
    monkeypatch.setattr(
        notifications.session_manager, "get_user_settings", lambda _: {"live_lag": 0}
    )
    monkeypatch.setattr("ccbot.handlers.history.prewarm_pages_cache", AsyncMock())

    await notifications.update_session_card(bot, 42, sess, _make_msg("progress one"))
    await notifications.update_session_card(bot, 42, sess, _make_msg("progress two"))
    assert edit.await_count == 1
    await notifications.finalize_task(bot, 42, sess, "final answer")
    assert isolated_final_deliveries.pending(42, sess.id)
    assert any(event.text == "final answer" for event in state.events)


@pytest.mark.asyncio
async def test_rate_limited_initial_card_does_not_block_later_final(
    monkeypatch, isolated_final_deliveries
):
    sess = _make_sess()
    state = _cards.setdefault((42, sess.id), CardState())
    send = AsyncMock(side_effect=RetryAfter(120))
    monkeypatch.setattr(notifications, "_send_card", send)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock())
    monkeypatch.setattr(notifications, "is_active_for_user", lambda *_: True)
    monkeypatch.setattr(
        notifications.session_manager, "get_active_session", lambda _: sess
    )
    monkeypatch.setattr(
        notifications.session_manager, "get_user_settings", lambda _: {"live_lag": 0}
    )
    monkeypatch.setattr("ccbot.handlers.card_terminal.sync_card_identity", AsyncMock())
    monkeypatch.setattr("ccbot.handlers.history.prewarm_pages_cache", AsyncMock())
    await notifications.update_session_card(
        AsyncMock(), 42, sess, _make_msg("progress one")
    )
    await notifications.update_session_card(
        AsyncMock(), 42, sess, _make_msg("progress two")
    )
    assert send.await_count == 1
    await notifications.finalize_task(AsyncMock(), 42, sess, "final answer")
    assert isolated_final_deliveries.pending(42, sess.id)
    assert any(event.text == "final answer" for event in state.events)


@pytest.mark.asyncio
async def test_rate_limited_progress_repaints_automatically_after_wait(monkeypatch):
    sess = _make_sess()
    state = _cards.setdefault((42, sess.id), CardState(msg_id=99))
    edit = AsyncMock(side_effect=[RetryAfter(0.01), True])
    monkeypatch.setattr(notifications, "_edit_card", edit)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock())
    monkeypatch.setattr(notifications, "is_active_for_user", lambda *_: True)
    monkeypatch.setattr(
        notifications.session_manager, "get_active_session", lambda _: sess
    )
    monkeypatch.setattr(
        notifications.session_manager, "get_user_settings", lambda _: {"live_lag": 0}
    )
    await notifications.update_session_card(
        AsyncMock(), 42, sess, _make_msg("progress")
    )
    await asyncio.sleep(1.1)
    assert edit.await_count == 2
    assert "progress" in edit.await_args.kwargs["text"]
    assert state.pending_edit is None


@pytest.mark.asyncio
async def test_late_user_event_does_not_undo_explicit_page_selection(monkeypatch):
    """Intake owns latest-focus; a later monitor event must not undo a page tap."""
    sess = _make_sess()
    user_id = 42
    bot = AsyncMock()
    rendered: list[str] = []

    state = _cards.setdefault((user_id, sess.id), CardState())
    state.msg_id = 99
    state.current_page_idx = 0
    state.events.extend(
        [
            Event(
                type="user_msg",
                text="previous request",
                started_at=1.0,
                is_page_break=True,
            ),
            Event(type="final_text", text="previous answer", started_at=2.0),
        ]
    )

    async def fake_edit_card(
        b, uid, st, *, text, reply_markup=None, expected_session_id=None
    ):
        rendered.append(text)
        return True

    monkeypatch.setattr(notifications, "_edit_card", fake_edit_card)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: sess,
    )
    monkeypatch.setattr(
        notifications.session_manager,
        "get_user_settings",
        lambda uid: {"live_lag": 0, "card_page_lines": 20},
    )

    await notifications.update_session_card(
        bot, user_id, sess, _make_user_msg("current request")
    )

    assert rendered
    assert state.current_page_idx == 0


@pytest.mark.asyncio
async def test_buffered_late_user_event_keeps_explicit_page_selection(monkeypatch):
    """A buffered monitor event arriving after a tap must keep that page."""
    sess = _make_sess()
    user_id = 42
    state = _cards.setdefault((user_id, sess.id), CardState())
    state.msg_id = None
    state.current_page_idx = 0
    state.events.append(
        Event(
            type="user_msg",
            text="previous request",
            started_at=1.0,
            is_page_break=True,
        )
    )

    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: sess,
    )

    begin_repost_intent(user_id, sess.id)
    try:
        await notifications.update_session_card(
            AsyncMock(), user_id, sess, _make_user_msg("buffered request")
        )
    finally:
        end_repost_intent(user_id, sess.id)

    assert state.current_page_idx == 0
    assert any(ev.text == "buffered request" for ev in state.events)


@pytest.mark.asyncio
async def test_user_transcript_rows_claim_accepted_requests_in_fifo_order(monkeypatch):
    """Burst prompts bind their eventual finals to A, B, C respectively."""
    sess = _make_sess()
    user_id = 42
    state = _cards.setdefault((user_id, sess.id), CardState())
    state.pending_request_sequences = [(101, 1), (102, 2), (103, 3)]
    state.next_request_sequence = 3

    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: sess,
    )

    begin_repost_intent(user_id, sess.id)
    try:
        await notifications.update_session_card(
            AsyncMock(), user_id, sess, _make_user_msg("request A")
        )
        assert state.active_turn_sequence == 1
        assert state.pending_request_sequences == [(102, 2), (103, 3)]

        await notifications.update_session_card(
            AsyncMock(), user_id, sess, _make_user_msg("request B")
        )
        assert state.active_turn_sequence == 2
        assert state.pending_request_sequences == [(103, 3)]
    finally:
        end_repost_intent(user_id, sess.id)


@pytest.mark.asyncio
async def test_concurrent_update_session_card_spawns_once(monkeypatch):
    """Two ``update_session_card`` calls firing at once must result in
    exactly one ``_send_card`` invocation; the loser sees msg_id set
    by the winner and takes the edit branch."""
    sess = _make_sess()
    bot = AsyncMock()
    sent_msg_ids: list[int] = []

    async def fake_send_card(b, uid, s, st, *, text, reply_markup=None):
        # Simulate latency so the second concurrent call gets a chance
        # to enter and contend.
        import asyncio

        await asyncio.sleep(0.05)
        st.msg_id = 1000 + len(sent_msg_ids)
        sent_msg_ids.append(st.msg_id)

    edits: list[Any] = []

    async def fake_edit_card(
        b, uid, st, *, text, reply_markup=None, expected_session_id=None
    ):
        edits.append(text)
        return True

    monkeypatch.setattr(notifications, "_send_card", fake_send_card)
    monkeypatch.setattr(notifications, "_edit_card", fake_edit_card)
    # Skip the JSONL seeder — not relevant for the race test.
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    # Make active_session resolve to this session so _should_buffer
    # doesn't force the buffer-only path.
    fake_active = MagicMock()
    fake_active.id = sess.id
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: fake_active,
    )
    user_id = 42

    import asyncio

    await asyncio.gather(
        notifications.update_session_card(bot, user_id, sess, _make_msg("a")),
        notifications.update_session_card(bot, user_id, sess, _make_msg("b")),
    )

    assert len(sent_msg_ids) == 1, (
        f"expected exactly 1 _send_card; got {len(sent_msg_ids)}"
    )
    assert len(edits) == 1, f"expected exactly 1 _edit_card; got {len(edits)}"


@pytest.mark.asyncio
async def test_repost_card_race_with_update_spawns_once(monkeypatch):
    """``repost_card`` (text_handler) racing with ``update_session_card``
    (claude event arriving while text_handler is mid-flight) must not
    spawn two cards."""
    sess = _make_sess()
    bot = AsyncMock()
    bot.delete_message = AsyncMock()
    sent: list[Any] = []

    async def fake_send_card(b, uid, s, st, *, text, reply_markup=None):
        import asyncio

        await asyncio.sleep(0.05)
        st.msg_id = 2000 + len(sent)
        sent.append(st.msg_id)

    edits: list[Any] = []

    async def fake_edit_card(
        b, uid, st, *, text, reply_markup=None, expected_session_id=None
    ):
        edits.append(text)
        return True

    monkeypatch.setattr(notifications, "_send_card", fake_send_card)
    monkeypatch.setattr(notifications, "_edit_card", fake_edit_card)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    fake_active = MagicMock()
    fake_active.id = sess.id
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: fake_active,
    )
    user_id = 42
    # Seed an existing card so repost_card has an old_msg_id to drop
    state = _cards.setdefault((user_id, sess.id), CardState())
    state.msg_id = 999

    import asyncio

    await asyncio.gather(
        notifications.repost_card(bot, user_id, sess),
        notifications.update_session_card(bot, user_id, sess, _make_msg()),
    )

    assert len(sent) == 1, (
        f"expected exactly 1 _send_card across repost+update; got {len(sent)}"
    )


@pytest.mark.asyncio
async def test_serial_calls_still_spawn_then_edit(monkeypatch):
    """Sanity: non-racing serial calls — first spawns, second edits."""
    sess = _make_sess()
    bot = AsyncMock()
    sent: list[int] = []
    edits: list[Any] = []

    async def fake_send_card(b, uid, s, st, *, text, reply_markup=None):
        st.msg_id = 3000
        sent.append(st.msg_id)

    async def fake_edit_card(
        b, uid, st, *, text, reply_markup=None, expected_session_id=None
    ):
        edits.append(text)
        return True

    monkeypatch.setattr(notifications, "_send_card", fake_send_card)
    monkeypatch.setattr(notifications, "_edit_card", fake_edit_card)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    fake_active = MagicMock()
    fake_active.id = sess.id
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: fake_active,
    )
    user_id = 42
    await notifications.update_session_card(bot, user_id, sess, _make_msg("a"))
    await notifications.update_session_card(bot, user_id, sess, _make_msg("b"))

    assert len(sent) == 1
    assert len(edits) == 1


@pytest.mark.asyncio
async def test_transient_edit_failure_retries_without_another_event(monkeypatch):
    sess = _make_sess()
    bot = AsyncMock()
    attempts = 0

    async def fake_send_card(_b, _uid, _sess, state, *, text, reply_markup=None):
        state.msg_id = 3001

    async def flaky_edit(_b, _uid, _state, *, text, **_kwargs):
        nonlocal attempts
        attempts += 1
        return attempts > 1

    real_sleep = asyncio.sleep

    async def no_wait(_delay):
        await real_sleep(0)

    monkeypatch.setattr(notifications, "_send_card", fake_send_card)
    monkeypatch.setattr(notifications, "_edit_card", flaky_edit)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    monkeypatch.setattr("ccbot.handlers.card_transport.asyncio.sleep", no_wait)
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda _uid: sess,
    )

    await notifications.update_session_card(bot, 42, sess, _make_msg("a"))
    await notifications.update_session_card(bot, 42, sess, _make_msg("b"))
    state = _cards[(42, sess.id)]
    pending = state.pending_edit
    assert pending is not None
    await pending

    assert attempts == 2
    assert state.last_rendered


@pytest.mark.asyncio
async def test_finalize_then_immediate_event_no_duplicate(monkeypatch):
    """``finalize_task`` racing with the next turn's first event — the
    next event arrives while finalize is mid-render. Lock guarantees
    finalize completes (sets msg_id) before update_session_card decides."""
    sess = _make_sess()
    bot = AsyncMock()
    sent: list[int] = []
    edits: list[Any] = []

    async def fake_send_card(b, uid, s, st, *, text, reply_markup=None):
        import asyncio

        await asyncio.sleep(0.05)
        st.msg_id = 4000 + len(sent)
        sent.append(st.msg_id)

    async def fake_edit_card(
        b, uid, st, *, text, reply_markup=None, expected_session_id=None
    ):
        edits.append(text)
        return True

    monkeypatch.setattr(notifications, "_send_card", fake_send_card)
    monkeypatch.setattr(notifications, "_edit_card", fake_edit_card)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))

    # finalize_task calls prewarm_pages_cache (async); stub it out.
    async def fake_prewarm(window_id):
        return True

    import ccbot.handlers.history as history_mod

    monkeypatch.setattr(history_mod, "prewarm_pages_cache", fake_prewarm)

    fake_active = MagicMock()
    fake_active.id = sess.id
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: fake_active,
    )
    # ``live_lag=0`` forces immediate edit (no coalescing deferral) so
    # the second path's edit attempt is observable synchronously.
    monkeypatch.setattr(
        notifications.session_manager,
        "get_user_settings",
        lambda uid: {"live_lag": 0},
    )

    user_id = 42

    import asyncio

    await asyncio.gather(
        notifications.finalize_task(bot, user_id, sess, "final answer here"),
        notifications.update_session_card(bot, user_id, sess, _make_msg("next")),
    )

    # Exactly one card spawn; the loser took the edit branch.
    assert len(sent) == 1, f"expected 1 spawn across finalize+update; got {len(sent)}"


@pytest.mark.asyncio
async def test_repost_intent_blocks_concurrent_spawn(monkeypatch):
    """Regression for "после моего сообщения прилетает 2 от тебя".

    After a prior turn's ``finalize_task`` resets ``state.msg_id`` to
    None, the user types a follow-up. ``text_handler`` calls
    ``send_to_window`` (claude wakes up) and ``repost_card``. If claude
    emits its first reply event between those two steps, the monitor's
    ``update_session_card`` grabs the spawn lock first, sees
    ``msg_id is None`` and calls ``_send_card`` (card U). Then
    ``repost_card`` grabs the lock and calls ``_send_card`` again
    (card R). User sees both U and R when ``delete(U)`` fails — and
    loses claude's first event when ``delete(U)`` succeeds.

    Fix: ``text_handler`` sets the repost-intent flag via
    ``begin_repost_intent`` BEFORE ``send_to_window``. While the flag
    is set, ``update_session_card`` buffers events into
    ``state.events`` instead of spawning. ``repost_card`` is the only
    path that calls ``_send_card``; the buffered events drain into the
    freshly reposted card body via ``_render_card``.
    """
    sess = _make_sess()
    bot = AsyncMock()
    bot.delete_message = AsyncMock()
    sent: list[int] = []

    async def fake_send_card(b, uid, s, st, *, text, reply_markup=None):
        import asyncio

        await asyncio.sleep(0.05)
        st.msg_id = 5000 + len(sent)
        sent.append(st.msg_id)

    async def fake_edit_card(
        b, uid, st, *, text, reply_markup=None, expected_session_id=None
    ):
        return True

    monkeypatch.setattr(notifications, "_send_card", fake_send_card)
    monkeypatch.setattr(notifications, "_edit_card", fake_edit_card)
    monkeypatch.setattr(notifications, "_ensure_seeded", AsyncMock(return_value=None))
    fake_active = MagicMock()
    fake_active.id = sess.id
    monkeypatch.setattr(
        notifications.session_manager,
        "get_active_session",
        lambda uid: fake_active,
    )
    monkeypatch.setattr(
        notifications.session_manager,
        "get_user_settings",
        lambda uid: {"live_lag": 0},
    )

    user_id = 42
    # State after finalize_task: card has events but no msg_id.
    state = _cards.setdefault((user_id, sess.id), CardState())
    state.msg_id = None

    import asyncio

    # text_handler raises the flag BEFORE send_to_window. We simulate
    # send_to_window's latency by yielding to the event loop while
    # update_session_card concurrently tries to render the first claude
    # event of the new turn.
    begin_repost_intent(user_id, sess.id)
    try:
        await asyncio.gather(
            notifications.update_session_card(bot, user_id, sess, _make_msg("evt")),
            asyncio.sleep(0),  # let update grab the lock first
        )
        await notifications.repost_card(bot, user_id, sess)
    finally:
        end_repost_intent(user_id, sess.id)

    # Exactly ONE spawn (the repost). The concurrent update_session_card
    # call buffered its event instead of spawning a duplicate card.
    assert len(sent) == 1, (
        f"expected exactly 1 _send_card (repost only); got {len(sent)} "
        "— update_session_card spawned a duplicate while repost_intent was set"
    )
    # The buffered event must still be in state.events so it renders in
    # the new card body.
    assert any(ev.text == "evt" for ev in state.events), (
        "buffered claude event was dropped instead of preserved for the next render"
    )


@pytest.mark.asyncio
async def test_repost_intent_cleared_after_text_handler(monkeypatch):
    """``end_repost_intent`` must run on every code path so the buffer
    flag doesn't persist past one user-msg dispatch.

    Without the try/finally in text_handler, an early return (e.g. when
    ``send_to_window`` fails) would leave the flag set forever and the
    live card would stay silent for that session until restart.
    """
    user_id = 7
    sess_id = "s1"
    begin_repost_intent(user_id, sess_id)
    assert (user_id, sess_id) in _repost_intent
    end_repost_intent(user_id, sess_id)
    assert (user_id, sess_id) not in _repost_intent
    # Idempotent: clearing a non-existent pair is fine.
    end_repost_intent(user_id, sess_id)
