"""In-app GPU lease kinds and the core_paused fast-fail (ADR-228, INFRA-2).

Covers the lease matrix (residency, short, exclusive), cancellation, quarantine, the host pause
record reader, the harness admission gate, the HTTP mapping and flag-off identity. Nothing here
touches a GPU, a model or the real runtime directory.
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI

from apps.harness import main as harness_main
from apps.harness.routes import STREAM_MESSAGES, stream_error_code
from apps.harness.service import (
    AdmissionBusy as SlotBusy,
    CorePausedError,
    HarnessError,
    PreemptibleAdmission,
)
from apps.harness.voice import HarnessGPUAdmission
from src.application.services import gpu_admission
from src.application.services.gpu_admission import (
    AdmissionBusy,
    CorePaused,
    GPUAdmission,
    guard_gpu,
)
from src.infrastructure import gpu_pause_state
from src.infrastructure.gpu_pause_state import HostPause, HostPauseState
from test_image_generation_backend import (  # noqa: F401 (layout is a fixture)
    FakeSpawner,
    backend_for,
    layout,
    request,
    success,
)

JOB = "job-0001"


class Clock:
    """A monotonic clock a test advances by hand."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class HostProbe:
    """Stand in for HostPauseState: None while CORE serves, a HostPause while paused."""

    def __init__(self):
        self.value, self.calls = None, 0

    def __call__(self):
        self.calls += 1
        return self.value


def exclusive_admission(cls=HarnessGPUAdmission, host=None, clock=None):
    admission = cls() if clock is None else cls(clock=clock)
    admission.configure_exclusive(host_pause=host)
    return admission


def refused(admission, code, **options):
    with pytest.raises(AdmissionBusy) as caught:
        admission.acquire_exclusive(
            options.get("job_id", JOB), eta_seconds=options.get("eta", 600)
        )
    assert str(caught.value) == code
    assert admission.exclusive is None and admission.mode == "shared"


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


# -- lease matrix ---------------------------------------------------------------------------------


def test_flag_off_refuses_every_exclusive_lease_and_never_reads_the_host():
    for admission in (GPUAdmission(), HarnessGPUAdmission()):
        refused(admission, "gpu_exclusive_disabled")
        assert admission.core_paused() is None and admission.host_pause is None
        assert admission.snapshot()["mode"] == "shared"


def test_voice_residency_blocks_short_and_exclusive_leases():
    admission = exclusive_admission()
    lease = admission.acquire()
    assert admission.try_lease("short") is None and admission.try_image_lease() is None
    refused(admission, "gpu_exclusive_voice_resident")
    admission.release(lease)
    assert admission.try_lease() is not None


def test_a_short_lease_blocks_voice_a_second_short_and_exclusive():
    admission = exclusive_admission()
    short = admission.try_lease("short")
    assert isinstance(short, gpu_admission.Lease) and short.kind == "short"
    assert admission.short is short
    assert admission.try_lease() is None
    with pytest.raises(AdmissionBusy, match="gpu_busy"):
        admission.acquire()
    refused(admission, "gpu_exclusive_short_lease_held")
    assert admission.release_lease(short) is True
    assert admission.acquire_exclusive(JOB, eta_seconds=60) is not None


def test_an_exclusive_lease_blocks_voice_short_and_a_second_exclusive():
    admission = exclusive_admission()
    lease = admission.acquire_exclusive(JOB, eta_seconds=600)
    assert lease.kind == "exclusive" and lease.job_id == JOB
    assert admission.mode == "pausing"
    with pytest.raises(CorePaused) as caught:
        admission.acquire()
    assert caught.value.code == "core_paused" and caught.value.source == "app"
    assert isinstance(caught.value, AdmissionBusy)
    assert admission.residency is None
    assert admission.try_lease() is None and admission.try_image_lease() is None
    with pytest.raises(AdmissionBusy, match="gpu_exclusive_held"):
        admission.acquire_exclusive("job-0002", eta_seconds=60)
    assert admission.exclusive is lease
    admission.release_lease(lease)
    assert admission.mode == "shared"
    voice = admission.acquire()
    admission.release(voice)
    assert not admission.poisoned


