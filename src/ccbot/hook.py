"""Hook subcommand for Claude Code and Codex session tracking.

Called by Claude Code's SessionStart hook to maintain a window↔session
mapping in <CCBOT_DIR>/session_map.json. Also provides `--install` to
auto-configure the hook in ~/.claude/settings.json.

This module must NOT import config.py (which requires TELEGRAM_BOT_TOKEN),
since hooks run inside tmux panes where bot env vars are not set.
Config directory resolution uses utils.ccbot_dir() (shared with config.py).

Key functions: hook_main() (CLI entry), _install_hook().
"""

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

logger = logging.getLogger(__name__)

# Validate session_id looks like a UUID
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

_CLAUDE_SETTINGS_FILE = Path.home() / ".claude" / "settings.json"
_CODEX_HOOKS_FILE = Path.home() / ".codex" / "hooks.json"

# The hook command suffix for detection
_HOOK_COMMAND_SUFFIX = "ccbot hook"

# Events this hook handles. SessionStart catches new claude processes;
# UserPromptSubmit self-heals stale session_map.json entries on every
# prompt — robust against /resume / /clear / bot restarts that miss the
# SessionStart firing.
_HOOK_EVENTS: tuple[str, ...] = ("SessionStart", "UserPromptSubmit")


def _opencode_publishes_from_pane(tty: str, publisher: int) -> bool:
    """Only the interactive OpenCode process may publish this pane's binding."""
    if not tty.startswith("/dev/"):
        return False
    snapshot = subprocess.run(
        ["ps", "-t", tty, "-o", "pid=,ppid=,pgid=,tpgid=,comm="],
        capture_output=True,
        text=True,
        timeout=2,
    )
    processes: dict[int, tuple[int, int, int, str]] = {}
    for line in snapshot.stdout.splitlines():
        pid, ppid, group, foreground, command = line.split(None, 4)
        processes[int(pid)] = (
            int(ppid),
            int(group),
            int(foreground),
            Path(command).name,
        )
    if publisher not in processes:
        return False
    parent, group, foreground, executable = processes[publisher]
    if group != foreground:
        return False
    # npm or a shell wrapper can lead the foreground job. Walk back to it:
    # a second OpenCode beneath the first is a tool, even in the same job.
    foreground_seen = publisher == foreground
    while parent in processes:
        foreground_seen |= parent == foreground
        parent, _, _, command = processes.pop(parent)
        if command in (executable, "opencode"):
            return False
    return foreground_seen


def _codex_transcript_matches(path_str: str, session_id: str) -> bool:
    """Only interactive rollouts can own the pane, even with a matching ID."""
    if not path_str:
        return False
    try:
        with Path(path_str).open("r", encoding="utf-8", errors="replace") as handle:
            for _ in range(8):
                line = handle.readline()
                if not line:
                    break
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("type") != "session_meta":
                    continue
                payload = row.get("payload")
                if not isinstance(payload, dict) or payload.get("id") != session_id:
                    return False
                # Older CLI rollouts omitted source. exec and spawned agents
                # inherit TMUX_PANE but never own the interactive session.
                source = payload.get("source")
                return (
                    source in (None, "cli")
                    and payload.get("originator") != "codex_exec"
                )
    except OSError:
        return False
    return False


def _find_ccbot_path() -> str:
    """Find the full path to the ccbot executable.

    Priority:
    1. shutil.which("ccbot") - if ccbot is in PATH
    2. Same directory as the Python interpreter (for venv installs)
    """
    # Try PATH first
    ccbot_path = shutil.which("ccbot")
    if ccbot_path:
        return ccbot_path

    # Fall back to the directory containing the Python interpreter
    # This handles the case where ccbot is installed in a venv
    python_dir = Path(sys.executable).parent
    ccbot_in_venv = python_dir / "ccbot"
    if ccbot_in_venv.exists():
        return str(ccbot_in_venv)

    # Last resort: assume it will be in PATH
    return "ccbot"


