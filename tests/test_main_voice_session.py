"""Test owner-group lifecycle, bounded attempts and joined retirement under adversarial asynchronous ordering."""

import asyncio
from uuid import uuid4

import pytest

from apps.api.voice_identity import Actor
from src.application.services.gpu_admission import AdmissionBusy, GPUAdmission
from src.application.services.voice_pipeline import VoiceError
from src.application.services.voice_session import VoiceSession


class DeferredRuntime:
    """Model a dependency that completes cancellation cleanup only when explicitly released by a test."""

    def __init__(self, owner, gate, lease):
        """Capture owner and held residency without native resource allocation."""
        self.owner, self.gate, self.lease = owner, gate, lease
        self.started = asyncio.Event()
        self.retired = asyncio.Event()
        self.allow_join = asyncio.Event()

    async def start(self):
        """Immediately report fake readiness without invoking an SDK."""
        return None

    def health(self):
        """Report a finite fake health state."""
        return None

    async def ask(self, raw, operation):
        """Suppress cancellation until cleanup joins and then attempt a stale result publication."""
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await self.allow_join.wait()
            self.retired.set()
        return {"answer": "stale"}

    async def close(self):
        """Assert shared admission remains held while this owned dependency retires."""
        assert self.gate.residency is self.lease


@pytest.mark.asyncio
async def test_cancelled_late_result_cannot_publish_or_release_early():
    """Retain owner/GPU admission through late dependency cleanup and reject delayed output."""
    gate = GPUAdmission()
    owner = Actor(uuid4(), "a" * 64)
    service = VoiceSession(DeferredRuntime, gate, lambda actor: True)
    await service.prepare(owner)
    await service.preparation
    runtime = service.runtime

    async def body():
        """Supply a neutral fake input only after owner admission."""
        return b"neutral"

    async def disconnected():
        """Keep the test client connected until explicit cancellation."""
        return False

    operation = str(uuid4())
    task = asyncio.create_task(service.submit(owner, operation, body, disconnected))
    await runtime.started.wait()
    cancel = asyncio.create_task(service.cancel(owner, operation))
    await asyncio.sleep(0.01)
    assert (
        not cancel.done() and service.owner == owner and gate.residency is runtime.lease
    )
    with pytest.raises(AdmissionBusy):
        async with gate.inference():
            pass
    runtime.allow_join.set()
    await cancel
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        runtime.retired.is_set() and service.runtime is None and gate.residency is None
    )
    await service.close()


@pytest.mark.asyncio
async def test_prepare_factory_failure_consumes_budget_and_releases_verified_empty_group():
    """Avoid leaking reservations when runtime construction fails before acquiring native resources."""
    gate = GPUAdmission()
    owner = Actor(uuid4(), "a" * 64)

    def factory(*args):
        """Reject startup before any worker or model is created."""
        raise RuntimeError("neutral_factory_failure")

    service = VoiceSession(factory, gate, lambda actor: True)
    for _ in range(3):
        await service.prepare(owner)
        await service.preparation
        assert (
            gate.residency is None
            and service.runtime is None
            and service.state == "error"
        )
    with pytest.raises(VoiceError):
        await service.prepare(owner)
    assert service.preparations == 3
    await service.close()


@pytest.mark.asyncio
async def test_retirement_failure_preserves_owner_and_quarantines_gpu():
    """Never clear ownership or reopen admission when a runtime cannot prove it has retired."""
    gate = GPUAdmission()
    owner = Actor(uuid4(), "a" * 64)

    class Runtime(DeferredRuntime):
        """Simulate a worker that cannot establish joined retirement."""

        async def close(self):
            """Fail cleanup without claiming that native work has stopped."""
            raise RuntimeError("neutral_cleanup_failure")

    service = VoiceSession(Runtime, gate, lambda actor: True)
    await service.prepare(owner)
    await service.preparation
    with pytest.raises(RuntimeError):
        await service.release(owner)
    assert gate.poisoned and gate.residency is not None and service.owner == owner
    assert service.status(owner)["error"] == "retirement_unverified"


