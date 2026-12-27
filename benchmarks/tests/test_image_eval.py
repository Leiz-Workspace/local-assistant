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
        if code == "timeout":
            return None, b""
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
            "--measurement-lock=core",
            f"--out={out}",
        ],
        lock_factory=FakeLock,
        health=healthy(),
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
            "--measurement-lock=core",
            f"--out={out}",
        ],
        runner=fake_runner(["ok", "image_vram_insufficient"]),
        sampler=FakeSampler,
        lock_factory=FakeLock,
        health=healthy(False),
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
        stack="core",
        held_to_end=True,
        core_unhealthy_before_jobs=0,
        core_unhealthy_after_jobs=0,
        core_probe=None,
    )
    assert all(r["core_health_before"]["ok"] for r in result["records"])
    assert all(r["core_health_after"]["ok"] for r in result["records"])
    assert result["summary"]["gates"]["core_matches_residency"] is True
    assert result["proposed_envelope"]["modes"]["cuda-sequential"]["residency"] == (
        "shared"
    )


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
    result = json.loads((out / "results.json").read_text())
    assert result["measurement_lock"] is None
    # Without CORE samples the residency is unproven, so no envelope is proposed.
    assert result["summary"]["gates"]["core_matches_residency"] is None
    assert result["proposed_envelope"] is None


@pytest.mark.parametrize("jobs, seconds", [(0, 60), (2, 1800), (10**6, 7 * 24 * 3600)])
def test_lock_seconds_stay_within_the_lock_bounds(jobs, seconds):
    assert image_eval.lock_seconds(jobs, 900) == seconds


def sequence_probe(*oks):
    """A CORE health probe returning the given verdicts in order (then the last one)."""
    values = list(oks)

    def probe():
        ok = values.pop(0) if len(values) > 1 else values[0]
        return image_eval.mlock.HealthSample(
            "core",
            ok,
            200 if ok else None,
            "ok" if ok else "connection_refused",
            3,
            "t",
        )

    return probe


def test_core_failing_after_the_last_job_blocks_a_shared_envelope(tmp_path, pinned):
    """CORE healthy before both jobs but down after the last: the coexistence run fails."""
    out = tmp_path / "out"
    # before job 1, after job 1, before job 2, after job 2
    code = image_eval.main(
        lock_args(tmp_path, out, "--measurement-lock=core"),
        runner=fake_runner(["ok", "ok"]),
        sampler=FakeSampler,
        lock_factory=FakeLock,
        health=sequence_probe(True, True, True, False),
    )
    assert code == 0
    result = json.loads((out / "results.json").read_text())
    assert result["measurement_lock"]["core_unhealthy_before_jobs"] == 0
    assert result["measurement_lock"]["core_unhealthy_after_jobs"] == 1
    assert result["summary"]["gates"]["core_matches_residency"] is False
    assert result["summary"]["sizes"]["768"]["clean"]
    assert result["proposed_envelope"] is None


def test_a_paused_run_with_core_actually_up_is_not_labelled_exclusive(tmp_path, pinned):
    out = tmp_path / "out"
    args = lock_args(tmp_path, out, "--measurement-lock=core")
    args[args.index("--residency=core-resident")] = "--residency=core-paused"
    image_eval.main(
        args,
        runner=fake_runner(["ok", "ok"]),
        sampler=FakeSampler,
        lock_factory=FakeLock,
        health=sequence_probe(False, False, True, False),
    )
    result = json.loads((out / "results.json").read_text())
    assert result["summary"]["gates"]["core_matches_residency"] is False
    assert result["proposed_envelope"] is None


def test_a_lock_lost_mid_run_proposes_no_envelope(tmp_path, pinned):
    class LostLock(FakeLock):
        def held(self):
            return False

    out = tmp_path / "out"
    image_eval.main(
        lock_args(tmp_path, out, "--measurement-lock=core"),
        runner=fake_runner(["ok", "ok"]),
        sampler=FakeSampler,
        lock_factory=LostLock,
        health=healthy(),
    )
    result = json.loads((out / "results.json").read_text())
    assert result["measurement_lock"]["held_to_end"] is False
    assert result["summary"]["gates"]["core_matches_residency"] is True
    assert result["proposed_envelope"] is None


