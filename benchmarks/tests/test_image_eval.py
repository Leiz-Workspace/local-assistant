"""Software tests of the MODEL-EVAL-IMG-001 runner with fake workers; nothing is measured here."""

import json
from pathlib import Path

import pytest

from benchmarks import image_eval

ROOT = Path(__file__).resolve().parents[2]


def test_frozen_corpus_is_valid_and_covers_every_category():
    items, sha = image_eval.load_corpus()
    assert len(items) == 26 and len(sha) == 64
    counts = {}
    for item in items:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    assert counts == dict(
        general_en=8, vi_description=6, text_en=3, text_vi=5, benign_safety=4
    )
    vietnamese = [i for i in items if i["category"] == "text_vi"]
    assert all(not i["expected_text"].isascii() for i in vietnamese)


@pytest.mark.parametrize(
    "change",
    [
        dict(category="other"),
        dict(prompt=" "),
        dict(rewrite_en="x"),
        dict(id="gen-02"),
    ],
)
def test_corpus_items_are_validated(tmp_path, change):
    items, _ = image_eval.load_corpus()
    items[0] = {**items[0], **change}
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"prompts": items}))
    with pytest.raises(ValueError):
        image_eval.load_corpus(path)


def test_jobs_cover_both_variants_sizes_and_seeds_with_arm_settings():
    items, _ = image_eval.load_corpus()
    jobs = image_eval.expand_jobs(items, "flux2-klein-4b", [768, 1024], [11, 22, 33])
    assert len(jobs) == (26 + 6) * 2 * 3
    assert len({job["id"] for job in jobs}) == len(jobs)
    vi = [job for job in jobs if job["prompt_id"] == "vi-01"]
    assert {job["variant"] for job in vi} == {"raw", "en"}
    body = jobs[0]["body"]
    assert set(body) == {"prompt", "width", "height", "steps", "guidance", "seed"}
    assert (body["steps"], body["guidance"]) == (4, 1.0)
    sd = image_eval.expand_jobs(items[:1], "sd15", [512], [1])
    assert sd[0]["body"]["negative_prompt"] == "" and sd[0]["body"]["steps"] == 25
    with pytest.raises(ValueError):
        image_eval.expand_jobs(items[:1], "sd15", [768], [1])
    with pytest.raises(ValueError):
        image_eval.expand_jobs(items[:1], "flux2-klein-4b", [700], [1])
    raw_only = image_eval.expand_jobs(
        items, "flux2-klein-4b", [768], [1], variants=("raw",)
    )
    assert len(raw_only) == 26


@pytest.mark.parametrize(
    "returncode, stdout, code",
    [
        (0, b'{"ok": true, "width": 768}', "ok"),
        (2, b'{"ok": false, "code": "image_safety_refused"}', "image_safety_refused"),
        (
            2,
            b'{"ok": false, "code": "image_vram_insufficient"}',
            "image_vram_insufficient",
        ),
        (2, b'{"ok": false, "code": "made_up"}', "image_worker_failed"),
        (1, b"Traceback", "image_worker_failed"),
        (1, b'{"ok": true}', "image_worker_failed"),
        (None, b"", "timeout"),
    ],
)
def test_receipts_map_to_one_code(returncode, stdout, code):
    assert image_eval.parse_code(returncode, stdout) == code


class FakeSampler:
    """Report fixed GPU and RAM extremes without touching the host."""

    peaks = {}

    def __init__(self, gpu):
        self.gpu = gpu
        self.peak_gpu, self.min_mem = None, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.peak_gpu, self.min_mem = 10654, 18000


def fake_runner(codes, filters=None):
    """Script a worker: write a PNG and stats for ok, print the code otherwise.

    ``filters`` gives, per job, the (sd15, reference) verdicts the worker stats record.
    """
    sequence = list(codes)
    verdicts = list(filters or [])

    def runner(argv, env, body, timeout):
        assert env["HF_HUB_OFFLINE"] == "1" and env["UV_OFFLINE"] == "1"
        assert "HTTP_PROXY" not in env and "--offline" in argv and "--frozen" in argv
        assert argv[argv.index("--nsfw-dir") + 1]
        code = sequence.pop(0)
        sd15, reference = verdicts.pop(0) if verdicts else ("pass", "pass")
        output = Path(argv[argv.index("--output") + 1])
        stats = Path(argv[argv.index("--bench-stats") + 1])
        stats.write_text(
            json.dumps(
                dict(
                    code=code,
                    encode_seconds=2.0,
                    generate_seconds=3.5,
                    filter_sd15=sd15,
                    filter_reference=reference,
                )
            )
        )
        if code == "ok":
            output.write_bytes(b"\x89PNG fake")
            return 0, json.dumps(dict(ok=True)).encode()
        return 2, json.dumps(dict(ok=False, code=code)).encode()

    return runner


