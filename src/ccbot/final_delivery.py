"""Persist final-answer obligations and retry them independently of UI tasks.

A send without an acknowledgement is held for explicit reconciliation. Edits
have a known Telegram identity and can safely be repeated after a lost reply.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
import json
import logging
from pathlib import Path
import time
from typing import Any, Awaitable, Callable
import uuid

import httpx
from telegram.error import BadRequest, NetworkError, RetryAfter

from .config import config
from .utils import atomic_write_json

logger = logging.getLogger(__name__)
RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0)


def before_submission(exc: BaseException) -> bool:
    """Trust typed connection/pool failures, never a substring in an error."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(
            current, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
        ):
            return True
        current = current.__cause__
    return False


@dataclass
class FinalDelivery:
    id: str
    user_id: int
    session_id: str
    payload: dict[str, Any]
    status: str = "pending"
    attempts: int = 0
    retry_at: float = 0.0
    cooldown_until: float = 0.0
    message_id: int | None = None
    created_at: float = field(default_factory=time.time)

    @property
    def history_only(self) -> bool:
        return self.payload.get("delivery_mode") == "history"

    @property
    def decision_key(self) -> str:
        """An answer has a stable id, but each manual retry consumes its buttons."""
        return f"{self.id}.{self.payload.get('decision_round', 0)}"

    def recover_interrupted(self) -> None:
        """A known Telegram identity is safe to reconcile after restart or cancellation."""
        self.status = "pending" if self.message_id is not None else "unknown"


Driver = Callable[[FinalDelivery], Awaitable[bool | None]]