def test_inference_in_flight_and_quarantine_refuse_exclusive():
    admission = exclusive_admission()
    admission.calls[object()] = 1
    refused(admission, "gpu_exclusive_inference_in_flight")
    admission.calls.clear()
    admission.quarantine()
    refused(admission, "gpu_admission_quarantined")


def test_a_host_pause_refuses_exclusive_short_and_voice():
    probe = HostProbe()
    admission = exclusive_admission(host=probe)
    probe.value = HostPause("paused", JOB, 120)
    refused(admission, "gpu_exclusive_host_paused")
    assert admission.try_lease() is None
    with pytest.raises(CorePaused) as caught:
        admission.acquire()
    assert caught.value.source == "host" and caught.value.retry_after == 120
    probe.value = None
    assert admission.try_lease() is not None


@pytest.mark.parametrize(
    "job_id, eta",
    [
        ("", 60),
        ("-lead", 60),
        ("has space", 60),
        ("x" * 65, 60),
        (123, 60),
        (JOB, 0),
        (JOB, gpu_admission.MAX_EXCLUSIVE_SECONDS + 1),
        (JOB, True),
        (JOB, 60.0),
    ],
)
def test_exclusive_arguments_are_bounded(job_id, eta):
    refused(
        exclusive_admission(), "gpu_exclusive_request_invalid", job_id=job_id, eta=eta
    )


@pytest.mark.parametrize("eta", [1, gpu_admission.MAX_EXCLUSIVE_SECONDS])
def test_exclusive_eta_boundaries_are_accepted(eta):
    admission = exclusive_admission()
    lease = admission.acquire_exclusive("x" * 64, eta_seconds=eta)
    assert admission.retry_after() == eta
    admission.release_lease(lease)


def test_retry_after_counts_down_then_falls_back():
    clock = Clock()
    admission = exclusive_admission(clock=clock)
    admission.acquire_exclusive(JOB, eta_seconds=100)
    assert admission.core_paused().retry_after == 100
    clock.now += 40.5
    assert admission.core_paused().retry_after == 60
    clock.now += 100
    assert admission.core_paused().retry_after == gpu_admission.UNKNOWN_RETRY_SECONDS


def test_mode_transitions_follow_the_job_and_refuse_anything_else():
    admission = exclusive_admission()
    lease = admission.acquire_exclusive(JOB, eta_seconds=600)
    with pytest.raises(AdmissionBusy, match="gpu_exclusive_not_held"):
        admission.set_mode(gpu_admission.Lease("exclusive", JOB), "paused")
    with pytest.raises(AdmissionBusy, match="gpu_mode_transition_invalid"):
        admission.set_mode(lease, "shared")
    admission.set_mode(lease, "paused")
    with pytest.raises(AdmissionBusy, match="gpu_mode_transition_invalid"):
        admission.set_mode(lease, "pausing")
    admission.set_mode(lease, "resuming")
    with pytest.raises(AdmissionBusy, match="gpu_mode_transition_invalid"):
        admission.set_mode(lease, "paused")
    assert admission.snapshot()["mode"] == "resuming"
    admission.release_lease(lease)
    with pytest.raises(AdmissionBusy, match="gpu_exclusive_not_held"):
        admission.set_mode(lease, "paused")


def test_a_pause_that_fails_early_can_go_straight_to_resuming():
    admission = exclusive_admission()
    lease = admission.acquire_exclusive(JOB, eta_seconds=600)
    admission.set_mode(lease, "resuming")
    admission.release_lease(lease)
    assert admission.mode == "shared"