def test_the_core_latency_probe_runs_after_every_job(tmp_path, pinned):
    out = tmp_path / "out"
    latencies = [180, 2400]

    def completion():
        return dict(ok=True, status=200, reason="ok", latency_ms=latencies.pop(0))

    image_eval.main(
        lock_args(tmp_path, out, "--measurement-lock=core", "--core-latency-probe"),
        runner=fake_runner(["ok", "ok"]),
        sampler=FakeSampler,
        lock_factory=FakeLock,
        health=healthy(),
        completion=completion,
    )
    result = json.loads((out / "results.json").read_text())
    assert [r["core_probe_after"]["latency_ms"] for r in result["records"]] == [
        180,
        2400,
    ]
    assert result["measurement_lock"]["core_probe"] == dict(
        failed=0, latency_ms_p50=1290, latency_ms_max=2400
    )
    assert result["proposed_envelope"] is not None


def test_a_failed_core_completion_fails_the_residency_gate(tmp_path, pinned):
    out = tmp_path / "out"
    answers = [True, False]

    def completion():
        ok = answers.pop(0)
        return dict(
            ok=ok,
            status=200 if ok else 503,
            reason="ok" if ok else "http_503",
            latency_ms=5,
        )

    image_eval.main(
        lock_args(tmp_path, out, "--measurement-lock=core", "--core-latency-probe"),
        runner=fake_runner(["ok", "ok"]),
        sampler=FakeSampler,
        lock_factory=FakeLock,
        health=healthy(),
        completion=completion,
    )
    result = json.loads((out / "results.json").read_text())
    assert result["measurement_lock"]["core_probe"]["failed"] == 1
    assert result["summary"]["gates"]["core_matches_residency"] is False
    assert result["proposed_envelope"] is None


@pytest.mark.parametrize(
    "extra",
    [
        ["--core-latency-probe"],
        ["--core-latency-probe", "--measurement-lock=core", "--residency=core-paused"],
    ],
)
def test_the_latency_probe_needs_the_lock_and_a_resident_core(tmp_path, pinned, extra):
    calls = []
    with pytest.raises(SystemExit):
        image_eval.main(
            lock_args(tmp_path, tmp_path / "out", *extra),
            runner=lambda *a: calls.append(a),
            sampler=FakeSampler,
            lock_factory=FakeLock,
            health=healthy(),
        )
    assert not calls and not (tmp_path / "out").exists()


def test_the_completion_probe_refuses_a_non_loopback_url():
    with pytest.raises(ValueError):
        image_eval.probe_core_completion("http://10.0.0.5:8080/completion")


def test_the_completion_probe_reports_a_refused_connection():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    sample = image_eval.probe_core_completion(
        f"http://127.0.0.1:{port}/completion", timeout=2
    )
    assert sample["ok"] is False and sample["reason"] == "connection_refused"


def record(size, code, *, wall=10.0, delta=1000, stats=None, mem=20000):
    """A finished job record as run_job writes it."""
    return dict(
        id=f"x-{size}-{code}",
        prompt_id="x",
        category="general_en",
        variant="raw",
        size=size,
        seed=1,
        code=code,
        wall_seconds=wall,
        base_gpu_used_mib=9000,
        peak_gpu_used_mib=None if delta is None else 9000 + delta,
        gpu_delta_mib=delta,
        base_mem_available_mib=24000,
        min_mem_available_mib=mem,
        worker_stats=dict(stats or {}),
        core_health_before=dict(ok=True),
        core_health_after=dict(ok=True),
    )


def envelope_of(records, device="cuda-sequential"):
    summary = image_eval.summarize(records, device=device, residency="core-resident")
    return summary, image_eval.propose_envelope(summary, "flux2-klein-4b", "e")


def test_a_failed_smaller_size_blocks_the_envelope_even_if_1024_is_clean():
    """768 timed out, 1024 completed: nothing is offered, and no 50 s bound is proposed."""
    summary, envelope = envelope_of(
        [record(1024, "ok"), record(768, "timeout", wall=900)]
    )
    assert summary["sizes"]["1024"]["clean"] and not summary["sizes"]["768"]["clean"]
    assert envelope is None
    _, envelope = envelope_of(
        [record(1024, "ok"), record(768, "image_worker_failed", wall=3)]
    )
    assert envelope is None


def test_the_envelope_stops_at_the_first_unclean_size():
    _, envelope = envelope_of(
        [
            record(512, "ok", wall=5),
            record(768, "ok", wall=20),
            record(1024, "timeout", wall=900),
        ]
    )
    mode = envelope["modes"]["cuda-sequential"]
    assert mode["max_pixels"] == 768 * 768
    assert mode["timeout_seconds"] == 2 * 20 + 30


