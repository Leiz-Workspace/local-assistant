"""Coordinate optional single-process GPU residency without changing disabled inference behavior.

Three lease kinds share one GPU (ADR-228): ``residency`` (one voice group), ``short`` (an image
or OCR job beside CORE) and ``exclusive`` (a job that needs the whole GPU while the host pauses
CORE). Exclusive leases exist only when ASSISTANT_GPU_EXCLUSIVE_JOBS=1 configured them; while one
is held, or while the host reports CORE paused, guarded inference fails fast with CorePaused.
"""

import asyncio
import logging
import math
import re
import time
from contextlib import asynccontextmanager
from functools import wraps

LOGGER = logging.getLogger(__name__)
_coordinator = None
LEASE_KINDS = ("residency", "short", "exclusive")
# The in-app GPU mode while an exclusive lease is held; "shared" otherwise.
MODES = ("shared", "pausing", "paused", "resuming")
TRANSITIONS = {
    "pausing": frozenset({"paused", "resuming"}),
    "paused": frozenset({"resuming"}),
    "resuming": frozenset(),
}
# One exclusive job is bounded by the 2700 s window of the host broker (ADR-228 §4).
MAX_EXCLUSIVE_SECONDS = 2700
# Retry-After for a pause whose expected end has passed or is unknown.
UNKNOWN_RETRY_SECONDS = 30
JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


class AdmissionBusy(RuntimeError):
    """Reject overlapping GPU work or uncertain retirement with a finite public error."""


class CorePaused(AdmissionBusy):
    """CORE is paused for an exclusive GPU job; callers fail fast with 503 core_paused.

    It subclasses AdmissionBusy, so a handler that predates ADR-228 still maps it to its busy
    code instead of a 500. ``retry_after`` is whole seconds or None; ``source`` is "app" (an
    in-app exclusive lease) or "host" (the guard's pause state).
    """

    status = 503
    code = "core_paused"

    def __init__(self, retry_after=None, source="app"):
        super().__init__("core_paused")
        self.retry_after = retry_after
        self.source = source


class Lease:
    """One short or exclusive lease token; identity, never equality, decides ownership."""

    __slots__ = ("kind", "job_id", "holder")

    def __init__(self, kind, job_id=None, holder=None):
        self.kind, self.job_id, self.holder = kind, job_id, holder

    def __repr__(self):
        return f"Lease(kind={self.kind!r})"


