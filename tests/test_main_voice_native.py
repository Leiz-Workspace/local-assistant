"""Verify native ownership, borrowed-CORE retirement, scope and physical-resource guards without model calls."""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.gpu_admission import GPUAdmission
from src.application.services.voice_pipeline import VoiceError
from src.infrastructure.voice import ipc, native
from src.infrastructure.voice.core import BorrowedCore
from src.infrastructure.voice.native import NativeRuntime
from src.infrastructure.voice.worker import LIMIT, MODELS, POLICIES, validate_scope


def runtime():
    """Create a model-free owner-bound runtime with an injected exact loopback CORE descriptor."""
    gate = GPUAdmission()
    lease = gate.acquire()
    settings = SimpleNamespace(
        value={
            "core": {"URL": "http://127.0.0.1:18080", "identity": {"pid": 123}},
            "reading_binding": {
                "speaker_sha256": "a" * 64,
                "reference_codes_sha256": "b" * 64,
            },
        }
    )
    return NativeRuntime(settings, uuid4(), gate, lease), gate, lease


@pytest.mark.asyncio
async def test_core_cancel_waits_for_real_response_and_quiescence(monkeypatch):
    """Keep exclusive residency while an already dispatched shared CORE request completes after cancellation."""
    value, gate, lease = runtime()
    started = asyncio.Event()
    release = asyncio.Event()
    observed = []
    monkeypatch.setattr(value.core, "check", lambda: None)

    async def idle():
        """Record the bounded backend idle check after the actual response has completed."""
        observed.append("idle")

    class Gateway:
        """Expose a controllable complete response that must not be aborted with its caller."""

        async def complete(self, **kwargs):
            """Observe explicit current-task authority and remain active until the backend signals completion."""
            assert gate.authorized[asyncio.current_task()] is lease
            started.set()
            await release.wait()
            observed.append("complete")
            return {"ok": True}

    monkeypatch.setattr(value.core, "quiesce", idle)
    task = asyncio.create_task(value.core_complete(Gateway(), []))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done() and gate.residency is lease
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observed == ["complete", "idle"] and not value.uncertain
    gate.release(lease)


@pytest.mark.asyncio
async def test_unknown_core_completion_never_releases_safety_lease(monkeypatch):
    """Refuse cleanup acceptance after transport failure even if a later slot poll could look idle."""
    value, gate, lease = runtime()
    monkeypatch.setattr(value.core, "check", lambda: None)

    class Gateway:
        """Simulate a failed connection after an unknown amount of server work."""

        async def complete(self, **kwargs):
            """Fail the request without asserting that the native backend stopped."""
            raise RuntimeError("neutral_transport_failure")

    with pytest.raises(RuntimeError):
        await value.core_complete(Gateway(), [])
    assert value.uncertain
    with pytest.raises(VoiceError):
        await value.close()
    assert gate.residency is lease and not value.closed


@pytest.mark.parametrize("role", list(MODELS))
def test_only_fixed_approved_roles_can_be_dispatched(role):
    """Admit the retained lane and reject changed precision, budget, model and voice before SDK imports."""
    scope = dict(
        role=role,
        native_authorized=True,
        max_requests=LIMIT,
        model=MODELS[role],
        policy=POLICIES[role],
        cpu_threads=2 if role == "vad" else 8,
        mode="voice",
        scope_sha256="a" * 64,
        voice="Trúc Ly",
        execution_backend="cuda-original-precision",
    )
    assert validate_scope(scope) == scope
    for key, bad in [
        ("max_requests", 25),
        ("max_requests", True),
        ("cpu_threads", 1),
        ("model", "other"),
        ("role", "whisper-small-ct2"),
        ("scope_sha256", "x" * 64),
        ("native_authorized", False),
    ]:
        with pytest.raises(ValueError):
            validate_scope(dict(scope, **{key: bad}))


@pytest.mark.parametrize(
    "URL",
    [
        "https://127.0.0.1:1",
        "http://localhost:1",
        "http://example.com:1",
        "http://127.0.0.1:1/path",
        "http://a:b@127.0.0.1:1",
        "http://127.0.0.1:1?secret=x",
    ],
)
def test_borrowed_core_refuses_unapproved_network_authority(URL):
    """Prevent model/user content from being sent to remote, credentialed or path-overridden endpoints."""
    with pytest.raises(ValueError):
        BorrowedCore({"URL": URL, "identity": {"pid": 123}})