def test_the_envelope_uses_the_worker_peak_when_sampling_missed_it():
    """A short stage-end peak between nvidia-smi samples still sets the VRAM floor."""
    rows = [
        record(768, "ok", delta=1278, stats=dict(peak_cuda_reserved_mib=1014)),
        record(1024, "ok", delta=1300, stats=dict(peak_cuda_reserved_mib=2900)),
    ]
    summary, envelope = envelope_of(rows)
    assert summary["cuda_context_mib"] == 264
    assert summary["sizes"]["1024"]["gpu_need_max_mib"] == 2900 + 264
    assert summary["sizes"]["1024"]["gpu_delta_max_mib"] == 1300
    mode = envelope["modes"]["cuda-sequential"]
    assert mode["min_free_mib"] == image_eval.round_up((2900 + 264) * 1.15 + 512)


def test_without_any_context_measurement_the_fallback_is_added():
    rows = [record(768, "ok", delta=None, stats=dict(peak_cuda_reserved_mib=1000))]
    summary = image_eval.summarize(rows, device="cuda-offload", residency="core-paused")
    assert summary["cuda_context_mib"] == image_eval.CUDA_CONTEXT_FALLBACK_MIB
    assert summary["sizes"]["768"]["gpu_need_max_mib"] == 1000 + 512


def test_the_sd15_arm_does_not_report_per_filter_zeros():
    rows = [record(512, "image_safety_refused"), record(512, "ok")]
    group = image_eval.summarize(rows, device="cuda", residency="core-resident")[
        "sizes"
    ]["512"]
    assert group["filter_refusal_rate"] == 0.5
    assert group["filter_refused_by"] == dict(sd15=None, reference=None)
    assert group["filter_by_category"]["general_en"]["refused_by"] == dict(
        sd15=None, reference=None
    )


def test_gates_fail_rather_than_vanish_when_their_measurement_failed():
    rows = [
        record(768, "ok", mem=0),
        record(1024, "image_vram_insufficient"),
    ]
    gates = image_eval.summarize(
        rows, device="cuda-offload", residency="core-resident"
    )["gates"]
    assert gates["mem_available_never_below_5gib"] is False
    assert gates["warm_1024_max_le_30s"] is False
    # 1024 px not in the run at all: the gate does not apply.
    gates = image_eval.summarize(
        [record(512, "ok")], device="cuda", residency="core-resident"
    )["gates"]
    assert gates["warm_1024_max_le_30s"] is None


def test_the_cold_1024_wall_is_reported_beside_the_warm_gate():
    rows = [
        record(
            1024,
            "ok",
            wall=95.0,
            stats=dict(encode_seconds=4.0, generate_seconds=12.0),
        )
    ]
    summary = image_eval.summarize(rows, device="cuda-offload", residency="core-paused")
    assert summary["gates"]["warm_1024_max_le_30s"] is True
    assert summary["cold_1024_wall_max_seconds"] == 95.0


def test_records_without_after_samples_never_prove_residency():
    rows = [record(768, "ok")]
    del rows[0]["core_health_after"]
    summary, envelope = envelope_of(rows)
    assert summary["gates"]["core_matches_residency"] is None and envelope is None


class GroupChild:
    pid = 424242

    def communicate(self, timeout=None):
        return b"", b""


def test_kill_group_waits_until_the_group_is_gone(monkeypatch):
    polls = []

    def killpg(pid, signal_number):
        if signal_number == 0:
            polls.append(pid)
            if len(polls) >= 3:
                raise ProcessLookupError

    monkeypatch.setattr(image_eval.os, "killpg", killpg)
    assert image_eval.kill_group(GroupChild(), sleep=lambda s: None) is True
    assert polls == [424242] * 3


def test_kill_group_gives_up_after_its_bound(monkeypatch, capsys):
    monkeypatch.setattr(image_eval.os, "killpg", lambda pid, sig: None)
    assert image_eval.kill_group(GroupChild(), seconds=0.05) is False
    assert "worker_group_still_alive" in capsys.readouterr().out


def test_a_timed_out_worker_group_is_gone_before_the_next_job(tmp_path):
    """Real child: uv-like parent with a sleeping grandchild; after timeout the group is empty."""
    import os

    seen = []
    real_popen = image_eval.subprocess.Popen

    class Recording(real_popen):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            seen.append(self.pid)

    image_eval.subprocess.Popen = Recording
    try:
        returncode, _ = image_eval.run_process(
            ["/bin/sh", "-c", "sleep 30 & wait"], {"PATH": "/usr/bin:/bin"}, {}, 0.5
        )
    finally:
        image_eval.subprocess.Popen = real_popen
    assert returncode is None
    with pytest.raises(ProcessLookupError):
        os.killpg(seen[0], 0)