def test_stale_or_foreign_tokens_release_nothing(caplog):
    admission = exclusive_admission()
    lease = admission.acquire_exclusive(JOB, eta_seconds=60)
    assert admission.release_lease(None) is False
    assert admission.release_lease(gpu_admission.Lease("exclusive", JOB)) is False
    assert admission.release_lease(object()) is False
    assert admission.exclusive is lease
    assert "gpu_lease_release_mismatch" in caplog.text
    assert admission.release_lease(lease) is True
    assert admission.release_lease(lease) is False


def test_try_lease_names_only_the_short_kind():
    admission = exclusive_admission()
    for kind in ("exclusive", "residency", "image"):
        with pytest.raises(ValueError, match="gpu_lease_kind_invalid"):
            admission.try_lease(kind)
    assert admission.short is None


def test_configure_refuses_while_a_lease_is_out():
    admission = HarnessGPUAdmission()
    short = admission.try_image_lease()
    with pytest.raises(AdmissionBusy, match="gpu_busy"):
        admission.configure_exclusive()
    assert not admission.exclusive_jobs
    admission.release_image_lease(short)
    admission.configure_exclusive()
    assert admission.exclusive_jobs


def test_snapshot_holds_counts_and_states_only():
    probe = HostProbe()
    admission = exclusive_admission(host=probe)
    assert admission.snapshot() == dict(
        mode="shared",
        source=None,
        retry_after=None,
        residency=False,
        short=False,
        exclusive=False,
        calls=0,
        quarantined=False,
    )
    probe.value = HostPause("failed", JOB, None)
    snapshot = admission.snapshot()
    assert snapshot["mode"] == "paused" and snapshot["source"] == "host"
    assert JOB not in json.dumps(snapshot)


# -- cancellation and guarded inference -----------------------------------------------------------


@pytest.mark.asyncio
async def test_exclusive_lease_is_returned_when_the_job_is_cancelled():
    admission = exclusive_admission()
    entered = asyncio.Event()

    async def job():
        async with admission.exclusive_lease(JOB, eta_seconds=600) as lease:
            admission.set_mode(lease, "paused")
            entered.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(job())
    await asyncio.wait_for(entered.wait(), 5)
    assert admission.core_paused() is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admission.exclusive is None and admission.mode == "shared"
    assert admission.core_paused() is None and not admission.poisoned


@pytest.mark.asyncio
async def test_exclusive_lease_is_returned_when_the_job_fails():
    admission = exclusive_admission()
    with pytest.raises(RuntimeError):
        async with admission.exclusive_lease(JOB, eta_seconds=60):
            raise RuntimeError("worker")
    assert admission.exclusive is None


@pytest.mark.asyncio
async def test_a_refused_exclusive_lease_never_enters_the_block():
    admission = exclusive_admission()
    voice = admission.acquire()
    entered = False
    with pytest.raises(AdmissionBusy, match="voice_resident"):
        async with admission.exclusive_lease(JOB, eta_seconds=60):
            entered = True
    assert not entered and admission.residency is voice


@pytest.mark.asyncio
async def test_guarded_inference_fails_fast_while_paused_without_quarantine():
    admission = exclusive_admission()
    calls = []

    @guard_gpu
    async def infer():
        calls.append(1)
        return "answer"

    gpu_admission.bind(admission)
    try:
        assert await infer() == "answer"
        lease = admission.acquire_exclusive(JOB, eta_seconds=300)
        with pytest.raises(CorePaused) as caught:
            await asyncio.wait_for(infer(), 1)
        assert caught.value.retry_after == 300
        assert calls == [1] and not admission.calls and not admission.poisoned
        admission.release_lease(lease)
        assert await infer() == "answer"
    finally:
        gpu_admission.unbind(admission)


@pytest.mark.asyncio
async def test_an_unborrowed_cancel_still_quarantines_with_exclusive_configured():
    admission = exclusive_admission()
    started = asyncio.Event()

    async def call():
        async with admission.inference():
            started.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(call())
    await asyncio.wait_for(started.wait(), 5)
    refused(admission, "gpu_exclusive_inference_in_flight")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admission.poisoned and not admission.calls
    refused(admission, "gpu_admission_quarantined")