class FakeWorker:
    """Answer one stage like the native worker protocol and record every dispatched operation."""

    def __init__(self, role, directory, segments=((0, 16000),)):
        """Bind a role, its private output directory and the VAD segments to report."""
        self.role, self.directory, self.segments = role, directory, segments
        self.messages = []
        self.process = SimpleNamespace(returncode=None, pid=0)
        self.log = None
        self.peak_rss = self.peak_vram = 0
        directory.joinpath("native").mkdir(parents=True)

    async def call(self, message):
        """Echo the bound identity fields with a neutral stage result."""
        self.messages.append(message["op"])
        if message["op"] == "detect":
            return dict(
                vad=dict(
                    waveform_sha256=message["waveform_sha256"],
                    sample_count=message["sample_count"],
                    source_samples_modified=False,
                    external_recording_resets=1,
                    segments=[dict(start=a, end=b) for a, b in self.segments],
                )
            )
        if message["op"] == "transcribe":
            return dict(asr=dict(text="xin chào", output_cap_reached=False))
        (self.directory / "native" / (message["id"] + ".f32")).write_bytes(b"x")
        return dict(sample_rate=16000, text=message["text"])


def wave_bytes(seconds=1.0):
    """Encode a neutral tone as the canonical browser WAV."""
    import numpy as np

    from src.infrastructure.voice.audio import encode_wave

    samples = int(16000 * seconds)
    tone = (np.sin(np.arange(samples) / 8) * 8000).astype("<i2").tobytes()
    return encode_wave(tone)


def product_runtime(tmp_path, monkeypatch, segments=((0, 16000),), llama_port=None):
    """Create a ready product runtime with no CORE block and three fake workers."""
    import time

    gate = GPUAdmission()
    lease = gate.acquire()
    settings = SimpleNamespace(
        value={
            "reading_binding": {
                "speaker_sha256": "a" * 64,
                "reference_codes_sha256": "b" * 64,
            }
        }
    )
    value = NativeRuntime(settings, uuid4(), gate, lease, llama_port)
    value.root = tmp_path
    for name in ("inputs", "views"):
        (tmp_path / name).mkdir()
    value.workers = [
        FakeWorker(role, tmp_path / role, segments)
        for role in ("vad", "qwen3-asr-0.6b", "turbo")
    ]
    value.deadline = value.expires = time.monotonic() + 600
    value.monitor = SimpleNamespace(
        sample=lambda pids=(): (0, 8 * 1024**3),
        require_owned_compute=lambda pids, llama_port=None: None,
    )
    monkeypatch.setattr(native, "rss_bytes", lambda pid: 1)
    monkeypatch.setattr(native, "process_tree", lambda pid: [pid])
    return value, gate, lease


def stage_messages(value):
    """Return the operations each fake worker received, keyed by role."""
    return {w.role: w.messages for w in value.workers}


def test_runtime_without_core_never_borrows_or_checks_core(tmp_path, monkeypatch):
    """Build and check resources with no CORE block; the voice turn stays unavailable."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    assert value.core is None
    value.check_resources()
    value.health()
    ports = native.Ports(value, None, "id")
    assert ports.gateway is None
    gate.release(lease)


@pytest.mark.asyncio
async def test_turn_and_core_completion_refused_without_core(tmp_path, monkeypatch):
    """Refuse /turn and any CORE completion when the manifest attests no CORE."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    with pytest.raises(VoiceError, match="closed"):
        await value.ask(wave_bytes(), "id")
    with pytest.raises(VoiceError, match="closed"):
        await value.core_complete(object(), [])
    ports = native.Ports(value, None, "id")
    with pytest.raises(VoiceError, match="invalid_input"):
        await ports.complete(
            profile="core", preset="fast", max_tokens=512, temperature=0, messages=[]
        )
    assert stage_messages(value) == {"vad": [], "qwen3-asr-0.6b": [], "turbo": []}
    gate.release(lease)


