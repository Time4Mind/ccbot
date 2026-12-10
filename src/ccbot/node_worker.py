"""Telegram-free tmux executor for remote worker sessions."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import tmux_input_transport
from .codex_startup import (
    CODEX_READY_SETTLE_SECONDS,
    CodexStartupError,
    drive_codex_startup,
)
from .config import config
from .node_inbox import WorkerInboxMixin
from .node_input_receipts import WorkerInputReceiptMixin
from .node_backend_readiness import probe_ready_backends
from .node_history import WorkerHistoryMixin
from .node_worker_events import WorkerEventPollingMixin
from .utils import ccbot_dir

logger = logging.getLogger(__name__)


@dataclass
class _TmuxWorkerSession:
    session_id: str
    window_id: str
    backend: str
    workdir: Path
    transcript_path: Path | None = None
    transcript_offset: int = 0
    pending_tools: dict[str, Any] = field(default_factory=dict)
    recovered: bool = False
    provider_session_id: str = ""
    provider_transcript_path: str = ""
    binding_announced: bool = False
    ignored_provider_session_id: str = ""


class TmuxWorkerExecutor(
    WorkerEventPollingMixin,
    WorkerInboxMixin,
    WorkerHistoryMixin,
    WorkerInputReceiptMixin,
):
    def __init__(
        self,
        *,
        workdir: str | Path,
        tmux_session: str = "ccbot-worker",
        claude_command: str = "claude",
        codex_command: str = "codex",
        zcode_command: str = "zcode",
        zcode_flags: str = "--mode yolo --locale en-US",
        opencode_command: str = "opencode",
        opencode_flags: str = "",
        claude_flags: str = "",
        codex_flags: str = "",
        ready_timeout: float = 120.0,
        codex_update_timeout: float | None = None,
        context_limit_bytes: int = 0,
        reconcile_interval: float = 10.0,
        codex_poll_interval: float = 0.25,
        codex_ready_settle_time: float = CODEX_READY_SETTLE_SECONDS,
    ):
        self._workdir = Path(workdir).expanduser().resolve()
        self._tmux_session = tmux_session
        self._claude_command = claude_command
        self._zcode_command = zcode_command
        self._zcode_flags = zcode_flags
        self._opencode_command = opencode_command
        self._opencode_flags = opencode_flags
        self._codex_command = codex_command
        self._claude_flags = claude_flags
        self._codex_flags = codex_flags
        self._ready_timeout = ready_timeout
        self._codex_update_timeout = (
            config.codex_update_timeout
            if codex_update_timeout is None
            else codex_update_timeout
        )
        self._context_limit_bytes = max(0, context_limit_bytes)
        self._reconcile_interval = max(0.0, reconcile_interval)
        self._codex_poll_interval = max(0.0, codex_poll_interval)
        self._codex_ready_settle_time = max(0.0, codex_ready_settle_time)
        self._last_reconcile_at = time.monotonic()
        self._sessions: dict[str, _TmuxWorkerSession] = {}
        self._startup_windows: dict[str, str] = {}
        self._startup_sessions: dict[str, str] = {}
        self._cancelled_startups: set[str] = set()
        self._backend_probe_at = float("-inf")
        self._backend_probe_configured: tuple[str, ...] | None = None
        self._ready_backend_cache: tuple[str, ...] = ()
        self._event_cursor_for: Callable[[str], int | None] | None = None
        self._ensure_event_cursor: Callable[[str, int], None] | None = None

    async def ready_backends(
        self, configured: tuple[str, ...], *, max_age: float = 60.0
    ) -> tuple[str, ...]:
        now = time.monotonic()
        if (
            configured == self._backend_probe_configured
            and now - self._backend_probe_at < max_age
        ):
            return self._ready_backend_cache
        self._backend_probe_at = now
        self._backend_probe_configured = configured
        self._ready_backend_cache = await probe_ready_backends(
            configured,
            commands=dict(
                claude=self._claude_command,
                codex=self._codex_command,
                zcode=self._zcode_command,
                opencode=self._opencode_command,
            ),
        )
        return self._ready_backend_cache

    def capacity_snapshot(self) -> dict[str, int]:
        return {
            "active_sessions": len(self._sessions),
            "max_sessions": 0,
        }

    def startup_timeouts(self) -> dict[str, float]:
        return {
            "startup_timeout": self._ready_timeout,
            "update_timeout": self._codex_update_timeout,
        }

    async def list_directories(self, *, path: str) -> dict[str, Any]:
        directory = self._resolve_directory(path)
        try:
            entries = await asyncio.to_thread(
                lambda: [
                    entry.name
                    for entry in directory.iterdir()
                    if entry.is_dir()
                    and (not entry.name.startswith(".") or self._show_hidden_dirs())
                ]
            )
        except (OSError, PermissionError) as exc:
            raise ValueError(f"cannot list directory: {directory}") from exc
        entries.sort(key=str.casefold)
        return {"ok": True, "path": str(directory), "directories": entries}

    async def create_directory(self, *, path: str, name: str) -> dict[str, Any]:
        if not self._valid_directory_name(name):
            raise ValueError("invalid directory name")
        parent = self._resolve_directory(path)
        target = (parent / name).resolve()
        if target.parent != parent:
            raise ValueError("directory must remain under the selected path")
        existed = target.exists()
        try:
            await asyncio.to_thread(target.mkdir)
        except FileExistsError:
            if not target.is_dir():
                raise ValueError("path exists and is not a directory") from None
        except OSError as exc:
            raise ValueError(f"cannot create directory: {target}") from exc
        result = await self.list_directories(path=str(target))
        result["existed"] = existed
        return result

    async def create_session(
        self,
        *,
        path: str,
        backend: str,
        name: str,
        startup_id: str = "",
        resume_session_id: str = "",
        source_backend: str = "",
        provider_transcript_path: str = "",
        startup_limits: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        directory = self._resolve_directory(path)
        if backend not in ("claude", "codex", "zcode", "opencode"):
            raise ValueError(f"unsupported backend: {backend}")
        command = self._agent_command(backend)
        deferred_prompt = ""
        if resume_session_id:
            source_backend = source_backend or backend
            transcript_path = await asyncio.to_thread(
                self._restore_transcript_path,
                resume_session_id,
                str(directory),
                source_backend,
                provider_transcript_path,
            )
            if source_backend == backend == "codex":
                from .codex_session_io import stage_session_rollout

                await asyncio.to_thread(
                    stage_session_rollout, transcript_path, resume_session_id
                )
            if source_backend == backend:
                command = self._agent_command(
                    backend, resume_session_id=resume_session_id
                )
            else:
                from .session_import import build_import_context, import_prompt
                from .session_models import Session

                archived = Session(
                    id=resume_session_id,
                    name=name,
                    backend=source_backend,
                    workdir=str(directory),
                    claude_session_id=resume_session_id,
                    provider_transcript_path=provider_transcript_path,
                )
                context_path = await asyncio.to_thread(
                    build_import_context, archived, backend
                )
                deferred_prompt = import_prompt(context_path, source_backend)
                command = self._agent_command(
                    backend,
                    initial_prompt=deferred_prompt,
                )
        result = await self._start_tmux_agent(
            workdir=directory,
            backend=backend,
            name=name,
            command=command,
            **(
                {"initial_prompt": deferred_prompt}
                if backend in ("zcode", "opencode")
                else {}
            ),
            startup_id=startup_id,
            startup_limits=startup_limits,
        )
        if resume_session_id and source_backend == backend:
            restored = self._sessions.get(str(result["target_agent_session_id"]))
            if restored is not None:
                restored.recovered = True
            result["provider_session_id"] = resume_session_id
        return result

    async def resolve_provider_session(
        self, *, path: str, backend: str, session_id: str
    ) -> dict[str, Any]:
        """Recover one legacy routing id only when transcript identity is exact."""
        directory = self._resolve_directory(path)
        live = await self._find_session(session_id)
        if live is not None:
            await self._bind_transcript(live)
            if live.provider_session_id:
                return {
                    "ok": True,
                    "provider_session_id": live.provider_session_id,
                    "transcript_path": live.provider_transcript_path,
                }
        if backend == "codex":
            from .codex_session_io import list_sessions_for_directory
        elif backend == "opencode":
            from .opencode_session_io import list_sessions_for_directory
        elif backend == "zcode":
            from .zcode_session_io import list_sessions_for_directory
        elif backend == "claude":
            from .session_claude_io import list_sessions_for_directory
        else:
            return {"ok": False, "error_code": "unsupported_backend"}
        candidates = await list_sessions_for_directory(str(directory))
        if len(candidates) != 1:
            return {
                "ok": False,
                "error_code": (
                    "ambiguous_transcript" if candidates else "missing_transcript"
                ),
            }
        candidate = candidates[0]
        return {
            "ok": True,
            "provider_session_id": candidate.session_id,
            "transcript_path": candidate.file_path,
        }

    async def start_context_session(
        self,
        *,
        context_path: str,
        backend: str,
        name: str,
        startup_limits: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        result = await self._start_tmux_agent(
            workdir=self._workdir,
            backend=backend,
            name=name,
            command=self._agent_command(backend, context_path),
            **(
                {
                    "initial_prompt": f"Read the complete transferred session context from {context_path}. Continue the conversation from that context."
                }
                if backend in ("zcode", "opencode")
                else {}
            ),
            startup_limits=startup_limits,
        )
        result.update(
            {
                "context_path": context_path,
                "context_error": (
                    "The transferred context exceeds the worker provider limit"
                    if self._context_limit_bytes
                    and Path(context_path).stat().st_size > self._context_limit_bytes
                    else ""
                ),
            }
        )
        return result

    async def _start_tmux_agent(
        self,
        *,
        workdir: Path,
        backend: str,
        name: str,
        initial_prompt: str = "",
        command: str,
        startup_id: str = "",
        session_id: str = "",
        startup_limits: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        if backend not in ("claude", "codex", "zcode", "opencode"):
            raise ValueError(f"unsupported backend: {backend}")
        if backend == "opencode":
            from .opencode_runtime import auth_state

            if not auth_state().configured:
                raise RuntimeError("OpenCode OpenAI subscription is not connected")
        if not self._workdir.is_dir():
            raise ValueError(f"worker workdir does not exist: {self._workdir}")
        if startup_id and startup_id in self._cancelled_startups:
            self._cancelled_startups.discard(startup_id)
            raise RuntimeError("worker session startup was cancelled")
        await self._recover_sessions(reconcile=True)
        await self._ensure_tmux_session()
        window_name = self._safe_window_name(name)
        code, stdout, stderr = await self._run_tmux(
            "new-window",
            "-t",
            self._tmux_session,
            "-P",
            "-F",
            "#{window_id}",
            "-n",
            window_name,
            "-c",
            str(workdir),
        )
        if code != 0:
            raise RuntimeError(stderr.strip() or "tmux new-window failed")
        window_id = stdout.strip()
        if not window_id:
            raise RuntimeError("tmux did not return a window id")
        if startup_id:
            self._startup_windows[startup_id] = window_id
        session_id = session_id or str(uuid.uuid4())
        try:
            if startup_id and startup_id in self._cancelled_startups:
                raise RuntimeError("worker session startup was cancelled")
            for option, value in (
                ("@ccbot_session_id", session_id),
                ("@ccbot_backend", backend),
            ):
                code, _stdout, stderr = await self._run_tmux(
                    "set-option", "-w", "-t", window_id, option, value
                )
                if code != 0:
                    raise RuntimeError(stderr.strip() or "tmux session metadata failed")
            code, _stdout, stderr = await self._run_tmux(
                "send-keys", "-t", window_id, command, "C-m"
            )
            if code != 0:
                raise RuntimeError(stderr.strip() or "tmux send-keys failed")
            if startup_limits is None:
                await self._wait_ready(window_id, backend, command=command)
            else:
                await self._wait_ready(
                    window_id, backend, command=command, startup_limits=startup_limits
                )
            if startup_id and startup_id in self._cancelled_startups:
                raise RuntimeError("worker session startup was cancelled")
            if backend in ("zcode", "opencode") and initial_prompt:
                if not await tmux_input_transport.send_literal_chunked(
                    window_id, initial_prompt, backend=backend
                ):
                    raise RuntimeError(f"Could not submit imported {backend} context")
        except BaseException:
            self._sessions.pop(session_id, None)
            try:
                cleanup_code, _stdout, cleanup_stderr = await self._run_tmux(
                    "kill-window", "-t", window_id
                )
                if cleanup_code != 0:
                    logger.error(
                        "Failed to roll back worker window %s: %s",
                        window_id,
                        cleanup_stderr.strip() or "tmux kill-window failed",
                    )
            except BaseException as cleanup_error:
                logger.error(
                    "Failed to roll back worker window %s: %s",
                    window_id,
                    cleanup_error,
                )
            raise
        finally:
            if startup_id:
                self._startup_windows.pop(startup_id, None)
                self._cancelled_startups.discard(startup_id)
        self._sessions[session_id] = _TmuxWorkerSession(
            session_id=session_id,
            window_id=window_id,
            backend=backend,
            workdir=workdir,
        )
        if startup_id:
            self._startup_sessions[startup_id] = session_id
        return {
            "target_window_id": window_id,
            "target_workdir": str(workdir),
            "target_agent_session_id": session_id,
        }

    async def send_text(self, *, session_id: str, text: str) -> dict[str, Any]:
        session = await self._find_session(session_id)
        if session is None:
            return {"ok": False, "error": "worker session not found"}
        await self._bind_transcript(session)
        ok = await tmux_input_transport.send_literal_chunked(
            session.window_id, text, backend=session.backend
        )
        return {"ok": ok, "error": "" if ok else "tmux input failed"}

    async def send_key(self, *, session_id: str, key: str) -> dict[str, Any]:
        session = await self._find_session(session_id)
        if session is None or not key:
            return {"ok": False, "error": "worker session not found"}
        if session.backend == "zcode" and key in ("Escape", "Esc"):
            from .zcode_runtime import navigation_key

            pane = await self.capture_session(session_id=session_id)
            key = navigation_key(key, pane.get("pane", ""))
        keys = (key,)
        if session.backend == "opencode" and key in ("Escape", "Esc"):
            from .opencode_runtime import navigation_keys

            pane = await self.capture_session(session_id=session_id)
            keys = navigation_keys(key, pane.get("pane", ""))
        code, stderr = 0, ""
        for native_key in keys:
            code, _stdout, stderr = await self._run_tmux(
                "send-keys", "-t", session.window_id, native_key
            )
            if code:
                break
            if len(keys) > 1:
                await asyncio.sleep(0.05)
        return {"ok": code == 0, "error": "" if code == 0 else stderr.strip()}

    async def capture_session(
        self, *, session_id: str, with_ansi: bool = False
    ) -> dict[str, Any]:
        session = await self._find_session(session_id)
        if session is None:
            return {"ok": False, "error": "worker session not found"}
        args = ["capture-pane", "-p"]
        if with_ansi:
            args.append("-e")
        code, stdout, stderr = await self._run_tmux(*args, "-t", session.window_id)
        return {
            "ok": code == 0,
            "pane": stdout if code == 0 else "",
            "error": "" if code == 0 else stderr.strip(),
        }

    async def terminate_session(self, *, session_id: str) -> dict[str, Any]:
        session = await self._find_session(session_id)
        if session is None:
            return {"ok": True}
        code, _stdout, stderr = await self._run_tmux(
            "kill-window", "-t", session.window_id
        )
        if code == 0:
            self._sessions.pop(session_id, None)
            for startup_id, created_session_id in tuple(self._startup_sessions.items()):
                if created_session_id == session_id:
                    self._startup_sessions.pop(startup_id, None)
        return {"ok": code == 0, "error": "" if code == 0 else stderr.strip()}

    async def cancel_session_start(self, *, startup_id: str) -> dict[str, Any]:
        if not startup_id:
            raise ValueError("startup_id is required")
        session_id = self._startup_sessions.pop(startup_id, "")
        if session_id:
            return await self.terminate_session(session_id=session_id)
        self._cancelled_startups.add(startup_id)
        window_id = self._startup_windows.get(startup_id, "")
        if window_id:
            await self._run_tmux("kill-window", "-t", window_id)
        return {"ok": True}

    async def _find_session(self, session_id: str) -> _TmuxWorkerSession | None:
        session = self._sessions.get(session_id)
        if session is None:
            await self._recover_sessions()
            session = self._sessions.get(session_id)
        return session

    async def _recover_sessions(self, *, reconcile: bool = False) -> None:
        code, stdout, _stderr = await self._run_tmux(
            "list-windows",
            "-t",
            self._tmux_session,
            "-F",
            "#{window_id}\t#{@ccbot_session_id}\t#{@ccbot_backend}\t#{pane_current_path}",
        )
        if code != 0:
            if reconcile:
                self._sessions.clear()
            return
        recovered: dict[str, _TmuxWorkerSession] = {}
        for line in stdout.splitlines():
            parts = line.split("\t")
            if len(parts) not in (3, 4):
                continue
            window_id, session_id, backend = parts[:3]
            workdir = parts[3] if len(parts) == 4 else str(self._workdir)
            if (
                not window_id
                or not session_id
                or backend not in ("claude", "codex", "zcode", "opencode")
            ):
                continue
            existing = self._sessions.get(session_id)
            recovered[session_id] = existing or _TmuxWorkerSession(
                session_id=session_id,
                window_id=window_id,
                backend=backend,
                workdir=Path(workdir).expanduser().resolve(),
                recovered=True,
            )
        if reconcile:
            self._sessions = recovered
        else:
            self._sessions.update(recovered)

    async def _ensure_tmux_session(self) -> None:
        code, _stdout, _stderr = await self._run_tmux(
            "has-session", "-t", self._tmux_session
        )
        if code == 0:
            return
        code, _stdout, stderr = await self._run_tmux(
            "new-session",
            "-d",
            "-s",
            self._tmux_session,
            "-c",
            str(self._workdir),
        )
        if code != 0:
            raise RuntimeError(stderr.strip() or "tmux new-session failed")

    def _agent_command(
        self,
        backend: str,
        context_path: str = "",
        *,
        resume_session_id: str = "",
        initial_prompt: str = "",
    ) -> str:
        if backend == "codex":
            command = self._codex_command
            flags = self._codex_flags
        elif backend == "opencode":
            command = self._opencode_command
            flags = self._opencode_flags
        elif backend == "zcode":
            command = self._zcode_command
            flags = self._zcode_flags
        else:
            command = self._claude_command
            flags = self._claude_flags
        home = os.environ.get("HOME") or str(Path.home())
        provider_env = {
            "HOME": home,
            "CODEX_HOME": os.environ.get("CODEX_HOME") or str(Path(home) / ".codex"),
            "CCBOT_CODEX_SESSIONS_PATH": str(config.codex_sessions_path),
            "CCBOT_DIR": str(ccbot_dir()),
            "CCBOT_AGENT_BACKEND": backend,
        }
        for key in (
            "CLAUDE_CONFIG_DIR",
            "CCBOT_CLAUDE_PROJECTS_PATH",
            "ZCODE_DATA_BASE_DIR",
            "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE",
            "ZCODE_SESSION_DB_PATH",
            "OPENCODE_SESSION_DB_PATH",
            "XDG_DATA_HOME",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
        ):
            if value := os.environ.get(key):
                provider_env[key] = value
        parts = [
            "env",
            *(f"{key}={shlex.quote(value)}" for key, value in provider_env.items()),
            command,
        ]
        if flags:
            parts.append(flags)
        if backend == "opencode":
            parts.extend(["--model", shlex.quote(config.opencode_model)])
        if resume_session_id:
            parts.extend(
                ["resume", shlex.quote(resume_session_id)]
                if backend == "codex"
                else ["--session", shlex.quote(resume_session_id)]
                if backend == "opencode"
                else ["--resume", shlex.quote(resume_session_id)]
            )
        if context_path and backend not in ("zcode", "opencode"):
            prompt = (
                "Read the complete transferred session context from "
                f"{context_path}. Continue the conversation from that context."
            )
            parts.append(shlex.quote(prompt))
        if initial_prompt and backend not in ("zcode", "opencode"):
            parts.append(shlex.quote(initial_prompt))
        return " ".join(parts)

    @staticmethod
    def _restore_transcript_path(
        session_id: str,
        workdir: str,
        backend: str,
        provider_transcript_path: str = "",
    ) -> Path:
        from .worker_transcripts import restore_transcript_path

        return restore_transcript_path(
            session_id, workdir, backend, provider_transcript_path
        )

    @staticmethod
    def _valid_directory_name(name: str) -> bool:
        return bool(
            name
            and name not in (".", "..")
            and "/" not in name
            and "\\" not in name
            and "\x00" not in name
        )

    @staticmethod
    def _show_hidden_dirs() -> bool:
        return os.environ.get("CCBOT_SHOW_HIDDEN_DIRS", "").lower() == "true"

    @staticmethod
    def _resolve_directory(path: str) -> Path:
        directory = Path(path).expanduser().resolve() if path else Path.home().resolve()
        if not directory.exists() or not directory.is_dir():
            raise ValueError(f"directory does not exist: {directory}")
        return directory

    async def _wait_ready(
        self,
        window_id: str,
        backend: str,
        *,
        command: str = "",
        startup_limits: dict[str, float] | None = None,
    ) -> None:
        if backend == "codex":
            if not command:
                raise ValueError("Codex startup requires its relaunch command")

            async def capture() -> str:
                code, stdout, stderr = await self._run_tmux(
                    "capture-pane", "-p", "-t", window_id
                )
                if code != 0:
                    raise CodexStartupError(
                        stderr.strip() or "worker Codex pane disappeared"
                    )
                return stdout

            async def current_process() -> str:
                code, stdout, stderr = await self._run_tmux(
                    "display-message",
                    "-p",
                    "-t",
                    window_id,
                    "#{pane_current_command}",
                )
                if code != 0:
                    raise CodexStartupError(
                        stderr.strip() or "worker Codex pane disappeared"
                    )
                return stdout.strip()

            async def send_key(key: str) -> None:
                tmux_key = {"ENTER": "C-m", "DOWN": "Down"}.get(key, key)
                code, _stdout, stderr = await self._run_tmux(
                    "send-keys", "-t", window_id, tmux_key
                )
                if code != 0:
                    raise CodexStartupError(stderr.strip() or "tmux send-keys failed")

            async def relaunch(exact_command: str) -> None:
                code, _stdout, stderr = await self._run_tmux(
                    "send-keys", "-t", window_id, exact_command, "C-m"
                )
                if code != 0:
                    raise CodexStartupError(stderr.strip() or "Codex relaunch failed")

            ready_timeout = self._ready_timeout
            update_timeout = self._codex_update_timeout
            if startup_limits is not None:
                import math

                ready_cap = float(startup_limits["startup_timeout"])
                update_cap = float(startup_limits["update_timeout"])
                if not all(
                    math.isfinite(value) and value > 0
                    for value in (ready_cap, update_cap)
                ):
                    raise ValueError("startup limits must be finite and positive")
                ready_timeout = min(ready_timeout, ready_cap)
                update_timeout = min(update_timeout, update_cap)
            await drive_codex_startup(
                command=command,
                capture=capture,
                current_process=current_process,
                send_key=send_key,
                relaunch=relaunch,
                timeout=ready_timeout,
                update_timeout=update_timeout,
                poll_interval=self._codex_poll_interval,
                ready_settle_time=self._codex_ready_settle_time,
            )
            return

        deadline = asyncio.get_running_loop().time() + self._ready_timeout
        while asyncio.get_running_loop().time() < deadline:
            code, stdout, _stderr = await self._run_tmux(
                "capture-pane", "-p", "-t", window_id
            )
            pane = stdout if code == 0 else ""
            if pane:
                tail = pane.splitlines()[-8:]
                if backend == "opencode":
                    from .opencode_runtime import is_ready

                    if is_ready(pane):
                        return
                elif backend == "zcode":
                    from .zcode_runtime import is_ready

                    if is_ready(pane):
                        return
                elif any(line.lstrip().startswith((">", "❯")) for line in tail):
                    return
            await asyncio.sleep(1.0)
        raise TimeoutError("worker agent did not become ready")

    @staticmethod
    def _safe_window_name(name: str) -> str:
        value = " ".join(name.split()).strip() or "transferred"
        return value[:80]

    @staticmethod
    async def _run_tmux(*args: str) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            "tmux",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        return (
            process.returncode or 0,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )
