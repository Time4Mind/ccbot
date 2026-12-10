"""Tests for status_polling — Settings UI detection via the poller path.

Simulates the user workflow: /model is sent to Claude Code, the Settings
model picker renders in the terminal, and the status poller detects it
on its next 1s tick.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ccbot.handlers.status_polling import (
    _drive_typing_indicator,
    status_poll_loop,
    update_status_message,
)
from ccbot.handlers.card_types import CardState, Event, TurnPhase
from ccbot.handlers.card_pagination import _card_is_busy
from ccbot.tmux_manager import TmuxWindow


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["codex", "opencode"])
@pytest.mark.parametrize("old_status", ["finished", "seen_finished", "working"])
async def test_model_picker_preserves_session_lifecycle(
    monkeypatch, sample_pane_codex_model_picker, backend, old_status
) -> None:
    from ccbot.handlers import bg_status, notifications, status_polling
    from ccbot.session_models import Session

    sess = Session(id="picker-status", window_id="@1", name="test", backend=backend)
    monkeypatch.setattr(bg_status, "_bg", {})
    bg_status.update_status(42, sess.id, old_status)
    monkeypatch.setattr(
        status_polling.session_manager, "find_session_by_window", lambda _w: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager, "get_active_session", lambda _u: sess
    )
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)
    monkeypatch.setattr(status_polling, "_drive_typing_indicator", AsyncMock())
    monkeypatch.setattr(status_polling, "refresh_panel", AsyncMock())
    monkeypatch.setattr(notifications, "has_pending_kb", lambda *_: (False, False))
    surface = AsyncMock()
    monkeypatch.setattr(notifications, "enter_kb_mode", surface)
    window = SimpleNamespace(window_id="@1")
    picker = (
        sample_pane_codex_model_picker
        if backend == "codex"
        else (
            "Select model                          esc\n"
            "Search\nGPT-6 Luna OpenAI\nConnect provider ctrl+a\n"
            "/tmp/lab                                     1.19.5"
        )
    )

    await update_status_message(AsyncMock(), 42, "@1", window=window, pane_text=picker)
    surface.assert_awaited_once()
    await update_status_message(
        AsyncMock(), 42, "@1", window=window, pane_text="back to composer"
    )

    assert bg_status.get_status(42, sess.id) == old_status
    assert bg_status.get_pending_interactive_ui(42, sess.id) is None


@pytest.mark.asyncio
async def test_active_default_reserve_surfaces_model_picker_on_first_poll(
    monkeypatch, sample_pane_codex_model_picker
) -> None:
    from ccbot.handlers import notifications, status_polling
    from ccbot.session_models import Session

    sess = Session(
        id="reserve",
        name="default",
        window_id="@1",
        backend="codex",
        default_reserve_user_id=42,
    )
    monkeypatch.setattr(
        status_polling.session_manager, "find_session_by_window", lambda _w: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager, "get_active_session", lambda _u: sess
    )
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)
    surface = AsyncMock()
    monkeypatch.setattr(notifications, "enter_kb_mode", surface)
    await update_status_message(
        AsyncMock(),
        42,
        "@1",
        window=SimpleNamespace(window_id="@1"),
        pane_text=sample_pane_codex_model_picker,
    )
    assert surface.await_args is not None
    assert surface.await_args.args[-1] == "Settings"


@pytest.mark.asyncio
async def test_background_default_reserve_keeps_model_picker_hidden(
    monkeypatch, sample_pane_codex_model_picker
) -> None:
    from ccbot.handlers import notifications, status_polling
    from ccbot.session_models import Session

    sess = Session(
        id="reserve",
        name="default",
        window_id="@1",
        backend="codex",
        default_reserve_user_id=42,
    )
    monkeypatch.setattr(
        status_polling.session_manager, "find_session_by_window", lambda _w: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager,
        "get_active_session",
        lambda _u: SimpleNamespace(id="other"),
    )
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)
    surface = AsyncMock()
    monkeypatch.setattr(notifications, "enter_kb_mode", surface)
    await update_status_message(
        AsyncMock(),
        42,
        "@1",
        window=SimpleNamespace(window_id="@1"),
        pane_text=sample_pane_codex_model_picker,
    )
    surface.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", ["on", "off"])
async def test_codex_mcp_permission_obeys_autoapproval(monkeypatch, auto):
    from ccbot.handlers import status_polling, notifications
    from ccbot.session_models import Session

    pane = (
        "Field 1/1\n"
        'Allow the yabro_agent_tools MCP server to run tool "browser_status"?\n'
        "› 1. Allow                   Run the tool and continue\n"
        "  2. Allow for this session  Run the tool and remember this choice for this\n"
        "                             session\n"
        "  3. Always allow            Run the tool and remember this choice for\n"
        "                             future tool calls\n"
        "  4. Cancel                  Cancel this tool call\n"
        "enter to submit | esc to cancel\n"
    )
    sess = Session(id="mcp", name="browser control", window_id="@57", backend="codex")
    send = AsyncMock(return_value=True)
    manual = AsyncMock()
    monkeypatch.setattr(
        status_polling.session_manager, "find_session_by_window", lambda _w: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager, "get_active_session", lambda _u: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager,
        "get_user_settings",
        lambda _u: {"auto_approve": auto},
    )
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)
    monkeypatch.setattr(status_polling.tmux_manager, "send_keys", send)
    monkeypatch.setattr(notifications, "enter_kb_mode", manual)
    monkeypatch.setattr(status_polling, "_drive_typing_indicator", AsyncMock())
    with patch.dict(status_polling._auto_approve_attempts, {}, clear=True):
        await update_status_message(
            AsyncMock(),
            42,
            "@57",
            window=SimpleNamespace(window_id="@57"),
            pane_text=pane,
        )
    if auto == "on":
        send.assert_awaited_once_with("@57", "2", enter=True, literal=False)
        manual.assert_not_awaited()
    else:
        send.assert_not_awaited()
        assert manual.await_args.args[-1] == "CodexMcpApproval"


@pytest.mark.asyncio
@pytest.mark.parametrize("page", [0, None])
async def test_compaction_pane_is_visible_on_current_card_page_and_clears(
    monkeypatch, page
) -> None:
    from ccbot.handlers import notifications, status_polling
    from ccbot.handlers.card_layout import _render_card
    from ccbot.session_models import Session

    sess = Session(id="compact", name="harness audit", window_id="@1", backend="codex")
    events = [
        Event(type="user_msg", text="first", started_at=1.0, is_page_break=True),
        Event(type="final_text", text="first answer", started_at=2.0),
        Event(type="user_msg", text="second", started_at=3.0, is_page_break=True),
        Event(type="final_text", text="second answer", started_at=4.0),
    ]
    state = CardState(
        msg_id=9, events=events, current_page_idx=page, turn_phase=TurnPhase.IDLE
    )
    painted = []

    async def refresh(_bot, uid, **_kwargs):
        painted.append(_render_card(sess, state, user_id=uid))
        return True

    monkeypatch.setattr(
        status_polling.session_manager, "find_session_by_window", lambda _w: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager, "get_active_session", lambda _u: sess
    )
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)
    monkeypatch.setattr(status_polling, "_pane_status_is_changing", lambda *_a: False)
    monkeypatch.setattr(status_polling, "refresh_panel", refresh)
    monkeypatch.setattr(status_polling, "fire_typing", AsyncMock())
    with patch.dict(notifications._cards, {(42, sess.id): state}, clear=True):

        async def poll(pane):
            await update_status_message(
                AsyncMock(),
                42,
                "@1",
                window=SimpleNamespace(window_id="@1"),
                pane_text=pane,
            )

        await poll(
            "• Compacting context (3m 41s • esc to interrupt)\n\n› Ask Codex to do anything"
        )
        assert painted, "ongoing compaction must repaint the live card"
        assert "▷ Compact · ⏳ 3m 41s" in painted[-1]
        assert _card_is_busy(state) is True
        assert state.current_page_idx == page

        state.in_menu_view = True
        count = len(painted)
        await poll(
            "• Compacting context (3m 42s • esc to interrupt)\n\n› Ask Codex to do anything"
        )
        assert len(painted) == count
        state.in_menu_view = False

        await poll("Worked for 4m 12s\n\n› Ask Codex to do anything")
        assert "Compact" not in painted[-1]
        assert _card_is_busy(state) is False
        assert state.current_page_idx == page
        assert state.events == events


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [None, ("Approve?", "Permission")])
async def test_dismissed_prompt_clears_attention_even_without_saved_snapshot(
    monkeypatch, snapshot
) -> None:
    from ccbot.handlers import bg_status, status_polling
    from ccbot.session_models import Session

    sess = Session(id="dismissed", name="dismissed", window_id="@5")
    monkeypatch.setattr(
        status_polling.session_manager, "find_session_by_window", lambda _wid: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager,
        "get_active_session",
        lambda _uid: SimpleNamespace(id="other"),
    )
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _uid: None)
    monkeypatch.setattr(status_polling, "refresh_panel", AsyncMock())
    monkeypatch.setattr(status_polling, "_drive_typing_indicator", AsyncMock())
    with patch.dict(bg_status._bg, {}, clear=True):
        bg_status.update_status(42, sess.id, "needs_action", interactive_ui=snapshot)
        assert bg_status.status_emoji(42, sess.id) == "❗"
        await update_status_message(
            AsyncMock(),
            42,
            "@5",
            window=SimpleNamespace(window_id="@5"),
            pane_text="› Ask Codex to do anything",
        )
        assert bg_status.status_emoji(42, sess.id) == "🔶"
        assert bg_status.get_pending_interactive_ui(42, sess.id) is None


@pytest.fixture
def mock_bot():
    bot = AsyncMock()
    sent_msg = MagicMock()
    sent_msg.message_id = 999
    bot.send_message.return_value = sent_msg
    return bot


@pytest.fixture
def _clear_interactive_state():
    """Ensure interactive state is clean before and after each test."""
    from ccbot.handlers.interactive_ui import (
        _active_interactive_window,
        _interactive_msgs,
    )

    _active_interactive_window.clear()
    _interactive_msgs.clear()
    yield
    _active_interactive_window.clear()
    _interactive_msgs.clear()


@pytest.mark.usefixtures("_clear_interactive_state")
class TestStatusPollerSettingsDetection:
    """Simulate the status poller detecting a Settings UI in the terminal.

    This is the actual code path for /model: no JSONL tool_use entry exists,
    so the status poller (update_status_message) is the only detector.
    """

    @pytest.mark.asyncio
    async def test_settings_ui_detected_and_keyboard_sent(
        self, mock_bot: AsyncMock, sample_pane_settings: str
    ):
        """Poller captures Settings pane → handle_interactive_ui sends keyboard."""
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux,
            patch(
                "ccbot.handlers.status_polling.handle_interactive_ui",
                new_callable=AsyncMock,
            ) as mock_handle_ui,
        ):
            mock_tmux.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux.capture_pane = AsyncMock(return_value=sample_pane_settings)
            mock_handle_ui.return_value = True

            await update_status_message(mock_bot, user_id=1, window_id=window_id)

            mock_handle_ui.assert_called_once_with(mock_bot, 1, window_id)

    @pytest.mark.asyncio
    async def test_normal_pane_no_interactive_ui(self, mock_bot: AsyncMock):
        """Normal pane text → no handle_interactive_ui call, just status check."""
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id
        normal_pane = (
            "some output\n"
            "✻ Reading file\n"
            "──────────────────────────────────────\n"
            "❯ \n"
            "──────────────────────────────────────\n"
            "  [Opus 4.6] Context: 50%\n"
        )

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux,
            patch(
                "ccbot.handlers.status_polling.handle_interactive_ui",
                new_callable=AsyncMock,
            ) as mock_handle_ui,
        ):
            mock_tmux.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux.capture_pane = AsyncMock(return_value=normal_pane)

            await update_status_message(mock_bot, user_id=1, window_id=window_id)

            mock_handle_ui.assert_not_called()

    @pytest.mark.asyncio
    async def test_settings_ui_end_to_end_sends_telegram_keyboard(
        self, mock_bot: AsyncMock, sample_pane_settings: str
    ):
        """Full end-to-end: poller → is_interactive_ui → handle_interactive_ui
        → bot.send_message with keyboard.

        Uses real handle_interactive_ui (not mocked) to verify the full path.
        """
        window_id = "@5"
        mock_window = MagicMock()
        mock_window.window_id = window_id

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux_poll,
            patch("ccbot.handlers.interactive_ui.tmux_manager") as mock_tmux_ui,
        ):
            mock_tmux_poll.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_poll.capture_pane = AsyncMock(return_value=sample_pane_settings)
            mock_tmux_ui.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_ui.capture_pane = AsyncMock(return_value=sample_pane_settings)

            await update_status_message(mock_bot, user_id=100, window_id=window_id)

            # Verify bot.send_message was called with keyboard.
            # In DM mode chat_id == user_id; no message_thread_id is passed.
            mock_bot.send_message.assert_called_once()
            call_kwargs = mock_bot.send_message.call_args.kwargs
            assert call_kwargs["chat_id"] == 100
            assert "message_thread_id" not in call_kwargs
            keyboard = call_kwargs["reply_markup"]
            assert keyboard is not None
            # Verify the message text contains model picker content
            assert "Select model" in call_kwargs["text"]

    @pytest.mark.asyncio
    async def test_codex_0156_model_picker_is_surfaced_with_buttons(
        self, mock_bot: AsyncMock, sample_pane_codex_model_picker: str
    ) -> None:
        """Codex 0.156's ``enter select · esc back`` footer is interactive."""
        window_id = "@5"
        mock_window = MagicMock(window_id=window_id)

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux_poll,
            patch("ccbot.handlers.interactive_ui.tmux_manager") as mock_tmux_ui,
        ):
            mock_tmux_poll.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_poll.capture_pane = AsyncMock(
                return_value=sample_pane_codex_model_picker
            )
            mock_tmux_ui.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_ui.capture_pane = AsyncMock(
                return_value=sample_pane_codex_model_picker
            )

            await update_status_message(mock_bot, user_id=100, window_id=window_id)

        call_kwargs = mock_bot.send_message.await_args.kwargs
        assert call_kwargs["text"].startswith("Select Model and Effort")
        labels = [
            button.text
            for row in call_kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        assert "⏎ Enter" in labels

    @pytest.mark.asyncio
    async def test_codex_0156_effort_picker_is_surfaced_with_buttons(
        self, mock_bot: AsyncMock, sample_pane_codex_effort_picker: str
    ) -> None:
        """Codex 0.156's effort footer is recognized after model selection."""
        window_id = "@5"
        mock_window = MagicMock(window_id=window_id)

        with (
            patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux_poll,
            patch("ccbot.handlers.interactive_ui.tmux_manager") as mock_tmux_ui,
        ):
            mock_tmux_poll.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_poll.capture_pane = AsyncMock(
                return_value=sample_pane_codex_effort_picker
            )
            mock_tmux_ui.find_window_by_id = AsyncMock(return_value=mock_window)
            mock_tmux_ui.capture_pane = AsyncMock(
                return_value=sample_pane_codex_effort_picker
            )

            await update_status_message(mock_bot, user_id=100, window_id=window_id)

        call_kwargs = mock_bot.send_message.await_args.kwargs
        assert call_kwargs["text"].startswith("Select Reasoning Level")
        assert call_kwargs["reply_markup"].inline_keyboard


@pytest.mark.asyncio
async def test_pre_resolved_window_skips_second_tmux_lookup(mock_bot: AsyncMock):
    """A background tick reuses its window snapshot without changing pane checks."""
    window_id = "@5"
    window = TmuxWindow(window_id, "work", "/tmp", "codex")

    with patch("ccbot.handlers.status_polling.tmux_manager") as mock_tmux:
        mock_tmux.find_window_by_id = AsyncMock()
        mock_tmux.capture_pane = AsyncMock(return_value="plain terminal output")

        await update_status_message(
            mock_bot,
            user_id=1,
            window_id=window_id,
            window=window,
        )

        mock_tmux.find_window_by_id.assert_not_awaited()
    mock_tmux.capture_pane.assert_awaited_once_with(window_id)


@pytest.mark.asyncio
async def test_remote_status_uses_worker_pane_without_local_tmux(
    monkeypatch: pytest.MonkeyPatch, mock_bot: AsyncMock
) -> None:
    from ccbot import terminal_runtime
    from ccbot.handlers import status_polling
    from ccbot.session_models import Session

    sess = Session(
        id="remote",
        name="Remote",
        node_id="worker-a",
        window_id="worker-a::@17",
        worker_session_id="worker-session",
        backend="codex",
    )
    pane = "› Ask anything\n\n  gpt-5.6-sol high · /srv/project"
    runtime = SimpleNamespace(
        capture_session=AsyncMock(return_value={"ok": True, "pane": pane})
    )
    drive = AsyncMock()
    local_tmux = MagicMock()
    local_tmux.find_window_by_id = AsyncMock()
    local_tmux.capture_pane = AsyncMock()
    monkeypatch.setattr(
        status_polling.session_manager, "find_session_by_window", lambda _wid: sess
    )
    monkeypatch.setattr(
        status_polling.session_manager, "get_active_session", lambda _uid: sess
    )
    monkeypatch.setattr(terminal_runtime, "get_node_runtime", lambda _nid: runtime)
    monkeypatch.setattr(status_polling, "tmux_manager", local_tmux)
    monkeypatch.setattr(
        status_polling, "_resolve_existing_interactive", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(status_polling, "is_interactive_ui", lambda _pane: False)
    monkeypatch.setattr(status_polling, "_reconcile_no_ui_state", AsyncMock())
    monkeypatch.setattr(status_polling, "_drive_typing_indicator", drive)

    await update_status_message(mock_bot, 42, sess.window_id)

    runtime.capture_session.assert_awaited_once_with(
        "worker-a", "worker-session", with_ansi=False
    )
    local_tmux.find_window_by_id.assert_not_awaited()
    local_tmux.capture_pane.assert_not_awaited()
    drive.assert_awaited_once_with(mock_bot, 42, sess.window_id, pane, sess, False)


@pytest.mark.asyncio
async def test_codex_background_terminal_reopens_working_surface(monkeypatch) -> None:
    from ccbot.handlers import status_polling

    sess = SimpleNamespace(id="s1", window_id="@1")
    state = CardState(
        msg_id=9,
        events=[Event(type="final_text", text="parent done", started_at=1.0)],
        turn_phase=TurnPhase.IDLE,
    )
    pane = (
        "• Working (9m 57s • esc to interrupt) · "
        "1 background terminal running · /ps to inspect"
    )
    bot = object()
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(
        status_polling, "get_card_state", lambda *_a: state, raising=False
    )
    monkeypatch.setattr(status_polling, "is_card_in_menu_view", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_busy", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_finalized", lambda *_a: True)
    monkeypatch.setattr(status_polling, "maybe_finalize_stalled", AsyncMock())
    monkeypatch.setattr(status_polling, "refresh_panel", refresh)
    monkeypatch.setattr(status_polling, "fire_typing", AsyncMock())
    monkeypatch.setattr(status_polling, "is_interactive_ui", lambda _p: False)
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)
    status_polling._pane_status_cache.clear()

    await _drive_typing_indicator(bot, 42, "@1", pane, sess, False)

    assert state.turn_phase is TurnPhase.RUNNING
    assert state.pane_status == "Working · 1 background terminal running"
    assert _card_is_busy(state) is True
    refresh.assert_awaited_once_with(
        bot, 42, immediate=False, refresh_keyboard=True, refresh_pane=True
    )


@pytest.mark.asyncio
async def test_live_pane_work_keeps_stop_visible_between_transcript_events(
    monkeypatch,
) -> None:
    """A silent working pane remains busy after the short event grace expires."""
    from ccbot.handlers import status_polling

    sess = SimpleNamespace(id="s1", window_id="@1")
    state = CardState(
        msg_id=9,
        events=[Event(type="tool_use", text="call", started_at=1.0)],
        last_event_ts=1.0,
        turn_phase=TurnPhase.RUNNING,
    )
    monkeypatch.setattr(status_polling, "get_card_state", lambda *_a: state)
    monkeypatch.setattr(status_polling, "parse_status_line", lambda _p: "Working (17s)")
    monkeypatch.setattr(status_polling, "is_card_in_menu_view", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_busy", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_finalized", lambda *_a: False)
    monkeypatch.setattr(status_polling, "_pane_status_is_changing", lambda *_a: True)
    monkeypatch.setattr(status_polling, "maybe_finalize_stalled", AsyncMock())
    monkeypatch.setattr(status_polling, "refresh_panel", AsyncMock(return_value=True))
    monkeypatch.setattr(status_polling, "fire_typing", AsyncMock())
    monkeypatch.setattr(status_polling, "is_interactive_ui", lambda _p: False)
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)

    await _drive_typing_indicator(
        object(), 42, "@1", "Working (17s - esc to interrupt)", sess, False
    )

    assert _card_is_busy(state) is True