def _is_event_installed(settings: dict[str, Any], event: str) -> bool:
    """True iff the ccbot hook command is registered for ``event``.

    Detects both 'ccbot hook' and full paths like '/path/to/ccbot hook'.
    """
    hooks = settings.get("hooks", {})
    entries = hooks.get(event, [])

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        inner_hooks = entry.get("hooks", [])
        for h in inner_hooks:
            if not isinstance(h, dict):
                continue
            cmd = h.get("command", "")
            if cmd == _HOOK_COMMAND_SUFFIX or cmd.endswith("/" + _HOOK_COMMAND_SUFFIX):
                return True
    return False


def _is_hook_installed(settings: dict[str, Any]) -> bool:
    """True iff every event in ``_HOOK_EVENTS`` is registered."""
    return all(_is_event_installed(settings, ev) for ev in _HOOK_EVENTS)


def _install_hook(backend: str = "claude") -> int:
    """Install the ccbot hook into the selected agent's settings.

    Returns 0 on success, 1 on error.
    """
    if backend == "opencode":
        from .opencode_hooks import install_hooks

        return install_hooks(_find_ccbot_path())
    if backend == "zcode":
        from .zcode_hooks import install_hooks

        return install_hooks(_find_ccbot_path())
    settings_file = _CODEX_HOOKS_FILE if backend == "codex" else _CLAUDE_SETTINGS_FILE
    settings_file.parent.mkdir(parents=True, exist_ok=True)

    # Read existing settings
    settings: dict[str, Any] = {}
    if settings_file.exists():
        try:
            settings = json.loads(settings_file.read_text())
        except (json.JSONDecodeError, OSError) as e:
            logger.error("Error reading %s: %s", settings_file, e)
            print(f"Error reading {settings_file}: {e}", file=sys.stderr)
            return 1

    # Per-event idempotent install: skip events already wired up, add the
    # missing ones. This handles upgrade from a SessionStart-only install
    # without duplicating that entry.
    if _is_hook_installed(settings):
        logger.info("Hook already installed in %s", settings_file)
        print(f"Hook already installed in {settings_file}")
        return 0
    missing = [ev for ev in _HOOK_EVENTS if not _is_event_installed(settings, ev)]

    # Find the full path to ccbot
    ccbot_path = _find_ccbot_path()
    hook_command = f"{ccbot_path} hook"
    hook_config = {"type": "command", "command": hook_command, "timeout": 5}
    logger.info("Installing hook command: %s (events=%s)", hook_command, missing)

    if "hooks" not in settings:
        settings["hooks"] = {}
    for event in missing:
        if event not in settings["hooks"]:
            settings["hooks"][event] = []
        settings["hooks"][event].append({"hooks": [hook_config]})

    # Write back
    try:
        settings_file.write_text(
            json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
        )
    except OSError as e:
        logger.error("Error writing %s: %s", settings_file, e)
        print(f"Error writing {settings_file}: {e}", file=sys.stderr)
        return 1

    logger.info("Hook installed successfully in %s", settings_file)
    print(f"Hook installed successfully in {settings_file}")
    return 0


