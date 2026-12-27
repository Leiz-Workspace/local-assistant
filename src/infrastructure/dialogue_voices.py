"""Read a conversation aloud with several preset voices of the installed reading model (ADR-235).

It uses the files of the voice lane's held manifest (VieNeu v3 Turbo and its environment, already
on the machine) and starts its own short bubblewrap worker: no network, no GPU, one private
output directory. The voice lane itself, which is pinned to one voice, is not touched. Logs
carry codes, counts and seconds only, never a line.
"""

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from src.application.ports.media_generation import GenerationError
from src.application.services.dialogue_script import SAMPLE_RATE, VOICE_NAMES
from src.application.services.media_audio import PCM, wav_info
from src.infrastructure.image_generation import available_memory_mib
from src.infrastructure.media_mux import (
    MediaMuxError,
    default_work_root,
    joined,
    private_dir,
    run_cancellable,
)

LOGGER = logging.getLogger(__name__)
WORKER = Path(__file__).with_name("dialogue_voice_worker.py")
PATHS = ("tts_venv", "tts_sources", "tts_model", "tts_cache")
BWRAP = "/usr/bin/bwrap"
# Measured: five lines took 8 s in all, model load included.
READ_SECONDS = 180
MIN_AVAILABLE_MIB = 4096
MEMORY_BYTES = 6 * 1024**3
MAX_LINE_SECONDS = 20
MIN_LINE_SECONDS = 0.2
# One finished line: a 44-byte WAV header and s16 mono samples.
MAX_LINE_BYTES = 44 + 2 * SAMPLE_RATE * MAX_LINE_SECONDS
START = (
    "import site,runpy;"
    'site.addsitedir("/venv/lib/python3.12/site-packages");'
    'runpy.run_path("/app/worker.py",run_name="__main__")'
)


def reading_command(paths, job, out, worker=WORKER):
    """Return the fixed sandbox command: the reading files read-only, /out writable, no network."""
    command = [BWRAP, "--unshare-all", "--die-with-parent", "--new-session"]
    command += ["--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr"]
    for name in ("bin", "lib", "lib64"):
        command += ["--symlink", f"usr/{name}", f"/{name}"]
    for source, target in (
        (paths["tts_venv"], "/venv"),
        (paths["tts_sources"], "/sources"),
        (paths["tts_model"], "/model"),
        (paths["tts_cache"], "/hf/hub"),
        (worker, "/app/worker.py"),
        (job, "/job"),
    ):
        command += ["--ro-bind", str(source), target]
    command += ["--bind", str(out), "/out", "--proc", "/proc", "--dev", "/dev"]
    command += ["--tmpfs", "/tmp"]
    for name, value in (
        ("PATH", "/venv/bin:/usr/bin"),
        ("PYTHONPATH", "/sources"),
        ("PYTHONDONTWRITEBYTECODE", "1"),
        ("HOME", "/tmp"),
        ("LANG", "C.UTF-8"),
        ("HF_HOME", "/hf"),
        ("HF_HUB_CACHE", "/hf/hub"),
        ("HF_HUB_OFFLINE", "1"),
        ("TRANSFORMERS_OFFLINE", "1"),
        ("NUMBA_CACHE_DIR", "/tmp/numba"),
        ("OMP_NUM_THREADS", "8"),
    ):
        command += ["--setenv", name, value]
    return command + [
        "--",
        "/usr/bin/prlimit",
        f"--as={MEMORY_BYTES * 4}",
        f"--cpu={READ_SECONDS * 8}",
        f"--fsize={MAX_LINE_BYTES}",
        "--core=0",
        "--",
        "/venv/bin/python",
        "-c",
        START,
    ]


