"""Tmux window creation and agent startup orchestration.

This module builds Claude/Codex commands, creates the libtmux window, and
handles known Codex startup screens. ``TmuxManager`` remains the public API and
passes its patchable dependencies into these helpers explicitly.
"""

from __future__ import annotations

import asyncio
import logging
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .codex_startup import CODEX_READY_SETTLE_SECONDS, drive_codex_startup


_CODEX_STARTUP_POLL_SECONDS = 0.25
StartupFailureHandler = Callable[[str, BaseException], Awaitable[None]]


async def wait_for_codex_startup(manager: Any, window_id: str) -> bool:
    """Keep sends gated until this window's startup screen watcher finishes."""
    task = manager._startup_tasks_by_window.get(window_id)
    if task is None:
        return True
    try:
        # The task result says whether Codex updated, not whether it is ready.
        # Successful completion proves readiness in both cases; failures raise.
        await task
        return True
    except Exception:
        # The watcher has already run its rollback callback.
        return False
    finally:
        if manager._startup_tasks_by_window.get(window_id) is task:
            manager._startup_tasks_by_window.pop(window_id, None)


def handle_codex_startup_screen(
    pane: object,
    *,
    trust_prompt: str,
    trust_yes: str,
    logger_obj: logging.Logger,
) -> tuple[bool, bool]:
    """Handle one captured startup screen.

    Returns ``(acted, terminal)``. Terminal means the normal Codex input
    is ready or the pane can no longer be inspected.
    """
    capture = getattr(pane, "capture_pane", None)
    send_keys = getattr(pane, "send_keys", None)
    if not callable(capture) or not callable(send_keys):
        return False, True
    try:
        lines = capture()
        text = "\n".join(lines) if isinstance(lines, list) else str(lines)
    except Exception:
        return False, True
    if trust_prompt in text and trust_yes in text:
        send_keys("", enter=True)
        logger_obj.info("Accepted Codex directory trust prompt")
        return True, False
    if (
        "Choose working directory to resume this session" in text
        and "1. Use session directory" in text
        and "2. Use current directory" in text
        and "Press enter to continue" in text
    ):
        send_keys("Down", enter=False)
        send_keys("", enter=True)
        logger_obj.info("Selected current directory for Codex resume")
        return True, False
    return False, "OpenAI Codex" in text and "›" in text


def accept_codex_directory_trust(
    pane: object,
    *,
    sleep: Any,
    handler: Any,
) -> bool:
    """Synchronously handle known prompts (small helper/test surface).

    Codex can show this before its normal input box even in full-access
    mode. The bot already owns the selected working directory, so leaving
    the TUI blocked here makes Telegram input appear broken. A resumed
    rollout can also remember a different directory; in that case choose
    the current directory that the user selected for this bot session.
    Poll briefly because the Node wrapper needs a moment to draw prompts.
    """
    accepted = False
    for _ in range(30):
        sleep(_CODEX_STARTUP_POLL_SECONDS)
        acted, terminal = handler(pane)
        accepted = accepted or acted
        if terminal:
            return accepted
    return accepted


async def watch_codex_startup_screens(
    pane: object,
    *,
    command: str,
    timeout: float,
    update_timeout: float = 900.0,
    to_thread: Any,
    poll_interval: float = _CODEX_STARTUP_POLL_SECONDS,
    ready_settle_time: float = CODEX_READY_SETTLE_SECONDS,
) -> bool:
    """Drive the same bounded Codex lifecycle used by remote workers."""
    capture_pane = getattr(pane, "capture_pane", None)
    send_keys = getattr(pane, "send_keys", None)
    if not callable(capture_pane) or not callable(send_keys):
        raise RuntimeError("Codex pane cannot be inspected or controlled")

    async def capture() -> str:
        lines = await to_thread(capture_pane)
        return "\n".join(lines) if isinstance(lines, list) else str(lines)

    async def current_process() -> str:
        def read_live_process() -> str:
            # libtmux panes cache attributes. This pane was captured before
            # Codex was sent to the shell, so its original command can remain
            # "zsh" even while the live pane is running node/npm.
            refresh = getattr(pane, "refresh", None)
            if callable(refresh):
                refresh()
            return str(getattr(pane, "pane_current_command", ""))

        return await to_thread(read_live_process)

    async def send_key(key: str) -> None:
        if key == "DOWN":
            await to_thread(send_keys, "Down", enter=False)
        elif key == "ENTER":
            await to_thread(send_keys, "", enter=True)
        else:
            await to_thread(send_keys, key, enter=False)

    async def relaunch(exact_command: str) -> None:
        await to_thread(send_keys, exact_command, enter=True)

    result = await drive_codex_startup(
        command=command,
        capture=capture,
        current_process=current_process,
        send_key=send_key,
        relaunch=relaunch,
        timeout=timeout,
        update_timeout=update_timeout,
        poll_interval=poll_interval,
        ready_settle_time=ready_settle_time,
    )
    return result.updated


