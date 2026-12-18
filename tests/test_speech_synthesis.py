"""Verify the speech synthesis backend (ADR-227 WP16) with a fake reading worker.

No VieNeu model, ONNX runtime, bubblewrap or voice manifest is loaded: the worker is an in-process
fake that writes the same native float/WAV pair the real reader writes, and the voice manifest is a
small stand-in. The text splitter, the WAV helpers, the native-output reader and the job manager
are the real ones.
"""

import asyncio
import io
import logging
import struct
import time
import wave
from pathlib import Path
from uuid import UUID, uuid4

import numpy as np
import pytest

from apps.harness.generation import GenerationJobs, screening
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
)
from src.application.services.media_audio import GUID_TAIL, pcm16_wav, wav_info
from src.application.services.speech_text import speech_pieces
from src.application.services.voice_pipeline import VoiceError
from src.infrastructure import speech_synthesis as module
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.speech_synthesis import (
    SpeechRuntime,
    VieNeuSpeechBackend,
    create_speech_backend,
    join_pieces,
    quantize,
)
from src.infrastructure.voice.waveform import native_bytes

ROOT = Path(__file__).resolve().parents[1]
TEXT = "PRIVATE-TEXT Xin chào. Hôm nay trời đẹp quá!"
RATE = 48000


class FakeSettings:
    """The harness's loaded voice manifest: verify(), the reading binding and the paths."""

    def __init__(self, error=None):
        self.error, self.verified = error, 0
        self.value = dict(reading_binding=dict(speaker_sha256="a" * 64))
        self.sha256 = "b" * 64

    def verify(self):
        self.verified += 1
        if self.error is not None:
            raise ValueError(self.error)


class FakeProcess:
    returncode = None
    pid = 1


class FakeWorker:
    """Stand in for IPCWorker(runtime, "turbo"): write native float/WAV pairs per call."""

    def __init__(
        self,
        runtime,
        *,
        seconds=1.0,
        start_error=None,
        call_error=None,
        fail_at=None,
        hang=None,
        rate=RATE,
        amplitude=0.25,
    ):
        self.runtime = runtime
        self.directory = runtime.root / "turbo"
        self.process = None
        self.seconds, self.rate, self.amplitude = seconds, rate, amplitude
        self.start_error, self.call_error, self.fail_at = (
            start_error,
            call_error,
            fail_at,
        )
        self.hang = hang
        self.messages, self.closed = [], []

    async def start(self):
        self.directory.mkdir(mode=0o700)
        (self.directory / "native").mkdir(mode=0o700)
        self.process = FakeProcess()
        if self.start_error is not None:
            raise self.start_error
        if self.hang == "start":
            await asyncio.Event().wait()

    async def call(self, message):
        self.messages.append(message)
        if self.hang == "call":
            await asyncio.Event().wait()
        if self.call_error is not None and len(self.messages) - 1 == (
            self.fail_at or 0
        ):
            raise self.call_error
        count = int(self.rate * self.seconds)
        values = (
            np.sin(np.arange(count, dtype=np.float32) / 7.0) * self.amplitude
        ).astype(np.float32)
        raw, wav = native_bytes(
            values, self.rate if self.rate in (22050, 48000) else 48000
        )
        native = self.directory / "native"
        for name, data in (
            (f"{message['id']}.f32", raw),
            (f"{message['id']}.wav", wav),
            (f"{message['id']}-chunk-0.f32", raw),
        ):
            # The real worker runs with umask 077; read_native refuses wider modes.
            (native / name).write_bytes(data)
            (native / name).chmod(0o600)
        import hashlib

        return dict(
            event="result",
            id=message["id"],
            operation="synthesize",
            native_sha256=hashlib.sha256(raw).hexdigest(),
            wav_sha256=hashlib.sha256(wav).hexdigest(),
            sample_rate=self.rate,
            channels=1,
            samples=count,
            dtype="float32",
            generation_complete=True,
        )

    async def close(self, force=False):
        self.closed.append(force)
        if self.process is not None:
            self.process.returncode = -9 if force else 0