@pytest.mark.asyncio
async def test_start_without_core_skips_borrowed_core_verification(
    tmp_path, monkeypatch
):
    """Start verifies artifacts but performs no CORE attestation when the block is absent."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    verified = []
    value.settings.verify = lambda: verified.append("artifacts")
    monkeypatch.setattr(native.tempfile, "gettempdir", lambda: "/dev/shm")
    monkeypatch.setattr(native, "mem_available", lambda: 0)
    with pytest.raises(VoiceError, match="dependency_failed"):
        await value.start()
    assert verified == ["artifacts"] and not value.core_verified
    assert value.startup_error is None
    gate.release(lease)


@pytest.mark.asyncio
async def test_transcribe_dispatches_only_vad_and_asr(tmp_path, monkeypatch):
    """Run VAD then ASR, never TTS or CORE, and erase the turn's RAM files."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    result = await value.transcribe(wave_bytes(), "op")
    assert result["transcript"] == "xin chào" and set(result) == {
        "transcript",
        "stages",
    }
    assert stage_messages(value) == {
        "vad": ["detect"],
        "qwen3-asr-0.6b": ["transcribe"],
        "turbo": [],
    }
    assert value.counts == dict(vad=1, asr=1, core=0, tts=0)
    assert not any((tmp_path / "inputs").iterdir())
    assert not any((tmp_path / "views").iterdir())
    gate.release(lease)


@pytest.mark.asyncio
async def test_transcribe_without_speech_skips_asr(tmp_path, monkeypatch):
    """Report no speech after VAD finds no segment, without dispatching ASR."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch, segments=())
    with pytest.raises(VoiceError, match="no_speech"):
        await value.transcribe(wave_bytes(), "op")
    assert stage_messages(value) == {
        "vad": ["detect"],
        "qwen3-asr-0.6b": [],
        "turbo": [],
    }
    assert not any((tmp_path / "views").iterdir())
    gate.release(lease)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [b"", b"RIFF" + b"\0" * 100, b"x" * 700000],
    ids=["empty", "short", "oversize"],
)
async def test_transcribe_rejects_invalid_audio_before_any_stage(
    tmp_path, monkeypatch, raw
):
    """Refuse malformed, short or oversized WAV bodies without dispatching any worker."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    with pytest.raises(VoiceError, match="invalid_input"):
        await value.transcribe(raw, "op")
    assert value.counts == dict(vad=0, asr=0, core=0, tts=0)
    gate.release(lease)


@pytest.mark.asyncio
async def test_transcribe_cancel_joins_and_erases(tmp_path, monkeypatch):
    """Join a cancelled ASR stage and still erase turn files before releasing the lock."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    started, joined = asyncio.Event(), asyncio.Event()

    async def stalled(message):
        """Block ASR until cancelled, then record the join."""
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            joined.set()
            raise

    value.workers[1].call = stalled
    task = asyncio.create_task(value.transcribe(wave_bytes(), "op"))
    await started.wait()
    assert value.lock.locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert joined.is_set() and not value.lock.locked()
    assert not any((tmp_path / "inputs").iterdir())
    gate.release(lease)


@pytest.mark.asyncio
async def test_transcribe_stage_timeout_is_bounded(tmp_path, monkeypatch):
    """Convert a stalled stage into a finite timeout instead of waiting forever."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(native, "STAGE_SECONDS", 0.05)

    async def stalled(message):
        """Never answer."""
        await asyncio.Future()

    value.workers[1].call = stalled
    with pytest.raises(VoiceError, match="timeout"):
        await value.transcribe(wave_bytes(), "op")
    gate.release(lease)


def patch_tts(monkeypatch, seen):
    """Replace native-trace verification and normalization so only dispatch is under test."""
    import numpy as np

    monkeypatch.setattr(
        native,
        "verify_native",
        lambda result, message, directory, binding: seen.append(message["text"]),
    )
    monkeypatch.setattr(
        native.original,
        "read_native",
        lambda directory, identity, result: np.full(1600, 0.1, "<f4").tobytes(),
    )

    class Normalizer:
        """Return a fixed PCM16 rendering of the native float output."""

        def normalize(self, wave):
            """Produce 1600 neutral samples."""
            return SimpleNamespace(pcm_s16le=b"\1\0" * 1600, sample_count=1600)

    monkeypatch.setattr(native, "NativeAudioNormalizer", Normalizer)