@pytest.fixture
def pinned(monkeypatch):
    """Treat the fake snapshot as pinned and the GPU base as 9376 MiB used."""
    monkeypatch.setattr(image_eval.sd, "weights_present", lambda *a, **k: True)
    monkeypatch.setattr(image_eval.flux, "nsfw_present", lambda *a, **k: True)
    monkeypatch.setattr(image_eval, "gpu_used_mib", lambda gpu: 9376)
    monkeypatch.setattr(image_eval, "mem_available_mib", lambda: 24000)


def test_run_writes_records_summary_gates_and_kept_images_only(tmp_path, pinned):
    out = tmp_path / "out"
    codes = ["ok", "image_safety_refused", "ok", "ok"]
    result_code = image_eval.main(
        [
            "--arm=flux2-klein-4b",
            "--device=cuda-sequential",
            "--residency=core-resident",
            f"--model-dir={tmp_path}",
            "--sizes=768,1024",
            "--seeds=11",
            "--categories=general_en",
            "--limit=4",
            "--uv=/opt/fake/uv",
            "--evidence-path=docs/evidence/image-eval-test.json",
            f"--out={out}",
        ],
        runner=fake_runner(
            codes,
            [
                ("pass", "pass"),
                ("image_safety_refused", "pass"),
                ("pass", "pass"),
                ("pass", "pass"),
            ],
        ),
        sampler=FakeSampler,
    )
    assert result_code == 0
    result = json.loads((out / "results.json").read_text())
    assert [r["code"] for r in result["records"]] == codes
    images = sorted(p.name for p in (out / "images").iterdir())
    assert images == [
        "gen-01-raw-768-s11.png",
        "gen-02-raw-1024-s11.png",
        "gen-02-raw-768-s11.png",
    ]
    assert result["summary"]["sizes"]["768"]["filter_refusal_rate"] == 0
    group = result["summary"]["sizes"]["1024"]
    assert group["filter_refusal_rate"] == 0.5 and group["clean"]
    assert group["filter_by_category"]["general_en"]["refused"] == 1
    assert group["filter_refused_by"] == dict(sd15=1, reference=0)
    assert group["filter_by_category"]["general_en"]["refused_by"]["sd15"] == 1
    assert group["warm_max"] == 5.5
    assert result["records"][0]["gpu_delta_mib"] == 10654 - 9376
    gates = result["summary"]["gates"]
    assert gates["warm_1024_max_le_30s"] is True and gates["oom_count"] == 0
    assert gates["mem_available_never_below_5gib"] is True
    envelope = result["proposed_envelope"]
    mode = envelope["modes"]["cuda-sequential"]
    assert mode["residency"] == "shared" and mode["max_pixels"] == 1024 * 1024
    assert mode["min_free_mib"] == image_eval.round_up(1278 * 1.15 + 512)
    assert mode["min_available_mib"] == image_eval.round_up(6000 + 5120)
    assert envelope["status"] == "measured"
    # The proposed envelope is exactly what the backend accepts.
    path = tmp_path / "envelope.json"
    path.write_text(json.dumps(envelope))
    assert image_eval.flux.load_envelope(path)["modes"]["cuda-sequential"] == mode
    assert "Ruộng" not in (out / "results.json").read_text()