def hook_main() -> None:
    """Process a Claude Code hook event from stdin, or install the hook.

    For UserPromptSubmit specifically, Claude Code interprets stdout as
    text to prepend to the prompt. We therefore guarantee zero stdout
    output on the normal hook path (logger writes to stderr; the
    outer try/except swallows everything so a crash can't leak a
    traceback or block the user's prompt).
    """
    # Configure logging for the hook subprocess (main.py logging doesn't apply here)
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        level=logging.DEBUG,
        stream=sys.stderr,
    )

    parser = argparse.ArgumentParser(
        prog="ccbot hook",
        description="Claude Code session tracking hook",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Install the hook into ~/.claude/settings.json",
    )
    parser.add_argument(
        "--backend",
        choices=("claude", "codex", "zcode", "opencode"),
        default=os.environ.get("CCBOT_AGENT_BACKEND", "claude"),
        help="Agent whose hook configuration should be updated",
    )
    # Parse only known args to avoid conflicts with stdin JSON
    args, _ = parser.parse_known_args(sys.argv[2:])
    if args.backend in ("zcode", "opencode"):
        logging.getLogger().setLevel(logging.WARNING)

    if args.install:
        logger.info("Hook install requested")
        sys.exit(_install_hook(args.backend))

    try:
        if args.backend in ("zcode", "opencode"):
            _process_hook_event(backend=args.backend)
        else:
            _process_hook_event()
    except Exception as e:
        logger.warning("Hook event processing failed: %s", e)
    # Always exit 0: a non-zero exit on UserPromptSubmit blocks the user.


