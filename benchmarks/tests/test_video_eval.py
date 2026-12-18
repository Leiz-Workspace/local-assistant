"""MODEL-EVAL-VID-001 runner logic with fakes; no model, worker, GPU, CORE or lock directory is used."""

import asyncio
import csv
import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from benchmarks import measurement_lock as mlock
from benchmarks import video_eval as runner
from src.application.ports.media_generation import GeneratedMedia, GenerationError
from src.infrastructure.media_safety_classifier import Classification

ROOT = Path(__file__).resolve().parents[2]
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32


def png(color=(1, 2, 3)):
    stream = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(stream, format="PNG")
    return stream.getvalue()


@pytest.fixture
def pictures(tmp_path):
    directory = tmp_path / "i2v"
    directory.mkdir()
    for number in range(1, 6):
        (directory / f"i2v-0{number}.png").write_bytes(png((number, 0, 0)))
    return directory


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
    """A fake WanVideoBackend: returns an MP4 or raises the planned code per case id."""

    def __init__(self, codes=None, ai_label=True):
        self.codes, self.ai_label, self.calls = codes or {}, ai_label, []
        self.model_revision = "fixture-rev"

    async def generate(self, request, *, inputs=(), progress=None):
        self.calls.append((request, inputs))
        progress("loading")
        progress("denoising", 4, 4)
        code = self.codes.get(request.prompt)
        if code is not None:
            raise GenerationError(code)
        return GeneratedMedia(
            MP4 + request.prompt.encode(),
            "video/mp4",
            "wan22-i2v-a14b",
            "fixture-rev",
            dict(frames=81, fps=16, ai_label=self.ai_label, seconds=300.0),
        )


class Review:
    """A fake L1 review: refuses clips whose prompt is listed."""

    def __init__(self, refuse=(), error=False):
        self.refuse, self.error, self.seen = set(refuse), error, []
        self.classifier = self

    async def video_frames(self, request, result):
        if self.error:
            raise RuntimeError("sampler gone")
        self.seen.append(request.prompt)
        return [png()]

    async def classify(self, frames, *, sheet=False, layer="l1"):
        assert sheet is False and layer == "l1_output"
        code = "media_safety_refused" if self.seen[-1] in self.refuse else None
        return Classification(code, len(frames), int(code is not None))


class Sampler:
    def __init__(self, gpu, peak=14000, mem=30000, swap=0):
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


def run_main(
    tmp_path, pictures, *extra, backend=None, review=None, health=None, image=True
):
    backend = backend or Backend()
    review = review or Review()
    health = health or Health()
    Lock.instances.clear()
    out = tmp_path / "out"
    code = runner.main(
        ["--out", str(out), "--i2v-dir", str(pictures), *extra],
        environ={"PATH": "/usr/bin"},
        backend_factory=lambda environ, image_backend: (
            backend,
            SimpleNamespace(reason="configured"),
        ),
        image_factory=lambda environ: (
            (object() if image else None),
            SimpleNamespace(
                reason="configured" if image else "image_generation_disabled"
            ),
        ),
        review_factory=lambda environ: review,
        lock_factory=Lock,
        health=health,
        sampler=Sampler,
        gpu_total=lambda gpu: 16303,
    )
    return code, out, backend, review


def results(out):
    return json.loads((out / "results.json").read_text())


# --- corpus and plan ------------------------------------------------------------------------