async def keep_request(owner, request, inputs):
    """Stand in for the L0 prepare hook (marked with ``screening``): keep the request."""
    return request


def backend_for(tmp_path, *, worker=None, settings=None, environ=None, **extra):
    """Build a backend with the flag on, a fake worker and a private work root."""
    created = []
    factory_options = worker or {}

    def factory(runtime):
        item = FakeWorker(runtime, **factory_options)
        created.append(item)
        return item

    held = FakeSettings() if settings is None else settings
    options = dict(
        environ={module.FLAG: "1"} if environ is None else environ,
        settings=lambda: held,
        work_root=tmp_path / "jobs",
        worker_factory=factory,
        verify=lambda result, message, directory, binding: None,
        memory_probe=lambda: 20 * 1024**3,
    )
    options.update(extra)
    backend = VieNeuSpeechBackend(**options)
    backend.created = created
    backend.held = held
    return backend


def speech(text=TEXT):
    return GenerationRequest(kind="speech", speech_text=text)


async def wait_for(condition, task, seconds=10):
    """Poll a condition while the job runs; fail fast if the job ended or time ran out."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        if task.done():
            await task
            raise AssertionError("job ended before the condition held")
        assert asyncio.get_running_loop().time() < deadline, "condition timed out"
        await asyncio.sleep(0.01)


def job_dirs(tmp_path):
    root = tmp_path / "jobs"
    return [] if not root.exists() else sorted(root.iterdir())


# ---------------------------------------------------------------- pure helpers


def test_pieces_keep_sentences_whole_and_bounded():
    text = "Một. Hai! Ba? Bốn; năm: sáu.\nBảy\tTám."
    pieces = speech_pieces(text, limit=20, sentences=2)
    assert pieces == ("Một. Hai!", "Ba? Bốn;", "năm: sáu.", "Bảy Tám.")
    assert all(len(piece) <= 20 for piece in pieces)


def test_a_long_sentence_splits_at_commas_then_words():
    sentence = "aaaa bbbb, cccc dddd eeee ffff gggg hhhh, iiii."
    pieces = speech_pieces(sentence, limit=15, sentences=4)
    assert all(len(piece) <= 15 for piece in pieces)
    assert " ".join(pieces).replace("  ", " ") == sentence


@pytest.mark.parametrize(
    "text",
    ["", "   ", "a\x00b", "a‮b", "x" * 200, 7, None],
)
def test_pieces_refuse_control_characters_and_unsplittable_words(text):
    with pytest.raises(ValueError):
        speech_pieces(text)


def test_too_many_pieces_are_refused():
    with pytest.raises(ValueError, match="speech_text_too_long"):
        speech_pieces("Câu. " * 50, limit=10, sentences=1, max_pieces=12)
    assert len(speech_pieces("Câu. " * 12, limit=4, sentences=1)) == 12


def test_wav_info_reads_pcm_float_and_extensible_headers():
    pcm = pcm16_wav(b"\x01\x00" * 48000, 48000)
    info = wav_info(pcm)
    assert (info.sample_rate, info.channels, info.bits, info.frames) == (
        48000,
        1,
        16,
        48000,
    )
    assert info.duration == 1.0
    raw, floating = native_bytes(np.zeros(22050, dtype=np.float32), 22050)
    assert wav_info(floating).duration == 1.0
    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setnchannels(2)
        writer.setsampwidth(3)
        writer.setframerate(16000)
        writer.writeframes(b"\x00" * 6 * 800)
    assert wav_info(stream.getvalue()).duration == 0.05
    extensible = bytearray(
        struct.pack(
            "<4sI4s4sIHHIIHHHHI",
            b"RIFF",
            0,
            b"WAVE",
            b"fmt ",
            40,
            0xFFFE,
            1,
            8000,
            16000,
            2,
            16,
            22,
            16,
            0,
        )
    )
    extensible += struct.pack("<H", 1) + GUID_TAIL
    extensible += b"data" + struct.pack("<I", 16000) + b"\x00" * 16000
    assert wav_info(bytes(extensible)).duration == 1.0


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"RIFF" + b"\x00" * 40,
        pcm16_wav(b"\x00\x00" * 10, 8000)[:40],
        pcm16_wav(b"\x00\x00" * 10, 8000).replace(b"fmt ", b"junk"),
        pcm16_wav(b"\x00\x00" * 10, 8000).replace(b"data", b"date"),
        # mu-law (format 7) is not PCM.
        pcm16_wav(b"\x00\x00" * 10, 8000)[:20]
        + b"\x07"
        + pcm16_wav(b"\x00\x00" * 10, 8000)[21:],
        bytearray(pcm16_wav(b"\x00\x00" * 10, 8000)),
    ],
)
def test_wav_info_refuses_malformed_headers(content):
    with pytest.raises(ValueError):
        wav_info(content)


def test_pcm16_wav_refuses_odd_payloads():
    for pcm, rate in ((b"", 48000), (b"\x00", 48000), (b"\x00\x00", 100)):
        with pytest.raises(ValueError):
            pcm16_wav(pcm, rate)


def test_quantize_matches_the_voice_lane_conversion_and_refuses_clipping():
    from src.infrastructure.voice.resources import pcm_wave

    values = np.array([-1.0, -0.5, 0.0, 0.25, 1.0], dtype="<f4")
    expected = pcm_wave(values.tobytes(), 48000)[44:]
    assert quantize(values.tobytes()) == expected
    for bad in ([1.5], [float("nan")], []):
        with pytest.raises(ValueError):
            quantize(np.array(bad, dtype="<f4").tobytes())


def test_join_pieces_inserts_a_fixed_gap():
    content = join_pieces([b"\x01\x00" * 10, b"\x02\x00" * 10], rate=8000, gap=0.01)
    info = wav_info(content)
    assert info.frames == 10 + 80 + 10 and info.sample_rate == 8000


# ---------------------------------------------------------------- composition


def test_create_backend_is_off_by_default_and_reads_nothing(caplog):
    caplog.set_level(logging.INFO)
    calls = []

    def settings():
        calls.append(1)
        return FakeSettings()

    backend, reason = create_speech_backend({}, settings=settings)
    assert backend is None and reason == "speech_synthesis_disabled" and not calls
    backend, reason = create_speech_backend({module.FLAG: "true"}, settings=settings)
    assert backend is None and reason == "speech_synthesis_disabled"
    backend, reason = create_speech_backend({module.FLAG: "1"}, settings=None)
    assert backend is None and reason == "speech_voice_unavailable"
    backend, reason = create_speech_backend({module.FLAG: "1"}, settings=settings)
    assert isinstance(backend, VieNeuSpeechBackend) and reason == "configured"
    assert not calls
    assert "speech_synthesis_readiness ready=True" in caplog.text


def test_default_worker_is_the_voice_lane_reader(tmp_path):
    from src.infrastructure.voice.ipc import IPCWorker

    runtime = SpeechRuntime(FakeSettings(), tmp_path, time.monotonic() + 10)
    worker = module.default_worker(runtime)
    assert isinstance(worker, IPCWorker)
    assert worker.role == "turbo" and worker.directory == tmp_path / "turbo"
    assert worker.process is None


def test_runtime_checks_deadline_directory_and_worker_memory(tmp_path, monkeypatch):
    clock = [0.0]
    runtime = SpeechRuntime(FakeSettings(), tmp_path, 10.0, lambda: clock[0])
    runtime.check_resources()
    clock[0] = 10.0
    with pytest.raises(VoiceError) as error:
        runtime.check_resources()
    assert error.value.code == "timeout"
    clock[0] = 0.0
    big = tmp_path / "big"
    with open(big, "wb") as stream:
        stream.truncate(module.DIRECTORY_BYTES + 1)
    with pytest.raises(VoiceError) as error:
        runtime.check_resources()
    assert error.value.code == "dependency_failed"
    big.unlink()
    from src.infrastructure.voice import resources

    worker = type("W", (), {})()
    worker.process = FakeProcess()
    runtime.workers.append(worker)
    monkeypatch.setattr(resources, "process_tree", lambda pid: {pid, pid + 1})
    monkeypatch.setattr(
        resources, "rss_bytes", lambda pid: module.WORKER_RSS_BYTES // 2 + 1
    )
    with pytest.raises(VoiceError):
        runtime.check_resources()
    monkeypatch.setattr(resources, "rss_bytes", lambda pid: 1024)
    runtime.check_resources()


# ---------------------------------------------------------------- jobs


@pytest.mark.asyncio
async def test_a_job_reads_every_piece_and_returns_one_wav(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    backend = backend_for(tmp_path)
    events = []
    result = await backend.generate(
        speech(), progress=lambda *event: events.append(event)
    )
    assert isinstance(result, GeneratedMedia)
    assert (
        result.mime_type == "audio/wav" and result.model_id == "vieneu-v3-turbo-truc-ly"
    )
    assert result.model_revision == module.model_revision()
    info = wav_info(result.content)
    assert (info.sample_rate, info.channels, info.bits) == (48000, 1, 16)
    worker = backend.created[0]
    assert [message["id"] for message in worker.messages] == ["speech-0"]
    assert worker.messages[0]["voice"] == "Trúc Ly"
    assert "PRIVATE-TEXT" in worker.messages[0]["text"]
    assert result.details["pieces"] == 1 and result.details["device"] == "cpu"
    assert abs(result.details["duration_seconds"] - 1.0) < 1e-3
    assert events[0] == ("loading", None, None)
    assert ("synthesizing", 1, 1) in events
    assert worker.closed == [False]
    assert backend.held.verified == 1
    assert job_dirs(tmp_path) == []
    assert "PRIVATE-TEXT" not in caplog.text
    assert "speech_synthesis_finished code=ok pieces=1" in caplog.text


@pytest.mark.asyncio
async def test_pieces_are_joined_with_gaps_and_native_files_erased(tmp_path):
    seen = []

    def verify(result, message, directory, binding):
        seen.append(sorted(path.name for path in directory.iterdir()))
        assert binding == dict(speaker_sha256="a" * 64)

    backend = backend_for(tmp_path, verify=verify, worker=dict(seconds=0.5))
    text = "Câu một rất dài. " * 12
    result = await backend.generate(speech(text))
    pieces = len(speech_pieces(text))
    assert pieces > 1 and result.details["pieces"] == pieces
    gap = round(RATE * module.GAP_SECONDS)
    assert wav_info(result.content).frames == pieces * RATE // 2 + (pieces - 1) * gap
    # Each piece's native files are erased before the next piece is read.
    assert all(len(names) == 3 for names in seen)


@pytest.mark.asyncio
async def test_more_than_thirty_seconds_stops_early(tmp_path):
    backend = backend_for(tmp_path, worker=dict(seconds=11.0))
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech("Một câu. " * 30))
    assert error.value.code == "speech_too_long"
    assert len(backend.created[0].messages) == 3
    assert backend.created[0].closed == [True]
    assert job_dirs(tmp_path) == []


@pytest.mark.asyncio
async def test_exactly_thirty_seconds_is_kept(tmp_path):
    # Two pieces of 14.875 s plus one 0.25 s gap: exactly the 30 s budget.
    backend = backend_for(tmp_path, worker=dict(seconds=14.875))
    result = await backend.generate(speech("Một câu. " * 5))
    assert result.details["pieces"] == 2
    assert result.details["duration_seconds"] == 30.0


@pytest.mark.parametrize(
    "text, code",
    [
        ("Dùng <|en|> nhé", "speech_text_unsupported"),
        ("x" * 300, "speech_text_unsupported"),
        ("Câu. " * 200, "speech_text_too_long"),
    ],
)
@pytest.mark.asyncio
async def test_unsupported_text_is_refused_before_any_worker(tmp_path, text, code):
    backend = backend_for(tmp_path)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech(text))
    assert error.value.code == code
    assert backend.created == [] and job_dirs(tmp_path) == []


@pytest.mark.parametrize(
    "request_value",
    [
        GenerationRequest(kind="image", prompt="x"),
        "speech",
        None,
    ],
)
@pytest.mark.asyncio
async def test_other_requests_are_invalid(tmp_path, request_value):
    backend = backend_for(tmp_path)
    with pytest.raises(GenerationError) as error:
        await backend.generate(request_value)
    assert error.value.code == "speech_request_invalid"


@pytest.mark.asyncio
async def test_inputs_are_refused(tmp_path):
    backend = backend_for(tmp_path)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech(), inputs=(object(),))
    assert error.value.code == "speech_request_invalid"


@pytest.mark.asyncio
async def test_flag_off_missing_voice_and_resident_voice_refuse(tmp_path):
    backend = backend_for(tmp_path, environ={})
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_unavailable"
    backend = backend_for(tmp_path, settings=None)
    backend.settings = lambda: None
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_unavailable"
    bare = VieNeuSpeechBackend(environ={module.FLAG: "1"})
    assert bare.readiness() == (False, "speech_voice_unavailable")
    with pytest.raises(GenerationError) as error:
        await bare.generate(speech())
    assert error.value.code == "speech_unavailable"
    backend = backend_for(tmp_path, voice_idle=lambda: False)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_busy"
    assert job_dirs(tmp_path) == []


@pytest.mark.asyncio
async def test_low_memory_and_a_changed_manifest_refuse_before_the_worker(tmp_path):
    backend = backend_for(tmp_path, memory_probe=lambda: 13 * 1024**3)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_memory_insufficient"
    backend = backend_for(tmp_path, memory_probe=lambda: None)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_memory_insufficient"
    backend = backend_for(tmp_path, settings=FakeSettings(error="voice_source_changed"))
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_unavailable"
    assert backend.created == [] and job_dirs(tmp_path) == []


@pytest.mark.asyncio
async def test_an_unsafe_work_root_is_refused(tmp_path):
    root = tmp_path / "jobs"
    root.mkdir(mode=0o755)
    backend = backend_for(tmp_path)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_workdir_unavailable"


@pytest.mark.asyncio
async def test_a_second_job_while_one_runs_is_busy(tmp_path):
    backend = backend_for(tmp_path, worker=dict(hang="call"))
    first = asyncio.create_task(backend.generate(speech()))
    await wait_for(lambda: backend.created and backend.created[0].messages, first)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_busy"
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)


@pytest.mark.parametrize(
    "options, code",
    [
        (dict(start_error=VoiceError("dependency_failed")), "speech_worker_failed"),
        (dict(start_error=VoiceError("timeout")), "speech_timeout"),
        (
            dict(start_error=ValueError("voice_namespace_output_or_role")),
            "speech_worker_failed",
        ),
        (dict(start_error=OSError("bwrap")), "speech_worker_failed"),
        (dict(call_error=VoiceError("invalid_result")), "speech_worker_failed"),
        (dict(call_error=VoiceError("timeout")), "speech_timeout"),
        (dict(rate=22050), "speech_output_invalid"),
        (dict(amplitude=1.5), "speech_output_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_worker_failures_map_to_finite_codes_and_clean_up(
    tmp_path, options, code
):
    backend = backend_for(tmp_path, worker=options)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == code
    assert backend.created[0].closed == [True]
    assert job_dirs(tmp_path) == []


@pytest.mark.asyncio
async def test_the_real_native_verification_refuses_a_bare_result(tmp_path):
    backend = backend_for(tmp_path, verify=module.default_verify)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_output_invalid"
    assert job_dirs(tmp_path) == []


@pytest.mark.asyncio
async def test_a_tampered_native_file_is_refused(tmp_path):
    def verify(result, message, directory, binding):
        path = directory / f"{message['id']}.f32"
        data = bytearray(path.read_bytes())
        data[0] ^= 1
        path.write_bytes(bytes(data))

    backend = backend_for(tmp_path, verify=verify)
    with pytest.raises(GenerationError) as error:
        await backend.generate(speech())
    assert error.value.code == "speech_output_invalid"


@pytest.mark.parametrize("stage", ["start", "call"])
@pytest.mark.asyncio
async def test_cancellation_joins_the_worker_and_removes_the_directory(tmp_path, stage):
    backend = backend_for(tmp_path, worker=dict(hang=stage))
    task = asyncio.create_task(backend.generate(speech()))
    await wait_for(
        lambda: backend.created and (stage != "call" or backend.created[0].messages),
        task,
    )
    await asyncio.sleep(0.02)
    task.cancel()
    results = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert backend.created[0].closed == [True]
    assert job_dirs(tmp_path) == []
    assert not backend.lock.locked()


@pytest.mark.asyncio
async def test_a_failing_progress_sink_never_fails_the_job(tmp_path, caplog):
    backend = backend_for(tmp_path)

    def sink(*event):
        raise RuntimeError("sink")

    result = await backend.generate(speech(), progress=sink)
    assert result.mime_type == "audio/wav"
    assert "speech_progress_sink_failed" in caplog.text


@pytest.mark.asyncio
async def test_the_job_manager_stores_a_wav_artifact(tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    try:
        backend = backend_for(tmp_path)
        jobs = GenerationJobs(
            asyncio.Lock(),
            backends={"speech": backend},
            enabled_kinds={"image", "speech"},
            store=store,
            prepare=screening(keep_request),
        )
        owner = uuid4()
        row = jobs.start(owner, speech("Chào buổi sáng."))
        await asyncio.gather(*jobs.tasks.values(), return_exceptions=True)
        row = jobs.get(owner, UUID(row["id"]))
        assert row["state"] == "succeeded", row
        assert row["mime_type"] == "audio/wav"
        assert row["name"].startswith("giong-") and row["name"].endswith(".wav")
        meta, stream = store.open(owner, UUID(row["artifact_id"]), "artifacts")
        with stream:
            assert wav_info(stream.read()).sample_rate == 48000
        await jobs.close()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_the_job_manager_timeout_cancels_and_cleans_up(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    try:
        backend = backend_for(tmp_path, worker=dict(hang="call"))
        backend.timeout_seconds = lambda kind="speech": 0.2
        jobs = GenerationJobs(
            asyncio.Lock(),
            backends={"speech": backend},
            enabled_kinds={"image", "speech"},
            store=store,
            prepare=screening(keep_request),
        )
        owner = uuid4()
        row = jobs.start(owner, speech())
        await asyncio.gather(*jobs.tasks.values(), return_exceptions=True)
        row = jobs.get(owner, UUID(row["id"]))
        assert row["state"] == "failed" and row["error"] == {
            "code": "generation_timeout"
        }
        assert backend.created[0].closed == [True]
        assert job_dirs(tmp_path) == []
        await jobs.close()
    finally:
        store.close()


def test_harness_wires_no_speech_backend_with_the_flag_off(auth_settings, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_product_harness import FixtureInference, fixture_assets

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        state = client.app.state
        assert state.speech_readiness == "speech_synthesis_disabled"
        assert state.lipsync_readiness == "lipsync_disabled"
        assert "speech" not in state.generation_jobs.backends
        assert "lipsync" not in state.generation_jobs.backends


def test_voice_idle_reads_the_admission_without_changing_it():
    from apps.harness.main import voice_idle, voice_settings
    from apps.harness.voice import HarnessGPUAdmission

    voice = type("Voice", (), {})()
    voice.admission = HarnessGPUAdmission()
    voice.settings = "manifest"
    idle = voice_idle(voice)
    assert idle() is True
    voice.admission.residency = object()
    assert idle() is False
    voice.admission.residency = None
    voice.admission.poisoned = True
    assert idle() is False
    assert voice_settings(voice)() == "manifest"


def test_every_speech_code_has_vietnamese_panel_text():
    import re

    source = (ROOT / "apps/harness/static/aevra/codes.js").read_text(encoding="utf-8")
    block = source.split("export const PANEL_ERRORS = Object.freeze({", 1)[1].split(
        "});", 1
    )[0]
    texts = dict(re.findall(r"^\s+([a-z_]+): \"(.+)\",$", block, re.M))
    for code in module.CODES:
        assert code in texts, code
        assert re.search(r"[ăâđêôơưàáảãạ]", texts[code]), code
