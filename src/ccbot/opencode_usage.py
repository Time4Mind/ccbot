"""Report OpenCode's recorded session usage while keeping unknown account quotas unknown."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field, replace

from . import codex_usage
from .codex_auth import cached_chatgpt_account_id
from .opencode_runtime import oauth_account_id

from .opencode_store import open_store

MSK = ZoneInfo("Europe/Moscow")


@dataclass(frozen=True)
class OpenCodeUsageInfo:
    total_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    model: str = ""
    codex_quota: codex_usage.CodexUsageInfo | None = None
    codex_account: str | None = field(default=None, repr=False)
    daily: tuple[tuple[date, int], ...] = ()


def _shared_account() -> str | None:
    account = oauth_account_id()
    return account if account and account == cached_chatgpt_account_id() else None


def shared_quota_for_user(
    user_id: int, usage: OpenCodeUsageInfo
) -> codex_usage.CodexUsageInfo | None:
    """Revalidate the account before displaying a previously fetched quota."""
    from .session import session_manager

    if (
        usage.codex_quota is not None
        and session_manager.get_selected_node_id(user_id) == "local"
        and usage.codex_account == _shared_account()
        and usage.codex_account
    ):
        return usage.codex_quota
    return None


def _daily_usage(sessions: set[tuple[str, str]], now: datetime) -> OpenCodeUsageInfo:
    days = {now.date() - timedelta(days=n): 0 for n in range(3)}
    if not sessions:
        return OpenCodeUsageInfo(daily=tuple(days.items()))
    start = int(
        (
            now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
        ).timestamp()
        * 1000
    )
    end = int(now.timestamp() * 1000)
    roots: dict[str, set[Path]] = {}
    for sid, cwd in sessions:
        roots.setdefault(sid, set()).add(Path(cwd).resolve())
    with open_store() as db:
        for sid, dirs in roots.items():
            owner = db.execute(
                "SELECT directory FROM session WHERE id=?", (sid,)
            ).fetchone()
            if not owner or Path(owner["directory"]).resolve() not in dirs:
                continue
            for record in db.execute(
                "SELECT data FROM message WHERE session_id=? AND time_updated>=?",
                (sid, start),
            ):
                data = json.loads(record["data"])
                completed = (data.get("time") or {}).get("completed")
                if (
                    data.get("role") != "assistant"
                    or not completed
                    or not start <= completed <= end
                ):
                    continue
                tokens = data.get("tokens") or {}
                cache = tokens.get("cache") or {}
                day = datetime.fromtimestamp(completed / 1000, MSK).date()
                days[day] += sum(
                    int(value or 0)
                    for value in (
                        tokens.get("input"),
                        tokens.get("output"),
                        cache.get("read"),
                        cache.get("write"),
                    )
                )
    return OpenCodeUsageInfo(daily=tuple(days.items()))


async def fetch_usage(*, now: datetime | None = None) -> OpenCodeUsageInfo:
    from .session import session_manager

    # Snapshot immutable values on the event loop, not live Session objects.
    sessions = {
        (s.claude_session_id, s.workdir)
        for s in session_manager.sessions.values()
        if s.backend == "opencode" and s.node_id == "local" and s.claude_session_id
    }
    info = await asyncio.to_thread(
        _daily_usage, sessions, now.astimezone(MSK) if now else datetime.now(MSK)
    )
    account = _shared_account()
    if account is None:
        return info
    # A transcript may contain quota from a previous login.
    quota = await codex_usage.fetch_codex_usage(allow_rollout_fallback=False)
    if quota is not None and account == _shared_account():
        return replace(info, codex_quota=quota, codex_account=account)
    return info
