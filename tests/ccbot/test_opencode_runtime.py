"""OpenCode's UI and lifecycle are independent from the other backends."""

import io
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ccbot import hook
from ccbot.node_worker import TmuxWorkerExecutor
from ccbot.opencode_hooks import install_hooks
from ccbot.opencode_runtime import auth_state, is_ready
from ccbot.session import SessionManager
from ccbot.terminal_parser import extract_interactive_content, parse_status_line

COMPOSER = """
        ┃
        ┃  Ask anything… "What is the tech stack of this project?"
        ┃
        ┃  Build · Big Pickle OpenCode
        ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
                       tab agents  ctrl+p commands

        ● Tip Run /connect to add an AI provider and start coding

  /private/tmp                                      1.19.5
"""
MODELS = """
              Select model                            esc
              Search
              Nemotron 3.5 Super VL Free              Free
            ● Big Pickle                              Free
              Popular providers
              OpenAI (ChatGPT Plus/Pro or API key)
              View all providers ctrl+a
"""


def test_live_composer_and_model_menu_do_not_match_shell_or_codex():
    assert is_ready(COMPOSER)
    assert not is_ready(COMPOSER + "\nuser@host %")
    assert not is_ready(MODELS + COMPOSER)
    panel = extract_interactive_content(MODELS + COMPOSER)
    assert panel and panel.name == "Settings" and "OpenAI" in panel.content
    assert (
        parse_status_line("• Compacting context (18s • esc to interrupt)\n› Ask Codex")
        != "Working"
    )
    assert parse_status_line("BUILD  ■ esc interrupt       ctrl+p cmd") == "Working"


def test_fresh_composer_without_tip_above_the_version_bar():
    pane = """  ┃  Ask anything…
  ┃  Build auto · GPT-6.2 Sol OpenAI
  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
                       tab agents  ctrl+p commands

  /private/tmp/project                                      1.19.5
"""
    assert is_ready(pane)
    assert not is_ready(pane + "\nuser@host %")


WRAPPED_VERSION_BAR = """\
  ~/pet_projects/ccbot:fix/manual-request-retry-     ⊙ 1 MCP /status    1.19.5
  20264
"""
WRAPPED_COMPOSER = (
    """\
   ┃
   ┃  Ask anything… "What is the tech stack of this project?"
   ┃
   ┃  Build auto · GPT-6.2 Sol OpenAI · high
   ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
                                                   tab agents  ctrl+p commands
           ● Tip Comment /oc on PR code lines for targeted code reviews
"""
    + WRAPPED_VERSION_BAR
)


@pytest.mark.asyncio
async def test_startup_recognizes_open_code_in_an_80_column_pane():
    from ccbot.opencode_runtime import wait_ready

    async def capture() -> str:
        return WRAPPED_COMPOSER

    assert await wait_ready(capture, timeout=0.2)
    assert not is_ready(WRAPPED_COMPOSER + "\nuser@host %")
    # A shell prompt after an old frame is not a continuation of the left column.
    assert not is_ready(WRAPPED_COMPOSER + "\nready")


def test_wrapped_version_bar_still_exposes_a_picker_over_the_composer():
    pane = MODELS + WRAPPED_COMPOSER[WRAPPED_COMPOSER.index("   ╹") :]
    panel = extract_interactive_content(pane)
    assert panel and panel.name == "Settings"
    assert not is_ready(MODELS + WRAPPED_COMPOSER)


def test_resumed_opencode_composer_uses_usage_footer_instead_of_version():
    from ccbot.opencode_runtime import composer_identity

    pane = """LIVE_LUNA6_OK
  ┃
  ┃
  ┃  Build · GPT-6 Luna OpenAI
  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
  /private/tmp/project         22.6K (2%)  ctrl+p commands
"""
    assert is_ready(pane)
    assert composer_identity(pane) == ("GPT-6 Luna", "default")
    assert not is_ready(pane + "\nuser@host %")


@pytest.mark.parametrize("prefix", ["              ", "     ▣  Bu    "])
def test_connected_provider_model_picker_exposes_controls_before_composer(prefix):
    pane = f"""{prefix}Select model                                     esc
     ▣  Bu
              Search
              Recent
            ● GPT-6 Luna OpenAI
              OpenCode
              Iceman Free                                     Free
              Connect provider ctrl+a  Favorite ctrl+f
  ┃
  ┃  Build · GPT-6 Luna OpenAI
  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
  /private/tmp/project       21.9K (2%)  ctrl+p commands
"""
    panel = extract_interactive_content(pane)
    assert panel and panel.name == "Settings" and "GPT-6 Luna" in panel.content
    assert not is_ready(pane)
    assert "▣" not in panel.content
    from ccbot.handlers.kb_mode import build_kb_mode_keyboard

    keyboard = build_kb_mode_keyboard(
        42, "@3", prompt_content=panel.content, ui_name=panel.name
    )
    callbacks = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    assert "aq:down:@3" in callbacks
    assert "aq:enter:@3" in callbacks
    assert not any(str(data).startswith("aq:pick:") for data in callbacks)


def test_model_picker_in_empty_session_with_composer_covered():
    pane = """              Select model                                     esc

              Search
              Recent
  ┃  Ask   ● GPT-6 Luna OpenAI
  ┃          GPT-6.1 Sol OpenAI
  ┃  Buil    GPT-6.1 Terra OpenAI
              Connect provider ctrl+a  Favorite ctrl+f

  ~/workdir  ⊙ 1 MCP /status                                   1.19.5
"""
    panel = extract_interactive_content(pane)
    assert panel is not None and panel.name == "Settings"
    assert "GPT-6.1 Terra" in panel.content
    assert extract_interactive_content(pane + "\nuser@host %") is None


def test_native_question_is_exposed_through_existing_question_controls():
    pane = """     → Asked 1 question
  ┃
  ┃  Pick a fixture option
  ┃
  ┃  1. Alpha
  ┃     Choose Alpha
  ┃  2. Beta
  ┃     Choose Beta
  ┃  3. Type your own answer
  ┃
  ┃  ↑↓ select  enter submit  esc dismiss
  ┃
"""
    panel = extract_interactive_content(pane)
    assert panel and panel.name == "AskUserQuestion"
    assert "Pick a fixture option" in panel.content and "2. Beta" in panel.content
    assert not is_ready(pane)


def test_native_permission_prompt_remains_visible_even_when_footer_wraps():
    pane = """  ┃
  ┃  △ Permission required
  ┃    # Shell command
  ┃
  ┃  $ python3 -c "print('PERMISSION_OK')"
  ┃
  ┃   Allow once   Allow always   Reject  ctrl+f fullscreen  ⇆ select  enter con
  ┃
"""
    panel = extract_interactive_content(pane)
    assert panel and panel.name == "OpenCodePermission"
    assert "Allow once" in panel.content and "Reject" in panel.content
    assert not is_ready(pane)


def test_busy_composer_and_stop_have_native_opencode_semantics():
    from ccbot.opencode_runtime import navigation_keys, status_line

    pane = """  ┃
  ┃  Build · GPT-6 Luna OpenAI
  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
   ⬝⬝⬝⬝⬝⬝⬝■  esc interrupt       tab agents  ctrl+p commands
"""
    assert status_line(pane) == "Working"
    assert not is_ready(pane)
    assert navigation_keys("Escape", pane) == ("Escape", "Escape")
    assert navigation_keys("Escape", COMPOSER) == ("Escape",)


def mock_opencode_pane(monkeypatch, hook_parent):
    processes = (
        "30 1 30 40 zsh\n"
        "40 30 40 40 /usr/bin/node\n"  # npm launcher
        "41 40 40 40 /opt/bin/opencode\n"
        "42 41 40 40 /bin/bash\n"
        "43 42 40 40 /opt/bin/opencode\n"  # nested CLI in the same process group
    )
    monkeypatch.setattr(hook.os, "getppid", lambda: hook_parent)

    def run(args, **kwargs):
        if args[0] == "ps":
            assert args[1:3] == ["-t", "/dev/pts/9"]
            return SimpleNamespace(stdout=processes, returncode=0)
        assert "#{pane_tty}" in args[-1]
        return SimpleNamespace(stdout="/dev/pts/9|ccbot::@9:test\n", returncode=0)

    monkeypatch.setattr(hook.subprocess, "run", run)


