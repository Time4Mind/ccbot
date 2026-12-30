"""OpenCode must accept each queued prompt once while Stop stays available."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest

from ccbot import tmux_input_transport
from ccbot.tmux_manager import TmuxManager

IDLE = "  ┃\n  ┃  Build · GPT-6 Luna OpenAI\n  /tmp/lab  24K (2%)  ctrl+p commands\n"
BUSY = IDLE.rsplit("  /tmp", 1)[0] + "  ■⬝⬝  esc interrupt  24K (2%) ctrl+p commands\n"
BLOCKED = (
    "  ┃  △ Permission required\n"
    "  ┃  Approve terminal command\n"
    "  ┃  Allow once   Allow always   Reject\n"
    "  ┃\n"
)


@pytest.mark.asyncio
async def test_opencode_long_unicode_is_one_literal_paste(monkeypatch):
    from ccbot import opencode_input

    calls = []

    async def run(*args, input_bytes=None):
        calls.append((args, input_bytes))
        return 0, b""

    async def submit(_window, _text, send):
        return await send(lambda: True)

    monkeypatch.setattr(opencode_input, "submit", submit)
    monkeypatch.setattr(tmux_input_transport, "_run_tmux", run)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    text = "first\n" + "абв🙂" * 350 + "\nlast"
    assert await tmux_input_transport.send_literal_chunked(
        "@7", text, backend="opencode"
    )
    loads = [data for args, data in calls if args[0] == "load-buffer"]
    assert loads == [text.encode("utf-8")]
    assert len([args for args, _ in calls if args[0] == "paste-buffer"]) == 1


@pytest.fixture
def native_input(tmp_path, monkeypatch):
    from ccbot.config import config

    db = sqlite3.connect(tmp_path / "opencode.db")
    db.executescript("""
        CREATE TABLE session(id TEXT PRIMARY KEY, directory TEXT, title TEXT,
            parent_id TEXT, time_updated INTEGER);
        CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT,
            time_created INTEGER, time_updated INTEGER, data TEXT);
        CREATE TABLE part(id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
            time_created INTEGER, time_updated INTEGER, data TEXT);
    """)
    db.execute("INSERT INTO session VALUES ('ses_input', '/tmp/lab','test',NULL,1)")
    db.commit()
    monkeypatch.setenv("CCBOT_DIR", str(tmp_path))
    monkeypatch.setenv("OPENCODE_SESSION_DB_PATH", str(tmp_path / "opencode.db"))
    (tmp_path / "session_map.json").write_text(
        json.dumps(
            {
                f"{config.tmux_session_name}:@7": {
                    "backend": "opencode",
                    "session_id": "ses_input",
                    "cwd": "/tmp/lab",
                }
            }
        )
    )
    yield db
    db.close()


@pytest.mark.asyncio
async def test_opencode_permission_keeps_prompt_waiting_and_allows_stop(
    native_input, monkeypatch
):
    idle = asyncio.Event()
    capture_seen = asyncio.Event()

    async def process(*args, **kwargs):
        if "capture-pane" in args:
            capture_seen.set()
            output = IDLE if idle.is_set() else BLOCKED
        else:
            output = "opencode"
        return SimpleNamespace(
            returncode=0, communicate=AsyncMock(return_value=(output.encode(), b""))
        )

    async def paste(window, text, before_paste):
        assert before_paste()
        assert idle.is_set(), (
            "second request pasted while OpenCode shows an approval dialog"
        )
        now = int(time.time() * 1000)
        native_input.execute(
            "INSERT INTO message VALUES ('m1','ses_input',?,?,?)",
            (now, now, json.dumps({"role": "user"})),
        )
        native_input.execute(
            "INSERT INTO part VALUES ('p1','m1','ses_input',?,?,?)",
            (now, now, json.dumps({"type": "text", "text": text})),
        )
        native_input.commit()
        return True

    monkeypatch.setattr(tmux_input_transport.asyncio, "create_subprocess_exec", process)
    raw = AsyncMock(side_effect=paste)
    monkeypatch.setattr(tmux_input_transport, "_send_opencode_input", raw)
    manager = TmuxManager()

    async def locked(window, text, enter, literal, *, backend):
        if literal:
            return await tmux_input_transport.send_literal_chunked(
                window, text, backend=backend
            )
        return True

    monkeypatch.setattr(manager, "_send_keys_locked", locked)
    task = asyncio.create_task(
        manager.send_keys("@7", "follow-up\n🙂", backend="opencode")
    )
    try:
        await asyncio.sleep(0.05)
        raw.assert_not_awaited()
        # A queued prompt must not hold the keyboard/navigation lock.
        assert await asyncio.wait_for(
            manager.send_keys(
                "@7", "Escape", enter=False, literal=False, backend="opencode"
            ),
            0.1,
        )
        idle.set()
        assert await asyncio.wait_for(task, 2)
        raw.assert_awaited_once_with("@7", "follow-up\n🙂", ANY)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_old_matching_prompt_never_acknowledges_a_new_send(
    native_input, monkeypatch
):
    from ccbot import opencode_input

    native_input.execute(
        "INSERT INTO message VALUES ('old','ses_input',1,1,?)",
        (json.dumps({"role": "user"}),),
    )
    native_input.execute(
        "INSERT INTO part VALUES ('old-part','old','ses_input',1,1,?)",
        (json.dumps({"type": "text", "text": "same prompt"}),),
    )
    native_input.execute(
        "INSERT INTO message VALUES ('done','ses_input',3,3,?)",
        (json.dumps({"role": "assistant", "time": {"completed": 2}}),),
    )
    native_input.commit()
    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=IDLE))
    monkeypatch.setattr(opencode_input, "ACK_TIMEOUT", 0.01)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(tmux_input_transport, "_send_opencode_input", send)
    assert not await tmux_input_transport.send_literal_chunked(
        "@7", "same prompt", backend="opencode"
    )
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_unready_or_dead_opencode_never_receives_queued_text(
    native_input, monkeypatch
):
    from ccbot import opencode_input

    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=BLOCKED))
    monkeypatch.setattr(opencode_input, "READY_TIMEOUT", 0.01)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=False)
    )
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(tmux_input_transport, "_send_opencode_input", send)
    assert not await tmux_input_transport.send_literal_chunked(
        "@7", "queued text", backend="opencode"
    )
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["wait", "exit", "restart", "photo", "photo_inbox"]
)
async def test_opencode_fifo_waits_past_readiness_deadline_or_reports_exit(
    native_input, monkeypatch, tmp_path, scenario
):
    from telegram import Update

    from ccbot import input_recovery, opencode_input
    from ccbot.bot import _messages_shared, inbound, input_feedback
    from ccbot.inbound_queue import enqueue_inbound, shutdown_inbound_queues
    from ccbot.session import Session, session_manager

    recovery = input_recovery.InputRecovery(tmp_path / "inputs.json")
    exits = scenario == "exit"
    first_payload = {
        "photo": ".ccbot-inbox/queued.jpg",
        "photo_inbox": "Посмотри фото\n\n.ccbot-inbox/queued.jpg",
    }.get(scenario, "first")
    recovery.bot = AsyncMock()
    recovery.bot.defaults = None
    recovery.bot.send_message.return_value.message_id = 500
    session = Session(id="s1", name="test", window_id="@7", backend="opencode")
    monkeypatch.setattr(input_recovery, "input_recovery", recovery)
    monkeypatch.setattr(session_manager, "get_session", lambda _: session)
    monkeypatch.setattr(session_manager, "find_session_by_window", lambda _: session)
    monkeypatch.setattr(session_manager, "is_window_starting", lambda _: False)
    monkeypatch.setattr(session_manager, "touch_session", lambda _: None)
    monkeypatch.setattr(
        _messages_shared, "_voice_transcript_checkpoint", lambda _: None
    )
    monkeypatch.setattr(opencode_input, "READY_TIMEOUT", 0.01)
    monkeypatch.setattr(opencode_input, "ACK_TIMEOUT", 0.5)
    ready = asyncio.Event()
    captures = asyncio.Queue()

    async def process_running(_window, *, backend):
        entry = recovery.current()
        return not exits or entry is None or entry.message_id != 1

    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", process_running
    )

    async def capture(_window):
        entry = recovery.current()
        assert entry is not None
        if entry.message_id == 1:
            captures.put_nowait(None)
        return IDLE if ready.is_set() else BLOCKED

    async def paste(_window, text, before_paste):
        assert before_paste()
        assert ready.is_set()
        if scenario == "photo" and text == first_payload:
            record_image(native_input, "photo", first_payload)
            return True
        sequence = 1 if text == first_payload else 2
        moment = 2 * sequence - 1
        native_input.execute(
            "INSERT INTO message VALUES (?, 'ses_input', ?, ?, ?)",
            (f"m{sequence}", moment, moment, json.dumps({"role": "user"})),
        )
        native_input.execute(
            "INSERT INTO part VALUES (?, ?, 'ses_input', ?, ?, ?)",
            (
                f"p{sequence}",
                f"m{sequence}",
                moment,
                moment,
                json.dumps({"type": "text", "text": text}),
            ),
        )
        native_input.execute(
            "INSERT INTO message VALUES (?, 'ses_input', ?, ?, ?)",
            (
                f"a{sequence}",
                moment + 1,
                moment + 1,
                json.dumps(
                    {
                        "role": "assistant",
                        "time": {"completed": moment + 1},
                        "finish": "stop",
                    }
                ),
            ),
        )
        native_input.commit()
        return True

    send = AsyncMock(side_effect=paste)
    monkeypatch.setattr(opencode_input, "_capture", capture)
    monkeypatch.setattr(tmux_input_transport, "_send_opencode_input", send)

    async def sender(wid, text, _session):
        accepted = await tmux_input_transport.send_literal_chunked(
            wid, text, backend="opencode"
        )
        return accepted, "Sent" if accepted else "tmux input failed"

    delivered_second = asyncio.Event()

    async def processor(update, _, wid):
        accepted, _ = await recovery.submit(wid, update.message.text, session, sender)
        if update.message.message_id == 2 and accepted:
            delivered_second.set()
        return accepted

    def admit(message_id, text):
        update = Update.de_json(
            {
                "update_id": message_id,
                "message": {
                    "message_id": message_id,
                    "date": 1,
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 42, "is_bot": False, "first_name": "Probe"},
                    "text": text,
                },
            },
            None,
        )
        kind = "photo" if message_id == 1 and scenario.startswith("photo") else "text"
        request = recovery.admit(update, kind, session)
        assert request is not None
        receipt = enqueue_inbound(
            42,
            "@7",
            update,
            None,
            kind=kind,
            processor=processor,
            recovery_id=request.id,
        )
        return request, receipt.completion

    try:
        first, first_completion = admit(1, first_payload)
        second, second_completion = admit(2, "second")
        await asyncio.wait_for(captures.get(), 1)
        if exits:
            assert not await asyncio.wait_for(first_completion, 1)
            await recovery.deliver_notice(first)
            recovery.bot.send_message.assert_awaited_once()
            notice = recovery.bot.send_message.await_args.kwargs
            assert notice["reply_parameters"].message_id == 1
            assert "Запрос не отправлен" in notice["text"]
        else:
            # The second poll occurs after the old readiness deadline.
            await asyncio.wait_for(captures.get(), 1)
            assert not first_completion.done() and not second_completion.done()
            assert first.state == "prepared"
            recovery.bot.send_message.assert_not_awaited()
        assert native_input.execute("SELECT count(*) FROM part").fetchone()[0] == 0

        if scenario == "restart":
            await shutdown_inbound_queues()
            bot = recovery.bot
            recovery = input_recovery.InputRecovery(recovery.path)
            monkeypatch.setattr(input_recovery, "input_recovery", recovery)
            monkeypatch.setattr(inbound, "_run_text", processor)
            monkeypatch.setattr(
                input_feedback, "refresh_request_status", AsyncMock(return_value=True)
            )
            ready.set()
            recovery.start(SimpleNamespace(bot=bot))
            await asyncio.wait_for(delivered_second.wait(), 2)
            assert not recovery.records
            bot.send_message.assert_not_awaited()
        else:
            ready.set()
            if not exits:
                assert await asyncio.wait_for(first_completion, 2)
            assert await asyncio.wait_for(second_completion, 2)
            assert second.confirmed
        if scenario.startswith("photo"):
            assert first.confirmed and second.confirmed
            assert [c.args[1] for c in send.await_args_list] == [
                first_payload,
                "second",
            ]
            recovery.bot.send_message.assert_not_awaited()
            if scenario == "photo":
                return
        parts = native_input.execute("SELECT data FROM part ORDER BY time_created")
        assert [json.loads(data)["text"] for (data,) in parts] == (
            ["second"] if exits else [first_payload, "second"]
        )
    finally:
        await shutdown_inbound_queues()
        await recovery.shutdown()


@pytest.mark.asyncio
async def test_open_composer_accepts_followup_during_active_tool(
    native_input, monkeypatch
):
    from ccbot import opencode_input

    native_input.execute(
        "INSERT INTO message VALUES ('first','ses_input',1,1,?)",
        (json.dumps({"role": "user"}),),
    )
    native_input.execute(
        "INSERT INTO message VALUES ('running','ses_input',2,2,?)",
        (json.dumps({"role": "assistant", "parentID": "first"}),),
    )
    native_input.execute(
        "INSERT INTO part VALUES ('tool','running','ses_input',2,2,?)",
        (json.dumps({"type": "tool", "state": {"status": "running"}}),),
    )
    native_input.commit()
    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=BUSY))
    monkeypatch.setattr(opencode_input, "READY_TIMEOUT", 0.01)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )

    async def paste(_window, text, before_paste):
        assert before_paste()
        native_input.execute(
            "INSERT INTO message VALUES ('follow-up','ses_input',3,3,?)",
            (json.dumps({"role": "user"}),),
        )
        native_input.execute(
            "INSERT INTO part VALUES ('follow-up','follow-up','ses_input',3,3,?)",
            (json.dumps({"type": "text", "text": text}),),
        )
        native_input.commit()
        return True

    monkeypatch.setattr(tmux_input_transport, "_send_opencode_input", paste)
    assert await tmux_input_transport.send_literal_chunked(
        "@7", "Change the current task", backend="opencode"
    )
    assert native_input.execute(
        "SELECT json_extract(data, '$.text') FROM part WHERE message_id='follow-up'"
    ).fetchall() == [("Change the current task",)]
    assert native_input.execute(
        "SELECT json_extract(data, '$.time.completed') FROM message WHERE id='running'"
    ).fetchone() == (None,)


@pytest.mark.asyncio
@pytest.mark.parametrize("pasting", [False, True])
async def test_restart_replays_only_prompt_that_has_not_started_pasting(
    tmp_path, monkeypatch, pasting
):
    from ccbot import opencode_input
    from ccbot import input_recovery as recovery_module
    from ccbot.input_recovery import InputRecovery, InputRequest

    recovery = InputRecovery(tmp_path / "input.json")
    request = InputRequest(
        "r1", 42, 1, "s1", "@7", "text", {}, state="dispatching", prepared="queued"
    )
    recovery.records[request.id] = request
    recovery.save()
    monkeypatch.setattr(recovery, "current", lambda: request)
    monkeypatch.setattr(recovery, "source", lambda _: SimpleNamespace())
    monkeypatch.setattr(recovery_module, "input_recovery", recovery)
    captured = asyncio.Event()
    sending = asyncio.Event()

    async def capture(window):
        captured.set()
        return IDLE if pasting else BLOCKED

    async def send(begin_paste):
        assert begin_paste()
        sending.set()
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(opencode_input, "_capture", capture)
    monkeypatch.setattr(opencode_input, "native_checkpoint", lambda *_: None)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    task = asyncio.create_task(opencode_input.submit("@7", "queued", send))
    try:
        await (sending.wait() if pasting else captured.wait())
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        restored = InputRecovery(recovery.path)
        restored.load()
        assert restored.records["r1"].state == ("unknown" if pasting else "prepared")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_waiting_for_opencode_keeps_previous_card_updates_visible(
    native_input, monkeypatch
):
    from ccbot import opencode_input
    from ccbot.bot import messages
    from ccbot.handlers import card_registry
    from ccbot.handlers.card_types import CardState
    from ccbot.session_models import Session

    session = Session(id="s1", name="test", window_id="@7", backend="opencode")
    state = CardState()
    manager = SimpleNamespace(
        find_session_by_window=lambda _: session,
        get_active_session=lambda _: session,
    )
    monkeypatch.setattr(messages, "session_manager", manager)
    monkeypatch.setattr(card_registry, "session_manager", manager)
    monkeypatch.setattr(card_registry, "_repost_intent", set())
    monkeypatch.setattr(messages, "get_card_state", lambda *_: state)
    monkeypatch.setattr(messages, "is_active_for_user", lambda *_: True)
    monkeypatch.setattr(messages, "_send_with_delivery_proof", None, raising=False)
    monkeypatch.setattr(messages, "safe_reply", AsyncMock())
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    waiting = asyncio.Event()
    ready = asyncio.Event()

    async def capture(_window):
        waiting.set()
        return IDLE if ready.is_set() else BLOCKED

    async def submit(wid, text, *_):
        ok = await tmux_input_transport.send_literal_chunked(
            wid, text, backend="opencode"
        )
        return ok, ""

    async def paste(_wid, _text, before_paste):
        assert before_paste()
        assert card_registry._should_buffer(42, session.id, state)
        return False

    monkeypatch.setattr(messages, "submit", submit)
    monkeypatch.setattr(opencode_input, "_capture", capture)
    monkeypatch.setattr(tmux_input_transport, "_send_opencode_input", paste)
    task = asyncio.create_task(
        messages._dispatch_text_to_active(
            SimpleNamespace(message=SimpleNamespace(message_id=1)),
            SimpleNamespace(),
            42,
            "@7",
            "second",
            _prepared_dispatch=SimpleNamespace(text="second"),
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert not card_registry._should_buffer(42, session.id, state)
        ready.set()
        assert not await asyncio.wait_for(task, 2)
        assert not card_registry._should_buffer(42, session.id, state)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def record_image(db, mid, path, caption="", *, marker="[Image 1]", session="ses_input"):
    text = (caption + "\n\n" if caption else "") + marker
    record_file(db, mid, path, text, "image/jpeg", session=session)


def record_file(db, mid, path, text, mime, *, session="ses_input"):
    db.execute(
        "INSERT INTO message VALUES (?,?,1,1,?)",
        (mid, session, json.dumps({"role": "user"})),
    )
    parts = [{"type": "text", "text": text}] if text else []
    if path:
        parts.append({"type": "file", "mime": mime, "source": {"path": path}})
    for i, part in enumerate(parts):
        db.execute(
            "INSERT INTO part VALUES (?,?,?,1,1,?)",
            (f"{mid}-{i}", mid, session, json.dumps(part)),
        )
    db.commit()


@pytest.mark.asyncio
async def test_pdf_queue_releases_on_native_receipt(native_input, monkeypatch):
    from ccbot import opencode_input

    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=IDLE))
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    paths = [f".ccbot-inbox/{i}.pdf" for i in range(7)]
    sent = []

    async def submit(path):
        async def paste(begin_paste):
            assert begin_paste()
            sent.append(path)
            record_file(native_input, path, path, "[PDF 1]", "application/pdf")
            return True

        return await opencode_input.submit("@7", path, paste)

    batch = asyncio.gather(*(submit(path) for path in paths))
    assert all(await asyncio.wait_for(batch, 2))
    assert sent == paths


def test_document_marker_does_not_count_as_caption(native_input):
    from ccbot.opencode_receipt import native_checkpoint, received

    checkpoint = native_checkpoint("@7")
    path = ".ccbot-inbox/raw"
    record_file(native_input, "m", path, "[File 1]", None)
    assert not received(checkpoint, f"[File 1]\n\n{path}", photo=False)
    record_file(native_input, "n", path, "[File 1]\n\n[File 2]", None)
    assert received(checkpoint, f"[File 1]\n\n{path}", photo=False)


@pytest.mark.parametrize(
    ("name", "mime", "stored"),
    [
        ("report.pdf", "application/pdf", "Проверь\n\n[PDF 2]"),
        ("data.zip", "application/zip", "Проверь\n\n[File 12]"),
        ("clip.ogg", "audio/ogg", "Проверь\n\n[Audio 1]"),
        ("blob", None, "Проверь"),
        ("notes.txt", "text/plain", "Проверь\n\n.ccbot-inbox/notes.txt"),
    ],
)
def test_document_receipt_after_restart(native_input, tmp_path, name, mime, stored):
    from ccbot.input_recovery import InputRecovery, InputRequest
    from ccbot.opencode_receipt import native_checkpoint

    path = f".ccbot-inbox/{name}"
    record_file(native_input, "old", path, stored, mime)
    recovery = InputRecovery(tmp_path / "inputs.json")
    recovery.records["r"] = InputRequest(
        "r",
        42,
        3,
        "s1",
        "@7",
        "document",
        {},
        prepared=f"Проверь\n\n{path}",
        state="unknown",
        checkpoint={
            "backend": "opencode",
            "path": "",
            "offset": 0,
            "native": native_checkpoint("@7"),
        },
    )
    recovery.save()
    restored = InputRecovery(recovery.path)
    restored.load()
    request = restored.records["r"]
    record_file(native_input, "other", path, stored, mime, session="other")
    record_file(native_input, "wrong-file", path + ".bak", stored, mime)
    record_file(native_input, "wrong-caption", path, "Другое\n\n[File 1]", mime)
    record_file(native_input, "marker-only", None, "Проверь\n\n[File 1]", mime)
    assert not restored.reconcile(request) and request.state == "unknown"
    record_file(native_input, "late", path, stored, mime)
    assert restored.reconcile(request) and request.confirmed


def record_inbox_prompt(db, mid, text, *, session="ses_input", at=1):
    db.execute(
        "INSERT INTO message VALUES (?,?,?,?,?)",
        (mid, session, at, at, json.dumps({"role": "user"})),
    )
    db.execute(
        "INSERT INTO part VALUES (?,?,?,?,?,?)",
        (mid, mid, session, at, at, json.dumps({"type": "text", "text": text})),
    )
    db.commit()


@pytest.mark.parametrize("kind", ["text", "voice"])
@pytest.mark.parametrize("checkpoint_owner", ["child", "other", "old", "late"])
@pytest.mark.parametrize("native", [False, True])
def test_legacy_recovery_matches_original_root_only(
    native_input, tmp_path, monkeypatch, kind, checkpoint_owner, native
):
    from ccbot.input_recovery import InputRecovery, InputRequest
    from ccbot.opencode_session_io import ensure_projection
    from ccbot.session import Session, session_manager

    owner = Session(
        id="original",
        name="Original",
        backend="opencode",
        claude_session_id="ses_input",
        workdir="/tmp/lab",
        window_id="@7",
    )
    monkeypatch.setattr(session_manager, "sessions", {owner.id: owner})
    native_input.execute(
        "INSERT INTO session VALUES ('ses_child','/tmp/lab','child','ses_input',1)"
    )
    native_input.execute(
        "INSERT INTO session VALUES ('ses_other','/tmp/lab','other',NULL,1)"
    )
    text = "Проверяем точный запрос"
    record_inbox_prompt(native_input, "unrelated", text, session="ses_other", at=2001)
    record_inbox_prompt(native_input, "old_root", text, at=1000)
    if checkpoint_owner != "old":
        record_inbox_prompt(
            native_input, "root", text, at=12001 if checkpoint_owner == "late" else 2001
        )
    projected = "ses_other" if checkpoint_owner == "other" else "ses_child"
    path = ensure_projection(projected, "/tmp/lab")
    recovery = InputRecovery(tmp_path / "inputs.json")
    request = InputRequest(
        "42:3",
        42,
        3,
        owner.id,
        "@7",
        kind,
        {},
        state="unknown",
        notice_id=53,
        prepared=text,
        dispatch_started_at=2.0,
        checkpoint={
            "backend": "opencode",
            "path": str(path),
            "offset": path.stat().st_size,
        },
    )
    if native:
        assert request.checkpoint is not None
        request.checkpoint["native"] = {
            "db": str(tmp_path / "opencode.db"),
            "session_id": projected,
            "cwd": "/tmp/lab",
            "rowid": 0,
        }
    recovery.records[request.id] = request
    assert recovery.reconcile(request) is (checkpoint_owner == "child")
    assert bool(recovery.resolved_notices) is (checkpoint_owner == "child")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["warning", "command", "button"])
async def test_opencode_late_receipt_closes_warning_or_retry(
    native_input, tmp_path, monkeypatch, stage
):
    from ccbot import input_recovery, input_composer_queue
    from ccbot.bot import callbacks
    from ccbot.bot.commands import requests as command
    from ccbot.opencode_receipt import native_checkpoint
    from ccbot.session import Session, session_manager

    owner = Session(
        id="original",
        name="Original",
        backend="opencode",
        window_id="@7",
        state="active",
    )
    monkeypatch.setattr(session_manager, "sessions", {owner.id: owner})
    recovery = input_recovery.InputRecovery(tmp_path / "inputs.json")
    monkeypatch.setattr(input_recovery, "input_recovery", recovery)
    text = "Полученный после тайм-аута запрос"
    request = input_recovery.InputRequest(
        "42:3",
        42,
        3,
        owner.id,
        "@7",
        "text",
        {},
        state="unknown",
        notice="Доставка не подтверждена",
        notice_id=None if stage == "warning" else 53,
        prepared=text,
        checkpoint={
            "backend": "opencode",
            "path": "",
            "offset": 0,
            "native": native_checkpoint("@7"),
        },
    )
    recovery.records[request.id] = request
    recovery.changed(request)
    record_inbox_prompt(native_input, "late", text)
    recovery.bot = AsyncMock()
    recovery.bot.send_message.return_value = SimpleNamespace(message_id=53)
    queued = Mock()
    monkeypatch.setattr(input_composer_queue, "enqueue_saved", queued)
    if stage == "warning":
        await recovery.deliver_notice(request)
        recovery.bot.send_message.assert_not_awaited()
    else:
        ctx = SimpleNamespace(application=SimpleNamespace(), args=[])
        if stage == "command":
            monkeypatch.setattr(command, "is_user_allowed", lambda _: True)
            reply = AsyncMock()
            monkeypatch.setattr(command, "safe_reply", reply)
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=42),
                message=SimpleNamespace(text="/requests_retry_3", message_id=55),
            )
            for _ in range(2):
                await command.requests_command(update, ctx)
            replies = [call.args[1] for call in reply.await_args_list]
        else:
            monkeypatch.setattr(callbacks, "is_user_allowed", lambda _: True)
            query = SimpleNamespace(data="retry:3", id="tap", answer=AsyncMock())
            await callbacks.callback_handler(
                SimpleNamespace(
                    callback_query=query, effective_user=SimpleNamespace(id=42)
                ),
                ctx,
            )
            replies = [query.answer.await_args.args[0]]
        assert replies and all("уже получил" in reply for reply in replies)
        assert len(recovery.resolved_notices) == 1
    assert request.confirmed or request.id in recovery.completed
    queued.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered_while_queued", [True, False])
async def test_opencode_retry_checks_previous_attempt_at_paste_after_restart(
    native_input, tmp_path, monkeypatch, delivered_while_queued
):
    from ccbot import input_composer_queue, input_recovery, opencode_input
    from ccbot.bot.commands import requests as command
    from ccbot.opencode_receipt import native_checkpoint
    from ccbot.session import Session, session_manager

    owner = Session(
        id="original",
        name="Original",
        backend="opencode",
        window_id="@7",
        state="active",
    )
    monkeypatch.setattr(session_manager, "sessions", {owner.id: owner})
    recovery = input_recovery.InputRecovery(tmp_path / "inputs.json")
    monkeypatch.setattr(input_recovery, "input_recovery", recovery)
    payload = "Текст из исходного запроса"
    request = input_recovery.InputRequest(
        "42:3",
        42,
        3,
        owner.id,
        "@7",
        "text",
        {},
        state="unknown",
        prepared=payload,
        notice_id=53,
        checkpoint={
            "backend": "opencode",
            "path": "",
            "offset": 0,
            "native": native_checkpoint("@7"),
        },
    )
    recovery.records[request.id] = request
    recovery.save()
    queue = Mock()
    monkeypatch.setattr(input_composer_queue, "enqueue_saved", queue)
    monkeypatch.setattr(command, "safe_reply", AsyncMock())
    monkeypatch.setattr(command, "is_user_allowed", lambda _: True)
    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=IDLE))
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=42),
        message=SimpleNamespace(text="/requests_retry_3", message_id=55),
    )
    await command.requests_command(
        update, SimpleNamespace(application=SimpleNamespace(), args=[])
    )
    queue.assert_called_once()
    restored = input_recovery.InputRecovery(recovery.path)
    restored.load()
    monkeypatch.setattr(input_recovery, "input_recovery", restored)

    pasted = []

    async def paste(_wid, _name, chunk, *, before_paste):
        if delivered_while_queued:
            record_inbox_prompt(native_input, "original", payload)
        if not await before_paste():
            return False, False
        pasted.append(chunk.decode())
        return True, False

    async def enter(_window):
        record_inbox_prompt(native_input, "retry", payload)
        return True

    monkeypatch.setattr(tmux_input_transport, "_paste_chunk", paste)
    monkeypatch.setattr(tmux_input_transport, "_send_carriage_return", enter)

    async def sender(wid, text, _session):
        return await tmux_input_transport.send_literal_chunked(
            wid, text, backend="opencode"
        ), "Sent"

    async def process(_update, _context, wid):
        return (await restored.submit(wid, payload, owner, sender))[0]

    assert await restored.run(request.id, process, None, None, "@7")
    assert pasted == ([] if delivered_while_queued else [payload])
    assert len(restored.resolved_notices) == int(delivered_while_queued)
    assert native_input.execute("SELECT count(*) FROM message").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("arrives_during_grace", [True, False])
async def test_opencode_warning_waits_briefly_without_holding_queue(
    native_input, tmp_path, monkeypatch, arrives_during_grace
):
    from ccbot.input_recovery import InputRecovery, InputRequest, SubmissionUnknown
    from ccbot.opencode_receipt import native_checkpoint

    recovery = InputRecovery(tmp_path / "inputs.json")
    request = InputRequest(
        "42:3",
        42,
        3,
        "original",
        "@7",
        "text",
        {},
        state="dispatching",
        prepared="Опоздавшая запись",
        checkpoint={
            "backend": "opencode",
            "path": "",
            "offset": 0,
            "native": native_checkpoint("@7"),
        },
    )
    recovery.records[request.id] = request
    monkeypatch.setattr(recovery, "current", lambda: request)
    recovery.bot = AsyncMock()
    recovery.bot.send_message.return_value = SimpleNamespace(message_id=53)
    now = 100.0
    recovery.clock = lambda: now
    with pytest.raises(SubmissionUnknown):
        recovery.after_dispatch(False, "")
    assert request.state == "unknown"
    await recovery.deliver_notice(request)
    recovery.bot.send_message.assert_not_awaited()
    if arrives_during_grace:
        record_inbox_prompt(native_input, "late", request.prepared)
    now += 3
    await recovery.deliver_notice(request)
    assert request.confirmed is arrives_during_grace
    assert recovery.bot.send_message.await_count == int(not arrives_during_grace)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caption", "path", "stored_caption", "session", "expected"),
    [
        ("", ".ccbot-inbox/photo.jpg", "", "ses_input", True),
        ("Посмотри", ".ccbot-inbox/photo.jpg", "Посмотри", "ses_input", True),
        ("", ".ccbot-inbox/other.jpg", "", "ses_input", False),
        ("", None, "", "ses_input", False),
        ("Посмотри", ".ccbot-inbox/photo.jpg", "", "ses_input", False),
        ("", ".ccbot-inbox/photo.jpg", "", "other", False),
    ],
)
async def test_image_receipt(
    native_input, monkeypatch, caption, path, stored_caption, session, expected
):
    from ccbot import opencode_input

    photo = ".ccbot-inbox/photo.jpg"
    record_image(native_input, "old", photo, caption)

    async def paste(begin_paste):
        assert begin_paste()
        record_image(native_input, "new", path, stored_caption, session=session)
        return True

    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=IDLE))
    monkeypatch.setattr(opencode_input, "ACK_TIMEOUT", 0.05)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    payload = f"{caption}\n\n{photo}" if caption else photo
    assert await opencode_input.submit("@7", payload, paste) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["native", "inbox"])
async def test_restart_matches_late_image_and_corrects_inflight_warning(
    native_input, tmp_path, monkeypatch, format
):
    from ccbot import input_recovery, opencode_input
    from ccbot.bot import input_feedback

    photo = ".ccbot-inbox/late.jpg"
    record = record_image if format == "native" else record_inbox_prompt
    recovery = input_recovery.InputRecovery(tmp_path / "inputs.json")
    request = input_recovery.InputRequest(
        "r", 42, 3, "s1", "@7", "photo", {}, prepared=photo
    )
    recovery.records["r"] = request
    monkeypatch.setattr(input_recovery, "input_recovery", recovery)
    monkeypatch.setattr(recovery, "current", lambda: request)
    monkeypatch.setattr(recovery, "source", lambda _: True)
    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=IDLE))
    monkeypatch.setattr(opencode_input, "ACK_TIMEOUT", 0.0)
    record(native_input, "old", photo)
    paste = AsyncMock(side_effect=lambda begin_paste: begin_paste())
    assert not await opencode_input.submit("@7", photo, paste)
    restored = input_recovery.InputRecovery(recovery.path)
    restored.load()
    request = restored.records["r"]
    assert request.state == "unknown" and not restored.reconcile(request)
    if format == "inbox":
        record(native_input, "wrong-caption", f"Другое фото\n\n{photo}")
        record(native_input, "wrong-file", ".ccbot-inbox/other.jpg")
        record(native_input, "wrong-session", photo, session="other")
        assert not restored.reconcile(request)
    bot = restored.bot = AsyncMock()

    async def send_warning(**kwargs):
        record(native_input, "late", photo + " " if format == "inbox" else photo)
        assert restored.reconcile(request)
        return SimpleNamespace(message_id=53)

    bot.send_message.side_effect = send_warning
    await restored.deliver_notice(request)
    assert request.confirmed
    again = input_recovery.InputRecovery(recovery.path)
    again.load()
    again.bot = bot

    async def stop(_):
        raise asyncio.CancelledError()

    again.sleep = stop
    monkeypatch.setattr(
        input_feedback, "refresh_request_status", AsyncMock(return_value=True)
    )
    with pytest.raises(asyncio.CancelledError):
        await again.feedback_loop()
    edit = bot.edit_message_text.await_args
    assert edit and edit.kwargs["message_id"] == 53
    assert "получение агентом подтверждено" in edit.kwargs["text"]
    paste.assert_awaited_once()


def test_pre_upgrade_unknown_photo_uses_original_store_after_dispatch(
    native_input, tmp_path
):
    from ccbot.input_recovery import InputRecovery, InputRequest
    from ccbot.opencode_session_io import ensure_projection

    checkpoint = ensure_projection("ses_input", "/tmp/lab")
    photo = ".ccbot-inbox/legacy.jpg"
    journal = InputRecovery(tmp_path / "input.json")
    request = InputRequest(
        "r",
        42,
        1,
        "s1",
        "@7",
        "photo",
        {},
        state="unknown",
        checkpoint={
            "path": str(checkpoint),
            "offset": checkpoint.stat().st_size,
            "backend": "opencode",
        },
        prepared=photo,
        dispatch_started_at=1.0,
    )
    journal.records[request.id] = request
    record_image(native_input, "old", photo)
    assert not journal.reconcile(request)
    record_image(native_input, "new", photo)
    native_input.execute("UPDATE message SET time_created=1001 WHERE id='new'")
    native_input.commit()
    assert journal.reconcile(request) and request.confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["live", "restart"])
async def test_first_voice_binds_after_paste(
    native_input, tmp_path, monkeypatch, timing
):
    from ccbot import input_recovery, opencode_input
    from ccbot.config import config
    from ccbot.session import Session, session_manager

    session = Session(
        id="local",
        name="voice",
        backend="opencode",
        workdir="/tmp/lab",
        window_id="@7",
        activated_at=1,
    )
    monkeypatch.setattr(session_manager, "sessions", {session.id: session})
    recovery = input_recovery.InputRecovery(tmp_path / "inputs.json")
    spoken = "Первый голосовой запрос"
    request = input_recovery.InputRequest(
        "r", 42, 3, session.id, "@7", "voice", {}, prepared=spoken
    )
    recovery.records["r"] = request
    monkeypatch.setattr(input_recovery, "input_recovery", recovery)
    monkeypatch.setattr(recovery, "current", lambda: request)
    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=IDLE))
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(opencode_input, "ACK_TIMEOUT", 1 if timing == "live" else 0)
    mapping = tmp_path / "session_map.json"
    mapping.write_text("{}")
    native_input.execute(
        "INSERT INTO session VALUES ('ses_other', '/tmp/lab','other',NULL,1)"
    )

    def append(sid, mid):
        now = int(time.time() * 1000)
        native_input.execute(
            "INSERT INTO message VALUES (?,?,?,?,?)",
            (mid, sid, now, now, json.dumps({"role": "user"})),
        )
        native_input.execute(
            "INSERT INTO part VALUES (?,?,?,?,?,?)",
            (mid, mid, sid, now, now, json.dumps({"type": "text", "text": spoken})),
        )
        native_input.commit()

    def bind(window, sid):
        data = json.loads(mapping.read_text())
        data[f"{config.tmux_session_name}:{window}"] = {
            "backend": "opencode",
            "session_id": sid,
            "cwd": "/tmp/lab",
        }
        mapping.write_text(json.dumps(data))

    append("ses_input", "old")

    async def paste(begin_paste):
        assert begin_paste()
        append("ses_other", "concurrent")
        bind("@8", "ses_other")
        if timing == "live":
            append("ses_input", "first")
            bind("@7", "ses_input")
        return True

    send = AsyncMock(side_effect=paste)
    accepted = await opencode_input.submit("@7", spoken, send)
    if timing == "live":
        assert accepted
    else:
        assert not accepted
        restored = input_recovery.InputRecovery(recovery.path)
        restored.load()
        row = restored.records["r"]
        assert row.state == "unknown" and not restored.reconcile(row)
        bind("@7", "ses_input")
        session.activated_at = 2
        assert not restored.reconcile(row)  # window reclaimed after dispatch
        session.activated_at = 1
        assert not restored.reconcile(row)  # identical old message in this window
        bind("@7", "ses_other")  # a later rebind cannot redirect the receipt
        restored = input_recovery.InputRecovery(recovery.path)
        restored.load()
        row = restored.records["r"]
        assert not restored.reconcile(row)
        append("ses_input", "first")
        assert restored.reconcile(row) and row.confirmed
    send.assert_awaited_once()


@pytest.mark.parametrize(
    "first_text,confirmed", [("voice", True), ("different", False)]
)
def test_legacy_first_voice_requires_the_first_native_user_message(
    native_input, tmp_path, monkeypatch, first_text, confirmed
):
    from ccbot.input_recovery import InputRecovery, InputRequest
    from ccbot.session import Session, session_manager

    s = Session(
        id="local",
        name="voice",
        backend="opencode",
        workdir="/tmp/lab",
        window_id="@7",
        activated_at=7,
        claude_session_id="ses_input",
    )
    monkeypatch.setattr(session_manager, "sessions", {s.id: s})
    recovery = InputRecovery(tmp_path / "inputs.json")
    request = InputRequest(
        "r",
        42,
        3,
        s.id,
        "@7",
        "voice",
        {},
        prepared="voice",
        state="unknown",
        dispatch_started_at=8,
    )
    recovery.records["r"] = request
    native_input.execute(
        "ALTER TABLE session ADD COLUMN time_created INTEGER DEFAULT 8210"
    )
    for idx, value in enumerate([first_text, "voice"]):
        mid = f"m{idx}"
        native_input.execute(
            "INSERT INTO message VALUES (?, 'ses_input', ?, 1, ?)",
            (mid, 8219 + idx, json.dumps({"role": "user"})),
        )
        native_input.execute(
            "INSERT INTO part VALUES (?,?,'ses_input',1,1,?)",
            (mid, mid, json.dumps({"type": "text", "text": value})),
        )
    native_input.commit()
    assert recovery.reconcile(request) is confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "shell",
        "load",
        "vanished_at_paste",
        "paste_exception",
        "server_lost",
        "after_paste",
        "enter",
        "no_receipt",
    ],
)
async def test_fifo_distinguishes_refusal_from_uncertain_paste(
    native_input, tmp_path, monkeypatch, caplog, failure
):
    from ccbot import input_recovery, opencode_input
    from ccbot.bot import _messages_shared
    from ccbot.inbound_queue import enqueue_inbound, shutdown_inbound_queues
    from ccbot.session import Session, session_manager, tmux_manager

    recovery = input_recovery.InputRecovery(tmp_path / "inputs.json")
    session = Session(id="s", name="test", window_id="@7", backend="opencode")
    monkeypatch.setattr(input_recovery, "input_recovery", recovery)
    monkeypatch.setattr(session_manager, "get_session", lambda _: session)
    monkeypatch.setattr(session_manager, "find_session_by_window", lambda _: session)
    monkeypatch.setattr(session_manager, "is_window_starting", lambda _: False)
    monkeypatch.setattr(
        _messages_shared, "_voice_transcript_checkpoint", lambda _: None
    )
    monkeypatch.setattr(opencode_input, "_capture", AsyncMock(return_value=IDLE))
    monkeypatch.setattr(opencode_input, "ACK_TIMEOUT", 0.2)
    actions = {1: [], 2: []}

    async def window(_):
        if recovery.current().message_id == 1 and failure == "missing":
            return None
        return SimpleNamespace(window_id="@7", pane_current_command="opencode")

    monkeypatch.setattr(tmux_manager, "find_window_by_id", window)

    async def running(*_, **kwargs):
        i = recovery.current().message_id
        return (
            i == 2
            or failure != "shell"
            and not (failure == "after_paste" and "paste-buffer" in actions[i])
        )

    monkeypatch.setattr(tmux_input_transport, "zcode_process_is_running", running)

    def native_row(i):
        native_input.execute(
            "INSERT INTO message VALUES (?, 'ses_input',1,1,?)",
            (f"m{i}", json.dumps({"role": "user"})),
        )
        native_input.execute(
            "INSERT INTO part VALUES (?, ?, 'ses_input',1,1,?)",
            (f"p{i}", f"m{i}", json.dumps({"type": "text", "text": f"prompt {i}"})),
        )
        native_input.commit()

    async def run(command, *args, **kwargs):
        i = recovery.current().message_id
        actions[i].append(command)
        if i == 1 and (failure, command) in {
            ("load", "load-buffer"),
            ("enter", "send-keys"),
        }:
            return 1, b"unavailable"
        if i == 1 and command == "paste-buffer":
            if failure == "vanished_at_paste":
                return 1, b"can't find pane: @7"
            if failure == "server_lost":
                return 1, b"server exited unexpectedly"
            if failure == "paste_exception":
                raise TimeoutError()
        if command == "send-keys" and (i != 1 or failure != "no_receipt"):
            native_row(i)
        return 0, b""

    monkeypatch.setattr(tmux_input_transport, "_run_tmux", run)

    async def processor(update, context, wid):
        async def sender(wid, text, _session):
            return await session_manager.send_to_window(wid, text)

        ok, _ = await recovery.submit(
            wid, f"prompt {update.message.message_id}", session, sender
        )
        return ok

    def enqueue(i):
        req = input_recovery.InputRequest(
            f"42:{i}", 42, i, session.id, "@7", "text", {}, sequence=i
        )
        recovery.records[req.id] = req
        update = SimpleNamespace(message=SimpleNamespace(message_id=i))
        return req, enqueue_inbound(
            42, "@7", update, None, kind="text", processor=processor, recovery_id=req.id
        ).completion

    try:
        first, done = enqueue(1)
        second, next_done = enqueue(2)
        if failure in (
            "after_paste",
            "enter",
            "no_receipt",
            "server_lost",
            "paste_exception",
        ):
            async with asyncio.timeout(2):
                while first.state != "unknown":
                    await asyncio.sleep(0.01)
            assert not await asyncio.wait_for(done, 2)
            assert await asyncio.wait_for(next_done, 2)
            assert actions[1].count("paste-buffer") == 1
            assert actions[1].count("send-keys") == int(
                failure in ("enter", "no_receipt")
            )
            restored = input_recovery.InputRecovery(recovery.path)
            restored.load()
            assert not restored.reconcile(restored.records[first.id])
            native_row(1)
            assert restored.reconcile(restored.records[first.id])
            assert recovery.reconcile(first)
        else:
            assert not await asyncio.wait_for(done, 2)
            assert first.state == "failed" and "Запрос не отправлен" in first.notice
            assert actions[1].count("paste-buffer") == int(
                failure == "vanished_at_paste"
            )
            assert "send-keys" not in actions[1]
            if failure == "shell":
                assert "OpenCode input blocked" in caplog.text
        assert await asyncio.wait_for(next_done, 2) and second.confirmed
        assert actions[2].count("paste-buffer") == actions[2].count("send-keys") == 1
    finally:
        await shutdown_inbound_queues()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/model", "/models", "/variants"])
@pytest.mark.parametrize("already_open", [False, True])
async def test_picker_replaces_dirty_input_instead_of_submitting_it(
    monkeypatch, command, already_open
):
    from ccbot import opencode_input

    draft = "old draft\nsecond line"
    opened = already_open
    submitted = []
    keys = []
    panel = (
        "              Select model                                     esc\n              /models/models\n              Connect provider ctrl+a  Favorite ctrl+f\n"
        + IDLE
    )

    async def capture(window):
        return panel if opened else IDLE

    async def control(window, *sequence):
        nonlocal draft, opened
        keys.extend(sequence)
        if sequence == ("Escape",):
            opened = False
        elif sequence == ("End", "S-Home", "BSpace"):
            draft = ""
        return True

    async def send(begin):
        assert begin()
        assert not opened, "command was pasted into a selector search"
        submitted.append(draft + command)
        return True

    monkeypatch.setattr(opencode_input, "_capture", capture)
    monkeypatch.setattr(tmux_input_transport, "send_control_keys", control)
    monkeypatch.setattr(
        tmux_input_transport, "zcode_process_is_running", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(opencode_input, "READY_TIMEOUT", 0.02)
    assert await opencode_input.submit("@7", command, send)
    assert submitted == [command]
