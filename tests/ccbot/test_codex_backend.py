"""Codex backend contract: rollout discovery, parsing, and tmux launch."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest

from ccbot import codex_session_io
from ccbot.bot.callbacks import dir_browser as dir_browser_cb
from ccbot.config import config
from ccbot.handlers.callback_data import CB_ARC_RESTORE
from ccbot.handlers import archive
from ccbot.handlers.history import render_archived_card_pages
from ccbot.handlers.menu import build_footer_keyboard, render_settings_group_text
from ccbot.session import SessionManager, session_manager
from ccbot.session_import import build_full_import_context, build_import_context
from ccbot.session_models import Session as BotSession
from ccbot.tmux_manager import TmuxManager
from ccbot.transcript_parser import TranscriptParser


def _line(kind: str, payload: dict) -> dict:
    return {"timestamp": "2026-01-01T00:00:00Z", "type": kind, "payload": payload}


@pytest.mark.asyncio
async def test_local_startup_forwards_configured_update_budget(monkeypatch):
    from ccbot import tmux_manager

    watcher = AsyncMock(return_value=True)
    monkeypatch.setattr(
        tmux_manager._tmux_window, "watch_codex_startup_screens", watcher
    )
    monkeypatch.setattr(config, "resume_settle_timeout", 20)
    monkeypatch.setattr(config, "codex_update_timeout", 700)
    assert await TmuxManager._watch_codex_startup_screens(object(), command="codex")
    assert watcher.await_args.kwargs["timeout"] == 20
    assert watcher.await_args.kwargs["update_timeout"] == 700


def test_agent_backend_is_exposed_in_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_manager, "agent_backend", "codex")
    monkeypatch.setattr(
        session_manager,
        "get_user_settings",
        lambda _uid: {
            "language": "en",
            "live_lag": 4,
            "voice": "auto",
        },
    )

    text = render_settings_group_text(42, "settings_cat_sessions")
    keyboard = build_footer_keyboard(42, screen="settings_agent")

    assert "| Agent | Codex; default: Codex |" in text
    assert keyboard is not None
    choices = keyboard.inline_keyboard[0]
    assert [button.callback_data for button in choices] == [
        "st:agent:toggle:claude",
        "st:agent:toggle:codex",
        "st:agent:toggle:zcode",
        "st:agent:toggle:opencode",
    ]
    assert choices[1].text.startswith("✅ ")


def test_codex_directory_trust_prompt_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = iter(
        [
            ["Starting Codex…"],
            [
                "Do you trust the contents of this directory?",
                "1. Yes, continue",
                "2. No, quit",
            ],
        ]
    )

    class Pane:
        def __init__(self) -> None:
            self.sent: list[tuple[str, bool]] = []

        def capture_pane(self) -> list[str]:
            return next(screens)

        def send_keys(self, value: str, enter: bool = True) -> None:
            self.sent.append((value, enter))

    pane = Pane()
    monkeypatch.setattr("ccbot.tmux_manager.time.sleep", lambda _delay: None)

    accepted = TmuxManager._accept_codex_directory_trust(pane)

    assert accepted is True
    assert pane.sent == [("", True)]


def test_codex_startup_screen_poll_uses_250ms_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delays: list[float] = []

    class Pane:
        def capture_pane(self) -> list[str]:
            return ["OpenAI Codex", "›"]

        def send_keys(self, _value: str, enter: bool = True) -> None:
            raise AssertionError("ready prompt must not be modified")

    monkeypatch.setattr(
        "ccbot.tmux_manager.time.sleep", lambda delay: delays.append(delay)
    )

    assert TmuxManager._accept_codex_directory_trust(Pane()) is False
    assert delays == [0.25]


def test_codex_ready_prompt_is_not_auto_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Pane:
        def capture_pane(self) -> list[str]:
            return ["OpenAI Codex", "› Fix a bug"]

        def send_keys(self, _value: str, enter: bool = True) -> None:
            raise AssertionError("normal Codex input must not be auto-confirmed")

    monkeypatch.setattr("ccbot.tmux_manager.time.sleep", lambda _delay: None)

    assert TmuxManager._accept_codex_directory_trust(Pane()) is False


@pytest.mark.asyncio
async def test_local_codex_update_relaunches_the_exact_startup_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = [
        ["OpenAI Codex", "› Ask anything", "gpt-5.6 medium · ~/project"],
        ["OpenAI Codex", "› Ask anything", "gpt-5.6 medium · ~/project"],
        [
            "Update available! 0.147.0 -> 0.151.0",
            "› 1. Update now",
            "  2. Skip",
            "  3. Skip until next version",
            "Press enter to continue",
        ],
        ["Installing update"],
        ["shell"],
    ]
    processes = ["codex", "codex", "codex", "npm", "zsh"]

    class Pane:
        def __init__(self) -> None:
            self.sent: list[tuple[str, bool]] = []

        def capture_pane(self) -> list[str]:
            if screens:
                return screens.pop(0)
            return ["OpenAI Codex", "› Ask anything", "gpt-5.6 medium · ~/project"]

        @property
        def pane_current_command(self) -> str:
            return processes.pop(0) if processes else "codex"

        def send_keys(self, value: str, enter: bool = True) -> None:
            self.sent.append((value, enter))

    pane = Pane()
    command = "env CCBOT_INTERFACE=telegram codex --no-alt-screen resume abc"

    updated = await TmuxManager._watch_codex_startup_screens(
        pane, command=command, poll_interval=0.001, ready_settle_time=0.02
    )

    assert updated is True
    assert pane.sent == [("", True), (command, True)]


@pytest.mark.asyncio
async def test_local_startup_refreshes_cached_pane_process_before_classifying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("ccbot.tmux_manager.config.resume_settle_timeout", 0.05)
    screens = [
        [
            "Update available · 0.156.1 → 0.157.0",
            "› 1. Update now (runs npm install)",
            "  2. Skip",
            "  3. Skip until next version",
            "enter continue · esc skip",
        ],
        ["Installing update"],
        ["shell"],
        ["OpenAI Codex", "› Ask anything", "gpt-5.6 medium · ~/project"],
    ]
    processes = iter(["node", "npm", "zsh", "node"])

    class Pane:
        pane_current_command = "zsh"  # Cached before Codex was launched.

        def __init__(self) -> None:
            self.sent: list[tuple[str, bool]] = []
            self.refreshes = 0

        def refresh(self) -> None:
            self.refreshes += 1
            self.pane_current_command = next(processes, "node")

        def capture_pane(self) -> list[str]:
            return (
                screens.pop(0)
                if screens
                else ["OpenAI Codex", "› Ask anything", "gpt-5.6 medium · ~/project"]
            )

        def send_keys(self, value: str, enter: bool = True) -> None:
            self.sent.append((value, enter))

    pane = Pane()
    updated = await TmuxManager._watch_codex_startup_screens(
        pane, command="codex --no-alt-screen", poll_interval=0, ready_settle_time=0
    )

    assert updated is True
    assert pane.sent == [("", True), ("codex --no-alt-screen", True)]
    assert pane.refreshes >= 4


@pytest.mark.asyncio
async def test_local_codex_inline_hooks_review_sends_literal_trust_key() -> None:
    screens = iter(
        [
            [
                "1. Historical transcript row",
                "2. Another transcript row",
                "⚠ 2 hooks need review before they can run.",
                "Press t to trust all; enter to review hooks; esc to close",
            ],
            ["OpenAI Codex", "› Ask anything", "gpt-5.6 medium · ~/project"],
        ]
    )

    class Pane:
        pane_current_command = "codex"

        def __init__(self) -> None:
            self.sent: list[tuple[str, bool]] = []

        def capture_pane(self) -> list[str]:
            return next(screens)

        def send_keys(self, value: str, enter: bool = True) -> None:
            self.sent.append((value, enter))

    pane = Pane()

    updated = await TmuxManager._watch_codex_startup_screens(
        pane,
        command="codex resume abc",
        poll_interval=0,
        ready_settle_time=0,
    )

    assert updated is False
    assert pane.sent == [("t", False)]


def test_codex_resume_uses_selected_current_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screens = iter(
        [
            ["Starting Codex…"],
            [
                "Choose working directory to resume this session",
                "› 1. Use session directory (/old/project)",
                "  2. Use current directory (/safe/staging/project)",
                "Press enter to continue",
            ],
            ["OpenAI Codex", "›"],
        ]
    )

    class Pane:
        def __init__(self) -> None:
            self.sent: list[tuple[str, bool]] = []

        def capture_pane(self) -> list[str]:
            return next(screens)

        def send_keys(self, value: str, enter: bool = True) -> None:
            self.sent.append((value, enter))

    pane = Pane()
    monkeypatch.setattr("ccbot.tmux_manager.time.sleep", lambda _delay: None)

    accepted = TmuxManager._accept_codex_directory_trust(pane)

    assert accepted is True
    assert pane.sent == [("Down", False), ("", True)]


def test_claude_transcript_converts_to_portable_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = "550e8400-e29b-41d4-a716-446655440000"
    workdir = tmp_path / "project"
    workdir.mkdir()
    project_dir = tmp_path / "claude-projects" / str(workdir).replace("/", "-")
    project_dir.mkdir(parents=True)
    transcript = project_dir / f"{sid}.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [{"type": "text", "text": "Fix the parser"}]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [{"type": "text", "text": "I found the bug."}],
                            "stop_reason": "end_turn",
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    monkeypatch.setattr(config, "claude_projects_path", tmp_path / "claude-projects")
    monkeypatch.setattr(config, "config_dir", tmp_path / "ccbot")
    sess = BotSession(
        id="archive1",
        name="parser",
        workdir=str(workdir),
        claude_session_id=sid,
        backend="claude",
        state="archived",
    )

    context = build_import_context(sess, "codex")

    text = context.read_text()
    assert "Source agent: `claude`" in text
    assert "Target agent: `codex`" in text
    assert "## User\n\nFix the parser" in text
    assert "## Assistant\n\nI found the bug." in text


def test_full_import_context_keeps_all_importable_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = tmp_path / "project"
    workdir.mkdir()
    sid = "550e8400-e29b-41d4-a716-446655440000"
    project_dir = tmp_path / "claude-projects" / str(workdir).replace("/", "-")
    project_dir.mkdir(parents=True)
    transcript = project_dir / f"{sid}.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(
                {
                    "type": "user",
                    "message": {"content": [{"type": "text", "text": text}]},
                }
            )
            for text in ("first turn", "second turn", "last turn")
        )
        + "\n"
    )
    monkeypatch.setattr(config, "claude_projects_path", tmp_path / "claude-projects")
    monkeypatch.setattr(config, "config_dir", tmp_path / "ccbot")
    sess = BotSession(
        id="full-context",
        name="imported",
        workdir=str(workdir),
        claude_session_id=sid,
        backend="claude",
        state="archived",
    )

    context = build_full_import_context(sess, "codex")
    text = context.read_text()

    assert "## User\n\nfirst turn" in text
    assert "## User\n\nsecond turn" in text
    assert "## User\n\nlast turn" in text


@pytest.mark.asyncio
async def test_restore_claude_archive_imports_into_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SessionManager, "_load_state", lambda self: None)
    mgr = SessionManager()
    monkeypatch.setattr(mgr, "save_state", lambda: None)
    mgr.agent_backend = "codex"
    mgr.wait_for_session_map_entry = AsyncMock(return_value=True)  # type: ignore[method-assign]
    mgr.mark_window_starting = MagicMock()  # type: ignore[method-assign]
    monkeypatch.setattr(archive, "session_manager", mgr)
    monkeypatch.setattr(config, "config_dir", tmp_path / "ccbot")
    monkeypatch.setattr(config, "claude_projects_path", tmp_path / "claude-projects")

    sid = "550e8400-e29b-41d4-a716-446655440000"
    workdir = tmp_path / "project"
    workdir.mkdir()
    project_dir = tmp_path / "claude-projects" / str(workdir).replace("/", "-")
    project_dir.mkdir(parents=True)
    (project_dir / f"{sid}.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "message": {"content": [{"type": "text", "text": "Continue me"}]},
            }
        )
        + "\n"
    )
    sess = BotSession(
        id="old",
        name="old-claude",
        workdir=str(workdir),
        claude_session_id=sid,
        backend="claude",
        state="archived",
    )
    mgr.sessions[sess.id] = sess
    captured: dict[str, object] = {}

    async def create_window(*_args, **kwargs):
        captured.update(kwargs)
        ws = mgr.get_window_state("@9")
        ws.session_id = "660e8400-e29b-41d4-a716-446655440000"
        ws.cwd = str(workdir)
        ws.window_name = "project"
        return True, "ok", "project", "@9"

    tmux = MagicMock()
    tmux.create_window = create_window
    tmux.kill_window = AsyncMock()
    monkeypatch.setattr(archive, "tmux_manager", tmux)

    ok, message = await archive.restore_session(MagicMock(), 42, sess)

    assert ok is True
    assert captured["backend"] == "codex"
    assert captured["resume_session_id"] is None
    assert "Continue a session imported from claude" in str(captured["initial_prompt"])
    assert sess.backend == "codex"
    assert sess.claude_session_id == "660e8400-e29b-41d4-a716-446655440000"
    assert sess.imported_from_backend == "claude"
    assert sess.imported_from_session_id == sid
    assert "imported from claude" in message
    mgr.wait_for_session_map_entry.assert_awaited_once_with("@9", timeout=15.0)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_restore_codex_archive_does_not_wait_for_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SessionManager, "_load_state", lambda self: None)
    mgr = SessionManager()
    monkeypatch.setattr(mgr, "save_state", lambda: None)
    mgr.agent_backend = "codex"
    mgr.wait_for_session_map_entry = AsyncMock(return_value=False)  # type: ignore[method-assign]
    mgr.mark_window_starting = MagicMock()  # type: ignore[method-assign]
    monkeypatch.setattr(archive, "session_manager", mgr)

    sid = "550e8400-e29b-41d4-a716-446655440000"
    workdir = tmp_path / "project"
    workdir.mkdir()
    sess = BotSession(
        id="old",
        name="old-codex",
        workdir=str(workdir),
        claude_session_id=sid,
        backend="codex",
        state="archived",
    )
    mgr.sessions[sess.id] = sess

    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": sid}}) + "\n"
    )
    monkeypatch.setattr(config, "session_map_file", tmp_path / "session_map.json")
    monkeypatch.setattr(
        codex_session_io,
        "build_session_file_path",
        lambda _sid, _cwd: rollout,
    )

    tmux = MagicMock()
    tmux.create_window = AsyncMock(return_value=(True, "ok", "project", "@9"))
    monkeypatch.setattr(archive, "tmux_manager", tmux)

    ok, _message = await archive.restore_session(MagicMock(), 42, sess)

    assert ok is True
    mgr.mark_window_starting.assert_called_once_with(  # type: ignore[attr-defined]
        "@9", backend="codex", resume=True, bot=ANY, user_id=42
    )
    mgr.wait_for_session_map_entry.assert_not_awaited()  # type: ignore[attr-defined]
    ws = mgr.get_window_state("@9")
    assert ws.session_id == sid
    assert ws.cwd == str(workdir)
    assert ws.backend == "codex"
    assert ws.transcript_path == str(rollout)
    assert sess.window_id == "@9"
    session_map = json.loads(config.session_map_file.read_text())
    assert session_map["ccbot:@9"] == {
        "session_id": sid,
        "cwd": str(workdir),
        "window_name": "project",
        "backend": "codex",
        "transcript_path": str(rollout),
    }

    await mgr.load_session_map()
    assert mgr.get_window_state("@9").session_id == sid


@pytest.mark.asyncio
@pytest.mark.parametrize("original_state", ["archived", "completed", "lost"])
async def test_published_codex_restore_rolls_back_after_async_startup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    original_state: str,
) -> None:
    monkeypatch.setattr(SessionManager, "_load_state", lambda self: None)
    mgr = SessionManager()
    monkeypatch.setattr(mgr, "save_state", lambda: None)
    mgr.agent_backend = "codex"
    monkeypatch.setattr(archive, "session_manager", mgr)

    sid = "550e8400-e29b-41d4-a716-446655440000"
    workdir = tmp_path / "project"
    workdir.mkdir()
    prior = BotSession(
        id="prior",
        name="prior",
        window_id="@1",
        workdir=str(workdir),
        backend="codex",
        state="active",
    )
    restored = BotSession(
        id="restored",
        name="restored",
        workdir=str(workdir),
        claude_session_id=sid,
        backend="codex",
        state=original_state,  # type: ignore[arg-type]
        created_at=11.0,
        activated_at=15.0,
        lost_at=30.0 if original_state == "lost" else 0.0,
        last_event_at=22.0,
        archived_at=33.0,
        was_lost=original_state == "lost",
    )
    mgr.sessions.update({prior.id: prior, restored.id: restored})
    mgr.active_sessions[42] = prior.id
    mgr.active_sessions_by_node[42] = {"local": prior.id}
    mgr.active_history[42] = ["older"]

    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": sid}}) + "\n"
    )
    monkeypatch.setattr(config, "session_map_file", tmp_path / "session_map.json")
    monkeypatch.setattr(
        codex_session_io,
        "build_session_file_path",
        lambda _sid, _cwd: rollout,
    )

    startup_failure = None

    async def create_window(*_args, **kwargs):
        nonlocal startup_failure
        startup_failure = kwargs["on_startup_failure"]
        return True, "ok", "project", "@9"

    tmux = MagicMock()
    tmux.create_window = create_window
    monkeypatch.setattr(archive, "tmux_manager", tmux)

    ok, _message = await archive.restore_session(MagicMock(), 42, restored)
    assert ok is True
    assert startup_failure is not None
    assert restored.state == "active"
    assert restored.window_id == "@9"

    await startup_failure("@9", RuntimeError("unsupported startup prompt"))

    assert restored.state == original_state
    assert restored.window_id == ""
    assert restored.activated_at == 15.0
    assert restored.lost_at == (30.0 if original_state == "lost" else 0.0)
    assert restored.created_at == 11.0
    assert restored.last_event_at == 22.0
    assert restored.archived_at == 33.0
    assert restored.was_lost is (original_state == "lost")
    assert mgr.active_sessions[42] == prior.id
    assert mgr.active_sessions_by_node[42]["local"] == prior.id
    assert mgr.active_history[42] == ["older"]
    assert "@9" not in mgr.window_states
    session_map = json.loads(config.session_map_file.read_text())
    assert "ccbot:@9" not in session_map


@pytest.mark.asyncio
async def test_codex_picker_description_uses_user_message(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("{}\n")
    session = SimpleNamespace(
        session_id="codex-session",
        summary="investigate archive latency",
        file_path=str(rollout),
    )
    initial = await dir_browser_cb.resolve_session_summaries([session], user_id=42)

    assert initial == {"codex-session": "investigate archive latency"}


def test_codex_rollout_normalizes_text_and_tools() -> None:
    entries = [
        _line("event_msg", {"type": "user_message", "message": "fix it"}),
        _line(
            "response_item",
            {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call-1",
                "arguments": '{"cmd":"pytest"}',
            },
        ),
        _line(
            "response_item",
            {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "all green",
            },
        ),
        _line(
            "event_msg",
            {
                "type": "agent_message",
                "message": "Done.",
                "phase": "final_answer",
            },
        ),
    ]
    parsed, pending = TranscriptParser.parse_entries(entries)
    assert pending == {}
    assert [(item.role, item.content_type) for item in parsed] == [
        ("user", "text"),
        ("assistant", "tool_use"),
        ("assistant", "tool_result"),
        ("assistant", "text"),
    ]
    assert parsed[-1].text == "Done."
    assert parsed[-1].stop_reason == "end_turn"


def test_codex_0147_rollout_normalizes_numbered_message_items() -> None:
    entries = [
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "hidden"}],
                },
            ),
            "ordinal": 1,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Are you there?"}],
                },
            ),
            "ordinal": 2,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Yes."}],
                    "phase": "final_answer",
                },
            ),
            "ordinal": 3,
        },
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert [(item.role, item.text) for item in parsed] == [
        ("user", "Are you there?"),
        ("assistant", "Yes."),
    ]
    assert parsed[-1].stop_reason == "end_turn"


def test_codex_final_answer_strips_internal_memory_citation_block() -> None:
    entries = [
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                "Visible answer.\n\n"
                                "<oai-mem-citation>\n"
                                "<citation_entries>\n"
                                "MEMORY.md:1-2|note=[internal]\n"
                                "</citation_entries>\n"
                                "<rollout_ids>id</rollout_ids>\n"
                                "</oai-mem-citation>"
                            ),
                        }
                    ],
                    "phase": "final_answer",
                },
            ),
            "ordinal": 1,
        }
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert [(item.role, item.text) for item in parsed] == [
        ("assistant", "Visible answer.")
    ]


def test_codex_agent_event_strips_unclosed_memory_citation_tail() -> None:
    entries = [
        _line(
            "event_msg",
            {
                "type": "agent_message",
                "message": "Visible update.\n<oai-mem-citation>internal tail",
                "phase": "final_answer",
            },
        )
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert [(item.role, item.text) for item in parsed] == [
        ("assistant", "Visible update.")
    ]


def test_codex_0147_rollout_skips_injected_user_context() -> None:
    entries = [
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "# AGENTS.md instructions\n<INSTRUCTIONS>hidden</INSTRUCTIONS>",
                        },
                        {
                            "type": "input_text",
                            "text": "<environment_context>hidden</environment_context>",
                        },
                    ],
                },
            ),
            "ordinal": 1,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Fix the card"}],
                },
            ),
            "ordinal": 2,
        },
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert [(item.role, item.text) for item in parsed] == [("user", "Fix the card")]


def test_codex_rollout_skips_subagent_notification_harness_message() -> None:
    entries = [
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                '<subagent_notification>\n{"status":"completed"}'
                                "\n</subagent_notification>"
                            ),
                        }
                    ],
                },
            ),
            "ordinal": 1,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Real prompt"}],
                },
            ),
            "ordinal": 2,
        },
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert [(item.role, item.text) for item in parsed] == [("user", "Real prompt")]


def test_codex_rollout_hides_harness_tool_call_and_its_result() -> None:
    entries = [
        {
            **_line(
                "response_item",
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "harness-call",
                    "input": (
                        "sed -n '1,260p' /Users/artem/.agents/skills/tdd/SKILL.md"
                    ),
                },
            ),
            "ordinal": 1,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "custom_tool_call_output",
                    "call_id": "harness-call",
                    "output": "internal instructions",
                },
            ),
            "ordinal": 2,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "project-call",
                    "input": "pytest -q tests/test_card.py",
                },
            ),
            "ordinal": 3,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "custom_tool_call_output",
                    "call_id": "project-call",
                    "output": "1 passed",
                },
            ),
            "ordinal": 4,
        },
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert len(parsed) == 2
    assert [item.tool_use_id for item in parsed] == ["project-call", "project-call"]
    assert all("internal instructions" not in item.text for item in parsed)


def test_codex_rollout_keeps_structured_tool_output_text() -> None:
    """Real Codex exec output blocks must survive into the card tool result."""
    entries = [
        {
            **_line(
                "response_item",
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "exec-call",
                    "input": (
                        "const r = await tools.exec_command({"
                        + "cmd:"
                        + json.dumps("echo line 1\necho line 2")
                        + ","
                        + 'workdir:"/tmp"}); text(r.output);'
                    ),
                },
            ),
            "ordinal": 1,
        },
        {
            **_line(
                "response_item",
                {
                    "type": "custom_tool_call_output",
                    "call_id": "exec-call",
                    "output": [
                        {
                            "type": "input_text",
                            "text": (
                                "Script completed\nWall time 0.1 seconds\nOutput:\n"
                            ),
                        },
                        {"type": "input_text", "text": "line 1\nline 2\n"},
                    ],
                },
            ),
            "ordinal": 2,
        },
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert len(parsed) == 2
    assert parsed[0].tool_name == "Bash"
    assert "tools.exec_command" not in parsed[0].text
    assert "\\n" not in parsed[0].text
    assert "echo line 1\necho line 2" in parsed[0].text
    assert parsed[1].content_type == "tool_result"
    assert "Script completed" not in parsed[1].text
    assert "Wall time" not in parsed[1].text
    assert "status: completed" in parsed[1].text
    assert "duration: 0.1 s" in parsed[1].text
    assert "output:\nline 1\nline 2" in parsed[1].text
    assert "line 1\nline 2" in parsed[1].text

    from ccbot.handlers.card_event_render import render_event
    from ccbot.handlers.card_events import _apply_tool_result, _build_event
    from ccbot.handlers.card_types import CardState
    from ccbot.session_monitor import NewMessage

    state = CardState()
    for item in parsed:
        event = _build_event(
            NewMessage(
                session_id="s1",
                text=item.text,
                is_complete=False,
                content_type=item.content_type,
                tool_use_id=item.tool_use_id,
                role=item.role,
                tool_name=item.tool_name,
                timestamp=item.timestamp or "",
            )
        )
        if item.content_type == "tool_result":
            assert _apply_tool_result(state, event)
        else:
            state.events.append(event)

    rendered = render_event(state.events[0], in_flight=False, now=1.0)
    assert "\n- - -\n" in rendered
    assert "output:\n  line 1\n  line 2" in rendered

    from ccbot.rich import to_rich_markdown

    rich = to_rich_markdown(rendered)
    assert "<details>" in rich
    assert "tools.exec_command" not in rich
    assert "\\n" not in rich
    assert "\n- - -\n" in rich


def test_codex_exec_wrapper_accepts_real_quoted_cmd_key() -> None:
    entries = [
        {
            **_line(
                "response_item",
                {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "quoted-cmd",
                    "input": (
                        'const r = await tools.exec_command({"cmd":"printf ok",'
                        '"workdir":"/tmp"}); text(r.output);'
                    ),
                },
            ),
            "ordinal": 1,
        }
    ]

    parsed, _pending = TranscriptParser.parse_entries(entries)

    tool = next(item for item in parsed if item.tool_name == "Bash")
    assert "printf ok" in tool.text
    assert "tools.exec_command" not in tool.text


def test_codex_completed_command_without_stdout_is_explicit() -> None:
    from ccbot.transcript_codex import normalize_codex_entry

    normalized = normalize_codex_entry(
        {
            "type": "response_item",
            "timestamp": "2026-09-15T10:00:00Z",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "quiet-call",
                "output": [
                    {
                        "type": "text",
                        "text": "Script completed\nWall time 0.2 seconds\nOutput:\n",
                    }
                ],
            },
        }
    )

    assert normalized is not None
    content = normalized["message"]["content"][0]["content"]
    assert content[0]["text"] == (
        "status: completed\nduration: 0.2 s\noutput: no output"
    )


def test_codex_rollout_keeps_harness_tool_hidden_across_poll_batches() -> None:
    tool_call = {
        **_line(
            "response_item",
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "memory-call",
                "input": "rg ccbot /Users/artem/.codex/memories/MEMORY.md",
            },
        ),
        "ordinal": 1,
    }
    tool_result = {
        **_line(
            "response_item",
            {
                "type": "custom_tool_call_output",
                "call_id": "memory-call",
                "output": "private harness context",
            },
        ),
        "ordinal": 2,
    }

    first, pending = TranscriptParser.parse_entries([tool_call], {})
    second, pending = TranscriptParser.parse_entries([tool_result], pending)

    assert first == []
    assert second == []
    assert pending == {}


def test_shared_parser_boundary_skips_injected_user_text() -> None:
    entries = [
        {
            "type": "user",
            "timestamp": "2026-01-01T00:00:00Z",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": "<subagent_notification>hidden</subagent_notification>",
                    }
                ]
            },
        }
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert parsed == []


def test_codex_0146_unnumbered_message_items_do_not_duplicate_events() -> None:
    entries = [
        _line(
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Done."}],
                "phase": "final_answer",
            },
        ),
        _line(
            "event_msg",
            {
                "type": "agent_message",
                "message": "Done.",
                "phase": "final_answer",
            },
        ),
    ]

    parsed, pending = TranscriptParser.parse_entries(entries)

    assert pending == {}
    assert [(item.role, item.text) for item in parsed] == [("assistant", "Done.")]


def test_codex_pending_prompt_detection_only_matches_bottom_input() -> None:
    pane = "old output\n\n› send the report now\n\n  model · ~/project"
    assert TmuxManager._codex_prompt_contains(pane, "send the report now")
    assert not TmuxManager._codex_prompt_contains(pane, "different prompt")


def test_codex_pending_long_prompt_beyond_twenty_rows_is_detected() -> None:
    text = " ".join(f"word-{i}" for i in range(120))
    wrapped = "\n  ".join(" ".join(text.split()[i : i + 5]) for i in range(0, 120, 5))
    pane = f"old output\n\n› {wrapped}\n\n  model · ~/project"

    assert len(pane.splitlines()) > 20
    assert TmuxManager._codex_prompt_contains(pane, text)


def test_codex_completed_prompt_is_not_treated_as_pending() -> None:
    pane = "› send the report now\n\n• Working (2s)\n"
    assert not TmuxManager._codex_prompt_contains(pane, "send the report now")


@pytest.mark.asyncio
async def test_codex_pending_prompt_retries_until_it_is_submitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = TmuxManager()
    pending = "old output\n\n› a long voice prompt\n\n  model · ~/project"
    manager.capture_pane = AsyncMock(side_effect=[pending, pending, "› "])
    manager.send_keys = AsyncMock(return_value=True)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    assert await manager.ensure_codex_prompt_submitted("@5", "a long voice prompt")
    assert manager.send_keys.await_count == 2
    manager.send_keys.assert_awaited_with("@5", "Enter", enter=False, literal=False)
    assert sleep.await_count == 3


@pytest.mark.asyncio
async def test_codex_pending_prompt_stops_after_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = TmuxManager()
    pending = "› voice prompt\n\n  model · ~/project"
    manager.capture_pane = AsyncMock(return_value=pending)
    manager.send_keys = AsyncMock(return_value=True)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    assert not await manager.ensure_codex_prompt_submitted("@5", "voice prompt")
    assert manager.send_keys.await_count == 3


@pytest.mark.asyncio
async def test_missing_pane_is_not_submission_confirmation(monkeypatch):
    manager = TmuxManager()
    manager.capture_pane = AsyncMock(return_value=None)
    manager.send_keys = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert not await manager.ensure_codex_prompt_submitted("@5", "request")
    manager.send_keys.assert_not_awaited()


@pytest.mark.asyncio
async def test_codex_rollout_discovery_uses_session_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sessions"
    rollout = root / "2026" / "01" / "02" / "rollout-any-name.jsonl"
    rollout.parent.mkdir(parents=True)
    sid = "550e8400-e29b-41d4-a716-446655440000"
    rows = [
        _line("session_meta", {"id": sid, "cwd": str(tmp_path)}),
        _line("event_msg", {"type": "user_message", "message": "hello"}),
        _line(
            "event_msg",
            {"type": "agent_message", "message": "hi", "phase": "final_answer"},
        ),
    ]
    rollout.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    monkeypatch.setattr(config, "codex_sessions_path", root)

    found = await codex_session_io.get_session_direct(sid, str(tmp_path))
    assert found is not None
    assert found.file_path == str(rollout)
    assert found.summary == "hello"


@pytest.mark.asyncio
async def test_codex_rollout_exact_path_survives_resume_in_different_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sessions"
    rollout = root / "2026" / "01" / "02" / "rollout-original.jsonl"
    rollout.parent.mkdir(parents=True)
    original_cwd = tmp_path / "original"
    resumed_cwd = tmp_path / "safe-copy"
    sid = "550e8400-e29b-41d4-a716-446655440000"
    rows = [
        _line("session_meta", {"id": sid, "cwd": str(original_cwd)}),
        _line("event_msg", {"type": "user_message", "message": "history"}),
    ]
    rollout.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    monkeypatch.setattr(config, "codex_sessions_path", root)

    without_path = await codex_session_io.get_session_direct(sid, str(resumed_cwd))
    with_path = await codex_session_io.get_session_direct(
        sid, str(resumed_cwd), rollout
    )

    assert without_path is None
    assert with_path is not None
    assert with_path.file_path == str(rollout)


@pytest.mark.asyncio
async def test_manager_resolves_restored_codex_rollout_by_exact_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SessionManager, "_load_state", lambda self: None)
    mgr = SessionManager()
    monkeypatch.setattr(mgr, "save_state", lambda: None)
    root = tmp_path / "sessions"
    rollout = root / "2026" / "01" / "02" / "rollout-original.jsonl"
    rollout.parent.mkdir(parents=True)
    sid = "550e8400-e29b-41d4-a716-446655440000"
    rollout.write_text(
        json.dumps(_line("session_meta", {"id": sid, "cwd": "/original"})) + "\n"
    )
    monkeypatch.setattr(config, "codex_sessions_path", root)
    state = mgr.get_window_state("@9")
    state.session_id = sid
    state.cwd = "/safe-copy"
    state.backend = "codex"
    state.transcript_path = str(rollout)

    found = await mgr.resolve_session_for_window("@9")

    assert found is not None
    assert found.file_path == str(rollout)
    assert state.session_id == sid
    assert state.cwd == "/safe-copy"


@pytest.mark.asyncio
async def test_codex_archive_renders_final_answer_from_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sessions"
    sid = "550e8400-e29b-41d4-a716-446655440000"
    rollout = root / "2026" / "07" / "31" / f"rollout-{sid}.jsonl"
    rollout.parent.mkdir(parents=True)
    rows = [
        _line("session_meta", {"id": sid, "cwd": str(tmp_path)}),
        _line(
            "event_msg",
            {
                "type": "agent_message",
                "message": "the archived final answer",
                "phase": "final_answer",
            },
        ),
    ]
    rollout.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    monkeypatch.setattr(config, "codex_sessions_path", root)
    sess = BotSession(
        id="archive-codex",
        name="archive",
        backend="codex",
        workdir=str(tmp_path),
        claude_session_id=sid,
        state="archived",
    )

    rendered = await render_archived_card_pages(sess)

    assert rendered is not None
    pages, _ = rendered
    assert "the archived final answer" in pages[-1]


@pytest.mark.asyncio
async def test_archive_restore_rebuilds_live_card_on_existing_carrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ccbot.bot.callbacks import archive as archive_callback

    sess = BotSession(id="restored", name="restored", state="archived")
    query = MagicMock()
    query.data = f"{CB_ARC_RESTORE}{sess.id}"
    query.message.message_id = 77
    query.answer = AsyncMock()
    context = MagicMock()
    context.bot = MagicMock()
    user = MagicMock(id=42)
    paint = AsyncMock()
    reset = MagicMock()
    monkeypatch.setattr(
        archive_callback.session_manager, "get_session", lambda _sid: sess
    )
    monkeypatch.setattr(
        archive_callback.session_manager, "set_last_switcher_msg", MagicMock()
    )
    monkeypatch.setattr(
        archive_callback, "restore_session", AsyncMock(return_value=(True, "ok"))
    )
    monkeypatch.setattr(archive_callback, "paint_card_on_carrier", paint)
    monkeypatch.setattr(archive_callback, "reset_card", reset)

    handled = await archive_callback.handle(query, context, user)
    task = archive_callback._restore_tasks.get((42, sess.id))
    if task is not None:
        await task

    assert handled is True
    reset.assert_called_once_with(42, "restored")
    paint.assert_awaited_once_with(context.bot, 42, sess, 77)


@pytest.mark.asyncio
async def test_tmux_builds_codex_resume_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    trust_started = threading.Event()
    release_trust = threading.Event()

    class Pane:
        def send_keys(self, value: str, enter: bool = True) -> None:
            assert enter is True
            sent.append(value)

    class Window:
        window_id = "@7"
        active_pane = Pane()

        def set_window_option(self, _name: str, _value: str) -> None:
            pass

    class Session:
        def new_window(self, **_kwargs):
            return Window()

    mgr = TmuxManager()
    monkeypatch.setattr(mgr, "get_or_create_session", lambda: Session())

    async def wait_for_trust(_pane: object, **_kwargs: object) -> bool:
        trust_started.set()
        await asyncio.to_thread(release_trust.wait, 2.0)
        return True

    monkeypatch.setattr(mgr, "_watch_codex_startup_screens", wait_for_trust)

    async def no_existing(_name: str):
        return None

    monkeypatch.setattr(mgr, "find_window_by_name", no_existing)
    monkeypatch.setattr(
        config, "codex_command", "/data/data/com.termux/files/usr/bin/codex"
    )
    monkeypatch.setattr(
        config,
        "codex_flags",
        "--dangerously-bypass-approvals-and-sandbox --no-alt-screen",
    )

    ok, _message, _name, wid = await mgr.create_window(
        str(tmp_path),
        resume_session_id="550e8400-e29b-41d4-a716-446655440000",
        backend="codex",
    )
    assert ok is True
    assert wid == "@7"
    assert "CCBOT_AGENT_BACKEND=codex" in sent[0]
    assert f"CCBOT_DIR={config.config_dir}" in sent[0]
    assert "/data/data/com.termux/files/usr/bin/codex" in sent[0]
    assert " resume 550e8400-e29b-41d4-a716-446655440000" in sent[0]
    assert "--resume" not in sent[0]
    # create_window returned even though its startup-prompt worker is still
    # blocked. Trust handling must never hold the Telegram callback open.
    assert await asyncio.to_thread(trust_started.wait, 1.0)
    startup_tasks = tuple(mgr._startup_tasks)
    assert len(startup_tasks) == 1
    assert not startup_tasks[0].done()
    release_trust.set()
    await asyncio.gather(*startup_tasks)


@pytest.mark.asyncio
async def test_cancelled_local_codex_startup_rolls_back_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()

    class Pane:
        def send_keys(self, _value: str, enter: bool = True) -> None:
            pass

    class Window:
        window_id = "@31"
        active_pane = Pane()

        def __init__(self) -> None:
            self.killed = False

        def set_window_option(self, _name: str, _value: str) -> None:
            pass

        def kill(self) -> None:
            self.killed = True

    window = Window()

    class Session:
        def new_window(self, **_kwargs):
            return window

    mgr = TmuxManager()
    monkeypatch.setattr(mgr, "get_or_create_session", lambda: Session())
    monkeypatch.setattr(mgr, "find_window_by_name", AsyncMock(return_value=None))

    async def wait_forever(_pane: object, **_kwargs: object) -> bool:
        started.set()
        await asyncio.Event().wait()
        return False

    monkeypatch.setattr(mgr, "_watch_codex_startup_screens", wait_forever)
    task = asyncio.create_task(
        mgr.create_window(str(tmp_path), backend="codex", wait_for_codex_ready=True)
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert window.killed is True


@pytest.mark.asyncio
async def test_background_codex_startup_failure_notifies_restore_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Pane:
        def send_keys(self, _value: str, enter: bool = True) -> None:
            pass

    class Window:
        window_id = "@32"
        active_pane = Pane()

        def __init__(self) -> None:
            self.killed = False

        def set_window_option(self, _name: str, _value: str) -> None:
            pass

        def kill(self) -> None:
            self.killed = True

    window = Window()

    class Session:
        def new_window(self, **_kwargs):
            return window

    mgr = TmuxManager()
    monkeypatch.setattr(mgr, "get_or_create_session", lambda: Session())
    monkeypatch.setattr(mgr, "find_window_by_name", AsyncMock(return_value=None))

    async def fail_startup(_pane: object, **_kwargs: object) -> bool:
        raise RuntimeError("unsupported startup prompt")

    failure = AsyncMock()
    monkeypatch.setattr(mgr, "_watch_codex_startup_screens", fail_startup)

    ok, _message, _name, wid = await mgr.create_window(
        str(tmp_path),
        backend="codex",
        on_startup_failure=failure,
    )
    assert ok is True
    assert wid == "@32"
    await asyncio.gather(*tuple(mgr._startup_tasks), return_exceptions=True)

    assert window.killed is True
    assert failure.await_count == 1
    assert failure.await_args.args[0] == "@32"
    assert isinstance(failure.await_args.args[1], RuntimeError)


@pytest.mark.asyncio
async def test_tmux_rolls_back_created_window_when_agent_start_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Pane:
        def send_keys(self, _value: str, enter: bool = True) -> None:
            raise RuntimeError("agent launch failed")

    class Window:
        window_id = "@29"
        active_pane = Pane()

        def __init__(self) -> None:
            self.killed = False

        def set_window_option(self, _name: str, _value: str) -> None:
            pass

        def kill(self) -> None:
            self.killed = True

    window = Window()

    class Session:
        def new_window(self, **_kwargs):
            return window

    mgr = TmuxManager()
    monkeypatch.setattr(mgr, "get_or_create_session", lambda: Session())
    monkeypatch.setattr(mgr, "find_window_by_name", AsyncMock(return_value=None))

    ok, message, name, wid = await mgr.create_window(
        str(tmp_path),
        backend="claude",
    )

    assert ok is False
    assert "agent launch failed" in message
    assert name == ""
    assert wid == ""
    assert window.killed is True


@pytest.mark.asyncio
async def test_tmux_start_failure_reports_window_rollback_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Pane:
        def send_keys(self, _value: str, enter: bool = True) -> None:
            raise RuntimeError("agent launch failed")

    class Window:
        window_id = "@30"
        active_pane = Pane()

        def set_window_option(self, _name: str, _value: str) -> None:
            pass

        def kill(self) -> None:
            raise RuntimeError("window rollback failed")

    class Session:
        def new_window(self, **_kwargs):
            return Window()

    mgr = TmuxManager()
    monkeypatch.setattr(mgr, "get_or_create_session", lambda: Session())
    monkeypatch.setattr(mgr, "find_window_by_name", AsyncMock(return_value=None))

    ok, message, _name, _wid = await mgr.create_window(
        str(tmp_path),
        backend="claude",
    )

    assert ok is False
    assert "agent launch failed" in message
    assert "window rollback failed" in message


@pytest.mark.asyncio
async def test_killing_starting_window_stops_watcher_without_failure_callback(
    tmp_path, monkeypatch
):
    started = asyncio.Event()
    stopped = asyncio.Event()
    failure = AsyncMock()
    window = MagicMock(window_id="@startup")
    session = MagicMock()
    session.new_window.return_value = window
    session.windows.get.return_value = window
    mgr = TmuxManager()
    monkeypatch.setattr(mgr, "get_or_create_session", lambda: session)
    monkeypatch.setattr(mgr, "get_session", lambda: session)
    monkeypatch.setattr(mgr, "find_window_by_name", AsyncMock(return_value=None))
    monkeypatch.setattr(mgr, "_kill_grouped_session_for_window", lambda _: None)

    async def watch(*_args, **_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(mgr, "_watch_codex_startup_screens", watch)
    ok, _, _, wid = await mgr.create_window(
        str(tmp_path), backend="codex", on_startup_failure=failure
    )
    assert ok
    await started.wait()
    tasks = tuple(mgr._startup_tasks)
    try:
        assert await mgr.kill_window(wid)
        assert stopped.is_set(), "Startup watcher survived deletion of its window"
        window.kill.assert_called_once()
        failure.assert_not_awaited()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
