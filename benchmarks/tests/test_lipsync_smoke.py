"""LIP-001 smoke tool with fakes; no model, audio.cpp, GPU, CORE, FFmpeg or real lock is used.

The backend is the app's real LatentSyncLipsyncBackend over the stand-in layout of
tests/test_lipsync_backend.py (sparse GGUF, stand-in build with a schema-2 receipt, fake FFmpeg
sandbox); the sandbox launcher is scripted.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
from test_lipsync_backend import MP4, REF_H, REF_W, backend_for, make_layout, wav_of

from benchmarks import lipsync_smoke as tool
from benchmarks import measurement_lock as mlock
from src.infrastructure import lipsync
from src.infrastructure.media_mux import MediaMuxError

FRAME_BYTES = REF_W * REF_H * 3


class Health:
    """CORE health samples: down unless the call number is listed in up_at."""

    def __init__(self, up_at=()):
        self.calls, self.up_at = 0, set(up_at)

    def __call__(self):
        self.calls += 1
        ok = self.calls in self.up_at
        return mlock.HealthSample(
            "core", ok, 200 if ok else None, "ok" if ok else "refused", 1, "t"
        )


class Lock:
    """Record acquire/release; refuse with a code when told."""

    instances = []

    def __init__(self, stack, *, owner, purpose, expected_seconds, refuse=None):
        self.stack, self.owner, self.purpose = stack, owner, purpose
        self.expected_seconds, self.refuse = expected_seconds, refuse
        self.acquired = self.released = False
        Lock.instances.append(self)

    def acquire(self):
        if self.refuse:
            raise mlock.MeasurementLockRefused(self.refuse)
        self.acquired = True

    def release(self):
        self.released = True


class Samples:
    """A sampler context with fixed extremes."""

    def __init__(self, gpu):
        self.gpu = gpu

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def record(self):
        return dict(
            peak_gpu_used_mib=9300, min_mem_available_mib=9000, swap_growth_mib=0
        )


class Runner:
    """Stand in for media_mux.run_cancellable: write the CLI's outputs into the bound /out."""

    def __init__(self, frames=None, returncode=0, raises=None, extra_bytes=0):
        self.frames, self.returncode, self.raises = frames, returncode, raises
        self.extra_bytes, self.calls = extra_bytes, []

    def __call__(self, command, *, timeout, cancel, **options):
        self.calls.append((command, timeout, options))
        options["stdout"].write(b"session.wall_ms=1\n")
        out = Path(command[command.index("/out") - 1])
        assert command[command.index("/out") - 2] == "--bind"
        self.job_dir = out.parent
        if self.raises is not None:
            raise self.raises
        frames = self.frames if self.frames is not None else 52
        (out / lipsync.FRAMES_NAME).write_bytes(
            b"\x01" * (FRAME_BYTES * frames + self.extra_bytes)
        )
        (out / lipsync.METADATA_NAME).write_text(
            json.dumps(
                dict(
                    format="rgb24",
                    width=REF_W,
                    height=REF_H,
                    frames=frames,
                    fps=25,
                    file=lipsync.FRAMES_NAME,
                )
            )
        )
        return self.returncode


@pytest.fixture
def layout(tmp_path):
    return make_layout(tmp_path)


@pytest.fixture
def files(tmp_path):
    face, voice = tmp_path / "face.mp4", tmp_path / "voice.wav"
    face.write_bytes(MP4)
    voice.write_bytes(wav_of(2.0))
    return face, voice


def run(layout, files, tmp_path, *extra, health=None, runner=None, lock=Lock, **over):
    face, voice = files
    out = tmp_path / "smoke-out"
    argv = ["--face", str(face), "--voice", str(voice), "--out", str(out), *extra]
    runner = runner or Runner()
    options = dict(
        environ={"HOME": str(tmp_path)},
        lock_factory=lock,
        health=health or Health(),
        sampler=Samples,
        runner=runner,
        devices=lambda index: ("/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm"),
        backend_factory=lambda args, environ: backend_for(layout),
    )
    options.update(over)
    code = tool.main(argv, **options)
    return code, out, runner


def jobs_left(layout):
    root = layout["jobs"]
    return [] if not root.exists() else [p.name for p in root.iterdir()]