class FinalDeliveryQueue:
    """Disk-backed FIFO per session; lifecycle-owned workers survive UI resets."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.records: list[FinalDelivery] = []
        self.completed_keys: list[str] = []
        self.tasks: dict[tuple[int, str], asyncio.Task[None]] = {}
        self._wakeups: dict[tuple[int, str], asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._loaded = False
        self._checkpoint_pending = False
        self._driver: Driver | None = None
        self._ready: Callable[[FinalDelivery], bool] | None = None
        self._session_exists: Callable[[str], bool] | None = None

    def load(self) -> None:
        if self._loaded:
            return
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            raw = {"deliveries": []}
        # Fail closed on damaged state: silently overwriting it loses answers.
        records = [FinalDelivery(**row) for row in raw["deliveries"]]
        recovered = False
        from .handlers.final_snapshot import compact_legacy_snapshot

        for item in records:
            if compact_legacy_snapshot(item.payload, item.user_id):
                recovered = True
            if item.status == "preparing":
                recovered = True
                item.status = "pending"
            if item.status == "in_flight":
                recovered = True
                item.recover_interrupted()
        self.records = records
        self.completed_keys = raw.get("completed_keys", [])
        self._loaded = True
        if recovered:
            self._try_checkpoint()

    def save(self) -> None:
        self._write_records(self.records, self.completed_keys)

    def _write_records(
        self, records: list[FinalDelivery], completed_keys: list[str]
    ) -> None:
        atomic_write_json(
            self.path,
            {
                "version": 1,
                "deliveries": [asdict(r) for r in records],
                "completed_keys": completed_keys,
            },
            indent=None,
        )
        self._checkpoint_pending = False

    def _try_checkpoint(self) -> None:
        # Keep recovery and history-only decisions in memory if storage is full.
        # The next navigation or successful queue write checkpoints them.
        try:
            self.save()
        except OSError as exc:
            self._checkpoint_pending = True
            logger.warning("Final delivery journal write deferred: %s", exc)

    def pending(
        self,
        user_id: int,
        session_id: str | None = None,
        *,
        include_history: bool = False,
    ) -> list[FinalDelivery]:
        self.load()
        return [
            r
            for r in self.records
            if r.user_id == user_id
            and (session_id is None or r.session_id == session_id)
            and (include_history or not r.history_only)
        ]

    def missing_session(self, item: FinalDelivery) -> bool:
        return self._session_exists is not None and not self._session_exists(
            item.session_id
        )

    def review_groups(self, user_id: int) -> dict[str, list[FinalDelivery]]:
        """Newest decisions first for humans; leave sender FIFO untouched."""
        groups: dict[str, list[FinalDelivery]] = {
            "check": [],
            "queue": [],
            "history": [],
        }
        for item in reversed(self.pending(user_id, include_history=True)):
            if self.missing_session(item):
                groups["history"].append(item)
            elif item.status == "unknown":
                groups["check"].append(item)
            elif item.history_only:
                groups["history"].append(item)
            else:
                groups["queue"].append(item)
        return {key: items for key, items in groups.items() if items}

    def defer_to_history(self, user_id: int, session_id: str) -> None:
        """Navigation presents saved answers in place, without new sends.

        Keep unseen snapshots and unknown send outcomes intact until an exact
        visible receipt or explicit user acknowledgement resolves them.
        """
        self.load()
        changed = 0
        for item in self.records:
            if (
                item.user_id == user_id
                and item.session_id == session_id
                and item.message_id is None
                and not item.history_only
            ):
                item.payload["delivery_mode"] = "history"
                changed += 1
        if changed or self._checkpoint_pending:
            self._try_checkpoint()
        if changed:
            logger.info(
                "final_delivery_history user=%s session=%s retained=%s",
                user_id,
                session_id,
                changed,
            )
            wakeup = self._wakeups.get((user_id, session_id))
            if wakeup is not None:
                wakeup.set()

    def reconcile(self, user_id: int, decision_key: str, action: str) -> bool:
        """Consume one current decision, synchronously, before waking senders."""
        self.load()
        for index, item in enumerate(self.records):
            if item.user_id != user_id or item.decision_key != decision_key:
                continue
            if (
                item.status != "unknown"
                or item.message_id is not None
                or self.missing_session(item)
            ):
                return False
            if action == "ack":
                self.resolve(item)
            elif action == "retry":
                # Stage on a copy: even an already running worker must not see
                # permission to send until the journal write has succeeded.
                payload = item.payload.copy()
                payload.pop("delivery_mode", None)
                payload["decision_round"] = payload.get("decision_round", 0) + 1
                retry = replace(
                    item, status="pending", payload=payload, retry_at=time.time()
                )
                records = self.records.copy()
                records[index] = retry
                self._write_records(records, self.completed_keys)
                item.payload = payload
                item.retry_at = retry.retry_at
                item.status = retry.status
            else:
                return False
            self.kick()
            return True
        return False

    def contains_event(self, event_key: str) -> bool:
        self.load()
        return event_key in self.completed_keys or any(
            row.payload.get("event_key") == event_key for row in self.records
        )

    def enqueue(
        self,
        user_id: int,
        session_id: str,
        payload: dict[str, Any],
        *,
        preparing: bool = False,
        event_key: str = "",
    ) -> FinalDelivery | None:
        self.load()
        if event_key:
            if event_key in self.completed_keys:
                return None
            existing = next(
                (r for r in self.records if r.payload.get("event_key") == event_key),
                None,
            )
            if existing is not None:
                return existing
            payload["event_key"] = event_key
        item = FinalDelivery(
            uuid.uuid4().hex[:16],
            user_id,
            session_id,
            payload,
            status="preparing" if preparing else "pending",
        )
        records = [*self.records, item]
        self._write_records(records, self.completed_keys)
        self.records = records
        logger.info("final_delivery_queued id=%s session=%s", item.id, session_id)
        return item

    def owns(self, item: FinalDelivery) -> bool:
        return any(row is item for row in self.records)

    async def prepared(
        self, item: FinalDelivery, payload: dict[str, Any], driver: Driver | None
    ) -> None:
        """Replace the minimal snapshot without losing a concurrent history switch."""
        if not self.owns(item) or item.status != "preparing":
            return
        for key in ("event_key", "delivery_mode"):
            if key in item.payload:
                payload[key] = item.payload[key]
        item.payload = payload
        if driver is not None:
            await self.attempt(item, driver)
        if item.status == "preparing":
            self.release_preparation(item)
        else:
            self.kick()

    def release_preparation(self, item: FinalDelivery) -> None:
        """Release the FIFO even if card seeding or the first render failed."""
        if item.status == "preparing" and self.owns(item):
            item.status = "pending"
            self._try_checkpoint()
            self.kick()

    def checkpoint_render(
        self, item: FinalDelivery, text: str, media_anchor_offset: int | None
    ) -> None:
        if self.owns(item) and item.payload["text"] != text:
            item.payload["text"] = text
            item.payload["state"]["media_anchor_offset"] = media_anchor_offset
            self.save()

    def confirm_visible(self, item: FinalDelivery, message_id: int | None) -> None:
        """Settle a matched card repaint, ignoring already settled snapshots."""
        if not self.owns(item):
            return
        if message_id is not None:
            self.bind_ack(item.id, message_id)
        self.resolve(item)

    def bind_ack(self, delivery_id: str, message_id: int) -> None:
        """Checkpoint the known identity before any post-send UI bookkeeping."""
        for item in self.records:
            if item.id == delivery_id:
                if item.message_id == message_id:
                    # The card may already belong to another session by the
                    # time the driver returns the same transport receipt.
                    return
                item.message_id = message_id
                self.save()
                from .keyboard_cleanup import cleanup_queue

                from .handlers.saved_answers import snapshot

                cleanup_queue.remember_final(
                    item.user_id, message_id, item.session_id, answer=snapshot(item)
                )
                return

    def resolve(self, item: FinalDelivery) -> None:
        if item.message_id is not None:
            from .keyboard_cleanup import cleanup_queue

            # Repair a crash between the receipt checkpoint and ownership save
            # before removing the delivery obligation; never resend the answer.
            from .handlers.saved_answers import snapshot

            cleanup_queue.remember_final(
                item.user_id,
                item.message_id,
                item.session_id,
                only_if_unknown=True,
                answer=snapshot(item),
            )
        key = item.payload.get("event_key")
        completed = [*self.completed_keys[-511:], key] if key else self.completed_keys
        remaining = self.records.copy()
        remaining.remove(item)
        self._write_records(remaining, completed)
        self.records = remaining
        self.completed_keys = completed
        self._locks.pop(item.id, None)
        logger.info(
            "final_delivery_confirmed id=%s session=%s message_id=%s",
            item.id,
            item.session_id,
            item.message_id,
        )

    async def attempt(self, item: FinalDelivery, driver: Driver) -> bool | None:
        async with self._locks.setdefault(item.id, asyncio.Lock()):
            if not self.owns(item):
                return True
            if item.history_only:
                return None
            head = self.pending(item.user_id, item.session_id)[0]
            if (
                head is not item
                or item.status == "unknown"
                or time.time() < max(item.retry_at, item.cooldown_until)
            ):
                return False
            if self._ready is not None and not self._ready(item):
                return None
            item.status = "in_flight"
            self.save()
            try:
                delivered = await driver(item)
            except asyncio.CancelledError:
                item.recover_interrupted()
                self.save()
                raise
            except RetryAfter as exc:
                wait = exc.retry_after
                seconds = (
                    wait.total_seconds() if isinstance(wait, timedelta) else float(wait)
                )
                item.cooldown_until = time.time() + max(0.0, seconds)
                delivered = False
            except Exception as exc:
                if (
                    item.message_id is None
                    and isinstance(exc, (NetworkError, TimeoutError))
                    and not isinstance(exc, BadRequest)
                    and not before_submission(exc)
                ):
                    item.status = "unknown"
                    self.save()
                    logger.error(
                        "final_delivery_unknown id=%s session=%s; reconcile with /delivery",
                        item.id,
                        item.session_id,
                    )
                    return False
                delivered = False
                logger.warning(
                    "final_delivery_failed id=%s error_type=%s",
                    item.id,
                    type(exc).__name__,
                )
            if not self.owns(item):
                return True
            if delivered is None:
                item.status = "pending"
                self.save()
                return None
            if delivered:
                self.resolve(item)
                return True
            item.status = "pending"
            item.retry_at = (
                time.time() + RETRY_DELAYS[min(item.attempts, len(RETRY_DELAYS) - 1)]
            )
            item.attempts += 1
            self.save()
            logger.warning(
                "final_delivery_pending id=%s session=%s attempts=%s retry_at=%s",
                item.id,
                item.session_id,
                item.attempts,
                max(item.retry_at, item.cooldown_until),
            )
            return False

    def start(
        self,
        driver: Driver,
        *,
        ready: Callable[[FinalDelivery], bool] | None = None,
        session_exists: Callable[[str], bool] | None = None,
    ) -> None:
        self.load()
        self._driver = driver
        self._ready = ready
        self._session_exists = session_exists
        self.kick()

    def kick(self) -> None:
        if self._driver is None:
            return
        for item in self.records:
            if item.history_only or self.missing_session(item):
                continue
            key = (item.user_id, item.session_id)
            if key not in self.tasks or self.tasks[key].done():
                self.tasks[key] = asyncio.create_task(
                    self._run(key), name=f"final-delivery:{key[0]}:{key[1]}"
                )

    async def _wait(self, key: tuple[int, str], delay: float) -> None:
        """A manual view can retire the sleeping head without cancelling a send."""
        wakeup = self._wakeups.setdefault(key, asyncio.Event())
        sleeper = asyncio.create_task(asyncio.sleep(delay))
        changed = asyncio.create_task(wakeup.wait())
        try:
            await asyncio.wait({sleeper, changed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            changed.cancel()
            await asyncio.gather(sleeper, changed, return_exceptions=True)
            wakeup.clear()

    async def _run(self, key: tuple[int, str]) -> None:
        assert self._driver is not None
        while pending := self.pending(*key):
            item = pending[0]
            # A purged session cannot become ready by polling. Keep the
            # snapshot intact for manual reconciliation and future kicks.
            if self.missing_session(item):
                return
            if item.status == "unknown":
                return
            if item.status == "preparing":
                await asyncio.sleep(0.05)
                continue
            wait = max(item.retry_at, item.cooldown_until) - time.time()
            if wait > 0:
                await self._wait(key, wait)
                continue
            try:
                outcome = await self.attempt(item, self._driver)
                if outcome is None:
                    await self._wait(key, 1.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("final_delivery_worker_failed session=%s", key[1])
                await asyncio.sleep(1.0)

    async def shutdown(self) -> None:
        self._driver = None
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self._wakeups.clear()


final_delivery_queue = FinalDeliveryQueue(config.config_dir / "final-deliveries.json")