class Clock:
    """Provide a manually advanced monotonic clock for budget and idle tests."""

    def __init__(self):
        """Start at an arbitrary positive time."""
        self.now = 1000.0

    def __call__(self):
        """Return the current fake time."""
        return self.now


class ProductRuntime:
    """Record which runtime operation each submission dispatched, without native work."""

    def __init__(self, owner, gate, lease):
        """Capture the lease and start with no recorded calls."""
        self.owner, self.gate, self.lease = owner, gate, lease
        self.calls = []
        self.closed = 0
        self.block = None
        self.joined = asyncio.Event()
        self.unhealthy = None

    async def start(self):
        """Report fake readiness."""
        return None

    def health(self):
        """Raise an injected health failure when a test sets one."""
        if self.unhealthy is not None:
            raise self.unhealthy

    async def ask(self, raw, operation):
        """Record the evaluation turn."""
        self.calls.append("ask")
        return {"answer": "neutral"}

    async def transcribe(self, raw, operation):
        """Record dictation, optionally blocking until cancelled, or report no speech."""
        self.calls.append("transcribe")
        if raw == b"silence":
            raise VoiceError("no_speech")
        if self.block is not None:
            try:
                await self.block.wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.02)
                self.joined.set()
                raise
        return {"transcript": "neutral"}

    async def speak(self, text, operation):
        """Record read-aloud."""
        self.calls.append("speak")
        return {"audio_base64": "AA=="}

    async def close(self):
        """Count joined retirements."""
        self.closed += 1


def product(gate=None, clock=None, valid=lambda actor: True):
    """Build a product-budget session with a fake runtime and clock."""
    from src.application.services.voice_session import PRODUCT_BUDGETS

    clock = clock or Clock()
    gate = gate or GPUAdmission()
    return (
        VoiceSession(ProductRuntime, gate, valid, PRODUCT_BUDGETS, clock),
        gate,
        clock,
    )


async def ready(service, owner):
    """Prepare and wait for readiness."""
    await service.prepare(owner)
    await service.preparation
    assert service.state == "ready"
    return service.runtime


async def run(service, owner, kind, body=b"neutral"):
    """Submit one operation with a fresh identifier and a connected client."""

    async def read_body():
        """Return the supplied neutral body."""
        return body

    async def disconnected():
        """Keep the fake client connected."""
        return False

    return await service.submit(owner, str(uuid4()), read_body, disconnected, kind)


@pytest.mark.asyncio
async def test_product_operations_dispatch_only_their_own_runtime_method():
    """Route transcribe and speak to their runtime methods and refuse the evaluation turn."""
    service, gate, _ = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    assert (await run(service, owner, "transcribe"))["transcript"] == "neutral"
    assert (await run(service, owner, "speak", "Xin chào"))["audio_base64"] == "AA=="
    for kind in ("turn", "ask", "other"):
        with pytest.raises(VoiceError, match="invalid_input"):
            await run(service, owner, kind)
    assert runtime.calls == ["transcribe", "speak"]
    await service.close()
    assert gate.residency is None


@pytest.mark.asyncio
async def test_evaluation_session_refuses_product_operations_and_keeps_status_shape():
    """Keep the accepted evaluation surface: turn only and the original status fields."""
    gate = GPUAdmission()
    owner = Actor(uuid4(), "a" * 64)
    service = VoiceSession(ProductRuntime, gate, lambda actor: True)
    runtime = await ready(service, owner)
    for kind in ("transcribe", "speak"):
        with pytest.raises(VoiceError, match="invalid_input"):
            await run(service, owner, kind)
    await run(service, owner, "turn")
    assert runtime.calls == ["ask"]
    assert service.status(owner) == dict(
        state="ready", remaining=23, preparations_remaining=2, error=None
    )
    await service.close()