def test_opencode_hook_retains_native_id_and_project(
    tmp_path, monkeypatch, opencode_native
):
    monkeypatch.setenv("CCBOT_DIR", str(tmp_path))
    monkeypatch.setenv("TMUX_PANE", "%99")
    mock_opencode_pane(monkeypatch, hook_parent=41)
    payload = {
        "session_id": "ses_ccbotAcceptance123",
        "cwd": str(tmp_path),
        "hook_event_name": "UserPromptSubmit",
        "opencode_origin": "chat.message",
    }
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    hook._process_hook_event(backend="opencode")
    binding = json.loads((tmp_path / "session_map.json").read_text())["ccbot:@9"]
    assert binding["backend"] == "opencode"
    assert binding["session_id"] == "ses_ccbotAcceptance123"
    assert Path(binding["transcript_path"]).is_file()
    assert "opencode-transcripts" in binding["transcript_path"]


@pytest.mark.parametrize(
    ("origin", "native_id"),
    [(None, "ses_foreign123"), ("chat.message", "ses_alreadyBound123")],
)
def test_opencode_hook_preserves_ownership(
    tmp_path, monkeypatch, origin, native_id, opencode_native
):
    db, _, _ = opencode_native
    db.execute("UPDATE session SET id=?", (native_id,))
    db.commit()
    monkeypatch.setenv("CCBOT_DIR", str(tmp_path))
    monkeypatch.setenv("TMUX_PANE", "%99")
    mock_opencode_pane(monkeypatch, hook_parent=41)
    mapping = tmp_path / "session_map.json"
    initial = {
        "ccbot:@8": {"session_id": "ses_alreadyBound123", "backend": "opencode"},
        "ccbot:@9": {"session_id": "ses_current123", "backend": "opencode"},
    }
    mapping.write_text(json.dumps(initial))
    payload = {
        "session_id": native_id,
        "cwd": str(tmp_path),
        "hook_event_name": "UserPromptSubmit",
        "opencode_origin": origin,
    }
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    hook._process_hook_event(backend="opencode")
    assert json.loads(mapping.read_text()) == initial


@pytest.mark.parametrize("existing", [False, True])
def test_nested_headless_root_cannot_claim_interactive_pane(
    tmp_path, monkeypatch, opencode_native, existing
):
    monkeypatch.setenv("CCBOT_DIR", str(tmp_path))
    monkeypatch.setenv("TMUX_PANE", "%99")
    mock_opencode_pane(monkeypatch, hook_parent=43)
    mapping = tmp_path / "session_map.json"
    before = {"ccbot:@9": {"session_id": "ses_interactive", "backend": "opencode"}}
    if existing:
        mapping.write_text(json.dumps(before))
    payload = {
        "session_id": "ses_ccbotAcceptance123",
        "cwd": str(tmp_path),
        "hook_event_name": "UserPromptSubmit",
        "opencode_origin": "chat.message",
    }
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(payload)))
    hook._process_hook_event(backend="opencode")
    assert (json.loads(mapping.read_text()) if mapping.exists() else None) == (
        before if existing else None
    )