@pytest.mark.asyncio
async def test_a_borrowed_voice_call_fails_fast_when_the_host_pauses():
    probe = HostProbe()
    admission = exclusive_admission(host=probe)
    lease = admission.acquire()
    probe.value = HostPause("paused", JOB, 30)
    with pytest.raises(CorePaused):
        async with admission.borrow(lease):
            raise AssertionError("not reached")
    assert not admission.authorized and not admission.poisoned


@pytest.mark.asyncio
async def test_flag_off_inference_and_leases_never_consult_a_probe():
    admission = GPUAdmission()
    assert admission.host_pause is None and not admission.exclusive_jobs
    async with admission.inference():
        pass
    lease = admission.acquire()
    async with admission.borrow(lease):
        async with admission.inference():
            pass
    admission.release(lease)
    assert admission.core_paused() is None and not admission.poisoned


# -- host pause record ------------------------------------------------------------------------------


def write_state(runtime, **values):
    record = dict(stack="core", state="paused", job=JOB)
    record.update(values)
    path = runtime / gpu_pause_state.STATE_NAME
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return path


def iso(delta):
    return (datetime.now(timezone.utc) + timedelta(seconds=delta)).isoformat()


@pytest.fixture
def runtime(tmp_path):
    directory = tmp_path / "run"
    directory.mkdir(mode=0o700)
    return directory


def probe_for(runtime, stack="core"):
    return HostPauseState.from_environ(stack, {"XDG_RUNTIME_DIR": str(runtime)})


def test_no_record_means_core_serves(runtime):
    assert probe_for(runtime)() is None


@pytest.mark.parametrize("state", ["pausing", "paused", "resuming"])
def test_a_record_of_this_stack_pauses_with_a_bounded_retry(runtime, state):
    write_state(runtime, state=state, expected_end=iso(300))
    paused = probe_for(runtime)()
    assert paused.state == state and paused.job == JOB
    assert 295 <= paused.retry_after <= 300


def test_a_failed_record_pauses_without_a_retry_time(runtime):
    write_state(runtime, state="failed", expected_end=iso(300))
    assert probe_for(runtime)() == HostPause("failed", JOB, None)


@pytest.mark.parametrize(
    "end",
    [None, "soon", "2026-12-18T10:00:00", "past"],
)
def test_an_unknown_or_past_end_gives_the_default_retry(runtime, end):
    # The past time is computed at run time so every xdist worker collects the same test ids.
    write_state(runtime, expected_end=iso(-10) if end == "past" else end)
    assert probe_for(runtime)().retry_after == gpu_pause_state.UNKNOWN_RETRY_SECONDS


def test_a_far_end_is_capped(runtime):
    write_state(runtime, expected_end=iso(99999))
    assert probe_for(runtime)().retry_after == gpu_pause_state.MAX_RETRY_SECONDS


def test_the_other_stacks_record_does_not_pause_this_app(runtime):
    write_state(runtime, stack="unrestricted")
    assert probe_for(runtime, "core")() is None
    assert probe_for(runtime, "unrestricted")() is not None


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"[]",
        b'{"stack": "core"}',
        b'{"stack": "core", "state": "running"}',
        b'{"stack": "elsewhere", "state": "paused"}',
        b'{"stack": "core", "state": "paused", "state": "paused"}',
        b" " * (gpu_pause_state.MAX_BYTES + 1),
    ],
)
def test_an_untrusted_record_reads_as_paused(runtime, content, caplog):
    """Fail closed: a record nobody can read never sends chat to a stopped CORE."""
    path = runtime / gpu_pause_state.STATE_NAME
    path.write_bytes(content)
    paused = probe_for(runtime)()
    assert paused.state == "invalid" and paused.job is None
    assert paused.retry_after == gpu_pause_state.UNKNOWN_RETRY_SECONDS
    assert "gpu_host_state_changed from=absent to=invalid" in caplog.text


