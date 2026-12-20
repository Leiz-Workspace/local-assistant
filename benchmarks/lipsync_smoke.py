"""LIP-001 r0 smoke (registered in ADR-227 §11.6a, not a gate): one sandboxed LatentSync run.

The first real run of the pinned audio.cpp build on this host. It uses the app's own pieces: the
voice is normalized and the face video becomes the silent 25 fps reference in the FFmpeg sandbox
(LatentSyncLipsyncBackend.normalize_voice / reference), the job directory is made by the backend
(disk floor, 0700, never /tmp), and the CLI runs in exactly the job sandbox the app uses
(lipsync.audiocpp_command) with two diagnostic flags appended: --log (framework progress and
timing) and --metrics (wall time and RTF). stdout and stderr go to <out>/cli.log. While the CLI
runs it samples GPU memory used and MemAvailable/swap (video_eval.Sampler). The CLI's frame
sidecar is checked like a job (lipsync.parse_metadata); the raw frames are always deleted with the
job directory and never leave it: they carry no AI label and no review, so the tool has no option
to keep them (the owner's rule allows lip sync of a real person only with a visible AI label; the
registered runner benchmarks/lipsync_eval.py does the full labelled, reviewed job). <out> holds
only cli.log and smoke.json, which records codes, sizes, timings and the SHA-256 of the inputs.

The tool never starts, stops or pauses a service. CORE must already be down with no ADR-228
pause record (for example `stacks/bin/aevra-stack down core`, then `up core` afterwards): it takes
the CORE measurement lock (benchmarks/gpu_measurement_lock.py, which refuses core_paused) for
the whole run and refuses core_not_paused while CORE answers. Faces and voices are the
operator's consented private files; they never enter the repository. --dry-run prints the plan
and the sandbox command shape and touches nothing else.

Exit codes (ADR-227 §11.6a): 0 ok; 2 refused before the CLI ran (files, inputs, out dir, lock,
CORE answering, device nodes, voice or face the backend refuses, disk floor); 3 the CLI ran and
failed (worker_failed, timeout, output_invalid); 130 interrupted (Ctrl-C, code interrupted, or
SIGTERM, code cancelled). Every exit after the lock is taken writes smoke.json with the fields
computed so far, including job_dir_removed and core_down_after once a job directory existed.

    uv run --no-sync python -m benchmarks.lipsync_smoke --face F.mp4 --voice V.wav --out DIR
"""

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmarks import measurement_lock as mlock  # noqa: E402
from benchmarks.gpu_measurement_lock import MeasurementLock  # noqa: E402
from benchmarks.video_eval import Sampler, core_down  # noqa: E402
from src.application.ports.media_generation import GenerationError  # noqa: E402
from src.infrastructure import lipsync  # noqa: E402

EVAL_ID = "MODEL-EVAL-LIP-001-smoke"
ROUND = "r0"
SEED = 20261218
MAX_FACE_BYTES = 48 * 1024 * 1024
MAX_VOICE_BYTES = 16 * 1024 * 1024
DIAGNOSTIC_FLAGS = ("--log", "--metrics")


class SmokeRefused(Exception):
    """Carry one finite refusal code; nothing about the inputs rides along."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def read_input(path, limit, magic):
    """Read one operator file without following a link; check its size and container magic."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            data = stream.read(limit + 1)
    except OSError:
        raise SmokeRefused("input_unreadable") from None
    if not data or len(data) > limit or not magic(data):
        raise SmokeRefused("input_invalid")
    return data


def is_mp4(data):
    return data[4:8] == b"ftyp"