@pytest.mark.asyncio
async def test_product_budgets_are_per_group_and_renew_on_prepare():
    """Exhaust one operation's 24 calls without affecting the other, then renew on the next Prepare."""
    service, gate, clock = product()
    owner = Actor(uuid4(), "a" * 64)
    await ready(service, owner)
    for _ in range(24):
        await run(service, owner, "transcribe")
    with pytest.raises(VoiceError, match="closed"):
        await run(service, owner, "transcribe")
    await run(service, owner, "speak", "Xin chào")
    status = service.status(owner)
    assert status["operations_remaining"] == {"speak": 23, "transcribe": 0}
    assert status["remaining"] == 0 and status["state"] == "ready"
    await service.release(owner)
    assert service.status(owner)["released"] == "owner"
    await ready(service, owner)
    assert service.status(owner)["operations_remaining"] == {
        "speak": 24,
        "transcribe": 24,
    }
    await run(service, owner, "transcribe")
    await service.close()
    assert gate.residency is None


@pytest.mark.asyncio
async def test_prepare_rate_limit_is_three_per_ten_minutes():
    """Refuse a fourth Prepare inside 600 s and allow it again once the oldest leaves the window."""
    service, gate, clock = product()
    owner = Actor(uuid4(), "a" * 64)
    for step in range(3):
        await ready(service, owner)
        await service.release(owner)
        clock.now += 100
    assert service.status(owner)["preparations_remaining"] == 0
    with pytest.raises(VoiceError, match="busy"):
        await service.prepare(owner)
    assert gate.residency is None and service.state == "idle"
    clock.now = 1000.0 + 599.9
    with pytest.raises(VoiceError, match="busy"):
        await service.prepare(owner)
    clock.now = 1000.0 + 600
    assert service.status(owner)["preparations_remaining"] == 1
    await ready(service, owner)
    await service.close()


@pytest.mark.asyncio
async def test_idle_release_after_120_seconds_without_activity():
    """Release a ready group exactly at the idle limit, measured from its last operation."""
    service, gate, clock = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    clock.now += 100
    await run(service, owner, "transcribe")
    clock.now += 119.9
    await service.check()
    assert service.state == "ready" and gate.residency is runtime.lease
    clock.now += 0.1
    await service.check()
    assert service.state == "idle" and gate.residency is None and runtime.closed == 1
    status = service.status(owner)
    assert status["released"] == "idle" and status["error"] is None
    assert status["idle_release_seconds"] == 120
    await service.close()


@pytest.mark.asyncio
async def test_idle_release_never_interrupts_an_operation_in_flight():
    """Skip idle release while an operation runs, then measure idleness from its end."""
    service, gate, clock = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    runtime.block = asyncio.Event()
    task = asyncio.create_task(run(service, owner, "transcribe"))
    await asyncio.sleep(0.01)
    clock.now += 500
    await service.check()
    assert service.state == "busy" and not task.done()
    runtime.block.set()
    await task
    await service.check()
    assert service.state == "ready"
    clock.now += 120
    await service.check()
    assert service.state == "idle" and gate.residency is None
    await service.close()


@pytest.mark.asyncio
async def test_release_joins_in_flight_operation_before_retiring():
    """Return from release only after the running operation's cancellation joined and the lease is free."""
    service, gate, _ = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    runtime.block = asyncio.Event()
    task = asyncio.create_task(run(service, owner, "transcribe"))
    await asyncio.sleep(0.01)
    assert service.state == "busy"
    await service.release(owner)
    assert runtime.joined.is_set() and runtime.closed >= 1
    assert gate.residency is None and service.runtime is None
    with pytest.raises(asyncio.CancelledError):
        await task
    status = service.status(owner)
    assert status["state"] == "idle" and status["released"] == "owner"
    await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raised, startup_error, shown",
    [
        (VoiceError("memory_low"), None, "memory_low"),
        (VoiceError("timeout"), None, "timeout"),
        (RuntimeError("PRIVATE_TEXT"), None, "dependency_failed"),
        (ValueError("core_not_ready"), "core_not_ready", "core_not_ready"),
    ],
)
async def test_a_failed_prepare_says_why(raised, startup_error, shown):
    """Only a finite code is shown; the group can be prepared again once the cause is gone."""
    gate = GPUAdmission()
    owner = Actor(uuid4(), "a" * 64)
    faults = [raised]

    class ShortRuntime(ProductRuntime):
        """Fail the first start only."""

        async def start(self):
            """Raise the injected fault once."""
            if faults:
                self.startup_error = startup_error
                raise faults.pop()

    from src.application.services.voice_session import PRODUCT_BUDGETS

    service = VoiceSession(
        ShortRuntime, gate, lambda actor: True, PRODUCT_BUDGETS, Clock()
    )
    await service.prepare(owner)
    await service.preparation
    status = service.status(owner)
    assert status["state"] == "error" and status["error"] == shown
    assert gate.residency is None
    await service.prepare(owner)
    await service.preparation
    status = service.status(owner)
    assert status["state"] == "ready" and status["error"] is None
    await service.close()


