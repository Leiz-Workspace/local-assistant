"""Hear recordings with the installed speech models of the voice lane, beside CORE (ADR-257).

The dictation workers take 24 clips of 20 seconds from one person; this worker takes the pieces of
a long recording. It uses the same Qwen3-ASR-0.6B and Silero VAD, whose places come from the loaded
voice manifest. That manifest pins every file of them, so they are only ever bound read-only and no
Python runs from them outside the sandbox: one stray .pyc would stop all voice.

The text of a recording is handed to the caller and never logged.
"""

import asyncio
import json
import logging
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path

from src.infrastructure.media_mux import (
    MediaMuxError,
    joined,
    open_input,
    run_cancellable,
)

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
WORKER = "src.infrastructure.speech_text_worker"
TOOLS = ("/usr/bin/bwrap", "/usr/bin/prlimit", "/usr/bin/nice")
# The places of the voice manifest this worker needs.
PLACES = (
    "asr_model",
    "asr_sources",
    "asr_venv",
    "cuda_venv",
    "vad_venv",
    "vad_official",
)
GIB = 1024**3
CPU_THREADS, GPU_THREADS = 2, 8
# Address space: the detector, the model on the CPU, and beside the CUDA runtime.
FIND_BYTES, CPU_BYTES, GPU_BYTES = 4 * GIB, 16 * GIB, 64 * GIB
SANDBOX_TMP_BYTES = 256 * 1024**2
MAX_ANSWER_BYTES = 16 * 1024**2
FIND_SECONDS = 900
# Loading the model, and for each second of speech (measured on two CPU threads: 0.6).
START_SECONDS, CPU_FACTOR, GPU_FACTOR = 300, 4, 1
POLL_SECONDS = 1.0


class SpeechError(Exception):
    """Carry one finite code: speech_failed or speech_timeout. ``started``: the model was loaded."""

    def __init__(self, code, started=False):
        """Keep the code and how far the worker came."""
        self.code, self.started = code, started
        super().__init__(code)


def ready(paths):
    """Whether every program and every place of the models is there."""
    return all(os.access(tool, os.X_OK) for tool in TOOLS) and all(
        Path(paths.get(name, "/nowhere")).is_dir() for name in PLACES
    )


def command(paths, spec, sound, gpu=None):
    """The bubblewrap command of one run; ``sound`` is a descriptor, ``gpu`` (index, device nodes)."""
    finding = spec["mode"] == "find"
    threads = CPU_THREADS if gpu is None else GPU_THREADS
    args = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    args += ["--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr"]
    for name in ("bin", "lib", "lib64"):
        args += ["--symlink", f"usr/{name}", f"/{name}"]
    binds = [
        (ROOT / "src", "/app/src"),
        (paths["vad_venv" if finding else "asr_venv"], "/venv"),
    ]
    if finding:
        binds.append((paths["vad_official"], "/official"))
    else:
        binds += [(paths["asr_sources"], "/sources"), (paths["asr_model"], "/model")]
    env = dict(
        PATH="/usr/bin",
        PYTHONPATH="/app:/sources:/official",
        PYTHONDONTWRITEBYTECODE="1",
        HOME="/tmp",
        # torch asks for a user name, and the sandbox has none.
        USER="aevra",
        LANG="C.UTF-8",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        TOKENIZERS_PARALLELISM="false",
        NUMBA_CACHE_DIR="/tmp/numba",
        CUDA_VISIBLE_DEVICES="",
    )
    for name in ("OMP", "MKL", "OPENBLAS", "NUMBA"):
        env[f"{name}_NUM_THREADS"] = str(threads)
    python, limit = "/venv/bin/python", FIND_BYTES if finding else CPU_BYTES
    if gpu is not None:
        index, nodes = gpu
        binds.append((paths["cuda_venv"], "/cuda-venv"))
        python, limit = "/cuda-venv/bin/python", GPU_BYTES
        libraries = "/cuda-venv/lib/python3.12/site-packages/nvidia/{}/lib"
        parts = "cublas cuda_runtime cudnn nvjitlink cusparse cusolver".split()
        env.update(
            CUDA_DEVICE_ORDER="PCI_BUS_ID",
            CUDA_VISIBLE_DEVICES=str(index),
            LD_LIBRARY_PATH=":".join(
                [*map(libraries.format, parts), "/usr/lib/x86_64-linux-gnu"]
            ),
            CUBLAS_WORKSPACE_CONFIG=":4096:8",
            NVIDIA_TF32_OVERRIDE="0",
        )
    for source, target in binds:
        args += ["--ro-bind", str(source), target]
    args += ["--ro-bind-fd", str(sound), "/in/audio.pcm"]
    args += ["--proc", "/proc", "--dev", "/dev"]
    for node in () if gpu is None else nodes:
        args += ["--dev-bind", node, node]
    args += ["--size", str(SANDBOX_TMP_BYTES), "--tmpfs", "/tmp", "--chdir", "/app"]
    for name, value in env.items():
        args += ["--setenv", name, value]
    args += ["--remount-ro", "/", "--", "/usr/bin/nice", "-n", "10"]
    args += ["/usr/bin/prlimit", f"--as={limit}", f"--fsize={MAX_ANSWER_BYTES}"]
    args += ["--nofile=256", "--core=0", "--", python, "-B", "-m", WORKER]
    return [*args, json.dumps(spec, separators=(",", ":"))]


def run(paths, spec, sound, gpu, output, seconds, cancel):
    """Run the worker until it ends; its answers go to ``output``."""
    source = open_input(sound)
    try:
        return run_cancellable(
            command(paths, spec, source, gpu),
            timeout=seconds,
            cancel=cancel,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.DEVNULL,
            env={},
            close_fds=True,
            pass_fds=(source,),
            start_new_session=True,
        )
    finally:
        os.close(source)


async def answers(paths, spec, sound, gpu, seconds):
    """Yield what the worker answers, as it comes. Closing this ends the worker first."""
    started, count, rest = time.monotonic(), 0, b""
    with tempfile.TemporaryFile(dir=Path(sound).parent) as output:
        work = asyncio.create_task(
            joined(run, paths, spec, sound, gpu, output, seconds)
        )
        offset = 0
        try:
            while True:
                await asyncio.wait({work}, timeout=POLL_SECONDS)
                # Asked before the file is read: what a worker wrote that ended since then counts.
                over = work.done()
                # The worker writes at the shared position of this file, so it is not moved.
                while part := os.pread(output.fileno(), 65536, offset):
                    offset, rest = offset + len(part), rest + part
                *lines, rest = rest.split(b"\n")
                for line in lines:
                    count += 1
                    yield json.loads(line)
                if over:
                    break
            status = work.result()
            code = "speech_failed" if status else None
        except subprocess.TimeoutExpired:
            code = "speech_timeout"
        except (MediaMuxError, OSError, ValueError):
            code = "speech_failed"
        finally:
            if not work.done():
                work.cancel()
                await asyncio.wait({work})
    LOGGER.info(
        "speech_worker_finished mode=%s device=%s answers=%d code=%s elapsed_ms=%d",
        spec["mode"],
        "cpu" if gpu is None else "cuda",
        count,
        code or "ok",
        round((time.monotonic() - started) * 1000),
    )
    if code is not None:
        raise SpeechError(code, count > 0)


async def find_speech(paths, sound):
    """[[from, to], ...] in seconds: the pieces of at most 20 s that hold speech, in order."""
    spec = dict(mode="find")
    found = [answer async for answer in answers(paths, spec, sound, None, FIND_SECONDS)]
    return found[0]["pieces"]


def write_down(paths, sound, items, *, language=None, guess=(), gpu=None):
    """Yield {"language"} and then {"n", "lines": [[second, text or None], ...]} for each item.

    ``items`` are {"n", "pieces"}. Without a ``language`` the model names that of the pieces in
    ``guess``. ``gpu`` is (index, device nodes); without it the model runs on two CPU threads.
    Close the generator to end the worker early.
    """
    spec = dict(
        mode="write",
        device="cpu" if gpu is None else "cuda",
        language=language,
        guess=[list(piece) for piece in guess],
        items=[dict(n=item["n"], pieces=item["pieces"]) for item in items],
    )
    speech = sum(last - first for item in items for first, last in item["pieces"])
    seconds = START_SECONDS + math.ceil(
        speech * (CPU_FACTOR if gpu is None else GPU_FACTOR)
    )
    return answers(paths, spec, sound, gpu, seconds)
