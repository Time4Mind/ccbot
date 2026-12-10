from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ccbot.node_agent import NodeAgent
from ccbot.node_history import WorkerHistoryMixin
from ccbot.node_inbox import WorkerInboxMixin
from ccbot.node_runtime import RemoteNodeRuntime, connect_leader_rpc
from ccbot.node_transport import RelayServer, connect_relay
from ccbot.session_models import Session
from ccbot.transfer_models import SessionTransfer


class RecordingExecutor(WorkerInboxMixin, WorkerHistoryMixin):
    def __init__(self, workdir: Path) -> None:
        self.started: list[dict[str, str]] = []
        self.sent: list[tuple[str, str]] = []
        self.workdir = workdir
        self.transcript_path: Path | None = None

    async def _find_session(self, session_id: str):
        if session_id != "worker-session":
            return None
        return SimpleNamespace(
            window_id="@1",
            backend="codex",
            workdir=self.workdir,
            transcript_path=self.transcript_path,
        )

    async def _bind_transcript(self, _session):
        return None

    async def start_context_session(self, **kwargs):
        self.started.append(kwargs)
        return {
            "ok": True,
            "target_window_id": "@worker:1",
            "target_workdir": "/worker",
            "target_agent_session_id": "worker-session",
        }

    async def send_text(self, *, session_id: str, text: str):
        self.sent.append((session_id, text))
        return {"ok": True}