def test_a_symlink_or_directory_record_is_invalid(runtime, tmp_path):
    target = tmp_path / "target.json"
    target.write_text(json.dumps(dict(stack="core", state="paused")))
    path = runtime / gpu_pause_state.STATE_NAME
    path.symlink_to(target)
    assert probe_for(runtime)().state == "invalid"
    path.unlink()
    path.mkdir()
    assert probe_for(runtime)().state == "invalid"


def test_state_changes_are_logged_once(runtime, caplog):
    caplog.set_level(logging.INFO)
    probe = probe_for(runtime)
    write_state(runtime)
    for _ in range(3):
        probe()
    (runtime / gpu_pause_state.STATE_NAME).unlink()
    probe()
    probe()
    assert caplog.text.count("gpu_host_state_changed from=absent to=paused") == 1
    assert caplog.text.count("gpu_host_state_changed from=paused to=absent") == 1
    assert JOB not in caplog.text


@pytest.mark.parametrize(
    "environ, stack",
    [
        ({}, "core"),
        ({"XDG_RUNTIME_DIR": ""}, "core"),
        ({"XDG_RUNTIME_DIR": "relative/run"}, "core"),
        ({"XDG_RUNTIME_DIR": "/run/user/1"}, "other"),
    ],
)
def test_an_unusable_runtime_dir_gives_no_probe(environ, stack, caplog):
    assert HostPauseState.from_environ(stack, environ) is None
    assert "gpu_host_state_unavailable" in caplog.text


@pytest.mark.parametrize(
    "value, enabled",
    [
        (None, False),
        ("", False),
        ("0", False),
        ("1", True),
        (" 1", False),
        ("true", False),
    ],
)
def test_exclusive_jobs_come_with_video_or_music_set_to_exactly_one(value, enabled):
    video, music = gpu_pause_state.SWITCHES
    assert (video, music) == (
        "ASSISTANT_VIDEO_GENERATION_ENABLED",
        "ASSISTANT_MUSIC_GENERATION_ENABLED",
    )
    for name, other in ((video, music), (music, video)):
        for rest in ({}, {other: "0"}, {"ASSISTANT_GPU_EXCLUSIVE_JOBS": "0"}):
            environ = rest if value is None else rest | {name: value}
            assert gpu_pause_state.exclusive_jobs_enabled(environ) is enabled
    # The switch it once had decides nothing any more.
    old = {"ASSISTANT_GPU_EXCLUSIVE_JOBS": "1"}
    assert gpu_pause_state.exclusive_jobs_enabled(old) is False


# -- the harness CORE slot ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_a_gate_the_slot_is_unchanged():
    admission = PreemptibleAdmission()
    assert admission.pause_gate is None and admission.paused() is None
    async with admission:
        assert admission.locked()
    async with admission.background():
        pass


@pytest.mark.asyncio
async def test_a_paused_core_refuses_the_slot_at_once():
    admission = PreemptibleAdmission()
    probe = HostProbe()
    admission.pause_gate = probe
    probe.value = HostPause("paused", JOB, 90)
    with pytest.raises(CorePausedError) as caught:
        await asyncio.wait_for(admission.acquire(), 0.5)
    assert caught.value.code == "core_paused" and caught.value.status == 503
    assert caught.value.retry_after == 90 and isinstance(caught.value, HarnessError)
    assert not admission.locked()
    with pytest.raises(SlotBusy, match="core_paused"):
        async with admission.background():
            raise AssertionError("not reached")
    probe.value = None
    async with admission:
        assert admission.locked()


@pytest.mark.asyncio
async def test_a_pause_that_begins_while_queued_fails_the_waiter_and_frees_the_slot():
    admission = PreemptibleAdmission()
    probe = HostProbe()
    admission.pause_gate = probe
    await admission.acquire()
    waiter = asyncio.create_task(admission.acquire())
    await settle()
    probe.value = HostPause("pausing", JOB, 600)
    admission.release()
    with pytest.raises(CorePausedError):
        await waiter
    assert not admission._lock.locked()
    probe.value = None
    async with admission:
        pass


@pytest.mark.asyncio
async def test_a_gate_that_raises_after_the_wait_releases_the_slot():
    admission = PreemptibleAdmission()
    calls = []

    def gate():
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("probe")
        return None

    admission.pause_gate = gate
    with pytest.raises(RuntimeError):
        await admission.acquire()
    assert not admission._lock.locked()


@pytest.mark.asyncio
async def test_a_cancelled_waiter_leaves_the_slot_consistent_while_paused():
    admission = PreemptibleAdmission()
    probe = HostProbe()
    admission.pause_gate = probe
    await admission.acquire()
    waiter = asyncio.create_task(admission.acquire())
    await settle()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    admission.release()
    assert not admission._lock.locked() and admission._waiting == 0


@pytest.mark.asyncio
async def test_the_harness_gate_follows_the_gpu_admission():
    gpu = exclusive_admission()
    slot = PreemptibleAdmission()
    slot.pause_gate = gpu.core_paused
    lease = gpu.acquire_exclusive(JOB, eta_seconds=120)
    with pytest.raises(CorePausedError) as caught:
        await slot.acquire()
    assert caught.value.retry_after == 120
    gpu.release_lease(lease)
    async with slot:
        pass


# -- HTTP and stream mapping ----------------------------------------------------------------------


def test_core_paused_maps_to_503_with_retry_after_in_detail():
    error = CorePausedError(42)
    assert harness_main.error_detail(error.code, error) == {
        "detail": {"code": "core_paused", "retry_after": 42}
    }
    assert harness_main.error_detail("core_paused", CorePausedError(None)) == {
        "detail": {"code": "core_paused"}
    }
    # Only core_paused carries a retry time.
    other = HarnessError("inference_busy", 503)
    other.retry_after = 5
    assert "retry_after" not in harness_main.error_detail(other.code, other)["detail"]


def test_streams_end_with_the_core_paused_code():
    assert stream_error_code(CorePausedError(10), None) == "core_paused"
    assert "paused" in STREAM_MESSAGES["core_paused"]


@pytest.mark.asyncio
async def test_the_harness_handler_sends_retry_after(monkeypatch):
    import httpx

    app = FastAPI()

    @app.get("/paused")
    async def paused():
        raise CorePausedError(77)

    @app.get("/busy")
    async def busy():
        raise HarnessError("inference_busy", 503)

    handler = None
    composed = harness_main.compose(FastAPI())
    for kind, function in composed.exception_handlers.items():
        if kind is HarnessError:
            handler = function
    assert handler is not None
    app.add_exception_handler(HarnessError, handler)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        response = await http.get("/paused")
        assert response.status_code == 503
        assert response.headers["retry-after"] == "77"
        assert response.json() == {"detail": {"code": "core_paused", "retry_after": 77}}
        response = await http.get("/busy")
        assert response.status_code == 503 and "retry-after" not in response.headers


@pytest.mark.asyncio
async def test_the_voice_app_maps_core_paused_to_503(tmp_path):
    """apps/api/voice keeps gpu_busy 409 and answers a paused CORE with 503 core_paused."""
    import httpx

    from apps.api.voice import compose as compose_voice_app
    from tests.test_main_voice_routes import Runtime

    composed = compose_voice_app(
        FastAPI(), auth_file=tmp_path / "auth", runtime_factory=Runtime
    )
    app = FastAPI()
    for kind in (CorePaused, AdmissionBusy):
        app.add_exception_handler(kind, composed.exception_handlers[kind])

    @app.get("/paused")
    async def paused():
        raise CorePaused(15)

    @app.get("/unknown")
    async def unknown():
        raise CorePaused(None)

    @app.get("/busy")
    async def busy():
        raise AdmissionBusy("gpu_busy")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        response = await http.get("/paused")
        assert response.status_code == 503 and response.json() == {
            "code": "core_paused"
        }
        assert response.headers["retry-after"] == "15"
        response = await http.get("/unknown")
        assert response.status_code == 503 and "retry-after" not in response.headers
        response = await http.get("/busy")
        assert response.status_code == 409 and response.json() == {"code": "gpu_busy"}


# -- composition and flag-off identity ------------------------------------------------------------


def test_flag_off_keeps_the_adr204_admission_choice():
    class Voice:
        admission = HarnessGPUAdmission()

    voice = Voice()
    assert harness_main.gpu_admission_for(None, "core", {}) is None
    assert harness_main.gpu_admission_for(voice, "core", {}) is voice.admission
    assert not voice.admission.exclusive_jobs
    for value in ("", "0", "yes"):
        environ = dict.fromkeys(gpu_pause_state.SWITCHES, value)
        assert harness_main.gpu_admission_for(None, "core", environ) is None


@pytest.mark.parametrize("switch", gpu_pause_state.SWITCHES)
def test_video_or_music_configures_the_voice_or_a_standalone_admission(
    tmp_path, switch
):
    environ = {switch: "1", "XDG_RUNTIME_DIR": str(tmp_path)}

    class Voice:
        admission = HarnessGPUAdmission()

    voice = Voice()
    admission = harness_main.gpu_admission_for(voice, "core", environ)
    assert admission is voice.admission and admission.exclusive_jobs
    assert isinstance(admission.host_pause, HostPauseState)
    alone = harness_main.gpu_admission_for(None, "unrestricted", environ)
    assert isinstance(alone, HarnessGPUAdmission) and alone.exclusive_jobs
    assert alone.host_pause.stack == "unrestricted"
    write_state(tmp_path, stack="unrestricted")
    assert isinstance(alone.core_paused(), CorePaused)
    os.unlink(tmp_path / gpu_pause_state.STATE_NAME)
    assert alone.core_paused() is None


@pytest.mark.asyncio
async def test_flag_off_composition_sets_no_gate(tmp_path, monkeypatch):
    monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    from test_harness_voice_composition import build

    app, _, _ = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app):
        assert app.state.product_harness.admission.pause_gate is None
        assert app.state.gpu_admission is None


@pytest.mark.asyncio
async def test_flag_on_composition_fails_chat_fast_while_the_host_is_paused(
    tmp_path, monkeypatch, auth_settings, private_home
):
    from test_harness_voice_composition import UI, build, client, pair

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("ASSISTANT_VIDEO_GENERATION_ENABLED", "1")
    monkeypatch.delenv("ASSISTANT_VOICE_ENABLED", raising=False)
    app, _, inference = build(tmp_path, monkeypatch, voice=False)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        admission = app.state.gpu_admission
        assert admission is not None and admission.exclusive_jobs
        assert app.state.product_harness.admission.pause_gate == admission.core_paused
        body = {"messages": [{"role": "user", "content": "xin chao"}], "stream": True}
        write_state(runtime, expected_end=iso(200))
        response = await http.post("/v1/chat/completions", headers=UI, json=body)
        assert b"core_paused" in response.content and b"fixture" not in response.content
        assert inference.calls == []
        os.unlink(runtime / gpu_pause_state.STATE_NAME)
        response = await http.post("/v1/chat/completions", headers=UI, json=body)
        assert response.status_code == 200 and b"fixture" in response.content


@pytest.mark.asyncio
async def test_voice_prepare_answers_core_paused_while_an_exclusive_job_runs(
    tmp_path, monkeypatch, auth_settings, private_home
):
    from test_harness_voice_composition import VOICE, UI, build, client, code, pair

    monkeypatch.setenv("ASSISTANT_MUSIC_GENERATION_ENABLED", "1")
    app, harness, _ = build(tmp_path, monkeypatch)
    async with app.router.lifespan_context(app), client(app) as http:
        await pair(http, auth_settings)
        admission = app.state.harness_voice.admission
        assert app.state.gpu_admission is admission and admission.exclusive_jobs
        lease = admission.acquire_exclusive(JOB, eta_seconds=300)
        response = await http.post(VOICE + "/prepare", headers=UI)
        assert response.status_code == 503 and code(response) == "core_paused"
        assert 1 <= int(response.headers["retry-after"]) <= 300
        assert not harness.runtimes and admission.residency is None
        admission.release_lease(lease)
        response = await http.post(VOICE + "/prepare", headers=UI)
        assert response.status_code == 202


# -- image jobs take short leases -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_image_job_holds_a_short_lease_that_blocks_exclusive(layout):  # noqa: F811
    admission = exclusive_admission()
    gate, running = asyncio.Event(), asyncio.Event()
    inner = success()

    async def script(child, argv):
        running.set()
        await gate.wait()
        await inner(child, argv)

    backend = backend_for(layout, FakeSpawner(script), gpu_coordinator=admission)
    task = asyncio.ensure_future(backend.generate(request()))
    await asyncio.wait_for(running.wait(), 5)
    assert admission.short is not None and admission.short.kind == "short"
    refused(admission, "gpu_exclusive_short_lease_held")
    gate.set()
    media = await task
    assert media.details["device"] == "cuda" and admission.short is None


@pytest.mark.asyncio
async def test_an_image_job_runs_on_the_cpu_while_core_is_paused(layout):  # noqa: F811
    admission = exclusive_admission()
    lease = admission.acquire_exclusive(JOB, eta_seconds=600)
    spawn = FakeSpawner(success(device="cpu"))
    backend = backend_for(layout, spawn, gpu_coordinator=admission)
    media = await backend.generate(request())
    assert media.details["device"] == "cpu" and spawn.calls[0][0][-1] == "cpu"
    assert admission.short is None and admission.exclusive is lease


@pytest.mark.asyncio
async def test_a_generic_admission_lends_the_short_kind_to_image_jobs(layout, caplog):  # noqa: F811
    """A coordinator without the ADR-204 names is asked for try_lease("short")."""
    caplog.set_level(logging.INFO)
    admission = GPUAdmission()
    seen = []
    inner = success()

    async def script(child, argv):
        seen.append(admission.short)
        await inner(child, argv)

    backend = backend_for(layout, FakeSpawner(script), gpu_coordinator=admission)
    media = await backend.generate(request())
    assert media.details["device"] == "cuda"
    assert seen[0] is not None and seen[0].kind == "short" and admission.short is None
    assert "gpu_short_lease_acquired" in caplog.text
    assert "gpu_short_lease_released" in caplog.text


@pytest.mark.asyncio
async def test_the_voice_admission_keeps_the_adr204_audit_lines(layout, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    admission = HarnessGPUAdmission()
    backend = backend_for(layout, FakeSpawner(success()), gpu_coordinator=admission)
    await backend.generate(request())
    assert "gpu_image_lease_acquired" in caplog.text
    assert "gpu_image_lease_released" in caplog.text
    assert "gpu_short_lease" not in caplog.text


@pytest.mark.asyncio
async def test_a_generation_job_fails_with_core_paused_without_running():
    from uuid import uuid4

    from apps.harness.generation import GenerationJobs
    from src.application.ports.media_generation import GenerationRequest

    class Backend:
        calls = 0

        async def generate(self, request):
            Backend.calls += 1
            raise AssertionError("not reached")

    slot = PreemptibleAdmission()
    probe = HostProbe()
    probe.value = HostPause("paused", JOB, 60)
    slot.pause_gate = probe
    jobs = GenerationJobs(slot, backends={"image": Backend()})
    owner = uuid4()
    jobs.start(owner, GenerationRequest(kind="image", prompt="a red apple"))
    await asyncio.wait_for(asyncio.gather(*jobs.tasks.values()), 5)
    row = jobs.get(owner, next(iter(jobs.jobs)))
    assert row["state"] == "failed" and row["error"] == {"code": "core_paused"}
    assert Backend.calls == 0 and not slot._lock.locked()