@pytest.mark.asyncio
async def test_release_during_product_prepare_ends_idle_without_error():
    """Treat an owner release during Prepare as a clean stop rather than a startup failure."""
    gate = GPUAdmission()
    owner = Actor(uuid4(), "a" * 64)
    started = asyncio.Event()

    class SlowRuntime(ProductRuntime):
        """Block startup until cancelled."""

        async def start(self):
            """Wait forever so release must cancel startup."""
            started.set()
            await asyncio.Future()

    from src.application.services.voice_session import PRODUCT_BUDGETS

    service = VoiceSession(
        SlowRuntime, gate, lambda actor: True, PRODUCT_BUDGETS, Clock()
    )
    await service.prepare(owner)
    await started.wait()
    await service.release(owner)
    status = service.status(owner)
    assert status["state"] == "idle" and status["error"] is None
    assert gate.residency is None and service.preparation is None
    await service.close()


@pytest.mark.asyncio
async def test_no_speech_keeps_group_and_health_failures_report_reason():
    """Keep the group after no speech; retire on expiry or a crossed floor with a visible reason."""
    service, gate, _ = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    with pytest.raises(VoiceError, match="no_speech"):
        await run(service, owner, "transcribe", b"silence")
    assert service.state == "ready" and runtime.closed == 0
    runtime.unhealthy = VoiceError("dependency_failed")
    await service.check()
    assert service.status(owner)["released"] == "unhealthy"
    assert gate.residency is None
    runtime = await ready(service, owner)
    runtime.unhealthy = VoiceError("closed")
    await service.check()
    assert service.status(owner)["released"] == "expired"
    await service.close()


@pytest.mark.asyncio
async def test_revoked_owner_is_released_by_watchdog():
    """Release the group when the owner's credential stops being valid."""
    allowed = {"value": True}
    service, gate, _ = product(valid=lambda actor: allowed["value"])
    owner = Actor(uuid4(), "a" * 64)
    await ready(service, owner)
    allowed["value"] = False
    await service.check()
    assert gate.residency is None and service.released == "revoked"
    await service.close()


@pytest.mark.asyncio
async def test_watch_loop_runs_checks_until_closed():
    """Drive the watchdog loop with a short interval and stop it on close."""
    service, gate, clock = product()
    owner = Actor(uuid4(), "a" * 64)
    await ready(service, owner)
    clock.now += 121
    watcher = asyncio.create_task(service.watch(interval=0.005))
    for _ in range(100):
        if service.state == "idle":
            break
        await asyncio.sleep(0.005)
    assert service.released == "idle"
    await service.close()
    await asyncio.wait_for(watcher, 1)


@pytest.mark.parametrize(
    "budgets",
    [
        dict(operations=frozenset()),
        dict(operations=frozenset({"shell"})),
        dict(per_group=True),
        dict(per_group=True, preparation_window=0),
    ],
)
def test_invalid_budgets_are_refused(budgets):
    """Refuse empty or unknown operations and per-group budgets without a positive window."""
    from src.application.services.voice_session import VoiceBudgets

    with pytest.raises(ValueError, match="voice_budgets"):
        VoiceSession(
            ProductRuntime, GPUAdmission(), lambda a: True, VoiceBudgets(**budgets)
        )
    with pytest.raises(ValueError, match="voice_budgets"):
        VoiceSession(ProductRuntime, GPUAdmission(), lambda a: True, dict(budgets))