@pytest.mark.asyncio
async def test_opencode_interrupt_footer_keeps_stop_after_unchanged_status(monkeypatch):
    """Native interrupt chrome stays authoritative during a silent long tool."""
    import time

    from ccbot.handlers import status_polling

    sess = SimpleNamespace(id="opencode-long", window_id="@1", backend="opencode")
    state = CardState(
        msg_id=9,
        events=[Event(type="tool_use", text="long command", started_at=1.0)],
        last_event_ts=1.0,
        turn_phase=TurnPhase.RUNNING,
    )
    pane = (
        "  ┃\n  ┃  Build · GPT-6 Luna OpenAI\n"
        "  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀\n"
        "   ■⬝⬝⬝⬝⬝⬝⬝  esc interrupt     24.1K (2%)  ctrl+p commands\n"
    )
    monkeypatch.setattr(status_polling, "get_card_state", lambda *_a: state)
    monkeypatch.setattr(status_polling, "is_card_in_menu_view", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_busy", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_finalized", lambda *_a: False)
    monkeypatch.setattr(status_polling, "maybe_finalize_stalled", AsyncMock())
    monkeypatch.setattr(status_polling, "refresh_panel", AsyncMock(return_value=True))
    monkeypatch.setattr(status_polling, "fire_typing", AsyncMock())
    monkeypatch.setattr(status_polling, "is_interactive_ui", lambda _p: False)
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)
    monkeypatch.setitem(
        status_polling._pane_status_cache,
        (42, sess.id),
        ("Working", time.time() - 300),
    )

    await _drive_typing_indicator(object(), 42, "@1", pane, sess, False)
    assert _card_is_busy(state) is True

    idle_pane = pane.rsplit("   ■", 1)[0] + (
        "  /private/tmp/project       24.1K (2%)  ctrl+p commands\n"
    )
    await _drive_typing_indicator(object(), 42, "@1", idle_pane, sess, False)
    assert _card_is_busy(state) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("footer", "expected"),
    [("gpt-5.6-sol medium", "gpt-5.6-sol"), ("GPT-6.1 Terra high", "GPT-6.1 Terra")],
)
async def test_codex_footer_change_refreshes_session_model_header(
    monkeypatch, footer, expected
) -> None:
    """The session's own footer is authoritative after /model or effort."""
    from ccbot.handlers import status_polling

    sess = SimpleNamespace(id="s1", window_id="@1", backend="codex")
    state = CardState(
        msg_id=9,
        agent_model="gpt-5.5",
        reasoning_effort="low",
    )
    pane = f"› Ask anything\n\n  {footer} · ~/pet_projects/ccbot"
    bot = object()
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(status_polling, "get_card_state", lambda *_a: state)
    monkeypatch.setattr(status_polling, "parse_status_line", lambda _p: "")
    monkeypatch.setattr(status_polling, "is_card_in_menu_view", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_busy", lambda *_a: False)
    monkeypatch.setattr(status_polling, "is_card_finalized", lambda *_a: True)
    monkeypatch.setattr(status_polling, "maybe_finalize_stalled", AsyncMock())
    monkeypatch.setattr(status_polling, "refresh_panel", refresh)
    monkeypatch.setattr(status_polling, "fire_typing", AsyncMock())
    monkeypatch.setattr(status_polling, "is_interactive_ui", lambda _p: False)
    monkeypatch.setattr(status_polling, "get_interactive_window", lambda _u: None)

    await _drive_typing_indicator(bot, 42, "@1", pane, sess, False)

    assert state.agent_model == expected
    assert state.reasoning_effort == footer.rsplit(" ", 1)[1]
    refresh.assert_awaited_once_with(
        bot,
        42,
        immediate=False,
        refresh_keyboard=True,
        refresh_pane=False,
    )


@pytest.mark.asyncio
async def test_status_tick_uses_one_window_snapshot_for_all_live_sessions():
    """One poll tick has fixed discovery cost instead of one scan per session."""
    sessions = [
        SimpleNamespace(id="s1", window_id="@1"),
        SimpleNamespace(id="s2", window_id="@2"),
    ]
    windows = [
        TmuxWindow("@1", "one", "/one", "codex"),
        TmuxWindow("@2", "two", "/two", "codex"),
    ]

    with (
        patch("ccbot.handlers.status_polling.config.allowed_users", {7}),
        patch(
            "ccbot.handlers.status_polling.session_manager.list_user_sessions",
            return_value=sessions,
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.polling_snapshot",
            new_callable=AsyncMock,
            return_value=windows,
        ) as snapshot,
        patch(
            "ccbot.handlers.status_polling.tmux_manager.find_window_by_id",
            new_callable=AsyncMock,
        ) as find_window,
        patch(
            "ccbot.handlers.status_polling.tmux_manager.capture_panes",
            new_callable=AsyncMock,
            return_value={"@1": "one pane", "@2": "two pane"},
        ) as capture,
        patch(
            "ccbot.handlers.status_polling.update_status_message",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "ccbot.handlers.status_polling.idle_archive_sweep",
            new_callable=AsyncMock,
        ),
        patch("ccbot.handlers.status_polling.session_manager.save_state") as save_state,
        patch("ccbot.handlers.status_polling.time.monotonic", return_value=120.0),
        patch("ccbot.handlers.status_polling.purge_sweep"),
        patch("ccbot.handlers.status_polling.inbox_sweep"),
        patch(
            "ccbot.handlers.status_polling.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=asyncio.CancelledError,
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await status_poll_loop(AsyncMock())

    snapshot.assert_awaited_once_with()
    capture.assert_awaited_once_with(["@1", "@2"])
    find_window.assert_not_awaited()
    assert update.await_count == 2
    assert [call.kwargs["window"] for call in update.await_args_list] == windows
    save_state.assert_not_called()  # The status pass does not own archive checkpoints.


@pytest.mark.asyncio
async def test_archive_wait_does_not_block_status_and_stops_with_owner(monkeypatch):
    from ccbot.handlers import status_polling

    archiving = asyncio.Event()
    cancelled = asyncio.Event()

    async def archive(*_args):
        archiving.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def status(_bot):
        await asyncio.wait_for(archiving.wait(), timeout=1.0)
        assert not cancelled.is_set()

    monkeypatch.setattr(status_polling.config, "allowed_users", {7})
    monkeypatch.setattr(status_polling, "idle_archive_sweep", archive)
    monkeypatch.setattr(status_polling, "_poll_terminal_status", status)
    await status_polling.status_poll_loop(AsyncMock())
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_status_tick_polls_remote_active_session_without_local_lookup():
    session = SimpleNamespace(
        id="remote",
        window_id="worker-a::@17",
        node_id="worker-a",
    )
    update = AsyncMock()
    with (
        patch("ccbot.handlers.status_polling.config.allowed_users", {7}),
        patch(
            "ccbot.handlers.status_polling.session_manager.list_user_sessions",
            return_value=[session],
        ),
        patch(
            "ccbot.handlers.status_polling.session_manager.get_active_session",
            return_value=session,
        ),
        patch(
            "ccbot.handlers.status_polling.session_manager.find_session_by_window",
            return_value=session,
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.polling_snapshot",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.capture_panes",
            new_callable=AsyncMock,
        ) as local_capture,
        patch(
            "ccbot.handlers.status_polling.update_status_message",
            update,
        ),
        patch(
            "ccbot.handlers.status_polling.idle_archive_sweep",
            new_callable=AsyncMock,
        ),
        patch("ccbot.handlers.status_polling.session_manager.save_state"),
        patch("ccbot.handlers.status_polling.time.monotonic", return_value=120.0),
        patch("ccbot.handlers.status_polling.purge_sweep"),
        patch("ccbot.handlers.status_polling.inbox_sweep"),
        patch(
            "ccbot.handlers.status_polling.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=asyncio.CancelledError,
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await status_poll_loop(AsyncMock())

    local_capture.assert_not_awaited()
    update.assert_awaited_once()
    assert update.await_args.args[2] == "worker-a::@17"


@pytest.mark.asyncio
async def test_unchanged_windows_reuse_pane_text_without_recapture():
    sessions = [SimpleNamespace(id="s1", window_id="@1")]
    window = TmuxWindow("@1", "one", "/one", "codex", activity=100)

    with (
        patch("ccbot.handlers.status_polling.config.allowed_users", {7}),
        patch(
            "ccbot.handlers.status_polling.session_manager.list_user_sessions",
            return_value=sessions,
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.polling_snapshot",
            new_callable=AsyncMock,
            return_value=[window],
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.capture_panes",
            new_callable=AsyncMock,
            return_value={"@1": "cached pane"},
        ) as capture,
        patch(
            "ccbot.handlers.status_polling.update_status_message",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "ccbot.handlers.status_polling.idle_archive_sweep",
            new_callable=AsyncMock,
        ),
        patch("ccbot.handlers.status_polling.purge_sweep"),
        patch("ccbot.handlers.status_polling.inbox_sweep"),
        patch("ccbot.handlers.status_polling.ACTIVITY_CAPTURE_GRACE", 0.0),
        patch(
            "ccbot.handlers.status_polling.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=[None, asyncio.CancelledError],
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await status_poll_loop(AsyncMock())

    capture.assert_awaited_once_with(["@1"])
    assert update.await_count == 1
    assert [call.kwargs["pane_text"] for call in update.await_args_list] == [
        "cached pane",
    ]


@pytest.mark.asyncio
async def test_failed_capture_of_changed_window_is_retried():
    sessions = [SimpleNamespace(id="s1", window_id="@1")]
    windows = [
        TmuxWindow("@1", "one", "/one", "codex", activity=100),
        TmuxWindow("@1", "one", "/one", "codex", activity=101),
        TmuxWindow("@1", "one", "/one", "codex", activity=101),
    ]

    with (
        patch("ccbot.handlers.status_polling.config.allowed_users", {7}),
        patch(
            "ccbot.handlers.status_polling.session_manager.list_user_sessions",
            return_value=sessions,
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.polling_snapshot",
            new_callable=AsyncMock,
            side_effect=[[windows[0]], [windows[1]], [windows[2]]],
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.capture_panes",
            new_callable=AsyncMock,
            side_effect=[{"@1": "old"}, {}, {"@1": "new"}],
        ) as capture,
        patch(
            "ccbot.handlers.status_polling.update_status_message",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "ccbot.handlers.status_polling.idle_archive_sweep",
            new_callable=AsyncMock,
        ),
        patch("ccbot.handlers.status_polling.purge_sweep"),
        patch("ccbot.handlers.status_polling.inbox_sweep"),
        patch("ccbot.handlers.status_polling.ACTIVITY_CAPTURE_GRACE", 0.0),
        patch(
            "ccbot.handlers.status_polling.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=[None, None, asyncio.CancelledError],
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await status_poll_loop(AsyncMock())

    assert capture.await_count == 3
    assert [call.kwargs["pane_text"] for call in update.await_args_list] == [
        "old",
        "new",
    ]


@pytest.mark.asyncio
async def test_unchanged_window_gets_periodic_status_recheck():
    sessions = [SimpleNamespace(id="s1", window_id="@1")]
    window = TmuxWindow("@1", "one", "/one", "codex", activity=100)

    with (
        patch("ccbot.handlers.status_polling.config.allowed_users", {7}),
        patch(
            "ccbot.handlers.status_polling.session_manager.list_user_sessions",
            return_value=sessions,
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.polling_snapshot",
            new_callable=AsyncMock,
            return_value=[window],
        ),
        patch(
            "ccbot.handlers.status_polling.tmux_manager.capture_panes",
            new_callable=AsyncMock,
            return_value={"@1": "cached pane"},
        ) as capture,
        patch(
            "ccbot.handlers.status_polling.update_status_message",
            new_callable=AsyncMock,
        ) as update,
        patch(
            "ccbot.handlers.status_polling.idle_archive_sweep",
            new_callable=AsyncMock,
        ),
        patch("ccbot.handlers.status_polling.purge_sweep"),
        patch("ccbot.handlers.status_polling.inbox_sweep"),
        patch("ccbot.handlers.status_polling.ACTIVITY_CAPTURE_GRACE", 0.0),
        patch("ccbot.handlers.status_polling.UNCHANGED_STATUS_RECHECK", 0.0),
        patch(
            "ccbot.handlers.status_polling.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=[None, asyncio.CancelledError],
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            await status_poll_loop(AsyncMock())

    capture.assert_awaited_once_with(["@1"])
    assert update.await_count == 2
