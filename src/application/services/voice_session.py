"""Own authenticated optional voice groups with finite budgets and verified GPU retirement."""

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass

from src.application.services.gpu_admission import AdmissionBusy
from src.application.services.voice_pipeline import VoiceError
from src.application.services.web_fetch_tasks import finish_owned, spawn_owned

LOGGER = logging.getLogger(__name__)
RUNTIME_METHODS = {"turn": "ask", "transcribe": "transcribe", "speak": "speak"}


@dataclass(frozen=True, slots=True)
class VoiceBudgets:
    """Describe finite voice budgets: lifetime evaluation limits or renewable per-group product limits."""

    operations: frozenset = frozenset({"turn"})
    turns: int = 24
    preparations: int = 3
    preparation_window: float | None = None
    per_group: bool = False
    idle_seconds: float | None = None


EVALUATION_BUDGETS = VoiceBudgets()
# ADR-201: dictation and read-aloud only; budgets renew per group, Prepare is rate limited.
PRODUCT_BUDGETS = VoiceBudgets(
    operations=frozenset({"transcribe", "speak"}),
    preparation_window=600,
    per_group=True,
    idle_seconds=120,
)


class VoiceSession:
    """Associate one explicit native group with one authenticated credential-bound principal."""

    def __init__(
        self, factory, admission, valid, budgets=EVALUATION_BUDGETS, clock=None
    ):
        """Inject trusted runtime/authentication capabilities without loading models or reading audio."""
        if (
            type(budgets) is not VoiceBudgets
            or not budgets.operations
            or not budgets.operations <= set(RUNTIME_METHODS)
            or budgets.per_group
            and not (budgets.preparation_window or 0) > 0
        ):
            raise ValueError("voice_budgets")
        self.factory, self.admission, self.valid = factory, admission, valid
        self.budgets, self.clock = budgets, clock or time.monotonic
        self.owner = self.runtime = self.lease = None
        self.preparation = self.active = self.operation = None
        self.state, self.error = "idle", None
        self.attempts = self.preparations = 0
        self.group_calls = dict.fromkeys(budgets.operations, 0)
        self.prepared_at = deque()
        self.last_activity = 0.0
        self.released = None
        self.releasing = False
        self.seen, self.cancelled = set(), set()
        self.closed = False
        self.wake = asyncio.Event()
        self.retirement = asyncio.Lock()

    def authorize(self, actor):
        """Reject stale credentials and foreign group access before reading a request body."""
        if self.closed or not self.valid(actor):
            raise VoiceError("closed")
        if self.owner is not None and self.owner != actor:
            raise VoiceError("busy")

    def status(self, actor):
        """Expose finite readiness/quota/error state without any owner or operation identifiers."""
        self.authorize(actor)
        if not self.budgets.per_group:
            return dict(
                state=self.state,
                remaining=max(0, self.budgets.turns - self.attempts),
                preparations_remaining=max(
                    0, self.budgets.preparations - self.preparations
                ),
                error=self.error,
            )
        unavailable = self.unavailable()
        operations = {
            kind: 0 if kind in unavailable else max(0, self.budgets.turns - count)
            for kind, count in sorted(self.group_calls.items())
        }
        return dict(
            state=self.state,
            remaining=min(
                (n for kind, n in operations.items() if kind not in unavailable),
                default=0,
            ),
            operations_remaining=operations,
            preparations_remaining=self.preparations_available(),
            idle_release_seconds=self.budgets.idle_seconds,
            released=self.released,
            error=self.error,
        )

    def unavailable(self):
        """Name the operations the resident group was loaded without (dictation when VRAM is short)."""
        return getattr(self.runtime, "unavailable", frozenset())

    def preparations_available(self):
        """Count Prepare calls still allowed inside the sliding product window."""
        cutoff = self.clock() - self.budgets.preparation_window
        while self.prepared_at and self.prepared_at[0] <= cutoff:
            self.prepared_at.popleft()
        return max(0, self.budgets.preparations - len(self.prepared_at))

    async def prepare(self, actor):
        """Reserve credential ownership and resident GPU capacity before starting explicit preparation."""
        self.authorize(actor)
        if self.state not in {"idle", "error"} or self.preparation or self.runtime:
            raise VoiceError("busy")
        if self.budgets.per_group:
            if not self.preparations_available():
                LOGGER.warning("voice_prepare_rate_limited")
                raise VoiceError("busy")
        elif (
            self.preparations >= self.budgets.preparations
            or self.attempts >= self.budgets.turns
        ):
            raise VoiceError("closed")
        lease = self.admission.acquire()
        self.owner, self.lease = actor, lease
        self.preparations += 1
        if self.budgets.per_group:
            self.prepared_at.append(self.clock())
            self.group_calls = dict.fromkeys(self.budgets.operations, 0)
            self.seen.clear()
            self.cancelled.clear()
        self.state, self.error, self.released = "preparing", None, None
        self.preparation = spawn_owned(self.load())
        LOGGER.info("voice_prepare_admitted count=%d", self.preparations)

    async def load(self):
        """Publish readiness only after actual runtime startup and a fresh identity recheck."""
        try:
            self.runtime = self.factory(
                self.owner.principal, self.admission, self.lease
            )
            await self.runtime.start()
            self.authorize(self.owner)
            self.state = "ready"
            self.last_activity = self.clock()
        except BaseException as error:
            # Product groups treat an owner or watchdog release during Prepare as a clean stop.
            released = self.releasing and self.budgets.per_group
            self.error = (
                None
                if released
                else getattr(self.runtime, "startup_error", None)
                or (
                    error.code if isinstance(error, VoiceError) else "dependency_failed"
                )
            )
            try:
                await finish_owned(spawn_owned(self.retire()))
            except BaseException:
                self.admission.quarantine()
                released = False
                self.error = self.error or "retirement_unverified"
            self.state = "idle" if released else "error"
            LOGGER.warning("voice_prepare_failed released=%s", released)
        finally:
            self.preparation = None

    async def submit(self, actor, operation, read_body, disconnected, kind="turn"):
        """Reserve one nonqueued operation before body admission and join cancellation through completion."""
        if kind not in self.budgets.operations:
            raise VoiceError("invalid_input")
        self.authorize(actor)
        key = (actor, operation)
        if self.state != "ready" or self.active is not None:
            raise VoiceError("busy")
        if kind in self.unavailable():
            # Refused before the body is read, so the group stays ready for reading aloud.
            raise VoiceError("gpu_busy")
        used = self.group_calls[kind] if self.budgets.per_group else self.attempts
        if used >= self.budgets.turns or key in self.seen or key in self.cancelled:
            raise VoiceError("closed")
        self.seen.add(key)
        self.attempts += 1
        if self.budgets.per_group:
            self.group_calls[kind] += 1
        self.last_activity = self.clock()
        self.state, self.operation = "busy", key
        self.active = spawn_owned(
            self.execute(actor, operation, read_body, disconnected, kind)
        )
        LOGGER.info("voice_turn_admitted kind=%s count=%d", kind, self.attempts)
        try:
            return await asyncio.shield(self.active)
        except asyncio.CancelledError:
            self.active.cancel()
            try:
                await finish_owned(self.active)
            except BaseException:
                LOGGER.info("voice_turn_cancel_joined")
            raise
        finally:
            self.active = self.operation = None
            self.last_activity = self.clock()
            if self.state == "busy":
                self.state = "ready" if self.runtime else "idle"

    async def execute(self, actor, operation, read_body, disconnected, kind="turn"):
        """Publish only current complete owner-bound results with bounded read/work/disconnect handling."""
        task = None
        started = time.monotonic()
        try:
            async with asyncio.timeout(65):
                raw = await read_body()
                self.authorize(actor)
                method = getattr(self.runtime, RUNTIME_METHODS[kind])
                task = spawn_owned(method(raw, operation))
                while not task.done():
                    if not self.valid(actor) or await disconnected():
                        raise asyncio.CancelledError()
                    await asyncio.wait({task}, timeout=0.1)
                result = task.result()
                self.authorize(actor)
                if (
                    actor,
                    operation,
                ) in self.cancelled or asyncio.current_task().cancelling():
                    raise asyncio.CancelledError()
                return dict(
                    result, id=operation, server_seconds=time.monotonic() - started
                )
        except BaseException as error:
            if task and not task.done():
                task.cancel()
                try:
                    await finish_owned(task)
                except BaseException:
                    LOGGER.info("voice_dependency_cancel_joined")
            # Before the work task exists the runtime was never touched, so a cancel, body
            # failure or read timeout leaves the group ready instead of retiring it.
            if task is not None and not (
                isinstance(error, VoiceError)
                and error.code in {"invalid_input", "no_speech"}
            ):
                await finish_owned(spawn_owned(self.retire()))
            if isinstance(error, (VoiceError, asyncio.CancelledError, AdmissionBusy)):
                raise
            raise VoiceError(
                "timeout" if isinstance(error, TimeoutError) else "dependency_failed"
            ) from None

    async def cancel(self, actor, operation):
        """Cancel only this authenticated owner's operation, retaining bounded early-cancel tombstones."""
        self.authorize(actor)
        key = (actor, operation)
        if len(self.cancelled) >= 64 and key not in self.cancelled:
            raise VoiceError("closed")
        self.cancelled.add(key)
        if self.operation == key and self.active:
            self.active.cancel()
            try:
                await finish_owned(self.active)
            except BaseException:
                LOGGER.info("voice_cancel_joined")
        LOGGER.info("voice_cancel_completed")

    async def retire(self):
        """Release GPU ownership only after native close proves joined workers and borrowed-CORE quiescence."""
        async with self.retirement:
            await self.retire_joined()

    async def retire_joined(self):
        """Serialize idempotent retirement across cancellation, revocation, expiry and shutdown."""
        self.state = "retiring"
        if self.runtime:
            try:
                await self.runtime.close()
            except BaseException:
                self.admission.quarantine()
                self.state, self.error = "error", "retirement_unverified"
                raise
        if self.lease is not None:
            self.admission.release(self.lease)
        self.runtime = self.owner = self.lease = None
        self.state = "idle"
        LOGGER.info("voice_group_retired")

    async def release(self, actor):
        """Join this owner's preparation/turn before closing the ready session without a retry refund."""
        self.authorize(actor)
        await self.stop("owner")

    async def watch(self, interval=1):
        """Retire revoked, expired, idle or unhealthy groups while preserving ownership until cleanup joins."""
        while not self.closed:
            try:
                await asyncio.wait_for(self.wake.wait(), interval)
            except TimeoutError:
                pass
            if self.closed:
                break
            await self.check()

    def stop_watch(self):
        """Close admission and wake the watchdog so it exits after any pass already in progress."""
        self.closed = True
        self.wake.set()

    async def check(self):
        """Apply one watchdog pass: revocation, idle release, then runtime health."""
        if self.owner and not self.valid(self.owner):
            await self.stop("revoked")
        elif (
            self.budgets.idle_seconds is not None
            and self.runtime
            and self.state == "ready"
            and self.active is None
            and self.clock() - self.last_activity >= self.budgets.idle_seconds
        ):
            LOGGER.info("voice_idle_release seconds=%s", self.budgets.idle_seconds)
            await self.stop("idle")
        elif self.runtime and self.state in {"ready", "busy"}:
            try:
                self.runtime.health()
            except Exception as error:
                code = getattr(error, "code", None)
                await self.stop("expired" if code == "closed" else "unhealthy")

    async def stop(self, reason="shutdown"):
        """Join owned tasks and retain a quarantined lease if cleanup cannot be verified."""
        self.releasing = True
        try:
            for task in (self.preparation, self.active):
                if task:
                    task.cancel()
                    try:
                        await finish_owned(task)
                    except BaseException:
                        LOGGER.info("voice_stop_task_joined")
            await self.retire()
        finally:
            self.releasing = False
        self.released = reason
        LOGGER.info("voice_group_released reason=%s", reason)

    async def close(self):
        """Permanently close admission and join all owned work during application shutdown."""
        self.stop_watch()
        await self.stop()
        LOGGER.info("voice_service_closed")