class EventExecutor:
    def __init__(self) -> None:
        self.polls = 0

    async def poll_events(self):
        self.polls += 1
        if self.polls == 1:
            return [
                {
                    "event_type": "session_message",
                    "session_id": "worker-session",
                    "role": "assistant",
                    "text": "relay answer",
                }
            ]
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize("photo", [False, True])
async def test_worker_late_input_receipt_survives_restart(tmp_path, monkeypatch, photo):
    from ccbot import input_recovery, opencode_input, tmux_input_transport
    from ccbot.bot._messages_shared import _send_with_delivery_proof
    from ccbot.node_input_receipts import CAPABILITY, delivery_id
    from ccbot.node_models import Node
    from ccbot.session import session_manager
    from ccbot.node_worker import TmuxWorkerExecutor

    db_path = tmp_path / "messages.db"
    monkeypatch.setenv("CCBOT_DIR", str(tmp_path))
    monkeypatch.setenv("OPENCODE_SESSION_DB_PATH", str(db_path))
    with sqlite3.connect(db_path) as db:
        db.executescript("""
            CREATE TABLE session(id TEXT, directory TEXT, title TEXT, parent_id TEXT, time_updated INT);
            CREATE TABLE message(id TEXT, session_id TEXT, time_created INT, time_updated INT, data TEXT);
            CREATE TABLE part(id TEXT, message_id TEXT, session_id TEXT, time_created INT, time_updated INT, data TEXT);
        """)
        db.execute(
            "INSERT INTO session VALUES ('ses_probe', ?, 'probe', NULL, 0)",
            (str(tmp_path),),
        )

    class Worker(TmuxWorkerExecutor):
        async def _find_session(self, session_id):
            if session_id == "route":
                return SimpleNamespace(
                    window_id="@7",
                    backend="opencode",
                    provider_session_id="ses_probe",
                    workdir=tmp_path,
                )

        async def _bind_transcript(self, session):
            pass

        async def ready_backends(self, configured, **kwargs):
            return configured

        async def poll_events(self):
            return []

    paste = []

    async def send(wid, text, ready):
        if not ready():
            raise opencode_input.PasteNotSent()
        paste.append(text)
        return True

    monkeypatch.setattr(tmux_input_transport, "_send_opencode_input", send)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(opencode_input, "composer_is_available", lambda pane: True)
    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value="pane"))
    monkeypatch.setattr(opencode_input, "ACK_TIMEOUT", 0.02)
    relay = RelayServer(
        credentials={"leader": "test-leader", "worker": "test-worker"},
        leader_id="leader",
    )
    await relay.start("127.0.0.1", 0)
    rpc = await connect_leader_rpc(
        host="127.0.0.1", port=relay.port, leader_id="leader", secret="test-leader"
    )

    async def worker():
        transport = await connect_relay(
            "127.0.0.1",
            relay.port,
            node_id="worker",
            role="worker",
            secret="test-worker",
            leader_id="leader",
        )
        agent = NodeAgent(
            transport,
            Worker(workdir=tmp_path),
            context_dir=tmp_path / "ctx",
            node_id="worker",
            backends=("opencode",),
        )
        return transport, asyncio.create_task(agent.run())

    async def stop(transport, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await transport.close()

    route = RemoteNodeRuntime(rpc)
    text = "caption\n\n.ccbot-inbox/test.jpg" if photo else "late prompt"
    identifier = delivery_id("42:123", "route")
    journal = input_recovery.InputRecovery(tmp_path / "leader.json")
    journal.bot = AsyncMock()
    journal.bot.send_message.return_value = SimpleNamespace(message_id=500)
    owner = Session(
        id="probe",
        name="probe",
        backend="opencode",
        node_id="worker",
        state="active",
        window_id="worker::@7",
        worker_session_id="route",
        claude_session_id="ses_probe",
    )
    record = input_recovery.InputRequest(
        "42:123", 42, 123, owner.id, owner.window_id, "photo" if photo else "text", {}
    )
    journal.records[record.id] = record
    monkeypatch.setattr(input_recovery, "input_recovery", journal)
    monkeypatch.setattr(session_manager, "sessions", {owner.id: owner})
    monkeypatch.setattr(
        session_manager,
        "nodes",
        {
            "worker": Node(
                id="worker",
                display_name="probe",
                state="ready",
                last_seen_at=time.time(),
                capabilities={CAPABILITY: True},
            )
        },
    )
    monkeypatch.setattr("ccbot.transfer_runtime.get_node_runtime", lambda _: route)

    async def processor(_update, _context, wid):
        return (await journal.submit(wid, text, owner, _send_with_delivery_proof))[0]

    transport, task = await worker()
    try:

        async def attempt(*, check=False):
            return (
                await route.tracked_input(
                    "worker", "route", text, identifier, photo=photo, check=check
                )
            )["delivery"]

        assert await attempt(check=True) == "not_sent"
        assert not await journal.run(record.id, processor, None, None, owner.window_id)
        assert record.state == "unknown"
        await journal.deliver_notice(record)
        assert record.notice_id == 500
        await stop(transport, task)
        transport, task = await worker()
        assert (
            await attempt() == "uncertain"
        )  # New RPC after restart cannot paste again.
        with sqlite3.connect(db_path) as db:
            db.execute(
                "INSERT INTO message VALUES ('m1', 'ses_probe', 1, 1, ?)",
                (json.dumps({"role": "user"}),),
            )
            db.execute(
                "INSERT INTO part VALUES ('p1','m1','ses_probe',1,1,?)",
                (json.dumps({"type": "text", "text": text}),),
            )
        assert await attempt(check=True) == "confirmed"
        await journal.deliver_notice(record)
        assert record.confirmed and journal.resolved_notices[0]["notice_id"] == 500
        assert await attempt() == "confirmed"
        assert paste == [text]
    finally:
        await stop(transport, task)
        await rpc.close()
        await relay.close()


@pytest.mark.asyncio
async def test_worker_event_is_applied_and_acked_across_real_relay(tmp_path: Path):
    server = RelayServer(
        credentials={"leader": "leader-secret", "worker-a": "worker-secret"},
        leader_id="leader",
    )
    await server.start("127.0.0.1", 0)
    leader_rpc = None
    worker_transport = None
    worker_task: asyncio.Task[None] | None = None
    applied = asyncio.Event()
    handled: list[str] = []

    async def handle_event(message):
        if message.kind != "event":
            return
        handled.append(str((message.payload or {}).get("text", "")))
        applied.set()

    try:
        leader_rpc = await connect_leader_rpc(
            host="127.0.0.1",
            port=server.port,
            leader_id="leader",
            secret="leader-secret",
            event_handler=handle_event,
            event_state_path=tmp_path / "leader-events.json",
        )
        worker_transport = await connect_relay(
            "127.0.0.1",
            server.port,
            node_id="worker-a",
            role="worker",
            secret="worker-secret",
            leader_id="leader",
        )
        executor = EventExecutor()
        agent = NodeAgent(
            worker_transport,
            executor,
            context_dir=tmp_path / "worker-contexts",
            node_id="worker-a",
            display_name="Worker A",
            backends=("codex",),
        )
        worker_task = asyncio.create_task(agent.run())

        await asyncio.wait_for(applied.wait(), timeout=2)
        while agent._event_pump.pending:
            await asyncio.sleep(0.01)

        assert handled == ["relay answer"]
        assert executor.polls >= 1
        assert not agent._event_pump.pending
    finally:
        if worker_task is not None:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        if worker_transport is not None:
            await worker_transport.close()
        if leader_rpc is not None:
            await leader_rpc.close()
        await server.close()


@pytest.mark.asyncio
async def test_context_transfer_crosses_real_relay_and_worker_agent(tmp_path: Path):
    server = RelayServer(
        credentials={"leader": "leader-secret", "worker-a": "worker-secret"},
        leader_id="leader",
    )
    await server.start("127.0.0.1", 0)
    leader_rpc = None
    worker_transport = None
    worker_task: asyncio.Task[None] | None = None
    try:
        leader_rpc = await connect_leader_rpc(
            host="127.0.0.1",
            port=server.port,
            leader_id="leader",
            secret="leader-secret",
        )
        worker_transport = await connect_relay(
            "127.0.0.1",
            server.port,
            node_id="worker-a",
            role="worker",
            secret="worker-secret",
            leader_id="leader",
        )
        executor = RecordingExecutor(tmp_path / "worker-project")
        executor.workdir.mkdir()
        agent = NodeAgent(
            worker_transport,
            executor,
            context_dir=tmp_path / "worker-contexts",
            node_id="worker-a",
            display_name="Worker A",
            backends=("codex",),
        )
        worker_task = asyncio.create_task(agent.run())

        context_path = tmp_path / "context.md"
        context_path.write_text("full transferred context", encoding="utf-8")
        source = Session(
            id="source",
            name="Transferred task",
            backend="claude",
            node_id="local",
        )
        transfer = SessionTransfer(
            id="transfer",
            source_session_id=source.id,
            source_node_id="local",
            target_node_id="worker-a",
            target_backend="codex",
            context_path=str(context_path),
        )

        runtime = RemoteNodeRuntime(leader_rpc, chunk_size=4)
        result = await runtime.start_context_transfer(
            transfer=transfer,
            source=source,
            user_id=42,
            bot=SimpleNamespace(),
        )

        assert result.target_agent_session_id == "worker-session"
        assert executor.started[0]["backend"] == "codex"
        assert Path(executor.started[0]["context_path"]).read_text(
            encoding="utf-8"
        ) == ("full transferred context")

        update = SimpleNamespace(message=SimpleNamespace(text="continue"))
        assert await result.delivery(update, SimpleNamespace())
        assert executor.sent == [("worker-session", "continue")]
        uploaded = await runtime.upload_inbox_file(
            "worker-a", "worker-session", "../../photo.jpg", b"image-bytes"
        )
        worker_file = executor.workdir / uploaded["relative_path"]
        assert worker_file.read_bytes() == b"image-bytes"
        assert worker_file.name.endswith("-photo.jpg")

        artifact = executor.workdir / "result.zip"
        artifact.write_bytes(b"worker-output")
        downloaded = await runtime.download_session_file(
            "worker-a", "worker-session", str(artifact)
        )
        assert downloaded == {
            "ok": True,
            "name": "result.zip",
            "content": b"worker-output",
        }
        streamed = io.BytesIO()
        stream_result = await runtime.download_session_file_to(
            "worker-a",
            "worker-session",
            str(artifact),
            streamed,
            expected_size=len(b"worker-output"),
        )
        assert stream_result["name"] == "result.zip"
        assert streamed.getvalue() == b"worker-output"

        executor.transcript_path = executor.workdir / "session.jsonl"
        executor.transcript_path.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "worker history"}],
                        "stop_reason": "end_turn",
                    },
                    "timestamp": "2026-09-21T10:00:01Z",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        history = await runtime.seed_session_history("worker-a", "worker-session", 20)
        assert history["ok"] is True
        assert [entry["text"] for entry in history["entries"]] == ["worker history"]
    finally:
        if leader_rpc is not None:
            await leader_rpc.close()
        if worker_transport is not None:
            await worker_transport.close()
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        await server.close()


