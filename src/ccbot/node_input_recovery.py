"""Leader-side binding and late readback of durable worker input receipts."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TYPE_CHECKING, cast

from .node_input_receipts import CAPABILITY, delivery_id
from .node_models import Node
from .session_models import Session

if TYPE_CHECKING:
    from .input_recovery import InputRecovery, InputRequest

BACKEND = "remote_opencode"


async def send_node_input(
    runtime: Any, node: Node, session: Session, routing_id: str, text: str
) -> dict[str, Any]:
    from .input_recovery import input_recovery

    request = input_recovery.current()
    if not (
        request is not None
        and request.session_id == session.id
        and session.backend == "opencode"
        and session.claude_session_id
        and not text.lstrip().startswith("/")
        and node.capabilities.get(CAPABILITY, False)
    ):
        # A previously tracked attempt must not be replayed via an older worker.
        if request and input_recovery.retry_sources.get(request.id, {}).get(
            "tracked_node"
        ):
            return {"ok": False, "error": "Worker input receipts are unavailable"}
        return await runtime.send_text(node.id, routing_id, text)

    archive = input_recovery.retry_sources.get(request.id, {})
    previous_node = archive.get("tracked_node")
    if previous_node and (
        previous_node["routing"] != routing_id or previous_node["node"] != node.id
    ):
        request.checkpoint = previous_node
        return {"ok": False, "error": "Original worker routing changed"}
    stamp = {
        "backend": BACKEND,
        "node": node.id,
        "routing": routing_id,
        "delivery_id": delivery_id(request.id, routing_id),
        "photo": request.kind == "photo",
    }
    request.checkpoint = stamp
    input_recovery.changed(request)  # Durable before the RPC can paste.
    result = await runtime.tracked_input(
        node.id,
        routing_id,
        text,
        stamp["delivery_id"],
        photo=stamp["photo"],
        check=False,
    )
    if result.get("delivery") != "confirmed":
        return {"ok": False, "error": "Worker input delivery is not confirmed"}
    if archive.get("tracked_notice_id") is not None:
        request.notice_id = archive["tracked_notice_id"]
        request.state = "unknown"
    return {"ok": True}


async def reconcile_node_input(recovery: InputRecovery, request: InputRequest) -> bool:
    from .session import session_manager
    from .transfer_runtime import get_node_runtime

    stamp = request.checkpoint or {}
    if stamp.get("backend") != BACKEND or not request.prepared:
        return False
    node = session_manager.get_node(stamp["node"])
    if (
        not node
        or not node.is_connected()
        or not node.capabilities.get(CAPABILITY, False)
    ):
        return False
    runtime = get_node_runtime(node.id)
    query = getattr(runtime, "tracked_input", None)
    if not callable(query):
        return False
    try:
        async with asyncio.timeout(2.5):
            result = await cast(Callable[..., Awaitable[dict[str, Any]]], query)(
                node.id,
                stamp["routing"],
                request.prepared,
                stamp["delivery_id"],
                photo=stamp["photo"],
                check=True,
            )
    except (TimeoutError, OSError, RuntimeError):
        return False
    if (
        result.get("delivery") != "confirmed"
        or recovery.records.get(request.id) is not request
    ):
        return False
    recovery.complete(request)
    return True