class GPUAdmission:
    """Reserve one resident voice group against all registered application inference paths."""

    def __init__(self, *, clock=time.monotonic):
        """Initialize an idle coordinator without contacting hardware or loading models."""
        self.residency = None
        self.calls = {}
        self.authorized = {}
        self.poisoned = False
        self.short = None
        self.exclusive = None
        self.mode = "shared"
        self.deadline = None
        # Exclusive leases and the host pause probe stay off unless configure_exclusive() ran.
        self.exclusive_jobs = False
        self.host_pause = None
        self.clock = clock

    def configure_exclusive(self, *, host_pause=None):
        """Allow exclusive leases (ASSISTANT_GPU_EXCLUSIVE_JOBS=1) and read the host pause state.

        ``host_pause`` is a callable returning None while CORE runs, or an object with
        ``retry_after`` while the guard reports it paused; it must not raise.
        """
        if self.exclusive is not None or self.short is not None:
            raise AdmissionBusy("gpu_busy")
        self.exclusive_jobs = True
        self.host_pause = host_pause
        LOGGER.info(
            "gpu_exclusive_jobs_configured host_state=%s",
            "on" if host_pause is not None else "off",
        )

    def retry_after(self):
        """Whole seconds until the exclusive lease's expected end, or the unknown default."""
        if self.deadline is None:
            return UNKNOWN_RETRY_SECONDS
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            return UNKNOWN_RETRY_SECONDS
        return min(MAX_EXCLUSIVE_SECONDS, max(1, math.ceil(remaining)))

    def host_paused(self):
        """Return the host's pause record, or None when no probe is configured or CORE runs."""
        if self.host_pause is None:
            return None
        return self.host_pause()

    def core_paused(self):
        """Return a CorePaused to raise while CORE is paused, or None while it serves."""
        if self.exclusive is not None:
            return CorePaused(self.retry_after(), "app")
        record = self.host_paused()
        if record is not None:
            return CorePaused(getattr(record, "retry_after", None), "host")
        return None

    def acquire(self):
        """Reserve residency atomically before any asynchronous preparation or model allocation."""
        if (
            self.poisoned
            or self.residency is not None
            or self.calls
            or self.short is not None
        ):
            LOGGER.warning("gpu_residency_denied")
            raise AdmissionBusy("gpu_busy")
        paused = self.core_paused()
        if paused is not None:
            LOGGER.warning("gpu_residency_denied reason=core_paused")
            raise paused
        self.residency = object()
        LOGGER.info("gpu_residency_acquired")
        return self.residency

    def release(self, lease):
        """Release only the exact joined lease with no inference remaining in its critical section."""
        if lease is not self.residency or self.calls or self.poisoned:
            self.poisoned = True
            raise AdmissionBusy("gpu_retirement_unverified")
        self.residency = None
        LOGGER.info("gpu_residency_released")

    def quarantine(self):
        """Close admission permanently for this process after unverified native retirement."""
        self.poisoned = True
        LOGGER.error("gpu_admission_quarantined")

    def grant_short(self, holder=None):
        """Lend one short lease without waiting; None while anything else may hold the GPU.

        ``holder`` names the borrower for status and logs only (None: an image job).
        """
        if (
            self.poisoned
            or self.residency is not None
            or self.calls
            or self.short is not None
            or self.exclusive is not None
            or self.host_paused() is not None
        ):
            return None
        self.short = Lease("short", holder=holder)
        return self.short

    def try_lease(self, kind="short", *, holder=None):
        """Return a short lease or None at once; the other kinds have their own entry points."""
        if kind != "short":
            raise ValueError("gpu_lease_kind_invalid")
        lease = self.grant_short(holder)
        LOGGER.info("gpu_short_lease_%s", "denied" if lease is None else "acquired")
        return lease

    def acquire_exclusive(self, job_id, *, eta_seconds):
        """Take the exclusive lease for one job, or raise AdmissionBusy with a finite code.

        Refused while the flag is off, the admission is quarantined, another exclusive lease is
        out, voice is resident, guarded inference runs, a short lease is out or the host already
        reports CORE paused. The mode starts at "pausing": from now on guarded inference and the
        harness admission fail fast with core_paused.
        """
        if not self.exclusive_jobs:
            code = "gpu_exclusive_disabled"
        elif self.poisoned:
            code = "gpu_admission_quarantined"
        elif self.exclusive is not None:
            code = "gpu_exclusive_held"
        elif self.residency is not None:
            code = "gpu_exclusive_voice_resident"
        elif self.calls:
            code = "gpu_exclusive_inference_in_flight"
        elif self.short is not None:
            code = "gpu_exclusive_short_lease_held"
        elif (
            type(job_id) is not str
            or not JOB_ID.fullmatch(job_id)
            or type(eta_seconds) is not int
            or not 1 <= eta_seconds <= MAX_EXCLUSIVE_SECONDS
        ):
            code = "gpu_exclusive_request_invalid"
        elif self.host_paused() is not None:
            code = "gpu_exclusive_host_paused"
        else:
            code = None
        if code is not None:
            LOGGER.warning("gpu_exclusive_denied code=%s", code)
            raise AdmissionBusy(code)
        self.exclusive = Lease("exclusive", job_id)
        self.mode = "pausing"
        self.deadline = self.clock() + eta_seconds
        LOGGER.info(
            "gpu_exclusive_acquired job_id=%s eta_seconds=%d", job_id, eta_seconds
        )
        return self.exclusive

    def set_mode(self, lease, mode):
        """Advance the exclusive lease pausing -> paused -> resuming; anything else is refused."""
        if lease is None or lease is not self.exclusive:
            raise AdmissionBusy("gpu_exclusive_not_held")
        if mode not in TRANSITIONS.get(self.mode, ()):
            raise AdmissionBusy("gpu_mode_transition_invalid")
        LOGGER.info(
            "gpu_mode_changed from=%s to=%s job_id=%s", self.mode, mode, lease.job_id
        )
        self.mode = mode

    def release_lease(self, lease):
        """Return the exact short or exclusive lease; a stale or foreign token changes nothing."""
        if lease is not None and lease is self.short:
            self.short = None
            LOGGER.info("gpu_short_lease_released")
            return True
        if lease is not None and lease is self.exclusive:
            self.exclusive, self.mode, self.deadline = None, "shared", None
            LOGGER.info("gpu_exclusive_released job_id=%s", lease.job_id)
            return True
        LOGGER.warning("gpu_lease_release_mismatch")
        return False

    @asynccontextmanager
    async def exclusive_lease(self, job_id, *, eta_seconds):
        """Hold the exclusive lease for a block and return it on every exit, cancellation included.

        The caller resumes CORE inside the block (in a shielded finally); releasing the lease
        only ends the in-app pause, and the host pause state keeps chat failing fast until the
        guard's llama-resume clears it.
        """
        lease = self.acquire_exclusive(job_id, eta_seconds=eta_seconds)
        try:
            yield lease
        finally:
            self.release_lease(lease)

    def snapshot(self):
        """Counts and states only, for /status and audit; never job inputs."""
        paused = self.core_paused()
        return dict(
            mode=self.mode
            if self.exclusive is not None
            else ("paused" if paused is not None else "shared"),
            source=None if paused is None else paused.source,
            retry_after=None if paused is None else paused.retry_after,
            residency=self.residency is not None,
            short=self.short is not None,
            exclusive=self.exclusive is not None,
            calls=sum(self.calls.values()),
            quarantined=self.poisoned,
        )

    @asynccontextmanager
    async def borrow(self, lease):
        """Authorize the current task only to use an existing resident group's shared CORE."""
        task = asyncio.current_task()
        if self.poisoned or lease is not self.residency or lease is None:
            raise AdmissionBusy("gpu_busy")
        paused = self.core_paused()
        if paused is not None:
            raise paused
        self.authorized[task] = lease
        try:
            yield
        finally:
            self.authorized.pop(task, None)

    @asynccontextmanager
    async def inference(self):
        """Count complete inference/context operations and prevent inherited child-task bypasses."""
        task = asyncio.current_task()
        paused = self.core_paused()
        if paused is not None:
            # Nothing was counted, so no quarantine: CORE is simply not serving now.
            LOGGER.warning("gpu_inference_core_paused source=%s", paused.source)
            raise paused
        if self.poisoned or (
            self.residency is not None
            and self.authorized.get(task) is not self.residency
        ):
            LOGGER.warning("gpu_inference_busy")
            raise AdmissionBusy("gpu_busy")
        self.calls[task] = self.calls.get(task, 0) + 1
        borrowed = task in self.authorized
        try:
            yield
        except asyncio.CancelledError:
            if not borrowed:
                self.quarantine()
            raise
        finally:
            self.calls[task] -= 1
            if not self.calls[task]:
                del self.calls[task]


def bind(coordinator):
    """Install exactly one optional coordinator for a supported single-worker app lifetime."""
    global _coordinator
    if _coordinator is not None:
        raise RuntimeError("gpu_coordinator_already_bound")
    _coordinator = coordinator
    LOGGER.info("gpu_admission_bound")


def unbind(coordinator):
    """Remove only the matching coordinator after the owning application has shut down."""
    global _coordinator
    if _coordinator is not coordinator:
        raise RuntimeError("gpu_coordinator_binding_mismatch")
    _coordinator = None
    LOGGER.info("gpu_admission_unbound")


def guard_gpu(function):
    """Guard an entire asynchronous inference entry point, preserving the disabled call verbatim.

    With a coordinator bound, a paused CORE raises CorePaused (503 core_paused) before the call.
    """

    @wraps(function)
    async def guarded(*args, **kwargs):
        """Retain admission across templates, classification and inference until the call exits."""
        gate = _coordinator
        if gate is None:
            return await function(*args, **kwargs)
        async with gate.inference():
            return await function(*args, **kwargs)

    return guarded
