from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ccbot.bot.callbacks import interactive_ui
from ccbot.handlers.kb_mode import build_kb_mode_keyboard
from ccbot.terminal_parser import extract_interactive_content


def picker_button(pane, index=0):
    content = extract_interactive_content(pane)
    keyboard = build_kb_mode_keyboard(42, "@5", content.name, content.content)
    return keyboard.inline_keyboard[index][0].callback_data


async def test_codex_double_tap_does_not_choose_effort(
    monkeypatch, sample_pane_codex_model_picker, sample_pane_codex_effort_picker
):
    session = SimpleNamespace(backend="codex", node_id="local", id="s1", window_id="@5")
    manager = interactive_ui.session_manager
    monkeypatch.setattr(manager, "find_session_by_window", lambda _: session)
    monkeypatch.setattr(manager, "get_active_session", lambda _: session)
    pane = [sample_pane_codex_model_picker]

    async def capture(wid):
        return pane[0]

    monkeypatch.setattr(interactive_ui, "capture_window", capture)
    monkeypatch.setattr(interactive_ui, "_refresh_after_selection", AsyncMock())
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(interactive_ui, "send_control_keys", send)
    user, context = SimpleNamespace(id=42), SimpleNamespace(bot=object())
    query = SimpleNamespace(data=picker_button(pane[0]), answer=AsyncMock())
    await interactive_ui.handle(query, context, user)
    await interactive_ui.handle(query, context, user)
    pane[0] = sample_pane_codex_effort_picker
    await interactive_ui.handle(query, context, user)
    assert send.await_count == 1
    query.data = picker_button(pane[0], 2)
    await interactive_ui.handle(query, context, user)
    assert send.await_count == 2
    send.assert_awaited_with("@5", "Down", "Enter")


async def test_codex_failed_key_send_allows_retry_on_same_screen(
    monkeypatch, sample_pane_codex_model_picker
):
    session = SimpleNamespace(backend="codex", node_id="local", id="s1", window_id="@5")
    manager = interactive_ui.session_manager
    monkeypatch.setattr(manager, "find_session_by_window", lambda _: session)
    monkeypatch.setattr(manager, "get_active_session", lambda _: session)
    monkeypatch.setattr(interactive_ui, "_refresh_after_selection", AsyncMock())
    monkeypatch.setattr(
        interactive_ui,
        "capture_window",
        AsyncMock(return_value=sample_pane_codex_model_picker),
    )
    send = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(interactive_ui, "send_control_keys", send)
    query = SimpleNamespace(
        data=picker_button(sample_pane_codex_model_picker), answer=AsyncMock()
    )
    for _ in range(3):
        await interactive_ui.handle(
            query, SimpleNamespace(bot=object()), SimpleNamespace(id=42)
        )
    assert send.await_count == 2


async def test_codex_old_model_tap_rejected_even_without_first_click(
    monkeypatch, sample_pane_codex_model_picker, sample_pane_codex_effort_picker
):
    session = SimpleNamespace(backend="codex", node_id="local", id="s1", window_id="@5")
    manager = interactive_ui.session_manager
    monkeypatch.setattr(manager, "find_session_by_window", lambda _: session)
    monkeypatch.setattr(manager, "get_active_session", lambda _: session)
    monkeypatch.setattr(interactive_ui, "_refresh_after_selection", AsyncMock())
    monkeypatch.setattr(
        interactive_ui,
        "capture_window",
        AsyncMock(return_value=sample_pane_codex_effort_picker),
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(interactive_ui, "send_control_keys", send)
    for data in (picker_button(sample_pane_codex_model_picker), "aq:pick:0:@5"):
        await interactive_ui.handle(
            SimpleNamespace(data=data, answer=AsyncMock()),
            SimpleNamespace(bot=object()),
            SimpleNamespace(id=42),
        )
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_codex_picker_refreshes_as_soon_as_effort_is_visible(
    monkeypatch, sample_pane_codex_model_picker, sample_pane_codex_effort_picker
):
    session = SimpleNamespace(backend="codex", node_id="local", id="s1", window_id="@5")
    monkeypatch.setattr(
        interactive_ui.session_manager, "get_active_session", lambda _: session
    )
    monkeypatch.setattr(
        interactive_ui.session_manager, "find_session_by_window", lambda _: session
    )
    moved_cursor = sample_pane_codex_model_picker.replace("› 4.", "  4.").replace(
        "  1.", "› 1."
    )
    capture = AsyncMock(
        side_effect=[
            sample_pane_codex_model_picker,
            moved_cursor,
            sample_pane_codex_effort_picker,
        ]
    )
    monkeypatch.setattr(interactive_ui, "capture_window", capture)
    send_keys = AsyncMock(return_value=True)
    monkeypatch.setattr(interactive_ui, "send_control_keys", send_keys)
    sleep = AsyncMock()
    monkeypatch.setattr(interactive_ui.asyncio, "sleep", sleep)
    refresh = AsyncMock()
    monkeypatch.setattr(interactive_ui, "_refresh_after_key", refresh)
    query = SimpleNamespace(
        data=picker_button(sample_pane_codex_model_picker), answer=AsyncMock()
    )
    context = SimpleNamespace(bot=SimpleNamespace())

    assert await interactive_ui.handle(query, context, SimpleNamespace(id=42))
    send_keys.assert_awaited_once_with("@5", "Up", "Up", "Up", "Enter")
    refresh.assert_awaited_once_with(
        context.bot, 42, "@5", pane_text=sample_pane_codex_effort_picker
    )
    sleep.assert_awaited_once_with(0.04)


@pytest.mark.asyncio
async def test_picker_button_moves_from_live_cursor_and_confirms(monkeypatch) -> None:
    order = []
    prompt = (
        "Select model\n"
        "\n"
        "› 1. Default (recommended)  Opus 4.6\n"
        "  2. Sonnet                 Sonnet 4.6\n"
        "  3. Haiku                  Haiku 4.5\n"
        "\n"
        "Enter to confirm · Esc to exit"
    )
    window = SimpleNamespace(window_id="@5")
    tmux = SimpleNamespace(
        find_window_by_id=AsyncMock(return_value=window),
        capture_pane=AsyncMock(
            side_effect=lambda *_args, **_kwargs: order.append("capture") or prompt
        ),
        send_keys=AsyncMock(),
    )
    monkeypatch.setattr(interactive_ui, "tmux_manager", tmux)
    monkeypatch.setattr(interactive_ui.asyncio, "sleep", AsyncMock())
    refresh = AsyncMock()
    monkeypatch.setattr(interactive_ui, "_refresh_after_key", refresh)
    query = SimpleNamespace(
        data="aq:pick:2:@5",
        answer=AsyncMock(side_effect=lambda: order.append("answer")),
    )
    context = SimpleNamespace(bot=SimpleNamespace())
    user = SimpleNamespace(id=42)

    assert await interactive_ui.handle(query, context, user) is True

    assert tmux.send_keys.await_args_list == [
        (("@5", "Down"), {"enter": False, "literal": False}),
        (("@5", "Down"), {"enter": False, "literal": False}),
        (("@5", "Enter"), {"enter": False, "literal": False}),
    ]
    refresh.assert_awaited_once_with(context.bot, 42, "@5")
    query.answer.assert_awaited_once()
    assert order[:2] == ["answer", "capture"]
