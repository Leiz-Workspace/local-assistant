"""Run one approved video job as the GPU broker's own worker (ADR-227 §17, ADR-228 §5).

~/.config/aevra/gpu-workers.json names this script for the job kind ``video``. The host broker
starts it after CORE is paused, with stdin closed and a minimal environment, in the job's private
directory, where the app has already written ``request.json`` and ``first_frame`` (or one
``first_frame_NN`` per shot of a spoken clip, ADR-235). The script:

1. checks the request again against the pinned model config, so only sampling, sizes and lengths
   the host fixed can reach the worker;
2. finds the pinned model files in --model-store, then under models/;
3. checks free VRAM and MemAvailable against the pinned envelope;
4. replaces itself with ``uv run scripts/video_generation_worker.py``: stdin is the request file,
   stdout is ``receipt.jsonl``, stderr is dropped. A request that names the talking film
   (ADR-245) becomes scripts/talk_video_worker.py in the sandbox of talking_film.py instead.

It execs instead of starting a child, and never opens a new session, so the broker's kill of its
one process group always reaches the worker. A refusal is one finite code in ``receipt.jsonl``
(the app shows it) and in the broker's worker.log, with exit code 3. Prompts, paths and exception
text are never printed.
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.application.ports.media_generation import (  # noqa: E402
    GenerationError,
    GenerationRequest,
)
from src.infrastructure import talking_film  # noqa: E402
from src.infrastructure import video_generation as video  # noqa: E402
from src.infrastructure.image_generation import (  # noqa: E402
    available_memory_mib,
    parse_gpus,
    regular_file,
)
from src.infrastructure.model_store import STORE_ENV  # noqa: E402

EXIT_REFUSED = 3
# Equal to the worker's own bound on its request (scripts/video_generation_worker.py).
REQUEST_BYTES = 64 * 1024
# The voices of the longest clip: 75 s of 48 kHz s16 mono, and the header.
VOICES_BYTES = 75 * 48000 * 2 + 1024
GPU_QUERY = ("--query-gpu=index,memory.free", "--format=csv,noheader,nounits")


def probe_gpus(path):
    """Return (index, free MiB) per GPU from nvidia-smi; [] when it cannot be read."""
    command = shutil.which("nvidia-smi", path=path)
    if command is None:
        return []
    try:
        result = subprocess.run(
            [command, *GPU_QUERY],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=video.PROBE_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    return parse_gpus(result.stdout[: video.PROBE_BYTES].decode("ascii", "replace"))


def private_dir(path):
    """Return whether path is a real directory of this user, closed to everyone else."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o077
    )


def checked_request(raw, backend, config):
    """Refuse any request the app would not have written for this pinned config.

    Return the names of its first frames in the job directory: one, or one per shot (ADR-235).
    """
    try:
        value = json.loads(raw)
        if type(value) is dict and "shots" in value:
            body = backend.shots_body(
                config, value["width"], value["height"], value["shots"]
            )
            if value != body:
                raise ValueError("shots")
            return [
                video.JOB_SHOT_FRAME.format(index)
                for index in range(len(body["shots"]))
            ]
        seconds, rest = divmod(value["frames"] - 1, value["fps"])
        request = GenerationRequest(
            kind="video",
            prompt=value["prompt"],
            width=value["width"],
            height=value["height"],
            seconds=seconds,
            fps=value["fps"],
            seed=value["seed"],
        )
        frames, _ = backend.check_request(request, config, ())
        same = rest == 0 and value == backend.request_body(
            request, config, frames, request.seed
        )
    except (ValueError, TypeError, KeyError, ZeroDivisionError, RecursionError):
        same = False
    if not same:
        raise GenerationError("video_request_invalid")
    return [video.JOB_FIRST_FRAME]


def open_job_file(path, high):
    """Open one job input that is a bounded regular file, without following links."""
    try:
        if not regular_file(path, 1, high):
            raise GenerationError("video_request_invalid")
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise GenerationError("video_request_invalid") from None


def wants_talking(raw):
    """Return whether the request names the talking film; its own check comes later."""
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return type(value) is dict and value.get("model") == talking_film.MODEL_ID