@pytest.mark.asyncio
async def test_speak_dispatches_only_tts(tmp_path, monkeypatch):
    """Run the reading-policy TTS only, return a canonical WAV and erase native output."""
    import base64

    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    seen = []
    patch_tts(monkeypatch, seen)
    result = await value.speak("Xin chào bạn.", "op")
    audio = base64.b64decode(result["audio_base64"])
    assert audio[:4] == b"RIFF" and len(audio) == 44 + 3200
    assert result["sample_count"] == 1600 and set(result) == {
        "audio_base64",
        "sample_count",
        "stages",
    }
    assert stage_messages(value) == {
        "vad": [],
        "qwen3-asr-0.6b": [],
        "turbo": ["synthesize"],
    }
    assert value.counts == dict(vad=0, asr=0, core=0, tts=1) and len(seen) == 1
    assert not any((tmp_path / "turbo" / "native").iterdir())
    gate.release(lease)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["", "   ", None, b"bytes", "a" * 2049, "ổ" * 700, "bad\x00control"],
    ids=["empty", "blank", "none", "bytes", "over", "over-utf8", "control"],
)
async def test_speak_rejects_invalid_text_before_dispatch(tmp_path, monkeypatch, text):
    """Refuse empty, non-string, oversized or control-character text without any worker call."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    with pytest.raises(VoiceError, match="invalid_input"):
        await value.speak(text, "op")
    assert value.counts == dict(vad=0, asr=0, core=0, tts=0)
    gate.release(lease)


@pytest.mark.asyncio
async def test_speak_trace_failure_is_dependency_failure_and_erases(
    tmp_path, monkeypatch
):
    """Map a native provenance mismatch to a finite failure and still erase output."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)

    def reject(*args):
        """Simulate a native trace that does not match the request."""
        raise ValueError("workflow_reading_native_trace")

    monkeypatch.setattr(native, "verify_native", reject)
    with pytest.raises(VoiceError, match="dependency_failed"):
        await value.speak("Xin chào.", "op")
    assert not any((tmp_path / "turbo" / "native").iterdir())
    gate.release(lease)