def is_wav(data):
    return data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--face", type=Path)
    parser.add_argument("--voice", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--models-root", type=Path, default=lipsync.MODELS_ROOT)
    parser.add_argument("--runtime-dir", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.dry_run and None in (args.face, args.voice, args.out):
        parser.error("--face, --voice and --out are required unless --dry-run")
    if not 0 <= args.seed < 2**32 or not 0 <= args.gpu < 16:
        parser.error("--seed or --gpu out of range")
    return args


def make_backend(args, environ):
    """The app's lip-sync backend with the flag on for this process only."""
    return lipsync.LatentSyncLipsyncBackend(
        environ={**environ, lipsync.FLAG: "1"},
        models_root=args.models_root,
        runtime_dir=args.runtime_dir,
    )


def plan(config, args):
    """Return the printable plan of a dry run: pins, flags and the sandbox command shape."""
    command = lipsync.audiocpp_command(
        bin_dir="<build>/bin",
        model="<models>/" + config.model["file"],
        job_in="<job>/in",
        job_out="<job>/out",
        devices=("/dev/nvidia<gpu>", "/dev/nvidiactl", "/dev/nvidia-uvm"),
        gpu_index=args.gpu,
        threads=config.envelope["threads"],
        cpu_seconds=config.envelope["worker_seconds"] * config.envelope["threads"],
        max_file_bytes=0,
        options=config.request,
        seed=args.seed,
    )
    return dict(
        eval=EVAL_ID,
        round=ROUND,
        registered=True,
        gate=False,
        model_revision=config.revision,
        runtime_commit=config.runtime["commit"],
        request=config.request,
        seed=args.seed,
        worker_seconds=config.envelope["worker_seconds"],
        command=command + list(DIAGNOSTIC_FLAGS),
    )


def run_cli(command, timeout, log_path, cancel, runner):
    """Run the sandboxed CLI with stdout and stderr in the log; return (returncode, code)."""
    descriptor = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    with os.fdopen(descriptor, "wb") as log:
        try:
            returncode = runner(
                command,
                timeout=timeout,
                cancel=cancel,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                env={},
                close_fds=True,
                start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            return None, "timeout"
        except Exception as error:
            # The cancel signal (media_mux_cancelled) and launch failures both end the run.
            code = getattr(error, "code", None)
            return (
                None,
                "cancelled" if code == "media_mux_cancelled" else "worker_failed",
            )
    return returncode, "ok" if returncode == 0 else "worker_failed"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def smoke(
    args,
    backend,
    config,
    inputs,
    files,
    *,
    runner,
    sampler,
    health,
    cancel,
    devices,
    record=None,
):
    """Prepare, run and check one job into ``record`` (shared with the caller, so an exception
    still leaves every field computed so far); return it. The job directory is always removed.
    """
    face, voice = inputs
    model, bin_dir = files
    mux = backend.media_mux(config)
    record = {} if record is None else record
    record.update(core_down_before=core_down(health()), job_dir_removed=True)
    if not record["core_down_before"]:
        raise SmokeRefused("core_not_paused")
    try:
        voice_wav, seconds = asyncio.run(backend.normalize_voice(mux, voice, config))
        reference, receipt = asyncio.run(backend.reference(mux, face, seconds, config))
    except GenerationError as error:
        raise SmokeRefused(error.code) from None
    width, height = receipt["width"], receipt["height"]
    fps, chunk = config.request["fps"], config.request["frames_per_chunk"]
    window = lipsync.frame_window(seconds, fps, chunk)
    frame_bytes = width * height * 3
    nodes = devices(args.gpu)
    if not nodes:
        raise SmokeRefused("device_nodes_missing")
    try:
        workdir = backend.make_job_dir(frame_bytes * window[1])
    except GenerationError as error:
        raise SmokeRefused(error.code) from None
    record["job_dir_removed"] = False
    record.update(
        width=width,
        height=height,
        audio_seconds=round(seconds, 4),
        reference_frames=int(receipt["frames"]),
        window=list(window),
    )
    try:
        job_in, job_out = workdir / "in", workdir / "out"
        lipsync.write_private(job_in / "face.mp4", reference)
        lipsync.write_private(job_in / "voice.wav", voice_wav)
        envelope = config.envelope
        command = lipsync.audiocpp_command(
            bin_dir=bin_dir,
            model=model,
            job_in=job_in,
            job_out=job_out,
            devices=nodes,
            gpu_index=args.gpu,
            threads=envelope["threads"],
            cpu_seconds=envelope["worker_seconds"] * envelope["threads"],
            max_file_bytes=frame_bytes * window[1] + lipsync.MIB,
            options=config.request,
            seed=args.seed,
        ) + list(DIAGNOSTIC_FLAGS)
        started = time.monotonic()
        with sampler(args.gpu) as samples:
            returncode, code = run_cli(
                command,
                envelope["worker_seconds"],
                args.out / "cli.log",
                cancel,
                runner,
            )
        record.update(
            returncode=returncode,
            code=code,
            seconds=round(time.monotonic() - started, 3),
            **samples.record(),
        )
        if code == "ok":
            try:
                frames = backend.read_metadata(job_out, width, height, fps, window)
                size = os.lstat(job_out / lipsync.FRAMES_NAME).st_size
            except (GenerationError, OSError):
                frames, size = None, None
            if frames is None or size != frames * frame_bytes:
                record["code"] = "output_invalid"
            else:
                record.update(frames=frames, frames_bytes=size)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        record["job_dir_removed"] = not workdir.exists()
        record["core_down_after"] = core_down(health())
    return record


def main(
    argv=None,
    *,
    environ=None,
    lock_factory=MeasurementLock,
    health=mlock.probe_core,
    sampler=Sampler,
    runner=None,
    devices=lipsync.nvidia_devices,
    backend_factory=make_backend,
):
    args = parse_args(argv)
    environ = dict(os.environ if environ is None else environ)
    backend = backend_factory(args, environ)
    try:
        config = backend.config()
    except lipsync.ConfigError:
        config = None
    if config is None:
        print(json.dumps({"ok": False, "code": "lipsync_config_invalid"}))
        return 2
    if args.dry_run:
        print(json.dumps(plan(config, args), ensure_ascii=False, indent=2))
        return 0
    if runner is None:
        from src.infrastructure.media_mux import run_cancellable as runner
    try:
        model = lipsync.model_path(config, backend.models_root)
        bin_dir = lipsync.runtime_bin(config, backend.build_dir(config), True)
        if model is None or bin_dir is None:
            raise SmokeRefused("lipsync_files_missing")
        inputs = (
            read_input(args.face, MAX_FACE_BYTES, is_mp4),
            read_input(args.voice, MAX_VOICE_BYTES, is_wav),
        )
        try:
            args.out.mkdir(mode=0o700)
        except OSError:
            raise SmokeRefused("out_unavailable") from None
    except SmokeRefused as refused:
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    lock = lock_factory(
        "core",
        owner="lipsync-smoke",
        purpose=f"{EVAL_ID} latentsync-1.6 core-down",
        expected_seconds=config.envelope["worker_seconds"] + 900,
    )
    try:
        lock.acquire()
    except mlock.MeasurementLockRefused as refused:
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    cancel = threading.Event()
    previous = signal.signal(signal.SIGTERM, lambda *_: cancel.set())
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    record = {}
    exit_code = None
    try:
        smoke(
            args,
            backend,
            config,
            inputs,
            (model, bin_dir),
            runner=runner,
            sampler=sampler,
            health=health,
            cancel=cancel,
            devices=devices,
            record=record,
        )
    except SmokeRefused as refused:
        # Every SmokeRefused is raised before the CLI starts.
        record["code"] = refused.code
        exit_code = 2
    except KeyboardInterrupt:
        record["code"] = "interrupted"
    finally:
        signal.signal(signal.SIGTERM, previous)
        lock.release()
    result = dict(
        eval=EVAL_ID,
        round=ROUND,
        registered=True,
        gate=False,
        model_revision=config.revision,
        runtime_commit=config.runtime["commit"],
        seed=args.seed,
        gpu=args.gpu,
        started=started,
        finished=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        face_sha256=sha256(inputs[0]),
        voice_sha256=sha256(inputs[1]),
        **record,
    )
    descriptor = os.open(
        args.out / "smoke.json",
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    ok = record.get("code") == "ok"
    print(json.dumps(dict(ok=ok, **record), ensure_ascii=False))
    if exit_code is not None:
        return exit_code
    if record.get("code") in ("interrupted", "cancelled"):
        return 130
    return 0 if ok else 3


if __name__ == "__main__":
    sys.exit(main())