@pytest.mark.asyncio
async def test_cancel_before_work_starts_keeps_the_group_ready():
    """A cancel during body admission never touches the runtime, so the group is not retired."""
    service, gate, _ = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    operation = str(uuid4())
    reading = asyncio.Event()

    async def read_body():
        """Block the upload until the owner cancels."""
        reading.set()
        await asyncio.Future()

    async def disconnected():
        """Keep the fake client connected."""
        return False

    submitted = asyncio.create_task(
        service.submit(owner, operation, read_body, disconnected, "transcribe")
    )
    await reading.wait()
    await service.cancel(owner, operation)
    with pytest.raises(asyncio.CancelledError):
        await submitted
    assert runtime.calls == [] and runtime.closed == 0
    assert service.state == "ready" and service.runtime is runtime
    assert gate.residency is service.lease is not None
    assert (await run(service, owner, "transcribe"))["transcript"] == "neutral"
    await service.close()
    assert runtime.closed == 1 and gate.residency is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, code",
    [(TimeoutError(), "timeout"), (RuntimeError("upload"), "dependency_failed")],
)
async def test_body_failure_before_work_starts_keeps_the_group_ready(failure, code):
    """A failed or timed-out upload reports its code but does not retire the untouched group."""
    service, gate, _ = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)

    async def read_body():
        """Fail the upload before any runtime method is dispatched."""
        raise failure

    async def disconnected():
        """Keep the fake client connected."""
        return False

    with pytest.raises(VoiceError, match=code):
        await service.submit(owner, str(uuid4()), read_body, disconnected, "speak")
    assert runtime.calls == [] and runtime.closed == 0 and service.state == "ready"
    await service.close()


@pytest.mark.asyncio
async def test_cancel_after_work_starts_still_retires_the_group():
    """Once the runtime method runs, a cancel joins it and retires the group as before."""
    service, gate, _ = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    runtime.block = asyncio.Event()
    operation = str(uuid4())

    async def read_body():
        """Return a neutral body at once."""
        return b"neutral"

    async def disconnected():
        """Keep the fake client connected."""
        return False

    submitted = asyncio.create_task(
        service.submit(owner, operation, read_body, disconnected, "transcribe")
    )
    while runtime.calls != ["transcribe"]:
        await asyncio.sleep(0)
    await service.cancel(owner, operation)
    with pytest.raises(asyncio.CancelledError):
        await submitted
    assert runtime.joined.is_set() and runtime.closed == 1
    assert service.runtime is None and gate.residency is None
    await service.close()


@pytest.mark.asyncio
async def test_stop_watch_wakes_the_watchdog_without_another_check():
    """Closing wakes a sleeping watchdog at once, and it runs no check after admission closes."""
    service, gate, clock = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    watcher = asyncio.create_task(service.watch(interval=60))
    await asyncio.sleep(0)
    clock.now += 121
    service.stop_watch()
    await asyncio.wait_for(watcher, 1)
    assert service.closed and service.released is None and runtime.closed == 0
    await service.close()
    assert runtime.closed == 1 and gate.residency is None


@pytest.mark.asyncio
async def test_a_group_loaded_without_dictation_still_reads_and_says_so():
    """Dictation is refused before its body is read and the group stays ready to read aloud."""
    service, gate, _ = product()
    owner = Actor(uuid4(), "a" * 64)
    runtime = await ready(service, owner)
    runtime.unavailable = frozenset({"transcribe"})
    status = service.status(owner)
    assert status["operations_remaining"] == {"speak": 24, "transcribe": 0}
    assert status["remaining"] == 24
    with pytest.raises(VoiceError, match="gpu_busy"):
        await run(service, owner, "transcribe")
    assert service.status(owner)["state"] == "ready"
    await run(service, owner, "speak", "Xin chào")
    assert runtime.calls == ["speak"]
    await service.close()
    assert gate.residency is None
