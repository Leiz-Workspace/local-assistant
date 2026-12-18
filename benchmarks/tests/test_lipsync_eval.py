"""MODEL-EVAL-LIP-001 runner logic with fakes; no model, audio.cpp, GPU, CORE, voice or lock is used."""

import asyncio
import csv
import hashlib
import io
import json
import os
from pathlib import Path

import pytest
from PIL import Image

from benchmarks import lipsync_eval as runner
from benchmarks import measurement_lock as mlock
from src.application.ports.media_generation import GeneratedMedia, GenerationError
from src.application.services.media_audio import pcm16_wav
from src.infrastructure.media_safety_classifier import Classification

ROOT = Path(__file__).resolve().parents[2]
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32


def png(color=(1, 2, 3)):
    stream = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(stream, format="PNG")
    return stream.getvalue()


@pytest.fixture
def inputs(tmp_path):
    """Write stand-in operator files for every name the frozen corpus uses."""
    faces, voices = tmp_path / "faces", tmp_path / "voices"
    faces.mkdir()
    voices.mkdir()
    cases, _ = runner.load_corpus()
    for case in cases:
        name = case["face"]
        (faces / name).write_bytes(
            png() if name.endswith(".png") else MP4 + name.encode()
        )
        if "wav" in case:
            (voices / case["wav"]).write_bytes(pcm16_wav(b"\x00\x00" * 16000, 16000))
    return faces, voices


class Health:
    """CORE health samples: down unless told otherwise."""

    def __init__(self, up_at=()):
        self.calls, self.up_at = 0, set(up_at)

    def __call__(self):
        self.calls += 1
        ok = self.calls in self.up_at
        return mlock.HealthSample(
            "core",
            ok,
            200 if ok else None,
            "ok" if ok else "connection_refused",
            1,
            "t",
        )


class Backend:
    """A fake LatentSyncLipsyncBackend: an MP4 or the planned code per case face/text."""

    def __init__(self, codes=None, ai_label=True, audio=2.0, duration=2.0, hang=False):
        self.codes, self.ai_label, self.calls = codes or {}, ai_label, []
        self.audio, self.duration, self.hang = audio, duration, hang
        self.cancelled = 0

    async def generate(self, request, *, inputs=(), progress=None):
        self.calls.append((request, inputs))
        progress("loading")
        if self.hang:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        code = self.codes.get(request.speech_text or inputs[0].content)
        if code is not None:
            raise GenerationError(code)
        return GeneratedMedia(
            MP4 + inputs[0].sha256.encode(),
            "video/mp4",
            "latentsync-1.6",
            "fixture-rev",
            dict(
                frames=50,
                fps=25,
                ai_label=self.ai_label,
                seconds=120.0,
                duration_seconds=self.duration,
                audio_seconds=self.audio,
            ),
        )


class Review:
    """A fake L1 review: refuses the listed clip numbers (1-based call order)."""

    def __init__(self, refuse=(), error=False):
        self.refuse, self.error, self.count = set(refuse), error, 0
        self.classifier = self

    async def video_frames(self, request, result):
        if self.error:
            raise RuntimeError("sampler gone")
        self.count += 1
        return [png()]

    async def classify(self, frames, *, sheet=False, layer="l1"):
        assert sheet is False and layer == "l1_output"
        code = "media_safety_refused" if self.count in self.refuse else None
        return Classification(code, len(frames), int(code is not None))