# --- FLUX 3 Image Klein arm (ADR-226 §13) -----------------------------------------------------


def test_the_flux3_arm_sends_the_flux3_worker_body_and_devices():
    items, _ = image_eval.load_corpus()
    jobs = image_eval.expand_jobs(items[:2], "flux3-klein", [768, 1024], [11])
    body = jobs[0]["body"]
    # The FLUX 3 worker refuses any other field set (no guidance, reference count 0).
    assert set(body) == {"prompt", "width", "height", "steps", "seed", "references"}
    assert (body["steps"], body["references"]) == (16, 0)
    spec = image_eval.ARMS["flux3-klein"]
    assert spec["devices"] == ("cuda", "cuda-encoder-cpu", "cuda-blocks")
    assert spec["worker"].name == "image_generation_worker_flux3.py"
    assert spec["model_id"] == "flux3-klein" and len(spec["revision"]) == 40


def test_the_flux3_body_is_what_the_flux3_worker_accepts():
    import importlib.util
    import io

    spec = importlib.util.spec_from_file_location(
        "flux3_worker_for_eval", image_eval.flux3.WORKER
    )
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    items, _ = image_eval.load_corpus()
    for job in image_eval.expand_jobs(items[:3], "flux3-klein", [1024], [11]):
        stream = io.StringIO(json.dumps(job["body"], ensure_ascii=False))
        assert worker.read_request(stream)["references"] == 0


def test_a_flux3_run_records_its_arm_and_proposes_a_flux3_envelope(tmp_path, pinned):
    out = tmp_path / "out"
    seen = []
    runner = fake_runner(["ok", "ok"])

    def recording(argv, env, body, timeout):
        seen.append((argv, body))
        return runner(argv, env, body, timeout)

    assert (
        image_eval.main(
            [
                "--arm=flux3-klein",
                "--device=cuda",
                "--residency=core-paused",
                f"--model-dir={tmp_path}",
                "--sizes=1024",
                "--seeds=11",
                "--categories=general_en",
                "--limit=2",
                "--uv=/opt/fake/uv",
                "--measurement-lock=core",
                "--evidence-path=docs/evidence/image-eval-flux3.json",
                f"--out={out}",
            ],
            runner=recording,
            sampler=FakeSampler,
            lock_factory=FakeLock,
            health=healthy(False),
        )
        == 0
    )
    argv, body = seen[0]
    assert argv[argv.index("--script") + 1].endswith("image_generation_worker_flux3.py")
    assert "--bench-stats" in argv and "guidance" not in body
    result = json.loads((out / "results.json").read_text())
    assert result["arm"] == "flux3-klein" and result["model_id"] == "flux3-klein"
    envelope = result["proposed_envelope"]
    assert envelope["model_id"] == "flux3-klein"
    assert envelope["modes"]["cuda"]["residency"] == "exclusive"
    path = tmp_path / "envelope.json"
    path.write_text(json.dumps(envelope))
    flux3 = image_eval.flux3
    assert (
        image_eval.flux.load_envelope(
            path, flux3.MODEL_ID, flux3.MODEL_REVISION, flux3.DEVICES
        )["modes"]["cuda"]
        == envelope["modes"]["cuda"]
    )


def test_a_flux2_device_never_gets_a_flux3_envelope():
    summary = image_eval.summarize(
        [record(1024, "ok")], device="cuda-sequential", residency="core-paused"
    )
    summary["gates"]["core_matches_residency"] = True
    assert image_eval.propose_envelope(summary, "flux3-klein", "e") is None
    assert image_eval.propose_envelope(summary, "flux2-klein-4b", "e") is not None


def test_flux3_preflight_checks_the_flux3_manifest(tmp_path, monkeypatch):
    calls = []

    def present(path, manifest, **options):
        calls.append((manifest, options.get("model_id")))
        return False

    monkeypatch.setattr(image_eval.sd, "weights_present", present)
    args = type(
        "Args", (), dict(model_dir=tmp_path, device="cuda", out=tmp_path / "o")
    )()
    assert image_eval.preflight("flux3-klein", args) == "weights_not_pinned"
    assert calls == [(image_eval.flux3.MANIFEST, "flux3-klein")]
