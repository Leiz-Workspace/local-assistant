"""Make the sounds of one finished clip with HunyuanVideo-Foley, which watches the picture (ADR-241).

scripts/foley_worker.py runs once per clip in a bubblewrap sandbox: no network, no host environment,
the pinned program, the weights and the locked uv environment read-only, only the NVIDIA device
nodes and a fresh /out. It runs beside CORE under the short GPU lease images use, after the clip
was filmed. The blocks of the model stay in the mapped weight file, so it needs little GPU memory
and much page cache.

What is asked for and paths never reach logs; the output of the worker is discarded.
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from src.application.ports.media_generation import GenerationError
from src.application.services.media_audio import PCM, wav_info
from src.infrastructure.image_generation import LocalImageBackend, available_memory_mib
from src.infrastructure.lipsync import (
    CONFIG_BYTES,
    CONFIG_DIR,
    MODELS_ROOT,
    nvidia_devices,
    read_json,
    tools_present,
)
from src.infrastructure.media_mux import (
    DISK_FLOOR_BYTES,
    MediaMuxError,
    default_work_root,
    joined,
    private_dir,
    run_cancellable,
)
from src.infrastructure.model_store import store_root
from src.infrastructure.music_generation import read_output

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
EFFECTS_FLAG = "ASSISTANT_SOUND_EFFECTS_ENABLED"
MODEL_ID = "hunyuanvideo-foley-xxl"
CONFIG_PATH = CONFIG_DIR / f"sound-model-{MODEL_ID}.json"
WORKER = ROOT / "scripts" / "foley_worker.py"
MODEL_SUBDIR = "audio"
CODE_DIR = Path(".cache") / "aevra" / "hunyuan-foley"
TOOLS = ("/usr/bin/bwrap", "/usr/bin/prlimit")
SAMPLE_RATE = 48000
SANDBOX_TMP_BYTES = 256 * 1024**2
# The longest spoken clip (video_generation.MAX_SHOTS, 75 s).
MAX_SHOTS, MAX_FRAMES = 24, 1200
TEXT_CHARS = 500
ENV_SECONDS = 20


@dataclass(frozen=True)
class SoundRequest:
    """What one finished clip shows and what is to be heard: English captions, frames per shot.

    A clip that is not ``watched`` gets sounds from the words alone: the model gives every mouth
    it sees move a voice of its own.
    """

    video: bytes
    shots: tuple
    fps: int
    sounds: str
    avoid: str
    seed: int | None = None
    watched: bool = True

    @property
    def layers(self):
        """Return the takes the worker makes, one channel each.

        What follows the picture changes at every cut, so a clip of several shots also gets a
        background that never saw it.
        """
        if not self.watched:
            return ("unseen",)
        return ("seen",) if len(self.shots) == 1 else ("seen", "unseen")


@dataclass(frozen=True)
class Readiness:
    """Say whether sounds can be made, else the first unmet prerequisite."""

    ready: bool
    reason: str | None


def file_digest(path):
    """Return the SHA-256 of one file."""
    with open(path, "rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def load_config(path):
    """Read the pinned model, program and resource envelope; raise ValueError when it is not valid."""
    value = read_json(path, CONFIG_BYTES)
    keys = {"schema", "model_id", "name", "license", "model", "code", "envelope"}
    if set(value) != keys or value["schema"] != 1 or value["model_id"] != MODEL_ID:
        raise ValueError("config")
    for part, field in (("model", "bytes"), ("code", "sha256")):
        for name, item in value[part]["files"].items():
            if Path(name).is_absolute() or ".." in Path(name).parts or not item[field]:
                raise ValueError("config_files")
    if any(type(number) not in (int, float) for number in value["envelope"].values()):
        raise ValueError("config_envelope")
    return value


def check_request(request):
    """Refuse a request outside the bounds of the worker."""
    if (
        type(request) is not SoundRequest
        or not request.video
        or not 1 <= len(request.shots) <= MAX_SHOTS
        or any(type(count) is not int or count < 1 for count in request.shots)
        or sum(request.shots) > MAX_FRAMES
        or type(request.fps) is not int
        or type(request.watched) is not bool
        or not 1 <= request.fps <= 30
        or any(
            type(text) is not str or not 1 <= len(text) <= TEXT_CHARS
            for text in (request.sounds, request.avoid)
        )
    ):
        raise GenerationError("effects_request_invalid")


def sandbox_command(
    *, environment, code, models, video, request, out, devices, gpu, limits
):
    """Return the bubblewrap command of one run; only host paths appear in it."""
    command = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    command += ["--cap-drop", "ALL", "--clearenv", "--ro-bind", "/usr", "/usr"]
    for name in ("bin", "lib", "lib64"):
        command += ["--symlink", f"usr/{name}", f"/{name}"]
    command += ["--proc", "/proc", "--dev", "/dev"]
    for node in devices:
        command += ["--dev-bind", node, node]
    command += ["--ro-bind", "/sys", "/sys"]
    command += ["--size", str(SANDBOX_TMP_BYTES), "--tmpfs", "/tmp"]
    for source, target in (
        # The interpreter of a virtual environment knows its own place.
        (environment, environment),
        (code, "/opt/foley"),
        (WORKER, "/opt/foley_worker.py"),
        (models, "/models"),
        (video, "/in/video.mp4"),
        (request, "/in/request.json"),
    ):
        command += ["--ro-bind", str(source), str(target)]
    command += ["--bind", str(out), "/out", "--chdir", "/tmp"]
    for name, value in dict(
        PATH="/usr/bin",
        HOME="/tmp",
        # torch asks for a user name, and the sandbox has none.
        USER="aevra",
        LANG="C.UTF-8",
        HF_HUB_OFFLINE="1",
        CUDA_DEVICE_ORDER="PCI_BUS_ID",
        CUDA_VISIBLE_DEVICES=str(gpu),
        OMP_NUM_THREADS=str(limits["threads"]),
        PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True",
    ).items():
        command += ["--setenv", name, value]
    command += ["--remount-ro", "/", "--", "/usr/bin/prlimit"]
    command += [f"--cpu={limits['cpu_seconds']}", f"--fsize={limits['file_bytes']}"]
    command += ["--core=0", "--", f"{environment}/bin/python3", "-B", "-s"]
    return command + ["/opt/foley_worker.py"]


class FoleyBackend:
    """Make one WAV per finished clip with the pinned HunyuanVideo-Foley in a sandbox."""

    model_id = MODEL_ID

    def __init__(
        self,
        *,
        environ=None,
        config_path=CONFIG_PATH,
        models_root=MODELS_ROOT,
        code_dir=None,
        environment=None,
        gpu_coordinator=None,
        gpu_probe=None,
        memory_probe=available_memory_mib,
        disk_probe=lambda path: shutil.disk_usage(path).free,
        work_root=None,
        devices=nvidia_devices,
        launcher=run_cancellable,
        tools=lambda: tools_present(TOOLS),
    ):
        """Bind host-fixed paths and injectable seams; nothing is read or started here."""
        self.environ = os.environ if environ is None else environ
        self.config_path, self.models_root = config_path, models_root
        self.code_dir, self.environment = code_dir, environment
        self.gpu_coordinator = gpu_coordinator
        self.host = LocalImageBackend(environ=self.environ)
        self.gpu_probe = gpu_probe or self.host.probe_gpus
        self.memory_probe, self.disk_probe = memory_probe, disk_probe
        self.work_root = work_root
        self.devices, self.launcher, self.tools = devices, launcher, tools
        self.admission = asyncio.Lock()

    @cached_property
    def config(self):
        """Return the pinned config, read once."""
        return load_config(self.config_path)

    def timeout(self, shots):
        """Return the wall time of a run over this many shots."""
        envelope = self.config["envelope"]
        return envelope["base_seconds"] + envelope["shot_seconds"] * shots

    def find_models(self):
        """Return the directory that holds every pinned weight file, or None."""
        files = self.config["model"]["files"]
        for root in (store_root(self.environ), self.models_root):
            if root is None:
                continue
            folder = Path(root) / MODEL_SUBDIR
            try:
                if all(
                    (folder / name).stat().st_size == item["bytes"]
                    for name, item in files.items()
                ):
                    return folder.resolve()
            except OSError:
                continue
        return None

    def find_code(self):
        """Return the directory of the pinned program when no file of it was changed, or None."""
        home = Path(self.environ.get("HOME") or Path.home())
        root = self.code_dir or home / CODE_DIR / self.config["code"]["commit"]
        files = self.config["code"]["files"]
        try:
            found = {
                str(path.relative_to(root))
                for path in Path(root).rglob("*.py")
                if path.is_file()
            }
            if found - set(files) or any(
                file_digest(root / name) != item["sha256"]
                for name, item in files.items()
            ):
                return None
        except OSError:
            return None
        return Path(root)

    def find_environment(self):
        """Return the locked uv environment of the worker, or None before it was installed."""
        # /status asks often; the found one is kept as long as it is there.
        if self.environment and (self.environment / "pyvenv.cfg").is_file():
            return self.environment
        command = self.host.uv()
        if not command:
            return None
        try:
            result = subprocess.run(
                [command, "python", "find", "--offline", "--script", str(WORKER)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=ENV_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        root = Path(result.stdout.strip()).parent.parent
        # Without an environment uv names the interpreter of the system.
        self.environment = root if (root / "pyvenv.cfg").is_file() else None
        return self.environment

    def readiness(self):
        """Report the first unmet prerequisite; with the flag off only the flag is read."""
        if self.environ.get(EFFECTS_FLAG, "0") != "1":
            return Readiness(False, "effects_disabled")
        try:
            for found, reason in (
                (self.find_models, "effects_weights_missing"),
                (self.find_code, "effects_code_missing"),
                (self.find_environment, "effects_environment_missing"),
                (self.tools, "effects_sandbox_missing"),
            ):
                if not found():
                    return Readiness(False, reason)
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            return Readiness(False, "effects_config_invalid")
        return Readiness(True, None)

    def make_job_dir(self):
        """Create a private job directory after the disk floor check."""
        root = Path(self.work_root or default_work_root(self.environ))
        try:
            os.close(private_dir(root))
            if self.disk_probe(root) < DISK_FLOOR_BYTES:
                raise GenerationError("effects_disk_insufficient")
            return Path(tempfile.mkdtemp(prefix="sounds-", dir=root))
        except (MediaMuxError, OSError):
            raise GenerationError("effects_workdir_unavailable") from None

    async def pick_gpu(self):
        """Return (GPU index, its device nodes) when GPU and RAM have the room this model needs."""
        envelope, gpus = self.config["envelope"], await self.gpu_probe()
        if not gpus:
            raise GenerationError("effects_gpu_unavailable")
        index, free = max(gpus, key=lambda item: (item[1], -item[0]))
        if free < envelope["min_free_vram_mib"]:
            LOGGER.warning("effects_refused reason=vram free_mib=%d", free)
            raise GenerationError("effects_vram_insufficient")
        available = self.memory_probe()
        if available is None or available < envelope["min_available_mib"]:
            LOGGER.warning("effects_refused reason=memory free_mib=%s", available)
            raise GenerationError("effects_memory_insufficient")
        devices = self.devices(index)
        if devices is None:
            raise GenerationError("effects_gpu_unavailable")
        return index, devices

    async def run_sandbox(self, command, timeout):
        """Run the worker in a thread; timeout and cancellation retire its namespace first."""
        try:
            returncode = await joined(
                lambda cancel: self.launcher(
                    command,
                    timeout=timeout,
                    cancel=cancel,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env={},
                    close_fds=True,
                    start_new_session=True,
                )
            )
        except subprocess.TimeoutExpired:
            raise GenerationError("effects_timeout") from None
        except (MediaMuxError, OSError, ValueError):
            raise GenerationError("effects_worker_failed") from None
        if returncode != 0:
            LOGGER.warning("effects_worker_exit returncode=%s", returncode)
            raise GenerationError("effects_worker_failed")

    async def render(self, request, workdir):
        """Hold the GPU lease for the checks and the run, never longer; return the WAV bytes."""
        envelope = self.config["envelope"]
        models, code, environment = await asyncio.gather(
            *(
                asyncio.to_thread(find)
                for find in (self.find_models, self.find_code, self.find_environment)
            )
        )
        if None in (models, code, environment):
            raise GenerationError("effects_unavailable")
        video, words, out = (workdir / name for name in ("in.mp4", "in.json", "out"))
        out.mkdir(mode=0o700)
        await asyncio.to_thread(video.write_bytes, request.video)
        words.write_text(
            json.dumps(
                dict(
                    frames=sum(request.shots),
                    layers=request.layers,
                    fps=request.fps,
                    sounds=request.sounds,
                    avoid=request.avoid,
                    seed=secrets.randbelow(2**31)
                    if request.seed is None
                    else request.seed,
                    steps=envelope["steps"],
                    guidance=envelope["guidance"],
                    max_vram_mib=envelope["max_vram_mib"],
                )
            ),
            encoding="utf-8",
        )
        frames = round(sum(request.shots) * SAMPLE_RATE / request.fps)
        channels = len(request.layers)
        limit, timeout = frames * 2 * channels + 4096, self.timeout(len(request.shots))
        lease = None
        if self.gpu_coordinator is not None:
            lease = self.gpu_coordinator.try_image_lease()
            if lease is None:
                raise GenerationError("effects_busy")
        try:
            index, devices = await self.pick_gpu()
            await self.run_sandbox(
                sandbox_command(
                    environment=environment,
                    code=code,
                    models=models,
                    video=video,
                    request=words,
                    out=out,
                    devices=devices,
                    gpu=index,
                    limits=dict(
                        threads=envelope["threads"],
                        cpu_seconds=timeout * envelope["threads"],
                        file_bytes=max(limit, 1024**2),
                    ),
                ),
                timeout,
            )
        finally:
            if lease is not None:
                self.gpu_coordinator.release_image_lease(lease)
        try:
            content = await asyncio.to_thread(read_output, out / "sounds.wav", limit)
            info = wav_info(content)
        except (GenerationError, ValueError):
            raise GenerationError("effects_output_invalid") from None
        if (info.format_tag, info.sample_rate, info.channels, info.bits) != (
            PCM,
            SAMPLE_RATE,
            channels,
            16,
        ) or abs(info.frames - frames) > 1:
            raise GenerationError("effects_output_invalid")
        return content

    async def generate(self, request):
        """Return one WAV as long as the clip, or raise a finite GenerationError."""
        check_request(request)
        if self.admission.locked():
            raise GenerationError("effects_busy")
        async with self.admission:
            loop = asyncio.get_running_loop()
            started, code, workdir = loop.time(), "effects_worker_failed", None
            try:
                workdir = self.make_job_dir()
                content = await self.render(request, workdir)
                code = "ok"
                return content
            except GenerationError as error:
                code = error.code
                raise
            except asyncio.CancelledError:
                code = "cancelled"
                raise
            except OSError:
                raise GenerationError(code) from None
            finally:
                if workdir is not None:
                    shutil.rmtree(workdir, ignore_errors=True)
                LOGGER.info(
                    "effects_finished code=%s shots=%d seconds=%.1f",
                    code,
                    len(request.shots),
                    loop.time() - started,
                )


def create_effects_backend(*, environ=None, gpu_coordinator=None, **overrides):
    """Return (backend, readiness) and log it; the backend is None unless it is ready."""
    backend = FoleyBackend(
        environ=environ, gpu_coordinator=gpu_coordinator, **overrides
    )
    state = backend.readiness()
    LOGGER.info("sound_effects_readiness ready=%s reason=%s", state.ready, state.reason)
    return (backend if state.ready else None), state