def read_wav(path):
    """Return the s16 mono samples of one line the worker wrote, or refuse the file."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            content = stream.read(MAX_LINE_BYTES + 1)
        if len(content) > MAX_LINE_BYTES:
            raise ValueError("long")
        info = wav_info(content)
    except (OSError, ValueError):
        raise GenerationError("dialogue_voice_invalid") from None
    if (info.format_tag, info.sample_rate, info.channels, info.bits) != (
        PCM,
        SAMPLE_RATE,
        1,
        16,
    ) or not MIN_LINE_SECONDS <= info.duration <= MAX_LINE_SECONDS:
        raise GenerationError("dialogue_voice_invalid")
    return content[-2 * info.frames :]


class DialogueVoices:
    """Turn (voice, speed, words) rows into s16 mono 48 kHz samples, one per row."""

    def __init__(
        self,
        settings,
        *,
        idle=None,
        work_root=None,
        launcher=run_cancellable,
        memory_probe=available_memory_mib,
        environ=None,
    ):
        """Bind seams; ``settings()`` returns the voice lane's loaded manifest or None."""
        self.settings = settings
        self.idle = idle if idle is not None else (lambda: True)
        self.work_root, self.environ = work_root, environ
        self.launcher, self.memory_probe = launcher, memory_probe

    def read_sync(self, lines, cancel):
        """Run the sandbox once for every line and return their samples."""
        settings = self.settings()
        if settings is None:
            raise GenerationError("dialogue_voice_unavailable")
        try:
            settings.verify()
            paths = {name: settings.paths[name] for name in PATHS}
        except (KeyError, OSError, ValueError):
            LOGGER.warning("dialogue_voice_refused reason=voice_manifest")
            raise GenerationError("dialogue_voice_unavailable") from None
        root = Path(self.work_root or default_work_root(self.environ))
        try:
            os.close(private_dir(root))
            workdir = Path(tempfile.mkdtemp(prefix="dialogue-", dir=root))
        except (MediaMuxError, OSError):
            raise GenerationError("video_workdir_unavailable") from None
        started = time.monotonic()
        try:
            job, out = workdir / "job", workdir / "out"
            job.mkdir(mode=0o700)
            out.mkdir(mode=0o700)
            rows = [
                dict(voice=voice, speed=speed, text=text)
                for voice, speed, text in lines
            ]
            (job / "lines.json").write_text(
                json.dumps(rows, ensure_ascii=False), encoding="utf-8"
            )
            try:
                returncode = self.launcher(
                    reading_command(paths, job, out),
                    timeout=READ_SECONDS,
                    cancel=cancel,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env={},
                    close_fds=True,
                    start_new_session=True,
                )
            except subprocess.TimeoutExpired:
                raise GenerationError("dialogue_voice_timeout") from None
            except (MediaMuxError, OSError):
                raise GenerationError("dialogue_voice_failed") from None
            if returncode != 0:
                LOGGER.warning("dialogue_voice_exit returncode=%s", returncode)
                raise GenerationError("dialogue_voice_failed")
            parts = [read_wav(out / f"{index:02d}.wav") for index in range(len(lines))]
        except OSError:
            raise GenerationError("video_workdir_unavailable") from None
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            if workdir.exists():
                LOGGER.warning("dialogue_voice_cleanup_incomplete")
        LOGGER.info(
            "dialogue_voice_ready lines=%d ms=%d",
            len(parts),
            round((time.monotonic() - started) * 1000),
        )
        return parts

    async def __call__(self, lines):
        """Read every line; cancellation stops the sandbox before it returns."""
        lines = [(voice, float(speed), text) for voice, speed, text in lines]
        if not lines or any(voice not in VOICE_NAMES for voice, _, _ in lines):
            raise GenerationError("dialogue_voice_failed")
        if not self.idle():
            raise GenerationError("dialogue_voice_busy")
        available = self.memory_probe()
        if available is None or available < MIN_AVAILABLE_MIB:
            LOGGER.warning("dialogue_voice_refused reason=memory")
            raise GenerationError("video_memory_insufficient")
        return await joined(self.read_sync, lines)