async def create_window(
    manager: Any,
    work_dir: str,
    window_name: str | None = None,
    start_claude: bool = True,
    resume_session_id: str | None = None,
    backend: str | None = None,
    initial_prompt: str | None = None,
    wait_for_codex_ready: bool = False,
    on_startup_failure: StartupFailureHandler | None = None,
    *,
    config_obj: Any,
    logger_obj: logging.Logger,
) -> tuple[bool, str, str, str]:
    """Create a new tmux window and optionally start the configured agent.

    Args:
        work_dir: Working directory for the new window
        window_name: Optional window name (defaults to directory name)
        start_claude: Whether to start claude command
        resume_session_id: If set, append --resume <id> to claude command
    Returns:
        Tuple of (success, message, window_name, window_id)
    """
    # Validate directory first
    path = Path(work_dir).expanduser().resolve()
    selected_backend = backend or config_obj.agent_backend
    if selected_backend not in ("claude", "codex", "zcode", "opencode"):
        return False, f"Unsupported agent backend: {selected_backend}", "", ""
    if selected_backend == "opencode":
        from .opencode_runtime import auth_state

        if not auth_state().configured:
            return False, "OpenCode OpenAI subscription is not connected", "", ""
    if not path.exists():
        return False, f"Directory does not exist: {work_dir}", "", ""
    if not path.is_dir():
        return False, f"Not a directory: {work_dir}", "", ""

    # Create window name, adding suffix if name already exists
    final_window_name = window_name if window_name else path.name

    # Check for existing window name
    base_name = final_window_name
    counter = 2
    while await manager.find_window_by_name(final_window_name):
        final_window_name = f"{base_name}-{counter}"
        counter += 1

    # Create window in thread
    created_pane: object | None = None
    created_window: Any | None = None
    created_command = ""

    def _create_and_start() -> tuple[bool, str, str, str]:
        nonlocal created_command, created_pane, created_window
        session = manager.get_or_create_session()
        window: Any | None = None
        try:
            # Create new window
            window = session.new_window(
                window_name=final_window_name,
                start_directory=str(path),
            )
            if window is None:
                raise RuntimeError("tmux did not return the created window")
            created_window = window

            wid = window.window_id or ""

            # Prevent Claude Code from overriding window name
            window.set_window_option("allow-rename", "off")

            # Start Claude Code if requested
            if start_claude:
                pane = window.active_pane
                if pane:
                    created_pane = pane
                    if selected_backend == "codex":
                        cmd = config_obj.codex_command
                        if config_obj.codex_flags:
                            cmd = f"{cmd} {config_obj.codex_flags}"
                        if resume_session_id:
                            cmd = f"{cmd} resume {shlex.quote(resume_session_id)}"
                    elif selected_backend == "opencode":
                        cmd = config_obj.opencode_command
                        cmd = f"{cmd} --model {shlex.quote(config_obj.opencode_model)}"
                        if config_obj.opencode_flags:
                            cmd = f"{cmd} {config_obj.opencode_flags}"
                        if resume_session_id:
                            cmd = f"{cmd} --session {shlex.quote(resume_session_id)}"
                    elif selected_backend == "zcode":
                        cmd = config_obj.zcode_command
                        if config_obj.zcode_flags:
                            cmd = f"{cmd} {config_obj.zcode_flags}"
                        if resume_session_id:
                            cmd = f"{cmd} --resume {shlex.quote(resume_session_id)}"
                    else:
                        cmd = config_obj.claude_command
                        if config_obj.claude_flags:
                            cmd = f"{cmd} {config_obj.claude_flags}"
                        if resume_session_id:
                            cmd = f"{cmd} --resume {shlex.quote(resume_session_id)}"
                    if initial_prompt and selected_backend not in ("zcode", "opencode"):
                        cmd = f"{cmd} {shlex.quote(initial_prompt)}"
                    # Identify the runtime so Claude (via the
                    # output-format guidance in CLAUDE.md) can
                    # tailor its replies to the Telegram surface AND
                    # know *which* bot / device hosts the session —
                    # useful when the user runs multiple ccbot
                    # deployments (e.g. Mac + arm64 box).
                    env_prefix = (
                        "CCBOT_INTERFACE=telegram "
                        f"CCBOT_AGENT_BACKEND={selected_backend} "
                        f"CCBOT_DIR={shlex.quote(str(config_obj.config_dir))}"
                    )
                    if config_obj.bot_username:
                        env_prefix += f" CCBOT_BOT_USERNAME={shlex.quote(config_obj.bot_username)}"
                    if config_obj.host_label:
                        env_prefix += (
                            f" CCBOT_HOST={shlex.quote(config_obj.host_label)}"
                        )
                    if config_obj.is_sandbox:
                        cmd = f"IS_SANDBOX=1 {env_prefix} {cmd}"
                    else:
                        cmd = f"{env_prefix} {cmd}"
                    created_command = cmd
                    pane.send_keys(cmd, enter=True)

            logger_obj.info(
                "Created window '%s' (id=%s) at %s",
                final_window_name,
                wid,
                path,
            )
            return (
                True,
                f"Created window '{final_window_name}' at {path}",
                final_window_name,
                wid,
            )

        except Exception as e:
            message = f"Failed to create window: {e}"
            logger_obj.error(message)
            if window is not None:
                failed_wid = window.window_id or final_window_name
                try:
                    window.kill()
                    logger_obj.info(
                        "Rolled back window %s after agent startup failure",
                        failed_wid,
                    )
                except Exception as cleanup_error:
                    logger_obj.error(
                        "Failed to roll back window %s: %s",
                        failed_wid,
                        cleanup_error,
                    )
                    message += f"; failed to roll back window: {cleanup_error}"
            return False, message, "", ""

    result = await asyncio.to_thread(_create_and_start)
    if (
        result[0]
        and selected_backend in ("codex", "zcode", "opencode")
        and created_pane is not None
    ):

        async def _drive_and_rollback_on_failure() -> bool:
            try:
                if selected_backend == "opencode":
                    from .opencode_runtime import wait_ready

                    async def capture_opencode() -> str:
                        return await manager.capture_pane(result[3]) or ""

                    await wait_ready(capture_opencode)
                    if initial_prompt and not await manager.send_keys(
                        result[3], initial_prompt, backend="opencode"
                    ):
                        raise RuntimeError("Could not submit imported OpenCode context")
                    return True
                if selected_backend == "zcode":
                    from .zcode_runtime import wait_ready

                    async def capture() -> str:
                        return await manager.capture_pane(result[3]) or ""

                    await wait_ready(capture)
                    if initial_prompt and not await manager.send_keys(
                        result[3], initial_prompt, backend="zcode"
                    ):
                        raise RuntimeError("Could not submit imported ZCode context")
                    return True
                return await manager._watch_codex_startup_screens(
                    created_pane, command=created_command
                )
            except BaseException as startup_error:
                if (
                    isinstance(startup_error, asyncio.CancelledError)
                    and manager._startup_tasks_by_window.get(result[3])
                    is not asyncio.current_task()
                ):
                    # kill_window owns intentional deletion and has detached
                    # this watcher. Do not report it as a failed startup.
                    raise
                if created_window is not None:
                    try:
                        await asyncio.to_thread(created_window.kill)
                    except Exception as cleanup_error:
                        logger_obj.error(
                            "Failed to roll back Codex window %s: %s",
                            result[3],
                            cleanup_error,
                        )
                if on_startup_failure is not None and result[3]:
                    try:
                        await on_startup_failure(result[3], startup_error)
                    except Exception as callback_error:
                        logger_obj.exception(
                            "Codex startup rollback callback failed for %s: %s",
                            result[3],
                            callback_error,
                        )
                raise

        task = asyncio.create_task(
            _drive_and_rollback_on_failure(),
            name=f"codex-startup-trust:{result[3]}",
        )
        manager._startup_tasks.add(task)
        manager._startup_tasks_by_window[result[3]] = task

        def _finish_startup_task(done: asyncio.Task[bool]) -> None:
            manager._startup_tasks.discard(done)
            try:
                done.result()
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger_obj.warning("Codex startup prompt handler failed: %s", e)

        task.add_done_callback(_finish_startup_task)
        if wait_for_codex_ready:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                manager._startup_tasks_by_window.pop(result[3], None)
                raise
            except Exception as exc:
                manager._startup_tasks_by_window.pop(result[3], None)
                return False, f"Failed to start Codex: {exc}", "", ""
            manager._startup_tasks_by_window.pop(result[3], None)
    return result