def scope_env(environment):
    """Return the environment systemd-run needs to reach the user's service manager."""
    runtime = f"/run/user/{os.geteuid()}"
    return {
        **{name: environment[name] for name in ("PATH", "HOME", "LANG")},
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
    }


def plan(job_dir, uv, backend, *, gpus, memory, talking=None):
    """Return (request file, argv, environment) of the worker, or raise the finite refusal."""
    request = open_job_file(job_dir / video.JOB_REQUEST, REQUEST_BYTES)
    raw = os.pread(request, REQUEST_BYTES + 1, 0)
    hears = talking is not None and wants_talking(raw)
    if hears:
        backend = talking
    try:
        config = backend.config()
    except video.ConfigError:
        raise GenerationError("video_unavailable") from None
    names = checked_request(raw, backend, config)
    if hears:
        os.close(open_job_file(job_dir / video.JOB_VOICES, VOICES_BYTES))
    first_frames = [job_dir / name for name in names]
    for path in first_frames:
        os.close(open_job_file(path, video.MAX_FIRST_FRAME_BYTES))
    dirs = backend.find_files(config)
    if (
        dirs is None
        or not video.worker_present(backend.worker, backend.lock_file)
        or not (os.path.isabs(uv) and os.path.isfile(uv) and os.access(uv, os.X_OK))
    ):
        raise GenerationError("video_unavailable")
    found = gpus()
    index, free = max(found, key=lambda item: (item[1], -item[0]), default=(0, 0))
    if free < config.envelope["min_free_vram_mib"]:
        print(f"video_job_vram free_mib={free}")
        raise GenerationError("video_exclusive_required")
    available = memory()
    if available is None or available < config.envelope["min_available_mib"]:
        print(f"video_job_memory available_mib={available}")
        raise GenerationError("video_memory_insufficient")
    if hears:
        argv = backend.sandbox(dirs, config, job_dir, index)
        return request, argv, scope_env(backend.child_env(index, job_dir))
    argv = backend.argv(uv, dirs, config, first_frames, job_dir / video.JOB_FRAMES)
    return request, argv, backend.child_env(index, job_dir)


def parser():
    """Return the command line: the job directory from the broker, the rest fixed by the owner."""
    value = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    value.add_argument("--job-dir", type=Path, required=True)
    value.add_argument("--uv", required=True, help="absolute path of uv")
    value.add_argument(
        "--model-store", default="", help="ASSISTANT_MODEL_STORE of common.env, if set"
    )
    return value


def main(
    argv=None,
    *,
    backend=None,
    talking=None,
    gpus=None,
    memory=available_memory_mib,
    execve=os.execve,
):
    """Check the job and become its worker; return an exit code only for a refusal."""
    args = parser().parse_args(argv)
    path = os.environ.get("PATH", "/usr/bin:/bin")
    if backend is None:
        environ = {
            "PATH": path,
            "HOME": os.environ.get("HOME", ""),
            STORE_ENV: args.model_store,
        }
        backend = video.WanVideoBackend(environ=environ)
        talking = talking_film.TalkingFilm(
            environ=environ, which=lambda _name, path=None: args.uv
        )
    if gpus is None:

        def gpus():
            """Probe the real GPUs."""
            return probe_gpus(path)

    if not args.job_dir.is_absolute() or not private_dir(args.job_dir):
        print("video_job_refused code=video_workdir_unavailable")
        return EXIT_REFUSED
    try:
        receipt = os.open(
            args.job_dir / video.JOB_RECEIPT,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except OSError:
        print("video_job_refused code=video_workdir_unavailable")
        return EXIT_REFUSED
    try:
        request, command, environment = plan(
            args.job_dir,
            args.uv,
            backend,
            gpus=gpus,
            memory=memory,
            talking=talking,
        )
    except GenerationError as error:
        os.write(receipt, json.dumps({"ok": False, "code": error.code}).encode())
        print(f"video_job_refused code={error.code}")
        return EXIT_REFUSED
    print("video_job_started", flush=True)
    # The measured runs (VID-001) had the checkout as the working directory.
    os.chdir(backend.root)
    os.dup2(request, 0)
    os.dup2(receipt, 1)
    os.dup2(os.open(os.devnull, os.O_WRONLY | os.O_CLOEXEC), 2)
    execve(command[0], list(command), environment)


if __name__ == "__main__":
    sys.exit(main())