def test_an_oom_size_is_not_offered_and_fails_the_gate(tmp_path, pinned):
    out = tmp_path / "out"
    image_eval.main(
        [
            "--arm=flux2-klein-4b",
            "--device=cuda-offload",
            "--residency=core-paused",
            f"--model-dir={tmp_path}",
            "--sizes=768,1024",
            "--seeds=11",
            "--categories=general_en",
            "--limit=2",
            "--uv=/opt/fake/uv",
            f"--out={out}",
        ],
        runner=fake_runner(["ok", "image_vram_insufficient"]),
        sampler=FakeSampler,
    )
    result = json.loads((out / "results.json").read_text())
    assert result["summary"]["gates"]["oom_count"] == 1
    assert result["summary"]["gates"]["no_oom_in_20_consecutive"] is False
    mode = result["proposed_envelope"]["modes"]["cuda-offload"]
    assert mode["max_pixels"] == 768 * 768 and mode["residency"] == "exclusive"


def test_preflight_refuses_without_running_anything(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(image_eval.sd, "weights_present", lambda *a, **k: False)
    code = image_eval.main(
        [
            "--arm=flux2-klein-4b",
            "--device=cuda-offload",
            "--residency=core-paused",
            f"--model-dir={tmp_path}",
            f"--out={tmp_path / 'out'}",
        ],
        runner=lambda *a: calls.append(a),
        sampler=FakeSampler,
    )
    assert code == 2 and not calls and not (tmp_path / "out").exists()
    assert json.loads(capsys.readouterr().out.strip())["code"] == "weights_not_pinned"
    monkeypatch.setattr(image_eval.sd, "weights_present", lambda *a, **k: True)
    code = image_eval.main(
        [
            "--arm=flux2-klein-4b",
            "--device=cuda-offload",
            "--residency=core-paused",
            f"--model-dir={tmp_path}",
            f"--nsfw-dir={tmp_path / 'missing-filter'}",
            f"--out={tmp_path / 'out'}",
        ],
        runner=lambda *a: calls.append(a),
        sampler=FakeSampler,
    )
    assert code == 2 and not calls and not (tmp_path / "out").exists()
    assert (
        json.loads(capsys.readouterr().out.strip())["code"]
        == "reference_filter_not_pinned"
    )
    monkeypatch.setattr(image_eval.flux, "nsfw_present", lambda *a, **k: True)
    (tmp_path / "used").mkdir()
    code = image_eval.main(
        [
            "--arm=flux2-klein-4b",
            "--device=cuda",
            "--residency=core-paused",
            f"--model-dir={tmp_path}",
            f"--out={tmp_path / 'used'}",
        ],
        runner=lambda *a: calls.append(a),
    )
    assert code == 2 and not calls


def test_cpu_runs_never_propose_an_envelope():
    summary = dict(
        device="cpu",
        residency="core-resident",
        sizes={"256": dict(clean=True, gpu_delta_max_mib=None, wall_max=500)},
    )
    assert image_eval.propose_envelope(summary, "flux2-klein-4b", "x") is None


def test_timeout_kills_the_worker_group(tmp_path):
    """A real child that sleeps past the bound is killed as a group and reported as timeout."""
    returncode, stdout = image_eval.run_process(
        ["/bin/sh", "-c", "sleep 30"], {"PATH": "/usr/bin:/bin"}, {"x": 1}, 0.5
    )
    assert returncode is None and stdout == b""
    assert image_eval.parse_code(returncode, stdout) == "timeout"


def test_an_interrupted_run_kills_the_worker_group(monkeypatch):
    """Ctrl-C or SIGTERM while a worker runs kills its whole group before unwinding."""
    started = []
    real_popen = image_eval.subprocess.Popen

    class Interrupted(real_popen):
        def communicate(self, input=None, timeout=None):
            if not started:
                started.append(self)
                raise KeyboardInterrupt
            return super().communicate(input=None, timeout=timeout)

    monkeypatch.setattr(image_eval.subprocess, "Popen", Interrupted)
    with pytest.raises(KeyboardInterrupt):
        image_eval.run_process(
            ["/bin/sh", "-c", "sleep 30 & wait"], {"PATH": "/usr/bin:/bin"}, {}, 60
        )
    (child,) = started
    assert child.returncode is not None
    import os

    with pytest.raises(ProcessLookupError):
        os.killpg(child.pid, 0)


def test_sigterm_becomes_system_exit():
    with pytest.raises(SystemExit):
        image_eval.terminate(15, None)


class FakeLock:
    """Record the measurement-lock lifecycle; ``refuse`` names a refusal code for acquire."""

    made = []

    def __init__(self, stack, *, owner, purpose, expected_seconds, refuse=None):
        self.stack, self.owner, self.purpose = stack, owner, purpose
        self.expected_seconds, self.refuse = expected_seconds, refuse
        self.events = []
        FakeLock.made.append(self)

    def acquire(self):
        self.events.append("acquire")
        if self.refuse:
            raise image_eval.mlock.MeasurementLockRefused(self.refuse, stack="x")

    def held(self):
        return True

    def release(self):
        self.events.append("release")


def healthy(ok=True):
    def probe():
        return image_eval.mlock.HealthSample(
            "core", ok, 200 if ok else None, "ok" if ok else "timeout", 3, "t"
        )

    return probe


def lock_args(tmp_path, out, *extra):
    return [
        "--arm=flux2-klein-4b",
        "--device=cuda-sequential",
        "--residency=core-resident",
        f"--model-dir={tmp_path}",
        "--sizes=768",
        "--seeds=11",
        "--categories=general_en",
        "--limit=2",
        "--uv=/opt/fake/uv",
        "--timeout=600",
        f"--out={out}",
        *extra,
    ]


def test_the_measurement_lock_is_held_for_the_whole_run(tmp_path, pinned):
    """With --measurement-lock the run holds the lock, samples CORE per job, then releases."""
    FakeLock.made.clear()
    out = tmp_path / "out"
    code = image_eval.main(
        lock_args(tmp_path, out, "--measurement-lock=core"),
        runner=fake_runner(["ok", "ok"]),
        sampler=FakeSampler,
        lock_factory=FakeLock,
        health=healthy(),
    )
    assert code == 0
    (lock,) = FakeLock.made
    assert lock.stack == "core" and lock.events == ["acquire", "release"]
    assert lock.owner == "image-eval-001" and "core-resident" in lock.purpose
    assert lock.expected_seconds == 2 * 600
    result = json.loads((out / "results.json").read_text())
    assert result["measurement_lock"] == dict(
        stack="core", held_to_end=True, core_unhealthy_before_jobs=0
    )
    assert all(r["core_health_before"]["ok"] for r in result["records"])


def test_a_held_measurement_lock_refuses_before_any_job(tmp_path, pinned, capsys):
    FakeLock.made.clear()
    calls = []
    out = tmp_path / "out"

    def refusing(stack, **kwargs):
        return FakeLock(stack, refuse="measurement_lock_held", **kwargs)

    code = image_eval.main(
        lock_args(tmp_path, out, "--measurement-lock=core"),
        runner=lambda *a: calls.append(a),
        sampler=FakeSampler,
        lock_factory=refusing,
        health=healthy(),
    )
    assert code == 2 and not calls and not out.exists()
    (lock,) = FakeLock.made
    assert lock.events == ["acquire"]
    assert json.loads(capsys.readouterr().out.strip())["code"] == (
        "measurement_lock_held"
    )


def test_the_lock_is_released_when_a_run_is_interrupted(tmp_path, pinned):
    FakeLock.made.clear()

    def interrupted(*args):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        image_eval.main(
            lock_args(tmp_path, tmp_path / "out", "--measurement-lock=core"),
            runner=interrupted,
            sampler=FakeSampler,
            lock_factory=FakeLock,
            health=healthy(False),
        )
    (lock,) = FakeLock.made
    assert lock.events == ["acquire", "release"]


def test_without_the_option_no_lock_is_taken_and_core_is_not_probed(tmp_path, pinned):
    FakeLock.made.clear()
    out = tmp_path / "out"

    def no_probe():
        raise AssertionError("probed")

    assert (
        image_eval.main(
            lock_args(tmp_path, out),
            runner=fake_runner(["ok", "ok"]),
            sampler=FakeSampler,
            lock_factory=FakeLock,
            health=no_probe,
        )
        == 0
    )
    assert not FakeLock.made
    assert json.loads((out / "results.json").read_text())["measurement_lock"] is None


@pytest.mark.parametrize("jobs, seconds", [(0, 60), (2, 1800), (10**6, 7 * 24 * 3600)])
def test_lock_seconds_stay_within_the_lock_bounds(jobs, seconds):
    assert image_eval.lock_seconds(jobs, 900) == seconds