@pytest.mark.asyncio
async def test_operations_are_not_queued_while_one_runs(tmp_path, monkeypatch):
    """Refuse a second operation with busy while the runtime lock is held."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    await value.lock.acquire()
    try:
        with pytest.raises(VoiceError, match="busy"):
            await value.transcribe(wave_bytes(), "op")
        with pytest.raises(VoiceError, match="busy"):
            await value.speak("Xin chào.", "op")
    finally:
        value.lock.release()
    gate.release(lease)


GIB = 1024**3
TCP_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    "   uid  timeout inode\n"
)


def fake_proc(tmp_path, monkeypatch, processes, listeners):
    """Write a fake procfs: {pid: (comm, socket inodes, start ticks)} and (port, state, inode) rows."""
    from src.infrastructure.voice import ipc

    proc = tmp_path / "proc"
    (proc / "net").mkdir(parents=True)
    rows = "".join(
        f"   {i}: 0100007F:{port:04X} 00000000:0000 {state} 00000000:00000000"
        f" 00:00000000 00000000  1000        0 {inode} 1 0000000000000000 100 0 0 10 0\n"
        for i, (port, state, inode) in enumerate(listeners)
    )
    (proc / "net" / "tcp").write_text(TCP_HEADER + rows)
    for pid, (comm, inodes, ticks) in processes.items():
        write_process(proc, pid, comm, inodes, ticks)
    monkeypatch.setattr(ipc, "PROC", proc)
    return proc


def write_process(proc, pid, comm, inodes, ticks):
    """Write one fake process directory with its name, start clock and socket descriptors."""
    import shutil

    base = proc / str(pid)
    shutil.rmtree(base, ignore_errors=True)
    (base / "fd").mkdir(parents=True)
    (base / "comm").write_text(comm + "\n")
    fields = ["S"] + ["0"] * 18 + [str(ticks), "0"]
    (base / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
    (base / "fd" / "0").symlink_to("/dev/null")
    for index, inode in enumerate(inodes, start=3):
        (base / "fd" / str(index)).symlink_to(f"socket:[{inode}]")


def nvml_monitor(rows):
    """Build a monitor over fixed NVML rows without loading the NVML library."""
    from src.infrastructure.voice import ipc

    monitor = ipc.Monitor.__new__(ipc.Monitor)
    monitor.device = 0
    monitor.module = SimpleNamespace(
        nvmlDeviceGetComputeRunningProcesses_v3=lambda device: list(rows)
    )
    return monitor


def gpu(pid, used):
    """Return one NVML compute row."""
    return SimpleNamespace(pid=pid, usedGpuMemory=used)


STACK = {200: ("llama-server", [5001], 777)}
LISTEN_8080 = [(8080, "0A", 5001)]


def test_stack_llama_gets_its_own_cap_but_a_foreign_2_gib_process_still_fails(
    tmp_path, monkeypatch
):
    """A 9 GiB llama-server on the profile port is tolerated; a foreign 2 GiB process is not."""
    fake_proc(
        tmp_path,
        monkeypatch,
        {**STACK, 300: ("Xorg", [], 900)},
        LISTEN_8080,
    )
    owned = gpu(1, 3 * GIB)
    llama = gpu(200, 9 * GIB)
    nvml_monitor([owned, llama]).require_owned_compute({1}, 8080)
    nvml_monitor([owned, llama, gpu(300, 512 * 1024**2)]).require_owned_compute(
        {1}, 8080
    )
    with pytest.raises(VoiceError, match="dependency_failed"):
        nvml_monitor([owned, llama, gpu(300, 2 * GIB)]).require_owned_compute({1}, 8080)


def test_stack_llama_tolerance_is_logged_once_per_change(tmp_path, monkeypatch, caplog):
    """The tolerated stack llama is logged with its size only when it changes."""
    fake_proc(tmp_path, monkeypatch, STACK, LISTEN_8080)
    monitor = nvml_monitor([gpu(200, 9 * GIB)])
    with caplog.at_level("INFO"):
        monitor.require_owned_compute(set(), 8080)
        monitor.require_owned_compute(set(), 8080)
    logged = [r.getMessage() for r in caplog.records if "stack_llama" in r.getMessage()]
    assert logged == ["voice_stack_llama_gpu_tolerated processes=1 mib=9216"]


@pytest.mark.parametrize(
    "used", [10 * GIB + 1, 11 * GIB, None, -1, 2**64 - 1, True, 9.0 * GIB]
)
def test_stack_llama_over_its_cap_or_unknown_size_fails_closed(
    tmp_path, monkeypatch, used
):
    """The llama cap is exact and NVML sizes that are unknown or not integers count as over it."""
    fake_proc(tmp_path, monkeypatch, STACK, LISTEN_8080)
    with pytest.raises(VoiceError, match="dependency_failed"):
        nvml_monitor([gpu(200, used)]).require_owned_compute(set(), 8080)


def test_stack_llama_cap_boundary_is_inclusive(tmp_path, monkeypatch):
    """Exactly STACK_LLAMA_VRAM_LIMIT bytes is still within the cap."""
    from src.infrastructure.voice import ipc

    fake_proc(tmp_path, monkeypatch, STACK, LISTEN_8080)
    nvml_monitor([gpu(200, ipc.STACK_LLAMA_VRAM_LIMIT)]).require_owned_compute(
        set(), 8080
    )


@pytest.mark.parametrize(
    "processes, listeners, port",
    [
        # No llama port configured: the old 1 GiB budget applies to everything.
        (STACK, LISTEN_8080, None),
        # A llama-server listening on another port is not the active profile's server.
        (STACK, [(8081, "0A", 5001)], 8080),
        # A connected (not listening) socket on the port does not count.
        (STACK, [(8080, "01", 5001)], 8080),
        # The process owns no socket of the listener.
        ({200: ("llama-server", [6000], 777)}, LISTEN_8080, 8080),
        # Another program that owns the listener is not a llama-server.
        ({200: ("python3", [5001], 777)}, LISTEN_8080, 8080),
        # The PID has no procfs entry at all.
        ({}, LISTEN_8080, 8080),
    ],
)
def test_unidentified_gpu_processes_keep_the_foreign_budget(
    tmp_path, monkeypatch, processes, listeners, port
):
    """Only a llama-server owning the profile's loopback listener escapes the 1 GiB limit."""
    fake_proc(tmp_path, monkeypatch, processes, listeners)
    with pytest.raises(VoiceError, match="dependency_failed"):
        nvml_monitor([gpu(200, 9 * GIB)]).require_owned_compute(set(), port)


def test_other_user_llama_server_is_not_trusted(tmp_path, monkeypatch):
    """A llama-server owned by another uid keeps the foreign budget."""
    fake_proc(tmp_path, monkeypatch, STACK, LISTEN_8080)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(VoiceError, match="dependency_failed"):
        nvml_monitor([gpu(200, 9 * GIB)]).require_owned_compute(set(), 8080)


def test_reused_llama_pid_is_identified_again(tmp_path, monkeypatch):
    """A cached identity is dropped when the PID now belongs to a different process."""
    proc = fake_proc(tmp_path, monkeypatch, STACK, LISTEN_8080)
    monitor = nvml_monitor([gpu(200, 9 * GIB)])
    monitor.require_owned_compute(set(), 8080)
    write_process(proc, 200, "python3", [5001], 778)
    with pytest.raises(VoiceError, match="dependency_failed"):
        monitor.require_owned_compute(set(), 8080)


def test_listener_identification_reads_real_procfs(monkeypatch):
    """A real loopback listener of this process is found through procfs and socket descriptors."""
    import socket
    from pathlib import Path

    from src.infrastructure.voice import ipc

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        inode = os.readlink(f"/proc/self/fd/{server.fileno()}")
        assert inode in ipc.loopback_listeners(port)
        comm = Path("/proc/self/comm").read_text().strip()
        assert not ipc.is_stack_llama(os.getpid(), port) or comm == "llama-server"
        monkeypatch.setattr(ipc, "STACK_LLAMA_NAME", comm)
        assert ipc.is_stack_llama(os.getpid(), port)
    assert not ipc.is_stack_llama(os.getpid(), port)


def test_runtime_passes_the_llama_port_only_without_a_core_block(tmp_path, monkeypatch):
    """Product runtimes hand the profile port to the guard; an attested CORE disables it."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch, llama_port=8080)
    seen = []
    value.monitor.require_owned_compute = lambda pids, port=None: seen.append(port)
    value.check_resources()
    assert seen == [8080]
    gate.release(lease)
    with_core = NativeRuntime(
        runtime()[0].settings, uuid4(), GPUAdmission(), None, llama_port=8080
    )
    assert with_core.llama_port is None and with_core.core is not None


@pytest.mark.parametrize(
    ("free", "foreign", "roles", "unavailable"),
    [
        (ipc.ASR_FREE_VRAM, False, ["vad", "qwen3-asr-0.6b", "turbo"], frozenset()),
        (ipc.ASR_FREE_VRAM - 1, False, ["turbo"], frozenset({"transcribe"})),
        (8 * 1024**3, True, ["turbo"], frozenset({"transcribe"})),
    ],
)
@pytest.mark.asyncio
async def test_start_leaves_dictation_out_when_vram_is_short(
    tmp_path, monkeypatch, free, foreign, roles, unavailable
):
    """Short VRAM or other GPU programs cost only the ASR: the CPU reader still loads."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    value.workers = []
    value.settings.verify = lambda: None
    value.settings.paths = {"cuda_venv": "unused"}

    class Worker(FakeWorker):
        """A worker that starts at once."""

        def __init__(self, runtime, role):
            """Place the fake worker below the group's own root."""
            super().__init__(role, runtime.root / role)

        async def start(self):
            """Load nothing."""

    monkeypatch.setattr(native, "IPCWorker", Worker)

    def owned(pids, llama_port=None):
        """Refuse when other programs hold more than their budget."""
        if foreign:
            raise VoiceError("dependency_failed")

    monitor = SimpleNamespace(
        sample=lambda pids=(): (0, free), require_owned_compute=owned
    )
    monkeypatch.setattr(native, "Monitor", lambda venv: monitor)
    monkeypatch.setattr(native.tempfile, "gettempdir", lambda: "/dev/shm")
    monkeypatch.setattr(native, "mem_available", lambda: 20 * 1024**3)
    await value.start()
    try:
        assert [w.role for w in value.workers] == roles
        assert value.unavailable == unavailable
    finally:
        value.temp.cleanup()
        gate.release(lease)


@pytest.mark.asyncio
async def test_a_group_without_dictation_reads_aloud_and_ignores_the_gpu(
    tmp_path, monkeypatch
):
    """The reader is found by role, and a crowded GPU does not stop it."""
    value, gate, lease = product_runtime(tmp_path, monkeypatch)
    value.workers = [w for w in value.workers if w.role == "turbo"]
    value.unavailable = frozenset({"transcribe"})

    def crowded(pids, llama_port=None):
        """Report too much GPU memory held by other programs."""
        raise VoiceError("dependency_failed")

    value.monitor.require_owned_compute = crowded
    value.health()
    assert value.worker("turbo") is value.workers[0]
    with pytest.raises(VoiceError, match="dependency_failed"):
        value.worker("vad")
    with pytest.raises(VoiceError, match="gpu_busy"):
        await value.transcribe(wave_bytes(), "id")
    assert stage_messages(value) == {"turbo": []}
    value.unavailable = frozenset()
    with pytest.raises(VoiceError, match="dependency_failed"):
        value.health()
    gate.release(lease)