def test_dry_run_prints_the_plan_and_touches_nothing(layout, capsys, tmp_path):
    Lock.instances.clear()
    code = tool.main(
        ["--dry-run"],
        environ={},
        lock_factory=Lock,
        backend_factory=lambda args, environ: backend_for(layout),
    )
    assert code == 0 and Lock.instances == []
    plan = json.loads(capsys.readouterr().out)
    assert plan["registered"] is True and plan["gate"] is False
    assert plan["round"] == "r0" and plan["seed"] == tool.SEED
    assert plan["command"][-2:] == ["--log", "--metrics"]
    assert "--dev-bind" in plan["command"] and "/sys" in plan["command"]
    assert not layout["jobs"].exists()


def test_a_smoke_run_records_the_cli_and_cleans_up(layout, files, tmp_path, capsys):
    Lock.instances.clear()
    code, out, runner = run(layout, files, tmp_path)
    assert code == 0
    result = json.loads((out / "smoke.json").read_text())
    assert result["code"] == "ok" and result["registered"] is True
    assert result["round"] == "r0" and result["gate"] is False
    assert result["frames"] == 52 and result["frames_bytes"] == 52 * FRAME_BYTES
    assert (result["width"], result["height"]) == (REF_W, REF_H)
    assert result["window"] == list(lipsync.frame_window(2.0, 25, 16))
    assert result["peak_gpu_used_mib"] == 9300 and result["job_dir_removed"]
    assert result["core_down_before"] and result["core_down_after"]
    assert result["face_sha256"] == tool.sha256(MP4)
    assert (out / "cli.log").read_bytes() == b"session.wall_ms=1\n"
    assert sorted(p.name for p in out.iterdir()) == ["cli.log", "smoke.json"]
    assert jobs_left(layout) == []
    lock = Lock.instances[-1]
    assert lock.acquired and lock.released and lock.stack == "core"
    command, timeout, options = runner.calls[0]
    assert command[-2:] == ["--log", "--metrics"] and timeout == 1500
    assert options["env"] == {} and options["stderr"] is subprocess.STDOUT
    assert command[command.index("--audio") + 1] == "/in/voice.wav"
    assert [command[i + 1] for i, x in enumerate(command) if x == "--dev-bind"] == [
        "/dev/nvidia0",
        "/dev/nvidiactl",
        "/dev/nvidia-uvm",
    ]
    assert stat_mode(out) == 0o700 and stat_mode(out / "smoke.json") == 0o600
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ok"] is True


def stat_mode(path):
    return os.stat(path).st_mode & 0o777


def test_there_is_no_way_to_keep_the_unlabelled_frames(layout, files, tmp_path, capsys):
    # The raw frames carry no AI label and no review; the owner's rule forbids keeping them.
    Lock.instances.clear()
    with pytest.raises(SystemExit) as exited:
        run(layout, files, tmp_path, "--keep-frames")
    assert exited.value.code == 2 and Lock.instances == []
    assert not (tmp_path / "smoke-out").exists() and jobs_left(layout) == []
    assert "keep" not in capsys.readouterr().out
    source = Path(tool.__file__).read_text(encoding="utf-8")
    assert "shutil.move" not in source and "keep_frames" not in source


@pytest.mark.parametrize(
    "runner, expected, exit_code",
    [
        (Runner(returncode=1), "worker_failed", 3),
        (Runner(raises=subprocess.TimeoutExpired("bwrap", 1500)), "timeout", 3),
        (Runner(raises=MediaMuxError("media_mux_cancelled")), "cancelled", 130),
        (Runner(raises=OSError("bwrap missing")), "worker_failed", 3),
        (Runner(frames=500), "output_invalid", 3),
        (Runner(extra_bytes=3), "output_invalid", 3),
    ],
    ids=["exit1", "timeout", "sigterm", "launch", "frames", "bytes"],
)
def test_worker_failures_are_codes_and_always_clean_up(
    layout, files, tmp_path, runner, expected, exit_code
):
    Lock.instances.clear()
    code, out, runner = run(layout, files, tmp_path, runner=runner)
    assert code == exit_code
    result = json.loads((out / "smoke.json").read_text())
    assert result["code"] == expected and result["job_dir_removed"] is True
    assert result["core_down_after"] is True
    assert not (out / lipsync.FRAMES_NAME).exists()
    assert jobs_left(layout) == [] and Lock.instances[-1].released