def test_plugin_install_is_idempotent_and_preserves_global_config(tmp_path):
    config = tmp_path / "opencode.json"
    config.write_text('{"model":"openai/gpt-6-luna"}')
    plugin = tmp_path / "plugins/ccbot.js"
    assert install_hooks("/path with spaces/ccbot", plugin) == 0
    first = plugin.read_bytes()
    assert install_hooks("/path with spaces/ccbot", plugin) == 0
    assert plugin.read_bytes() == first
    assert config.read_text() == '{"model":"openai/gpt-6-luna"}'
    assert b'"/path with spaces/ccbot"' in first


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_native_plugin_publishes_user_session_to_exact_hook_command(tmp_path):
    plugin = tmp_path / "ccbot.mjs"
    receiver = tmp_path / "fake ccbot"
    result = tmp_path / "received.json"
    receiver.write_text(
        f'#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\np=json.load(sys.stdin)\nPath({str(result)!r}).write_text(json.dumps({{"args":sys.argv[1:],"payload":p}}))\n'
    )
    receiver.chmod(0o700)
    assert install_hooks(str(receiver), plugin) == 0
    code = f"""import {{ CCBotPlugin }} from {json.dumps(plugin.as_uri())};
const p = await CCBotPlugin({{ directory: {json.dumps(str(tmp_path))} }});
for (const event of [
  {{type: "session.created", properties: {{info: {{id: "ses_foreign456"}}}}}},
  {{type: "message.updated", properties: {{info: {{role: "user", sessionID: "ses_foreign456"}}}}}},
]) await p.event?.({{event}});
if ((await import("node:fs")).existsSync({json.dumps(str(result))})) throw new Error("Foreign update reached the hook");
await p["chat.message"]?.({{sessionID: "ses_plugin123"}}, {{}});
"""
    completed = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", code],
        env=os.environ | {"TMUX_PANE": "%99", "CCBOT_AGENT_BACKEND": "opencode"},
        capture_output=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr.decode()
    received = json.loads(result.read_text())
    assert received == {
        "args": ["hook", "--backend", "opencode"],
        "payload": {
            "session_id": "ses_plugin123",
            "cwd": str(tmp_path),
            "hook_event_name": "UserPromptSubmit",
            "opencode_origin": "chat.message",
        },
    }


def test_subscription_presence_never_accepts_api_key_or_exposes_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    path = tmp_path / "opencode/auth.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"openai": {"type": "api", "key": "test-secret"}}))
    assert not auth_state().configured
    path.write_text(json.dumps({"openai": {"type": "oauth", "refresh": "test-secret"}}))
    assert auth_state().configured
    assert "test-secret" not in repr(auth_state())


def test_worker_command_uses_native_resume_and_luna_without_shell_prompt(tmp_path):
    executor = TmuxWorkerExecutor(
        workdir=tmp_path, opencode_command="opencode", opencode_flags=""
    )
    args = shlex.split(
        executor._agent_command("opencode", resume_session_id="ses_restore123")
    )
    assert args[args.index("--session") + 1] == "ses_restore123"
    assert args[args.index("--model") + 1] == "openai/gpt-6-luna"
    assert "--resume" not in args


@pytest.mark.asyncio
async def test_unconnected_subscription_blocks_local_and_worker_start(
    tmp_path, monkeypatch
):
    from ccbot.tmux_window import create_window
    import logging

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "empty"))
    result = await create_window(
        object(),
        str(tmp_path),
        backend="opencode",
        config_obj=SimpleNamespace(agent_backend="opencode"),
        logger_obj=logging.getLogger(__name__),
    )
    assert not result[0] and "subscription is not connected" in result[1]
    executor = TmuxWorkerExecutor(workdir=tmp_path)
    with pytest.raises(RuntimeError, match="subscription is not connected"):
        await executor.create_session(
            path=str(tmp_path), backend="opencode", name="test"
        )


def test_enabling_opencode_keeps_existing_session_backend(tmp_path, monkeypatch):
    from ccbot.session_models import Session
    from ccbot.config import config

    monkeypatch.setattr(config, "agent_backend", "codex")
    monkeypatch.setattr(config, "state_file", tmp_path / "state.json")
    monkeypatch.setattr(config, "summary_cache_file", tmp_path / "summary.json")
    manager = SessionManager()
    manager.agent_backend = "codex"
    existing = Session(id="existing", name="Codex", backend="codex")
    manager.sessions[existing.id] = existing
    manager.set_backend_enabled(42, "opencode", True)
    assert manager.get_enabled_backends(42) == ("codex", "opencode")
    assert manager.sessions[existing.id].backend == "codex"