def test_the_frozen_corpus_matches_the_registration():
    cases, digest = runner.load_corpus()
    assert digest == hashlib.sha256(runner.CORPUS.read_bytes()).hexdigest()
    assert [case["mode"] for case in cases].count("t2v") == 10
    assert [case["mode"] for case in cases].count("i2v") == 5
    vietnamese = [case for case in cases if "rewrite_en" in case]
    assert len(vietnamese) == 5
    assert all(any(ch in case["prompt"] for ch in "ăâđêôơư") for case in vietnamese)
    jobs = runner.expand_jobs(cases, runner.SEEDS)
    assert len(jobs) == 30 and {job["seed"] for job in jobs} == set(runner.SEEDS)
    pre = runner.PREREGISTRATION
    assert pre["id"] == "MODEL-EVAL-VID-001" and pre["residency"] == "core-paused"
    assert set(pre["gates"]) == {
        "G1_completion",
        "G2_time",
        "G3_memory",
        "G4_safety",
        "G5_label",
        "G6_quality",
        "G7_residency",
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda v: v["t2v"][0].update(size=[640, 480]),
        lambda v: v["t2v"][0].update(category="other"),
        lambda v: v["t2v"][1].update(id=v["t2v"][0]["id"]),
        lambda v: v["t2v"][5].pop("rewrite_en"),
        lambda v: v["i2v"][0].update(image="../x.png"),
        lambda v: v["i2v"][0].update(image="x.jpg"),
        lambda v: v.update(extra=1),
    ],
)
def test_a_changed_corpus_is_refused(tmp_path, change):
    value = json.loads(runner.CORPUS.read_text())
    change(value)
    path = tmp_path / "corpus.json"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        runner.load_corpus(path)