@pytest.mark.asyncio
async def test_inspect_retries_after_legacy_worker_is_replaced(tmp_path: Path):
    server = RelayServer(
        credentials={"leader": "leader-secret", "worker-a": "worker-secret"},
        leader_id="leader",
    )
    await server.start("127.0.0.1", 0)
    leader_rpc = await connect_leader_rpc(
        host="127.0.0.1",
        port=server.port,
        leader_id="leader",
        secret="leader-secret",
    )
    runtime = RemoteNodeRuntime(leader_rpc)
    worker_transport = None
    worker_task = None
    try:
        worker_transport = await connect_relay(
            "127.0.0.1",
            server.port,
            node_id="worker-a",
            role="worker",
            secret="worker-secret",
            leader_id="leader",
        )
        legacy = SimpleNamespace()
        legacy_agent = NodeAgent(
            worker_transport,
            legacy,
            context_dir=tmp_path / "legacy-contexts",
            node_id="worker-a",
        )
        worker_task = asyncio.create_task(legacy_agent.run())

        unsupported = await runtime.inspect_session("worker-a", "worker-session")
        assert unsupported["ok"] is False
        assert "inspect_session" in unsupported["error"]

        await worker_transport.close()
        worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)

        worker_transport = await connect_relay(
            "127.0.0.1",
            server.port,
            node_id="worker-a",
            role="worker",
            secret="worker-secret",
            leader_id="leader",
        )
        executor = RecordingExecutor(tmp_path / "worker-project")
        executor.workdir.mkdir()
        updated_agent = NodeAgent(
            worker_transport,
            executor,
            context_dir=tmp_path / "updated-contexts",
            node_id="worker-a",
        )
        worker_task = asyncio.create_task(updated_agent.run())

        inspected = await runtime.inspect_session("worker-a", "worker-session")
        assert inspected == {
            "ok": True,
            "found": True,
            "window_id": "@1",
            "workdir": str(executor.workdir),
            "backend": "codex",
        }
    finally:
        await leader_rpc.close()
        if worker_transport is not None:
            await worker_transport.close()
        if worker_task is not None and not worker_task.done():
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        await server.close()