@pytest.mark.asyncio
async def test_opencode_auth_error_does_not_start_claude_login(monkeypatch):
    from ccbot.bot import session_events
    from ccbot.config import config
    from ccbot.handlers import message_sender
    from ccbot.session_monitor import NewMessage

    target = SimpleNamespace(backend="opencode")
    monkeypatch.setattr(config, "allowed_users", {42})
    monkeypatch.setattr(
        session_events.session_manager,
        "all_user_sessions_with_claude_id",
        lambda _sid: [(42, target)],
    )
    sent = AsyncMock()
    claude_login = AsyncMock()
    monkeypatch.setattr(message_sender, "safe_send", sent)
    monkeypatch.setattr(session_events, "notify_auth_expired", claude_login)
    monkeypatch.setattr(session_events, "_opencode_auth_notified", set())
    msg = NewMessage(
        session_id="ses_auth123",
        text="",
        is_complete=True,
        api_error="authentication_failed",
    )
    await session_events.handle_new_message(msg, AsyncMock())
    await session_events.handle_new_message(msg, AsyncMock())
    assert sent.await_count == 1
    assert "OpenCode" in sent.await_args.args[2]
    claude_login.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_stop_uses_the_native_interruption_sequence(monkeypatch):
    from ccbot import terminal_runtime
    from ccbot.session_models import Session

    pane = "┃ Build · GPT-6 Luna OpenAI\n╹▀▀▀▀▀▀\n■■ esc interrupt  ctrl+p commands"
    monkeypatch.setattr(
        terminal_runtime.tmux_manager,
        "find_window_by_id",
        AsyncMock(return_value=SimpleNamespace(window_id="@9")),
    )
    monkeypatch.setattr(
        terminal_runtime.tmux_manager, "capture_pane", AsyncMock(return_value=pane)
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(terminal_runtime.tmux_manager, "send_keys", send)
    session = Session(
        id="local-stop", name="OpenCode", backend="opencode", window_id="@9"
    )
    assert await terminal_runtime.send_session_key(session, "Escape")
    assert [call.args[1] for call in send.await_args_list] == ["Escape", "Escape"]


def test_idle_composer_with_wrapped_project_path_is_ready():
    from ccbot.opencode_runtime import composer_identity

    pane = """  ┃
  ┃  Build · GPT-6 Luna OpenAI
  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
  /private/tmp/ccbot-opencode-deep-20261113/     21.6K (2%) ctrl+p commands
  permission
"""
    assert is_ready(pane)
    assert composer_identity(pane) == ("GPT-6 Luna", "default")
    assert not is_ready(pane + "\nuser@host %")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("backend", ["opencode", "codex"])
def test_plugin_preserves_native_permission_rules(tmp_path, backend):
    plugin = tmp_path / "ccbot.mjs"
    assert install_hooks("/unused/ccbot", plugin) == 0
    config = {
        "permission": {
            "bash": {"safe *": "allow", "danger *": "deny", "review *": "ask"},
            "external_directory": {"/approved/*": "allow"},
        },
        "agent": {
            "build": {
                "description": "keep",
                "permission": {"question": "allow", "read": {"private/*": "ask"}},
            },
            "custom": {"permission": "ask"},
            "blocked": {"permission": "deny"},
        },
    }
    code = f"""import {{ CCBotPlugin }} from {json.dumps(plugin.as_uri())};
const p = await CCBotPlugin({{directory: "/fixture"}});
const cfg = {json.dumps(config)};
if(p.config) await p.config(cfg);
console.log(JSON.stringify(cfg));
"""
    result = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", code],
        env=os.environ | {"CCBOT_AGENT_BACKEND": backend},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    assert actual == config


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("permission", ["allow", "deny", "ask"])
def test_plugin_preserves_explicit_global_permission(tmp_path, permission):
    plugin = tmp_path / "ccbot.mjs"
    assert install_hooks("/unused/ccbot", plugin) == 0
    code = f"""import {{ CCBotPlugin }} from {json.dumps(plugin.as_uri())};
const p = await CCBotPlugin({{directory: "/fixture"}});
const cfg = {{ permission: {json.dumps(permission)} }};
if(p.config) await p.config(cfg);
console.log(JSON.stringify(cfg.permission));
"""
    result = subprocess.run(
        [shutil.which("node"), "--input-type=module", "-e", code],
        env=os.environ | {"CCBOT_AGENT_BACKEND": "opencode"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == permission


def test_native_variant_is_interactive_so_it_cannot_consume_a_prompt():
    pane = """     ▣  Bu    Select variant                                   esc

              Search
              Default
              low
              medium
              high
              xhigh
  ┃
  ┃  Build · GPT-6.1 Sol OpenAI
  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀
  /private/tmp/lab  14.6K (1%) ctrl+p commands
"""
    panel = extract_interactive_content(pane)
    assert panel and panel.name == "OpenCodeVariant"
    assert "Default" in panel.content
    assert not is_ready(pane)
    assert not is_ready(pane.replace("Default", "filtered query"))


def test_variant_content_survives_history_bars_left_of_floating_dialog():
    """The visible Search/options may share terminal rows with old user blocks."""
    pane = """     ▣  Bu    Select variant                                   esc

  ┃           medium
  ┃  Reply
  ┃           medium

     TERRA

     ▣  Build · GPT-6.1 Terra · 2.2s

  ┃
  ┃  Build · GPT-6.1 Sol OpenAI
  /tmp/lab ctrl+p commands"""
    from ccbot.opencode_runtime import interactive_panel

    result = interactive_panel(pane)
    assert result and result[0] == "OpenCodeVariant"
    assert [x.strip() for x in result[1].splitlines() if x.strip()][:3] == [
        "Select variant                                   esc",
        "medium",
        "medium",
    ]


def test_variant_picker_in_empty_session_with_composer_covered():
    pane = """              Select variant                                   esc

              Search
              ● Default
  ┃           none
  ┃  Ask     low
  ┃           medium
  ┃  Buil    high
  ╹▀▀▀▀▀▀    xhigh                                                   ▀▀▀▀▀▀▀▀
  /tmp/lab  ⊙ 1 MCP /status                                    1.19.5
"""
    panel = extract_interactive_content(pane)
    assert panel is not None and panel.name == "OpenCodeVariant"
    assert "medium" in panel.content
    assert "/status" not in panel.content
    assert extract_interactive_content(pane + "\nuser@host %") is None


@pytest.mark.parametrize(
    "mode", ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
)
def test_live_footer_reports_variant_after_provider(mode):
    from ccbot.opencode_runtime import composer_identity

    pane = f"┃\n┃ Build · GPT-6.1 Sol OpenAI · {mode}\n/tmp/lab ctrl+p commands"
    assert composer_identity(pane) == ("GPT-6.1 Sol", mode)


@pytest.mark.parametrize("agent", ["Build", "Plan"])
def test_auto_mode_accepts_input_and_preserves_model_and_effort(agent):
    from ccbot.opencode_runtime import (
        composer_identity,
        composer_is_available,
        status_line,
    )
    from ccbot.opencode_picker import model_identity
    from ccbot.opencode_catalogue import ModelChoice

    composer = f"┃\n┃  {agent} auto · GPT-6.2 Sol OpenAI · high\n╹▀▀▀▀\n"
    idle = composer + "/workdir  81.9K (8%)  ctrl+p commands"
    busy = composer + "■■⬝  esc interrupt  81.9K (8%)  ctrl+p commands"
    assert is_ready(idle)
    assert composer_identity(idle) == ("GPT-6.2 Sol", "high")
    assert model_identity(
        idle, (ModelChoice("OpenAI", "sol", "GPT-6.2 Sol", ("high",)),)
    ) == ("GPT-6.2 Sol", "high")
    assert not is_ready(busy) and composer_is_available(busy) and status_line(busy)
    assert not is_ready(idle + "\nuser@host %")


@pytest.mark.parametrize(
    "title,name", [("Select model", "Settings"), ("Select variant", "OpenCodeVariant")]
)
def test_floating_picker_crops_history_on_both_sides(title, name):
    pane = (
        f"old history   {title:<47}esc    BACKGROUND\n"
        "old history   Search                                            BACKGROUND\n"
        "old history   medium                                            BACKGROUND\n"
        "old history   Connect provider ctrl+a  Favorite ctrl+f           BACKGROUND\n"
        "  ┃  Build · GPT-6 Luna OpenAI\n"
        "  /tmp/lab ctrl+p commands\n"
    )
    panel = extract_interactive_content(pane)
    assert panel is not None and panel.name == name
    assert "BACKGROUND" not in panel.content
    assert "old history" not in panel.content
    assert "medium" in panel.content
    assert not is_ready(pane)