def test_an_interrupt_retires_the_run_releases_the_lock_and_exits_130(
    layout, files, tmp_path
):
    Lock.instances.clear()
    code, out, _ = run(
        layout, files, tmp_path, runner=Runner(raises=KeyboardInterrupt())
    )
    assert code == 130
    result = json.loads((out / "smoke.json").read_text())
    assert result["code"] == "interrupted"
    # The fields smoke() computed before and in its finally survive the interrupt.
    assert result["job_dir_removed"] is True and result["core_down_after"] is True
    assert result["core_down_before"] is True and result["width"] == REF_W
    assert jobs_left(layout) == [] and Lock.instances[-1].released


def test_core_up_refuses_before_any_work(layout, files, tmp_path):
    Lock.instances.clear()
    runner = Runner()
    code, out, _ = run(layout, files, tmp_path, health=Health(up_at={1}), runner=runner)
    assert code == 2 and runner.calls == []
    result = json.loads((out / "smoke.json").read_text())
    assert result["code"] == "core_not_paused" and result["core_down_before"] is False
    assert result["job_dir_removed"] is True
    assert Lock.instances[-1].released and jobs_left(layout) == []


def test_missing_device_nodes_refuse_before_the_job_dir(layout, files, tmp_path):
    runner = Runner()
    code, out, _ = run(layout, files, tmp_path, runner=runner, devices=lambda i: None)
    assert code == 2 and runner.calls == []
    assert (
        json.loads((out / "smoke.json").read_text())["code"] == "device_nodes_missing"
    )
    assert jobs_left(layout) == []


def test_a_refused_lock_stops_before_any_work(layout, files, tmp_path, capsys):
    def refusing(*args, **kwargs):
        return Lock(*args, refuse="measurement_lock_held", **kwargs)

    runner = Runner()
    code, out, _ = run(layout, files, tmp_path, runner=runner, lock=refusing)
    assert code == 2 and runner.calls == []
    assert json.loads(capsys.readouterr().out)["code"] == "measurement_lock_held"
    assert not (out / "smoke.json").exists()


def test_files_inputs_and_out_dir_are_checked_first(layout, files, tmp_path, capsys):
    face, voice = files
    os.chmod(layout["build"] / "bin" / "audiocpp_cli", 0o775)
    code, _, runner = run(layout, files, tmp_path)
    assert code == 2 and runner.calls == []
    assert json.loads(capsys.readouterr().out)["code"] == "lipsync_files_missing"
    os.chmod(layout["build"] / "bin" / "audiocpp_cli", 0o755)
    link = tmp_path / "link.mp4"
    link.symlink_to(face)
    for bad in (link, voice):
        code, _, _ = run(layout, (bad, voice), tmp_path)
        assert code == 2
    assert [
        json.loads(line)["code"] for line in capsys.readouterr().out.split("\n")[:2]
    ] == [
        "input_unreadable",
        "input_invalid",
    ]
    (tmp_path / "smoke-out").mkdir()
    code, _, _ = run(layout, files, tmp_path)
    assert code == 2
    assert json.loads(capsys.readouterr().out)["code"] == "out_unavailable"


def test_a_voice_the_backend_refuses_is_a_finite_code(layout, files, tmp_path):
    face, _ = files
    short = tmp_path / "short.wav"
    short.write_bytes(wav_of(0.2))
    code, out, runner = run(layout, (face, short), tmp_path)
    assert code == 2 and runner.calls == []
    assert (
        json.loads((out / "smoke.json").read_text())["code"] == "lipsync_audio_invalid"
    )


def test_a_disk_refusal_is_exit_2_and_leaves_no_job_dir(layout, files, tmp_path):
    from src.application.ports.media_generation import GenerationError

    backend = backend_for(layout)

    def full(_bytes):
        raise GenerationError("lipsync_disk_insufficient")

    backend.make_job_dir = full
    runner = Runner()
    code, out, _ = run(
        layout,
        files,
        tmp_path,
        runner=runner,
        backend_factory=lambda args, environ: backend,
    )
    assert code == 2 and runner.calls == []
    result = json.loads((out / "smoke.json").read_text())
    assert result["code"] == "lipsync_disk_insufficient"
    assert result["job_dir_removed"] is True and jobs_left(layout) == []