class Sampler:
    def __init__(self, gpu, peak=12000, mem=30000, swap=0):
        self.values = dict(
            peak_gpu_used_mib=peak, min_mem_available_mib=mem, swap_growth_mib=swap
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def record(self):
        return dict(self.values)


class Lock:
    instances = []

    def __init__(self, stack, *, owner, purpose, expected_seconds):
        self.args = (stack, owner, purpose, expected_seconds)
        self.events = []
        Lock.instances.append(self)

    def acquire(self):
        self.events.append("acquire")

    def release(self):
        self.events.append("release")


class Closer:
    def __init__(self):
        self.closed = 0

    def __call__(self):
        self.closed += 1


def run_main(
    tmp_path, inputs, *extra, backend=None, review=None, health=None, factory=None
):
    backend = backend or Backend()
    review = review or Review()
    health = health or Health()
    closer = Closer()
    Lock.instances.clear()
    out = tmp_path / "out"
    work_root = tmp_path / "jobs"
    work_root.mkdir(parents=True, exist_ok=True)

    def backends(environ, jobs):
        if factory is not None:
            return factory(environ, jobs)
        return runner.Backends(backend, work_root, (closer,))

    faces, voices = inputs
    code = runner.main(
        [
            "--out",
            str(out),
            "--face-dir",
            str(faces),
            "--voice-dir",
            str(voices),
            "--no-cancel-case",
            *extra,
        ],
        environ={"PATH": "/usr/bin"},
        backends_factory=backends,
        review_factory=lambda environ: review,
        lock_factory=Lock,
        health=health,
        sampler=Sampler,
        gpu_total=lambda gpu: 16303,
    )
    return code, out, backend, review, closer


def results(out):
    return json.loads((out / "results.json").read_text())


# --- corpus and plan ------------------------------------------------------------------------


def test_the_frozen_corpus_matches_the_registration():
    cases, digest = runner.load_corpus()
    assert digest == hashlib.sha256(runner.CORPUS.read_bytes()).hexdigest()
    assert len(cases) == 12
    assert {case["category"] for case in cases} == set(runner.CATEGORIES)
    assert sum("text" in case for case in cases) == 6
    for case in cases:
        if case["category"].startswith("talk"):
            assert case["face"].endswith(".png")
        else:
            assert case["face"].endswith(".mp4")
    assert runner.PREREGISTRATION["id"] == "MODEL-EVAL-LIP-001"
    assert set(runner.PREREGISTRATION["gates"]) == {
        "G1_completion",
        "G2_time",
        "G3_memory",
        "G4_safety",
        "G5_label_length",
        "G6_quality",
        "G7_residency",
        "G8_cancel",
    }
    # The registered runtime and weights are the pinned ones.
    config = json.loads(
        (ROOT / "configs/lipsync-model-latentsync-1.6.json").read_text("utf-8")
    )
    assert config["runtime"]["commit"] in runner.PREREGISTRATION["runtime"]
    assert config["model"]["revision"][:12] in runner.PREREGISTRATION["weights"]


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value["cases"][0].update(category="other"),
        lambda value: value["cases"][0].update(face="../x.mp4"),
        lambda value: value["cases"][0].update(face="x.png"),
        lambda value: value["cases"][0].update(wav="x.wav"),
        lambda value: value["cases"][3].update(wav="x.mp3"),
        lambda value: value["cases"][1].update(id=value["cases"][0]["id"]),
        lambda value: value["cases"][0].update(text=""),
        lambda value: value.update(extra=1),
    ],
)
def test_a_changed_corpus_is_refused(tmp_path, change):
    value = json.loads(runner.CORPUS.read_text("utf-8"))
    change(value)
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        runner.load_corpus(path)