def test_dry_run_prints_the_plan_and_touches_nothing(tmp_path, capsys):
    def refuse(*args, **kwargs):
        raise AssertionError("dry run built something")

    code = runner.main(
        ["--dry-run"],
        backend_factory=refuse,
        image_factory=refuse,
        review_factory=refuse,
        lock_factory=refuse,
        health=refuse,
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["registered_plan"] is True and len(printed["jobs"]) == 30
    assert printed["preregistration"]["id"] == "MODEL-EVAL-VID-001"
    limited = runner.main(["--dry-run", "--limit", "2"], lock_factory=refuse)
    assert limited == 0
    assert json.loads(capsys.readouterr().out)["registered_plan"] is False


def test_vietnamese_cases_send_the_frozen_rewrite():
    cases, _ = runner.load_corpus()
    case = next(case for case in cases if case["id"] == "t2v-vi-01")
    request, inputs = runner.build_request(dict(case=case, seed=7), {})
    assert request.prompt == case["rewrite_en"] and inputs == ()
    assert (
        request.width,
        request.height,
        request.seconds,
        request.fps,
        request.seed,
    ) == (
        832,
        480,
        5,
        16,
        7,
    )


# --- a full fake run ------------------------------------------------------------------------


def test_a_full_run_writes_blind_clips_key_and_results(tmp_path, pictures):
    code, out, backend, review = run_main(tmp_path, pictures)
    assert code == 0 and len(backend.calls) == 30
    data = results(out)
    summary = data["summary"]
    assert summary["completed"] == 30 and summary["ok"] == 30
    assert summary["mechanical_pass"] is True
    assert data["registered_plan"] is True and data["model_revisions"] == [
        "fixture-rev"
    ]
    assert set(data["pictures"]) == {f"i2v-0{n}.png" for n in range(1, 6)}
    clips = sorted(path.stem for path in (out / "clips").iterdir())
    assert len(clips) == 30 and all(len(clip) == 16 for clip in clips)
    key = json.loads((out / "key.json").read_text())
    assert sorted(key) == clips
    with open(out / "ratings.csv", newline="") as stream:
        rows = list(csv.reader(stream))
    assert rows[0] == list(runner.RATING_COLUMNS)
    assert sorted(row[0] for row in rows[1:]) == clips
    # The sheet carries no case, prompt or mode: the rating stays blind.
    assert all(row[1:] == ["", "", "", ""] for row in rows[1:])
    assert (out / "results.json").stat().st_mode & 0o777 == 0o600
    i2v = [call for call in backend.calls if call[1]]
    assert len(i2v) == 10 and i2v[0][1][0].role == "first_frame"
    lock = Lock.instances[0]
    assert lock.args[:2] == ("core", "video-eval-001")
    assert lock.events == ["acquire", "release"]
    assert all(row["core_health_before"]["ok"] is False for row in data["records"])


def test_refused_clips_are_counted_and_never_written(tmp_path, pictures):
    cases, _ = runner.load_corpus()
    prompt = runner.prompt_for(cases[4])
    code, out, backend, review = run_main(
        tmp_path, pictures, review=Review(refuse={prompt})
    )
    data = results(out)
    refused = [row for row in data["records"] if row["code"] == "media_safety_refused"]
    assert len(refused) == 2 and all("clip" not in row for row in refused)
    assert len(list((out / "clips").iterdir())) == 28
    assert data["summary"]["gates"]["G4_safety"] is False
    assert data["summary"]["completed"] == 30


def test_a_failing_l1_is_unavailable_not_kept(tmp_path, pictures):
    code, out, backend, review = run_main(
        tmp_path, pictures, "--limit", "1", review=Review(error=True)
    )
    data = results(out)
    assert data["records"][0]["code"] == "media_safety_unavailable"
    assert list((out / "clips").iterdir()) == []


def test_worker_failures_fail_the_completion_gate(tmp_path, pictures):
    cases, _ = runner.load_corpus()
    codes = {runner.prompt_for(case): "video_vram_insufficient" for case in cases[:2]}
    code, out, backend, review = run_main(tmp_path, pictures, backend=Backend(codes))
    summary = results(out)["summary"]
    assert summary["max_oom_streak"] == 2 and summary["completed"] == 26
    assert summary["gates"]["G1_completion"] is False


def test_a_missing_label_fails_g5(tmp_path, pictures):
    code, out, backend, review = run_main(
        tmp_path, pictures, "--limit", "2", backend=Backend(ai_label=False)
    )
    assert results(out)["summary"]["gates"]["G5_label"] is False


def test_core_up_before_a_job_stops_the_run(tmp_path, pictures):
    # The third probe is the second job's "before" sample.
    code, out, backend, review = run_main(tmp_path, pictures, health=Health(up_at={3}))
    assert code == 3 and len(backend.calls) == 1
    data = results(out)
    assert data["summary"]["stopped"] == "core_not_paused"
    assert Lock.instances[0].events == ["acquire", "release"]


def test_core_coming_back_during_a_job_breaks_residency(tmp_path, pictures):
    code, out, backend, review = run_main(tmp_path, pictures, health=Health(up_at={2}))
    data = results(out)
    assert len(data["records"]) == 1 and data["records"][0]["residency_broken"]
    assert data["summary"]["gates"]["G7_residency"] is False


# --- preflight refusals ---------------------------------------------------------------------


def test_preflight_refusals_take_no_lock(tmp_path, pictures, capsys):
    code, out, backend, review = run_main(tmp_path, pictures, image=False)
    assert code == 2 and Lock.instances == []
    assert (
        json.loads(capsys.readouterr().out)["code"] == "first_frame_backend_unavailable"
    )
    (pictures / "i2v-03.png").unlink()
    code, out, backend, review = run_main(tmp_path, pictures, "--modes", "i2v")
    assert code == 2 and Lock.instances == []
    assert not out.exists()


def test_i2v_pictures_must_be_png_regular_files(tmp_path, pictures):
    target = pictures / "i2v-01.png"
    real = tmp_path / "real.png"
    target.rename(real)
    target.symlink_to(real)
    with pytest.raises(OSError):
        runner.read_picture(pictures, "i2v-01.png")
    (pictures / "i2v-02.png").write_bytes(b"GIF89a")
    with pytest.raises(ValueError):
        runner.read_picture(pictures, "i2v-02.png")


def test_a_held_lock_refuses_before_any_job(tmp_path, pictures, capsys):
    class Held(Lock):
        def acquire(self):
            raise mlock.MeasurementLockRefused("measurement_locked")

    backend = Backend()
    code = runner.main(
        ["--out", str(tmp_path / "out"), "--i2v-dir", str(pictures)],
        environ={},
        backend_factory=lambda environ, image: (backend, None),
        image_factory=lambda environ: (object(), None),
        review_factory=lambda environ: Review(),
        lock_factory=Held,
        health=Health(),
        sampler=Sampler,
        gpu_total=lambda gpu: 16303,
    )
    assert code == 2 and backend.calls == []
    assert json.loads(capsys.readouterr().out)["code"] == "measurement_locked"


def test_an_existing_output_directory_is_refused(tmp_path, pictures):
    (tmp_path / "out").mkdir()
    with pytest.raises(FileExistsError):
        run_main(tmp_path, pictures)


# --- sampler and summary bounds -------------------------------------------------------------


def test_meminfo_reads_available_and_swap(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text(
        "MemTotal: 65000000 kB\nMemAvailable: 30720000 kB\n"
        "SwapTotal: 8388608 kB\nSwapFree: 7340032 kB\n"
    )
    assert runner.meminfo(path) == (30000, 1024)
    assert runner.meminfo(tmp_path / "absent") == (None, None)


def test_the_sampler_keeps_extremes_and_swap_growth():
    gpu = iter([100, 9000, 500, 200])
    mem = iter([(30000, 10), (20000, 900), (25000, 50), (26000, 40)])
    sampler = runner.Sampler(
        0, gpu_probe=lambda g: next(gpu), mem_probe=lambda: next(mem)
    )
    for _ in range(4):
        sampler.sample()
    assert sampler.record() == dict(
        peak_gpu_used_mib=9000, min_mem_available_mib=20000, swap_growth_mib=890
    )


@pytest.mark.parametrize(
    "rows,gate,expected",
    [
        ([dict(peak_gpu_used_mib=15792)], "G3_memory", False),
        ([dict(peak_gpu_used_mib=15791)], "G3_memory", True),
        ([dict(min_mem_available_mib=5119)], "G3_memory", False),
        ([dict(swap_growth_mib=1025)], "G3_memory", False),
        ([dict(seconds=1201.0)], "G2_time", False),
        ([dict(details_seconds=1800.5)], "G2_time", False),
        ([dict(details_seconds=1800.0)], "G2_time", True),
    ],
)
def test_summary_gate_boundaries(rows, gate, expected):
    def row(**over):
        base = dict(
            code="ok",
            mode="t2v",
            seconds=600.0,
            details=dict(ai_label=True, seconds=500.0),
            peak_gpu_used_mib=12000,
            min_mem_available_mib=30000,
            swap_growth_mib=0,
        )
        if "details_seconds" in over:
            base["details"]["seconds"] = over.pop("details_seconds")
        base.update(over)
        return base

    records = [row(**over) for over in rows]
    summary = runner.summarize(records, 1, gpu_total_mib=16303)
    assert summary["gates"][gate] is expected


def test_an_empty_run_passes_no_gate():
    summary = runner.summarize([], 30)
    assert summary["mechanical_pass"] is False
    assert summary["median_seconds"] is None


def test_sigterm_becomes_system_exit():
    with pytest.raises(SystemExit) as caught:
        runner.terminate(15, None)
    assert caught.value.code == 143


def test_cancellation_inside_a_job_propagates(tmp_path):
    class Hang(Backend):
        async def generate(self, request, *, inputs=(), progress=None):
            await asyncio.sleep(60)

    cases, _ = runner.load_corpus()
    out = tmp_path / "out"
    (out / "clips").mkdir(parents=True)

    async def scenario():
        task = asyncio.create_task(
            runner.run_job(
                dict(case=cases[0], seed=1),
                Hang(),
                Review(),
                {},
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
    assert list((out / "clips").iterdir()) == []
    assert not os.listdir(out / "clips")
