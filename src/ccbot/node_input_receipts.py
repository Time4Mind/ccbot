"""Durable receipt for one routed OpenCode input, independent of RPC retries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any

from . import opencode_input, tmux_input_transport
from .opencode_receipt import received
from .opencode_store import database_path, open_store, root_session_id
from .utils import atomic_write_json, ccbot_dir

CAPABILITY = "opencode_input_receipts"
_OPERATIONS = {"send_tracked_input", "check_tracked_input"}


def input_reply(status: str) -> dict[str, Any]:
    return {"ok": status == "confirmed", "delivery": status}


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def dispatch_input(executor: Any, operation: str, payload: dict[str, Any]):
    session_id, text = (str(payload.get(key, "")) for key in ("session_id", "text"))
    if not session_id or not text:
        raise ValueError("session_id and text are required")
    if operation == "send_text":
        return await executor.send_text(session_id=session_id, text=text)
    if operation not in _OPERATIONS or not hasattr(executor, "tracked_input"):
        return input_reply("unavailable")
    return await executor.tracked_input(
        session_id,
        text,
        str(payload.get("delivery_id", "")),
        photo=payload.get("photo") is True,
        check=operation == "check_tracked_input",
    )


class WorkerInputReceiptMixin:
    _find_session: Any
    _bind_transcript: Any

    async def tracked_input(
        self, session_id: str, text: str, delivery_id: str, *, photo: bool, check: bool
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{64}", delivery_id) or text.lstrip().startswith(
            "/"
        ):
            return input_reply("unavailable")
        # A corrupt receipt must not be interpreted as permission to paste again.
        path = ccbot_dir() / "worker-input-receipts" / f"{delivery_id}.json"
        identity = {"session": session_id, "payload": _digest(text), "photo": photo}

        def read() -> dict[str, Any] | None:
            try:
                value = json.loads(path.read_text())
            except FileNotFoundError:
                return None
            if not isinstance(value, dict) or value.get("identity") != identity:
                raise ValueError("input receipt identity mismatch")
            return value

        def save(checkpoint: dict[str, Any], status: str) -> None:
            atomic_write_json(
                path, {"identity": identity, "checkpoint": checkpoint, "status": status}
            )

        def status(record: dict[str, Any]) -> str:
            checkpoint = record["checkpoint"]
            if record["status"] == "confirmed":
                return "confirmed"
            if received(checkpoint, text, photo=photo):
                save(checkpoint, "confirmed")
                return "confirmed"
            return "uncertain"

        try:
            record = read()
            if record is not None:
                return input_reply(await asyncio.to_thread(status, record))
            if check:
                return input_reply("not_sent")
            session = await self._find_session(session_id)
            if session is None or session.backend != "opencode":
                return input_reply("not_sent")
            await self._bind_transcript(session)

            def checkpoint() -> dict[str, Any] | None:
                sid = getattr(session, "provider_session_id", "")
                cwd = str(session.workdir)
                if not sid or root_session_id(sid, cwd) != sid:
                    return None
                db_path = database_path().resolve()
                with open_store(db_path) as db:
                    row = db.execute(
                        "SELECT COALESCE(MAX(rowid),0) FROM message"
                    ).fetchone()
                    return {
                        "db": str(db_path),
                        "session_id": sid,
                        "cwd": cwd,
                        "rowid": row[0],
                    }

            def before_paste(checkpoint: dict[str, Any] | None) -> bool:
                # Runs inside OpenCode's per-window lock. A waiting duplicate
                # checks the durable intent again at the actual paste boundary.
                if (
                    not checkpoint
                    or not checkpoint.get("session_id")
                    or read() is not None
                ):
                    return False
                if checkpoint["session_id"] != getattr(
                    session, "provider_session_id", ""
                ):
                    return False
                save(checkpoint, "uncertain")
                return True

            with opencode_input.record_worker_paste(
                session.window_id, checkpoint, before_paste, photo
            ):
                await tmux_input_transport.send_literal_chunked(
                    session.window_id, text, backend="opencode"
                )
            record = read()
            return input_reply(
                await asyncio.to_thread(status, record)
                if record is not None
                else "not_sent"
            )
        except (KeyError, OSError, ValueError):
            return input_reply("unavailable")


class RemoteInputMixin:
    _request: Any

    async def send_text(
        self, target_node_id: str, session_id: str, text: str
    ) -> dict[str, Any]:
        return await self._request(
            target_node_id, "send_text", {"session_id": session_id, "text": text}
        )

    async def tracked_input(
        self,
        node_id: str,
        routing_id: str,
        text: str,
        delivery_id: str,
        *,
        photo: bool,
        check: bool,
    ) -> dict[str, Any]:
        return await self._request(
            node_id,
            "check_tracked_input" if check else "send_tracked_input",
            {
                "session_id": routing_id,
                "text": text,
                "delivery_id": delivery_id,
                "photo": photo,
            },
            **({"timeout": 1.0} if check else {}),
        )


def delivery_id(request_id: str, routing_id: str) -> str:
    return _digest(json.dumps([request_id, routing_id]))
