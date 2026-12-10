"""Resolve archive identities without claiming a live session or window."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..session_models import Session
    from ..transfer_runtime import NodeRuntime


@dataclass(frozen=True)
class ProviderRestorePlan:
    session_id: str
    transcript_path: str


class RestorePlanError(Exception):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


async def resolve_worker_restore(
    session: Session, runtime: NodeRuntime, workdir: str
) -> ProviderRestorePlan:
    routing_id = session.worker_session_id
    if not routing_id:
        raise RestorePlanError(
            "missing_identity", "Remote archive has no worker or provider session id"
        )
    try:
        resolved = await runtime.resolve_provider_session(
            session.node_id, workdir, session.backend, routing_id
        )
    except Exception as exc:
        raise RestorePlanError(
            "resolve_error", "Could not resolve the remote provider session"
        ) from exc
    if not resolved.get("ok", False):
        reason = str(resolved.get("error_code", "unresolved_transcript"))
        message = (
            "Several remote transcripts share this workdir; the exact archived session cannot be selected safely"
            if reason == "ambiguous_transcript"
            else "Remote transcript was not found on the worker"
        )
        raise RestorePlanError(reason, message)
    session_id = str(resolved.get("provider_session_id", ""))
    if not session_id:
        raise RestorePlanError(
            "missing_provider_id", "Worker returned no provider session id"
        )
    return ProviderRestorePlan(session_id, str(resolved.get("transcript_path", "")))