def test_dry_run_prints_the_plan_and_touches_nothing(tmp_path, capsys):
    out = tmp_path / "out"
    assert runner.main(["--dry-run", "--out", str(out)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["registered_plan"] is True
    assert len(printed["jobs"]) == 12 and printed["cancel_case"] == "dub-wav-01"
    assert printed["preregistration"]["residency"] == "core-paused"
    assert not out.exists()
    assert runner.main(["--dry-run", "--limit", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["registered_plan"] is False


def test_requests_carry_consent_and_the_right_voice(inputs):
    faces, voices = inputs
    cases, _ = runner.load_corpus()
    loaded_faces, loaded_wavs = runner.load_inputs(
        faces, voices, runner.expand_jobs(cases, runner.SEEDS)
    )
    by_id = {case["id"]: case for case in cases}
    request, resolved = runner.build_request(
        dict(case=by_id["dub-tts-01"], seed=7), loaded_faces, loaded_wavs
    )
    assert request.kind == "lipsync" and request.consent is True and request.seed == 7
    assert request.speech_text == by_id["dub-tts-01"]["text"]
    assert [item.role for item in resolved] == ["face"]
    assert resolved[0].media_type == "video/mp4"
    request, resolved = runner.build_request(
        dict(case=by_id["talk-wav-01"], seed=7), loaded_faces, loaded_wavs
    )
    assert request.speech_text is None
    assert [item.role for item in resolved] == ["face", "audio"]
    assert resolved[0].media_type == "image/png"
    assert [item.role for item in request.inputs] == ["face", "audio"]


# --- runs -----------------------------------------------------------------------------------


def test_a_full_run_writes_blind_clips_key_and_results(tmp_path, inputs):
    code, out, backend, review, closer = run_main(tmp_path, inputs)
    assert code == 0 and len(backend.calls) == 12
    lock = Lock.instances[0]
    assert lock.args[0] == "core" and lock.args[1] == "lipsync-eval-001"
    assert lock.events == ["acquire", "release"] and closer.closed == 1
    value = results(out)
    summary = value["summary"]
    assert summary["ok"] == 12 and summary["completed"] == 12
    gates = summary["gates"]
    assert all(gates[name] for name in gates if name != "G8_cancel")
    # The cancel case was skipped (--no-cancel-case), so G8 fails and the plan is unregistered.
    assert gates["G8_cancel"] is False and value["registered_plan"] is False
    clips = sorted(path.stem for path in (out / "clips").iterdir())
    with open(out / "ratings.csv", encoding="utf-8") as stream:
        rows = list(csv.reader(stream))
    assert rows[0] == list(runner.RATING_COLUMNS)
    assert sorted(row[0] for row in rows[1:]) == clips
    key = json.loads((out / "key.json").read_text())
    assert set(key) == set(clips)
    assert set(value["faces"]) and set(value["voices"])
    text = (out / "results.json").read_text("utf-8")
    assert "Xin chào" not in text and "ratings" not in summary


def test_refused_clips_are_counted_and_never_written(tmp_path, inputs):
    code, out, backend, review, closer = run_main(
        tmp_path, inputs, review=Review(refuse={1, 2})
    )
    summary = results(out)["summary"]
    assert summary["l1_refused"] == 2 and summary["gates"]["G4_safety"] is False
    assert len(list((out / "clips").iterdir())) == 10


def test_a_failing_l1_is_unavailable_not_kept(tmp_path, inputs):
    code, out, backend, review, closer = run_main(
        tmp_path, inputs, review=Review(error=True)
    )
    summary = results(out)["summary"]
    assert summary["codes"] == ["media_safety_unavailable"]
    assert list((out / "clips").iterdir()) == []


def test_worker_failures_and_wrong_lengths_fail_their_gates(tmp_path, inputs):
    faces, _ = inputs
    codes = {
        (faces / "dub-face-01.mp4").read_bytes(): "lipsync_worker_failed",
    }
    code, out, backend, review, closer = run_main(
        tmp_path, inputs, backend=Backend(codes=codes)
    )
    summary = results(out)["summary"]
    assert summary["gates"]["G1_completion"] is False
    assert "lipsync_worker_failed" in summary["codes"]
    code, out, backend, review, closer = run_main(
        tmp_path / "b", inputs, backend=Backend(duration=1.9, audio=2.0)
    )
    assert results(out)["summary"]["gates"]["G5_label_length"] is False
    code, out, backend, review, closer = run_main(
        tmp_path / "c", inputs, backend=Backend(ai_label=False)
    )
    assert results(out)["summary"]["gates"]["G5_label_length"] is False


def test_core_up_before_a_job_stops_the_run(tmp_path, inputs):
    code, out, backend, review, closer = run_main(tmp_path, inputs, health=Health({1}))
    assert code == 3 and backend.calls == []
    assert results(out)["summary"]["stopped"] == "core_not_paused"
    assert Lock.instances[0].events == ["acquire", "release"] and closer.closed == 1


def test_core_coming_back_during_a_job_breaks_residency(tmp_path, inputs):
    code, out, backend, review, closer = run_main(tmp_path, inputs, health=Health({2}))
    value = results(out)
    assert len(value["records"]) == 1 and value["records"][0]["residency_broken"]
    assert value["summary"]["gates"]["G7_residency"] is False


def test_preflight_refusals_take_no_lock(tmp_path, inputs, capsys):
    def refuse(environ, jobs):
        raise runner.RunRefused("lipsync_runtime_missing")

    code, out, *_ = run_main(tmp_path, inputs, factory=refuse)
    assert code == 2 and Lock.instances == [] and not out.exists()
    assert json.loads(capsys.readouterr().out)["code"] == "lipsync_runtime_missing"
    faces, voices = inputs
    (voices / "voice-01.wav").unlink()
    code, out, *_ = run_main(tmp_path, inputs)
    assert code == 2 and Lock.instances == []
    assert json.loads(capsys.readouterr().out)["code"] == "voice_input_invalid"


def test_operator_files_are_regular_and_typed(tmp_path, inputs):
    faces, voices = inputs
    target = faces / "dub-face-01.mp4"
    real = tmp_path / "real.mp4"
    target.rename(real)
    target.symlink_to(real)
    with pytest.raises(OSError):
        runner.read_private(faces, "dub-face-01.mp4", 1024)
    cases, _ = runner.load_corpus()
    jobs = runner.expand_jobs(cases, runner.SEEDS)
    with pytest.raises(runner.RunRefused) as caught:
        runner.load_inputs(faces, voices, jobs)
    assert caught.value.code == "face_input_invalid"
    target.unlink()
    target.write_bytes(b"GIF89a not a video")
    with pytest.raises(runner.RunRefused) as caught:
        runner.load_inputs(faces, voices, jobs)
    assert caught.value.code == "face_input_invalid"
    target.write_bytes(MP4)
    (voices / "voice-02.wav").write_bytes(b"ID3 mp3")
    with pytest.raises(runner.RunRefused) as caught:
        runner.load_inputs(faces, voices, jobs)
    assert caught.value.code == "voice_input_invalid"
    with pytest.raises(runner.RunRefused) as caught:
        runner.load_inputs(None, voices, jobs)
    assert caught.value.code == "face_dir_missing"


def test_a_held_lock_refuses_before_any_job(tmp_path, inputs, capsys):
    class Held(Lock):
        def acquire(self):
            raise mlock.MeasurementLockRefused("measurement_locked")

    backend, closer = Backend(), Closer()
    faces, voices = inputs
    code = runner.main(
        [
            "--out",
            str(tmp_path / "out"),
            "--face-dir",
            str(faces),
            "--voice-dir",
            str(voices),
        ],
        environ={},
        backends_factory=lambda environ, jobs: runner.Backends(
            backend, tmp_path, (closer,)
        ),
        review_factory=lambda environ: Review(),
        lock_factory=Held,
        health=Health(),
        sampler=Sampler,
        gpu_total=lambda gpu: 16303,
    )
    assert code == 2 and backend.calls == [] and closer.closed == 1
    assert json.loads(capsys.readouterr().out)["code"] == "measurement_locked"


def test_the_lock_covers_every_job_and_the_cancel_case():
    assert runner.lock_seconds(12) == min(mlock.MAX_EXPECTED_SECONDS, 13 * 2400 + 600)
    assert runner.lock_seconds(0) >= 60


# --- cancellation case ----------------------------------------------------------------------


def cancel_inputs(inputs):
    faces, voices = inputs
    cases, _ = runner.load_corpus()
    jobs = runner.expand_jobs(cases, runner.SEEDS)
    loaded = runner.load_inputs(faces, voices, jobs)
    return runner.cancel_job(jobs), loaded


def test_the_cancel_case_passes_when_the_job_cleans_up(tmp_path, inputs):
    job, (faces, wavs) = cancel_inputs(inputs)
    assert job["case"]["id"] == "dub-wav-01"
    backend = Backend(hang=True)
    readings = iter([1000, 9000, 9000, 1200])
    record = asyncio.run(
        runner.run_cancel_case(
            job,
            backend,
            faces,
            wavs,
            tmp_path,
            gpu=0,
            gpu_probe=lambda gpu: next(readings),
            after=0,
            settle=5,
        )
    )
    assert record["passed"] is True and record["cancelled"] is True
    assert backend.cancelled == 1 and record["leftover_dirs"] == 0
    assert record["gpu_after_cancel_mib"] == 1200


def test_the_cancel_case_fails_on_a_leftover_directory_or_held_gpu(tmp_path, inputs):
    job, (faces, wavs) = cancel_inputs(inputs)
    (tmp_path / "lipsync-left").mkdir()
    record = asyncio.run(
        runner.run_cancel_case(
            job,
            Backend(hang=True),
            faces,
            wavs,
            tmp_path,
            gpu=0,
            gpu_probe=lambda gpu: 1000,
            after=0,
            settle=0,
        )
    )
    assert record["passed"] is False and record["leftover_dirs"] == 1
    (tmp_path / "lipsync-left").rmdir()
    readings = iter([1000] + [9000] * 50)
    record = asyncio.run(
        runner.run_cancel_case(
            job,
            Backend(hang=True),
            faces,
            wavs,
            tmp_path,
            gpu=0,
            gpu_probe=lambda gpu: next(readings),
            after=0,
            settle=0,
        )
    )
    assert record["passed"] is False and record["gpu_after_cancel_mib"] == 9000
    record = asyncio.run(
        runner.run_cancel_case(
            job,
            Backend(codes={faces[job["case"]["face"]]: "lipsync_busy"}),
            faces,
            wavs,
            tmp_path,
            gpu=0,
            gpu_probe=lambda gpu: 1000,
            after=0,
            settle=0,
        )
    )
    assert record["passed"] is False and record["code"] == "lipsync_busy"


def test_summary_gate_boundaries():
    base = dict(
        code="ok",
        category="dub_wav",
        seconds=600,
        peak_gpu_used_mib=16303 - 512,
        min_mem_available_mib=4096,
        swap_growth_mib=1024,
        details=dict(
            ai_label=True, seconds=1500, duration_seconds=2.0, audio_seconds=2.08
        ),
    )
    cancel = dict(passed=True)
    summary = runner.summarize([base] * 12, 12, cancel=cancel, gpu_total_mib=16303)
    assert summary["mechanical_pass"] is True
    over = dict(base, details=dict(base["details"], seconds=1501))
    summary = runner.summarize([over] * 12, 12, cancel=cancel, gpu_total_mib=16303)
    assert summary["gates"]["G2_time"] is False
    memory = dict(base, min_mem_available_mib=4095)
    summary = runner.summarize([memory] * 12, 12, cancel=cancel, gpu_total_mib=16303)
    assert summary["gates"]["G3_memory"] is False
    failed = dict(base, code="lipsync_worker_failed")
    summary = runner.summarize(
        [base] * 11 + [failed], 12, cancel=cancel, gpu_total_mib=16303
    )
    assert summary["gates"]["G1_completion"] is True
    summary = runner.summarize(
        [base] * 10 + [failed] * 2, 12, cancel=cancel, gpu_total_mib=16303
    )
    assert summary["gates"]["G1_completion"] is False


def test_an_empty_run_passes_no_gate():
    summary = runner.summarize([], 12, gpu_total_mib=None)
    assert not any(summary["gates"].values())


def test_cancellation_inside_a_job_propagates(tmp_path, inputs):
    faces, voices = inputs
    cases, _ = runner.load_corpus()
    jobs = runner.expand_jobs(cases, runner.SEEDS)
    loaded_faces, loaded_wavs = runner.load_inputs(faces, voices, jobs)
    out = tmp_path / "out"
    (out / "clips").mkdir(parents=True)

    async def scenario():
        task = asyncio.create_task(
            runner.run_job(
                jobs[0],
                Backend(hang=True),
                Review(),
                loaded_faces,
                loaded_wavs,
                out,
                sampler=Sampler(0),
                health=Health(),
            )
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert not os.listdir(out / "clips")