def _process_hook_event(backend: str | None = None) -> None:
    """Read one hook event from stdin and update session_map.json."""
    logger.debug("Processing hook event from stdin")
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError) as e:
        logger.warning("Failed to parse stdin JSON: %s", e)
        return

    session_id = payload.get("session_id", "")
    cwd = payload.get("cwd", "")
    event = payload.get("hook_event_name", "")
    transcript_path = str(payload.get("transcript_path") or "")

    if not session_id or not event:
        logger.debug("Empty session_id or event, ignoring")
        return

    detected_backend = backend or os.environ.get("CCBOT_AGENT_BACKEND", "")
    if not detected_backend:
        detected_backend = (
            "zcode"
            if session_id.startswith("sess_")
            else "codex"
            if "/.codex/" in transcript_path.replace("\\", "/")
            else "claude"
        )
    valid_id = _UUID_RE.fullmatch(session_id)
    if detected_backend == "opencode":
        from .opencode_store import SESSION_ID, root_session_id

        if payload.get("opencode_origin") != "chat.message":
            return
        valid_id = SESSION_ID.fullmatch(session_id)
        if valid_id and root_session_id(session_id, cwd) != session_id:
            return
    if detected_backend == "zcode":
        from .zcode_store import SESSION_ID

        valid_id = SESSION_ID.fullmatch(session_id)
    # Native ZCode IDs retain their sess_ namespace; do not weaken UUID
    # validation for the other backends.
    if not valid_id:
        logger.warning("Invalid session_id format: %s", session_id)
        return

    # Validate cwd is an absolute path (if provided)
    if cwd and not os.path.isabs(cwd):
        logger.warning("cwd is not absolute: %s", cwd)
        return

    if event not in _HOOK_EVENTS:
        logger.debug("Ignoring unsupported event: %s", event)
        return

    # Get tmux session:window key for the pane running this hook.
    # TMUX_PANE is set by tmux for every process inside a pane.
    pane_id = os.environ.get("TMUX_PANE", "")
    if not pane_id:
        logger.warning("TMUX_PANE not set, cannot determine window")
        return

    # Ask tmux for the SESSION GROUP name as well as the session name.
    # When ccbot's local-terminal helper attaches a per-window grouped
    # session (``ccbot-w<wid>``), ``#{session_name}`` resolves to that
    # grouped name — not the source ``ccbot``. ``#{session_group}`` is
    # the canonical name shared by every member of the group, so it
    # always points at the source. Fall back to ``session_name`` only
    # when ``session_group`` is empty (no grouping in play).
    window_format = "#{session_name}:#{session_group}:#{window_id}:#{window_name}"
    if detected_backend == "opencode":
        window_format = "#{pane_tty}|" + window_format
    result = subprocess.run(
        [
            "tmux",
            "display-message",
            "-t",
            pane_id,
            "-p",
            window_format,
        ],
        capture_output=True,
        text=True,
    )
    raw_output = result.stdout.strip()
    if detected_backend == "opencode":
        tty, _, raw_output = raw_output.partition("|")
        if not _opencode_publishes_from_pane(tty, os.getppid()):
            return
    # Expected format: "session_name:session_group:@id:window_name"
    parts = raw_output.split(":", 3)
    if len(parts) < 4:
        logger.warning(
            "Failed to parse session:group:window_id:window_name from tmux "
            "(pane=%s, output=%s)",
            pane_id,
            raw_output,
        )
        return
    raw_session_name, session_group, window_id, window_name = parts
    tmux_session_name = session_group or raw_session_name
    # Key uses window_id for uniqueness
    session_window_key = f"{tmux_session_name}:{window_id}"

    logger.debug(
        "tmux key=%s, window_name=%s, session_id=%s, cwd=%s",
        session_window_key,
        window_name,
        session_id,
        cwd,
    )

    # Read-modify-write with file locking to prevent concurrent hook races
    from .utils import ccbot_dir

    map_file = ccbot_dir() / "session_map.json"
    map_file.parent.mkdir(parents=True, exist_ok=True)

    lock_path = map_file.with_suffix(".lock")
    try:
        with open(lock_path, "w") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            logger.debug("Acquired lock on %s", lock_path)
            try:
                session_map: dict[str, dict[str, str]] = {}
                if map_file.exists():
                    try:
                        session_map = json.loads(map_file.read_text())
                    except (json.JSONDecodeError, OSError):
                        logger.warning(
                            "Failed to read existing session_map, starting fresh"
                        )

                # A nested CLI can lose CCBOT_AGENT_BACKEND and even be
                # misidentified as Claude. Check the owner under the map lock.
                existing = session_map.get(session_window_key)
                if (
                    detected_backend != "opencode"
                    and existing
                    and existing.get("backend") == "opencode"
                ):
                    return
                if detected_backend == "codex" and not _codex_transcript_matches(
                    transcript_path, session_id
                ):
                    logger.warning(
                        "Ignoring non-interactive or mismatched Codex rollout: id=%s path=%s",
                        session_id,
                        transcript_path,
                    )
                    return
                if detected_backend == "opencode":
                    from .opencode_session_io import ensure_projection

                    entries = cast("Mapping[str, object]", session_map)
                    if any(
                        key.rsplit(":", 1)[-1] != window_id
                        and isinstance(entry, dict)
                        and entry.get("backend") == "opencode"
                        and entry.get("session_id") == session_id
                        for key, entry in entries.items()
                    ):
                        logger.warning(
                            "OpenCode session %s is already bound to another window",
                            session_id,
                        )
                        return
                    transcript_path = str(ensure_projection(session_id, cwd))
                if detected_backend == "zcode":
                    from .zcode_session_io import ensure_projection

                    transcript_path = str(ensure_projection(session_id, cwd))
                new_entry = {
                    "session_id": session_id,
                    "cwd": cwd,
                    "window_name": window_name,
                    "backend": detected_backend,
                }
                if transcript_path:
                    new_entry["transcript_path"] = transcript_path

                # Clean up old-format key ("session:window_name") if it exists.
                # Previous versions keyed by window_name instead of window_id.
                old_key = f"{tmux_session_name}:{window_name}"
                removed_old = old_key != session_window_key and old_key in session_map

                # Fast path: UserPromptSubmit fires per-prompt; skip the
                # atomic rewrite when nothing actually changed.
                if session_map.get(session_window_key) == new_entry and not removed_old:
                    logger.debug(
                        "session_map already up-to-date for %s, skipping write",
                        session_window_key,
                    )
                    return

                session_map[session_window_key] = new_entry
                if removed_old:
                    del session_map[old_key]
                    logger.info("Removed old-format session_map key: %s", old_key)

                from .utils import atomic_write_json

                atomic_write_json(map_file, session_map)
                logger.info(
                    "Updated session_map: %s -> session_id=%s, cwd=%s",
                    session_window_key,
                    session_id,
                    cwd,
                )
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)
    except OSError as e:
        logger.error("Failed to write session_map: %s", e)
