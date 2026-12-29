"""Run local Wan2.2-I2V-A14B video jobs in a separate locked uv environment, one process per job (ADR-227 WP15).

The app never imports torch or diffusers. A job:

1. takes its first frame from the owner's ``first_frame`` input (image to video) or asks the
   wired image backend for one from the same English prompt (text to video = first frame, then
   image to video);
2. holds the GPU (the optional INFRA-4 exclusive broker, then the voice coordinator's lease) and
   refuses unless the free VRAM and MemAvailable meet the pinned envelope: the 14B experts only
   fit while CORE is paused, so with CORE resident the job is refused, never squeezed in;
3. launches ``scripts/video_generation_worker.py`` offline with a minimal environment in its own
   process group; the worker streams small progress lines and writes raw rgb24 frames into a
   private job directory on disk (never /tmp);
4. paints the visible AI label on the raw frames (only with ASSISTANT_MEDIA_AI_LABEL=visible;
   off by default) and muxes them to H.264 MP4 in the FFmpeg sandbox, validated by ffprobe.

A timeout or a cancellation kills the whole worker group and waits until it is gone before the
GPU is returned; the job directory is always removed. Model files come only from the pinned
config (configs/video-model-<id>.json); a request never names a model, a path or a step count.
Logs carry codes, sizes and durations only, never prompts.

``generate()`` runs all four steps here and is what the benchmark uses while CORE is stopped. The
app never holds the GPU for a video itself (ADR-227 §17): GenerationJobs calls ``exclusive_plan``,
``with_first_frame`` and ``write_inputs``, the host broker runs scripts/video_job_run.py as its own
child while CORE is paused, and ``finish`` turns the job directory into the MP4.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from src.application.ports.media_generation import (
    KIND_LIMITS,
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    ResolvedInput,
)
from src.infrastructure.model_store import store_root
from src.infrastructure.image_generation import (
    available_memory_mib,
    join_task,
    kill_group,
    parse_gpus,
    reap,
    read_bounded,
    regular_file,
)

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "scripts/video_generation_worker.py"
WORKER_LOCK = ROOT / "scripts/video_generation_worker.py.lock"
MODELS_ROOT = ROOT / "models"
CONFIG_DIR = ROOT / "configs"
FLAG = "ASSISTANT_VIDEO_GENERATION_ENABLED"
MODEL_ENV = "ASSISTANT_VIDEO_MODEL"
DEFAULT_MODEL = "wan22-i2v-a14b"
# ASSISTANT_VIDEO_MODEL values and their pinned config files; "" selects the default.
MODELS = {DEFAULT_MODEL: "video-model-wan22-i2v-a14b.json"}
# Model directories are looked up under these roots of models/, the promoted place first.
MODEL_SUBDIRS = ("video", "candidates/video")
MIB = 1024 * 1024
CONFIG_BYTES = 256 * 1024
# Weights are size-checked per job; every other pinned file is also hashed (largest:
# tokenizer.json, 16 MiB). scripts/video_model_verify.py hashes everything.
WEIGHT_SUFFIXES = (".safetensors", ".gguf")
HASH_MAX_BYTES = 32 * MIB
ALLOWED_SUFFIXES = (".json", ".safetensors", ".gguf", ".model", ".txt")
COMPONENTS = ("base", "experts", "loras")
ROLES = {
    "high_noise": ".gguf",
    "low_noise": ".gguf",
    "high_lora": ".safetensors",
    "low_lora": ".safetensors",
}
# Every file the worker loads from the diffusers base snapshot.
BASE_REQUIRED = (
    "model_index.json",
    "text_encoder/config.json",
    "tokenizer/tokenizer.json",
    "tokenizer/tokenizer_config.json",
    "transformer/config.json",
    "transformer_2/config.json",
    "vae/config.json",
    "vae/diffusion_pytorch_model.safetensors",
)
REVISION = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DIR_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
PROBE_SECONDS = 10
PROBE_BYTES = 4096
# The worker's stdout: progress lines plus one receipt, each a short JSON line.
STDOUT_BYTES = 64 * 1024
LINE_BYTES = 1024
GROUP_EXIT_SECONDS = 10
# The disk floor of media jobs (media_mux.DISK_FLOOR_BYTES) plus this job's own files.
DISK_FLOOR_BYTES = 42 * 1024**3
MAX_FIRST_FRAME_BYTES = 20 * MIB
# The worker's wall time in an approved host job; the approval card prints it and the host
# enforces it (ADR-227 §17). The longest measured worker took 293 s (VID-001).
EXCLUSIVE_SECONDS = 600
# A clip of several shots (ADR-235): the bounds of its worker request.
MAX_SHOTS = 24
MAX_SHOT_FRAMES_TOTAL = 1200
MAX_SHOT_PROMPT_CHARS = 1200
# The background music of a clip, which the app writes next to the frames.
MUSIC_NAME = "music.wav"
# Files of one job directory, shared by the app and scripts/video_job_run.py.
JOB_REQUEST = "request.json"
JOB_FIRST_FRAME = "first_frame"
# The first frame of each shot, in order: first_frame_00, first_frame_01, ...
JOB_SHOT_FRAME = "first_frame_{:02d}"
JOB_FRAMES = "frames.rgb"
# The voices of a spoken clip, for the film whose mouths follow them (ADR-245).
JOB_VOICES = "voices.wav"
JOB_RECEIPT = "receipt.jsonl"
WORKER_PHASES = frozenset({"encoding_prompt", "loading", "denoising", "decoding"})
WORKER_CODES = frozenset(
    {
        "video_request_invalid",
        "video_worker_paths_invalid",
        "video_first_frame_invalid",
        "video_vram_insufficient",
        "video_worker_failed",
    }
)
CODES = WORKER_CODES | {
    "video_unavailable",
    "video_busy",
    "video_timeout",
    "video_output_invalid",
    "video_exclusive_required",
    "video_memory_insufficient",
    "video_disk_insufficient",
    "video_workdir_unavailable",
    "video_first_frame_unavailable",
    "video_first_frame_failed",
    "video_mux_failed",
}
READINESS_REASONS = (
    "video_generation_disabled",
    "video_model_unknown",
    "video_config_invalid",
    "video_weights_missing",
    "video_worker_missing",
    "video_mux_unavailable",
    "uv_missing",
)
RECEIPT_INTS = (
    "width",
    "height",
    "frames",
    "fps",
    "steps",
    "high_steps",
    "low_steps",
    "high_lora_dropped",
    "low_lora_dropped",
    "peak_cuda_reserved_mib",
    "peak_rss_mib",
)
RECEIPT_SECONDS = (
    "seconds",
    "text_seconds",
    "condition_seconds",
    "high_seconds",
    "low_seconds",
    "decode_seconds",
)
RECEIPT_KEYS = frozenset({"ok", "device", *RECEIPT_INTS, *RECEIPT_SECONDS})
MUX_TOOLS = ("/usr/bin/bwrap", "/usr/bin/ffmpeg", "/usr/bin/ffprobe")


class ConfigError(ValueError):
    """The pinned video model config is absent or malformed."""


@dataclass(frozen=True)
class VideoReadiness:
    """Report whether the backend may run, with one finite reason ("configured" when it may)."""

    ready: bool
    reason: str


@dataclass(frozen=True)
class VideoModelConfig:
    """Hold one validated pinned video model: files, roles, sampling and the resource envelope."""

    model_id: str
    revision: str
    components: dict
    roles: dict
    sampling: dict
    envelope: dict

    def sizes(self):
        """Return the measured (width, height) pairs this model accepts."""
        return {tuple(item) for item in self.envelope["sizes"]}

    def first_frame_size(self, width, height):
        """Return the image size (multiples of 64) asked of the image backend for text to video."""
        value = self.envelope["first_frame_sizes"].get(f"{width}x{height}")
        return None if value is None else tuple(value)


@dataclass(frozen=True)
class VideoPlan:
    """One checked video job: the request, its pinned files and, once drawn, its first frame."""

    request: GenerationRequest = field(repr=False)
    config: VideoModelConfig = field(repr=False)
    dirs: dict = field(repr=False)
    command: str
    frames: int
    seed: int
    mode: str
    picture: bytes | None = field(default=None, repr=False)
    image_model: str | None = None
    # A WAV as long as the clip, when background music was asked for and could be made.
    music: bytes | None = field(default=None, repr=False)

    @property
    def seconds(self):
        """Return the length of the clip."""
        return self.frames / self.request.fps

    @property
    def frames_bytes(self):
        """Return the exact size of the worker's rgb24 frame file."""
        return self.request.width * self.request.height * 3 * self.frames


def safe_relative(value):
    """Return whether a manifest path is relative, without empty, '.' or '..' parts."""
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def finite(value, low, high):
    """Return whether value is a non-bool int or float within [low, high]."""
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and low <= value <= high
    )


def check_files(files):
    """Validate one component's file table: safe paths, allowed suffixes, sizes and SHA-256."""
    if not isinstance(files, dict) or not files:
        raise ConfigError("files")
    for name, entry in files.items():
        if not safe_relative(name) or not name.endswith(ALLOWED_SUFFIXES):
            raise ConfigError("file_name")
        if (
            not isinstance(entry, dict)
            or set(entry) != {"bytes", "sha256"}
            or type(entry["bytes"]) is not int
            or entry["bytes"] <= 0
            or not isinstance(entry["sha256"], str)
            or SHA256.fullmatch(entry["sha256"]) is None
        ):
            raise ConfigError("file_entry")


def check_sampling(value):
    """Validate the host-fixed sampling settings the worker receives."""
    if not isinstance(value, dict) or set(value) != {
        "steps",
        "sigmas",
        "shift",
        "guidance",
        "boundary_ratio",
        "max_sequence_length",
    }:
        raise ConfigError("sampling")
    steps, sigmas = value["steps"], value["sigmas"]
    if (
        type(steps) is not int
        or not 1 <= steps <= 50
        or not isinstance(sigmas, list)
        or len(sigmas) != steps
        or not all(finite(item, 1e-6, 1.0) for item in sigmas)
        or any(b >= a for a, b in zip(sigmas, sigmas[1:]))
        or not finite(value["shift"], 1.0, 20.0)
        or not finite(value["guidance"], 1.0, 10.0)
        or not finite(value["boundary_ratio"], 1e-6, 1.0 - 1e-6)
        or type(value["max_sequence_length"]) is not int
        or not 64 <= value["max_sequence_length"] <= 512
    ):
        raise ConfigError("sampling")


def check_envelope(value):
    """Validate the resource envelope: fps, sizes, duration, VRAM, RAM and the worker bound."""
    keys = {
        "measured",
        "fps",
        "sizes",
        "max_seconds",
        "first_frame_sizes",
        "min_free_vram_mib",
        "min_available_mib",
        "worker_seconds",
    }
    if not isinstance(value, dict) or set(value) != keys:
        raise ConfigError("envelope")
    if type(value["measured"]) is not bool:
        raise ConfigError("envelope")
    fps, seconds = value["fps"], value["max_seconds"]
    if type(fps) is not int or not 1 <= fps <= 24:
        raise ConfigError("envelope")
    if type(seconds) is not int or not 1 <= seconds <= 8:
        raise ConfigError("envelope")
    if (seconds * fps) % 4 or fps % 4:
        # Wan clips have 4k+1 frames: every whole second must add a multiple of 4.
        raise ConfigError("envelope")
    sizes = value["sizes"]
    if not isinstance(sizes, list) or not sizes:
        raise ConfigError("envelope")
    for item in sizes:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or any(type(side) is not int for side in item)
            or any(side % 32 or not 256 <= side <= 1280 for side in item)
            or min(item) > 720
        ):
            raise ConfigError("envelope")
    first = value["first_frame_sizes"]
    if not isinstance(first, dict):
        raise ConfigError("envelope")
    for key, item in first.items():
        if (
            key not in {f"{w}x{h}" for w, h in sizes}
            or not isinstance(item, list)
            or len(item) != 2
            or any(
                type(side) is not int or side % 64 or not 256 <= side <= 1024
                for side in item
            )
        ):
            raise ConfigError("envelope")
    for key, high in (
        ("min_free_vram_mib", 65536),
        ("min_available_mib", 131072),
        ("worker_seconds", KIND_LIMITS["video"].max_job_seconds - 300),
    ):
        if type(value[key]) is not int or not 1 <= value[key] <= high:
            raise ConfigError("envelope")


def parse_config(value, model_id):
    """Validate a decoded config and return a VideoModelConfig; raise ConfigError otherwise."""
    if not isinstance(value, dict) or set(value) != {
        "schema",
        "model_id",
        "name",
        "license",
        "components",
        "roles",
        "sampling",
        "envelope",
    }:
        raise ConfigError("keys")
    if value["schema"] != 1 or value["model_id"] != model_id:
        raise ConfigError("model_id")
    components = value["components"]
    if not isinstance(components, dict) or set(components) != set(COMPONENTS):
        raise ConfigError("components")
    for name in COMPONENTS:
        item = components[name]
        if (
            not isinstance(item, dict)
            or set(item) != {"repository", "revision", "dir", "files"}
            or not isinstance(item["repository"], str)
            or "/" not in item["repository"]
            or not isinstance(item["revision"], str)
            or REVISION.fullmatch(item["revision"]) is None
            or not isinstance(item["dir"], str)
            or DIR_NAME.fullmatch(item["dir"]) is None
        ):
            raise ConfigError("component")
        check_files(item["files"])
    if not set(BASE_REQUIRED) <= set(components["base"]["files"]):
        raise ConfigError("base_files")
    roles = value["roles"]
    if not isinstance(roles, dict) or set(roles) != set(ROLES):
        raise ConfigError("roles")
    for role, suffix in ROLES.items():
        item = roles[role]
        if (
            not isinstance(item, list)
            or len(item) != 2
            or item[0] not in ("experts", "loras")
            or item[1] not in components[item[0]]["files"]
            or not item[1].endswith(suffix)
        ):
            raise ConfigError("role")
    check_sampling(value["sampling"])
    check_envelope(value["envelope"])
    revision = "+".join(components[name]["revision"][:12] for name in COMPONENTS)
    return VideoModelConfig(
        model_id,
        revision,
        components,
        roles,
        value["sampling"],
        value["envelope"],
    )


def read_config(path):
    """Decode one bounded config file without following a symlink."""
    try:
        if not regular_file(path, 2, CONFIG_BYTES):
            raise ConfigError("config_file")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            return json.loads(stream.read(CONFIG_BYTES + 1))
    except (OSError, ValueError) as error:
        if isinstance(error, ConfigError):
            raise
        raise ConfigError("config_file") from None


def load_config(path, model_id):
    """Read and validate one pinned config file."""
    return parse_config(read_config(path), model_id)


def plain_dir(path):
    """Return whether path is a real directory reached without a final symlink."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def component_dir(models_root, name):
    """Return the first existing directory of a component under models/video or models/candidates/video."""
    root = Path(models_root)
    for subdir in MODEL_SUBDIRS:
        path = root
        ok = plain_dir(root)
        for part in (*subdir.split("/"), name):
            path = path / part
            ok = ok and plain_dir(path)
        if ok:
            return path
    return None


def sha256_file(path, limit=None):
    """Hash a file opened without following links; refuse it when it is longer than limit."""
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        read = 0
        while chunk := stream.read(8 * MIB):
            read += len(chunk)
            if limit is not None and read > limit:
                raise ValueError("file_too_long")
            digest.update(chunk)
    return digest.hexdigest()


def file_matches(path, size, digest, full=False):
    """Check one pinned file: exact size, and its SHA-256 unless it is a weight file (or full)."""
    if not regular_file(path, size, size):
        return False
    if not full and (path.name.endswith(WEIGHT_SUFFIXES) or size > HASH_MAX_BYTES):
        return True
    return sha256_file(path, size) == digest


def resolve_files(config, models_root, full=False):
    """Check every pinned file; return {component: directory} or None when anything differs.

    Each file must be a regular file reached without symlinked directories, with exactly its
    pinned size; small files also match their SHA-256 (``full`` hashes the weights too).
    """
    dirs = {}
    try:
        for name in COMPONENTS:
            component = config.components[name]
            directory = component_dir(models_root, component["dir"])
            if directory is None:
                return None
            for relative, entry in component["files"].items():
                path = directory
                for part in relative.split("/")[:-1]:
                    path = path / part
                    if not plain_dir(path):
                        return None
                if not file_matches(
                    directory / relative, entry["bytes"], entry["sha256"], full
                ):
                    return None
            dirs[name] = directory
    except (OSError, ValueError):
        return None
    return dirs


def worker_present(worker, lock):
    """Check the worker script and its uv lock are regular non-symlink files."""
    try:
        return regular_file(worker, 1, MIB) and regular_file(lock, 1, 16 * MIB)
    except OSError:
        return False


def mux_tools_present(paths=MUX_TOOLS):
    """Check the sandbox and FFmpeg binaries the mux needs are present."""
    return all(os.path.isfile(path) for path in paths)


def model_choice(environ):
    """Return the configured model id, or None when ASSISTANT_VIDEO_MODEL names no known model."""
    value = environ.get(MODEL_ENV, "") or DEFAULT_MODEL
    return value if value in MODELS else None


def flag_enabled(environ):
    """Read the opt-in flag; only exactly "1" turns video generation on."""
    return environ.get(FLAG, "0") == "1"


def frame_count(seconds, fps):
    """Return the clip's frame count: seconds * fps + 1 (Wan clips have 4k+1 frames)."""
    return seconds * fps + 1


def parse_event(line):
    """Decode one worker stdout line: ("progress", phase, step, total) or ("receipt", value)."""
    if len(line) > LINE_BYTES:
        raise GenerationError("video_output_invalid")
    try:
        value = json.loads(line)
    except ValueError:
        raise GenerationError("video_output_invalid") from None
    if not isinstance(value, dict):
        raise GenerationError("video_output_invalid")
    if value.get("event") != "progress":
        return ("receipt", value)
    keys = set(value)
    if keys not in ({"event", "phase"}, {"event", "phase", "step", "total"}):
        raise GenerationError("video_output_invalid")
    if value["phase"] not in WORKER_PHASES:
        raise GenerationError("video_output_invalid")
    step, total = value.get("step"), value.get("total")
    if step is not None and (
        type(step) is not int or type(total) is not int or not 0 <= step <= total
    ):
        raise GenerationError("video_output_invalid")
    return ("progress", value["phase"], step, total)


def parse_receipt(value, returncode, body, device):
    """Accept one exact success receipt, map finite worker failures, refuse everything else."""
    if value is None:
        raise GenerationError("video_worker_failed")
    if value.get("ok") is False:
        code = value.get("code")
        if set(value) == {"ok", "code"} and code in WORKER_CODES:
            raise GenerationError(code)
        raise GenerationError("video_worker_failed")
    if (
        value.get("ok") is not True
        or set(value) != RECEIPT_KEYS
        or returncode != 0
        or value["device"] != device
        or any(type(value[key]) is not int or value[key] < 0 for key in RECEIPT_INTS)
        or any(not finite(value[key], 0, 1e7) for key in RECEIPT_SECONDS)
        or any(
            value[key] != body[key]
            for key in ("width", "height", "frames", "fps", "steps")
        )
        or value["high_steps"] + value["low_steps"] != body["steps"]
        or min(value["high_steps"], value["low_steps"]) < 1
    ):
        raise GenerationError("video_output_invalid")
    return value


def read_receipt(path):
    """Return the receipt in a job's bounded receipt.jsonl, or None when the worker wrote none."""
    try:
        if not regular_file(path, 0, STDOUT_BYTES):
            raise GenerationError("video_output_invalid")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(STDOUT_BYTES + 1)
    except OSError:
        raise GenerationError("video_output_invalid") from None
    if len(raw) > STDOUT_BYTES:
        raise GenerationError("video_output_invalid")
    receipt = None
    for line in raw.splitlines():
        event = parse_event(line)
        if receipt is not None:
            raise GenerationError("video_output_invalid")
        if event[0] == "receipt":
            receipt = event[1]
    return receipt


def write_private(path, data):
    """Write bytes to a new 0600 file in the job directory without following links."""
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)


def frames_ready(path, expected):
    """Check the worker's frame file is a regular non-symlink file of exactly the expected size."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == expected


async def draw_picture(image_backend, request, inputs=()):
    """Draw or edit one picture of a clip of several shots; return (PNG bytes, model id)."""
    try:
        if inputs:
            result = await image_backend.generate(request, inputs=inputs)
        else:
            result = await image_backend.generate(request)
    except GenerationError as error:
        LOGGER.warning("clip_picture_refused image_code=%s", error.code)
        raise GenerationError(
            "video_busy" if error.code == "image_busy" else "video_first_frame_failed"
        ) from None
    except asyncio.CancelledError:
        raise
    except Exception:
        raise GenerationError("video_first_frame_failed") from None
    if (
        type(result) is not GeneratedMedia
        or result.mime_type != "image/png"
        or not 1 <= len(result.content) <= MAX_FIRST_FRAME_BYTES
    ):
        raise GenerationError("video_first_frame_failed")
    return result.content, str(result.model_id)[:64]


def picture_reference(picture):
    """Return a drawn picture as the reference input of an edit."""
    return ResolvedInput(
        "reference",
        str(uuid4()),
        "image/png",
        hashlib.sha256(picture).hexdigest(),
        picture,
    )


async def wait_group_gone(child, seconds=GROUP_EXIT_SECONDS):
    """After a kill, wait (bounded) until no process of the worker's group is left.

    uv runs the Python worker as its own child, which holds the CUDA context; reaping uv alone
    does not prove the GPU memory is free before the lease and the exclusive grant are returned.
    """
    if child is None:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        try:
            os.killpg(child.pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        await asyncio.sleep(0.05)
    LOGGER.warning("video_worker_group_still_alive")


class WanVideoBackend:
    """Generate one labelled MP4 per job with the pinned Wan2.2-I2V-A14B experts in an isolated uv worker."""

    kinds = ("video",)
    # The CORE prompt step writes one English paragraph (media_prompt target "video").
    prompt_language = "en"
    prompt_words = 200
    # The host broker's job kind and approved wall time: the job manager runs this kind only as
    # an exclusive job behind the owner's approval card, never through generate().
    exclusive_kind = "video"
    exclusive_seconds = EXCLUSIVE_SECONDS

    def __init__(
        self,
        *,
        environ=None,
        config_dir=CONFIG_DIR,
        models_root=MODELS_ROOT,
        worker=WORKER,
        lock=WORKER_LOCK,
        root=ROOT,
        which=shutil.which,
        gpu_probe=None,
        spawn=None,
        memory_probe=None,
        disk_probe=None,
        gpu_coordinator=None,
        exclusive_broker=None,
        image_backend=None,
        mux=None,
        work_root=None,
        label=True,
        labeler=None,
        randbelow=secrets.randbelow,
        mux_tools=mux_tools_present,
    ):
        """Bind host-fixed paths and injectable seams; nothing is started or loaded here.

        ``image_backend`` makes the text-to-video first frame (None: only image to video);
        ``exclusive_broker`` is the INFRA-4 seam (acquire(kind) -> grant | None, release(grant));
        ``gpu_coordinator`` is the voice admission's non-blocking GPU lease.
        """
        self.environ = os.environ if environ is None else environ
        self.config_dir, self.models_root = Path(config_dir), Path(models_root)
        self.worker, self.lock_file, self.root = Path(worker), Path(lock), Path(root)
        self.which = which
        self.gpu_probe = gpu_probe if gpu_probe is not None else self.probe_gpus
        self.spawn = spawn if spawn is not None else asyncio.create_subprocess_exec
        self.memory_probe = (
            memory_probe if memory_probe is not None else available_memory_mib
        )
        self.disk_probe = disk_probe if disk_probe is not None else self.free_bytes
        self.gpu_coordinator = gpu_coordinator
        self.exclusive_broker = exclusive_broker
        self.image_backend = image_backend
        self.mux = mux
        self.work_root = work_root
        self.label = label
        self.labeler = labeler
        self.randbelow = randbelow
        self.mux_tools = mux_tools
        self.admission = asyncio.Lock()
        self.late_releases = set()

    def timeout_seconds(self, kind="video"):
        """Return the whole-job bound the job manager applies (the kind's 2400 s)."""
        return KIND_LIMITS["video"].max_job_seconds

    def path(self):
        """Return the PATH the worker and probes receive."""
        return self.environ.get("PATH", "/usr/bin:/bin")

    def uv(self):
        """Resolve uv on the app's PATH, or None."""
        return self.which("uv", path=self.path())

    def config(self):
        """Load the selected pinned config; raise ConfigError (or return None for an unknown id)."""
        model_id = model_choice(self.environ)
        if model_id is None:
            return None
        return load_config(self.config_dir / MODELS[model_id], model_id)

    def find_files(self, config):
        """Resolve the pinned files in the model store (ADR-226 §16), then under models/."""
        for root in (store_root(self.environ), self.models_root):
            dirs = None if root is None else resolve_files(config, root)
            if dirs is not None:
                return dirs
        return None

    def readiness(self):
        """Report the first unmet prerequisite as a finite reason, or "configured"."""
        reason = None
        if not flag_enabled(self.environ):
            reason = "video_generation_disabled"
        elif model_choice(self.environ) is None:
            reason = "video_model_unknown"
        else:
            try:
                config = self.config()
            except ConfigError:
                config, reason = None, "video_config_invalid"
            if reason is None and self.find_files(config) is None:
                reason = "video_weights_missing"
            elif reason is None and not worker_present(self.worker, self.lock_file):
                reason = "video_worker_missing"
            elif reason is None and not self.mux_tools():
                reason = "video_mux_unavailable"
            elif reason is None and not self.uv():
                reason = "uv_missing"
        if reason is None:
            return VideoReadiness(True, "configured")
        return VideoReadiness(False, reason)

    def media_work_root(self):
        """Return the media job directory (ASSISTANT_MEDIA_JOB_DIR or ~/.cache/aevra/media-jobs)."""
        if self.work_root is not None:
            return Path(self.work_root)
        from src.infrastructure.media_mux import default_work_root

        return default_work_root(self.environ)

    @staticmethod
    def free_bytes(path):
        """Return the free bytes of the filesystem holding path or its nearest existing parent."""
        from src.infrastructure.media_mux import free_bytes_near

        return free_bytes_near(path)

    async def probe_gpus(self):
        """Read per-GPU free memory from nvidia-smi; any failure means no usable GPU."""
        command = self.which("nvidia-smi", path=self.path())
        if not command:
            return []
        child = work = None
        try:
            child = await self.spawn(
                command,
                "--query-gpu=index,memory.free",
                "--format=csv,noheader,nounits",
                env=dict(PATH=self.path(), LANG="C.UTF-8"),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            work = asyncio.ensure_future(read_bounded(child.stdout, PROBE_BYTES))
            stdout = await asyncio.wait_for(asyncio.shield(work), PROBE_SECONDS)
            await asyncio.wait_for(child.wait(), PROBE_SECONDS)
            if child.returncode != 0 or len(stdout) > PROBE_BYTES:
                return []
            return parse_gpus(stdout.decode("ascii", "replace"))
        except (OSError, TimeoutError, asyncio.TimeoutError, ValueError):
            LOGGER.warning("video_gpu_probe_failed")
            return []
        finally:
            kill_group(child)
            await reap(child, work)

    def check_request(self, request, config, inputs):
        """Refuse anything outside the measured envelope; return (frames, first-frame input or None)."""
        envelope = config.envelope
        frames = []
        for item in inputs:
            if item.role != "first_frame":
                raise GenerationError("video_request_invalid")
            frames.append(item)
        if (
            not isinstance(request, GenerationRequest)
            or request.kind != "video"
            or (request.width, request.height) not in config.sizes()
            or request.fps != envelope["fps"]
            or request.seconds is None
            or request.seconds > envelope["max_seconds"]
            or len(frames) > 1
            or len(frames) != len(request.inputs)
            or request.prompt is None
        ):
            raise GenerationError("video_request_invalid")
        count = frame_count(request.seconds, request.fps)
        if (count - 1) % 4:
            raise GenerationError("video_request_invalid")
        return count, (frames[0] if frames else None)

    def report(self, progress, phase, step=None, total=None):
        """Forward one progress event; a failing sink never fails the job."""
        if progress is None:
            return
        try:
            progress(phase, step, total)
        except Exception:
            LOGGER.warning("video_progress_sink_failed")

    async def first_frame(self, request, config, seed, progress):
        """Return (PNG bytes, image model) of the text-to-video first frame from the image backend."""
        size = config.first_frame_size(request.width, request.height)
        self.report(progress, "first_frame")
        try:
            image_request = GenerationRequest(
                kind="image",
                prompt=request.prompt,
                width=size[0],
                height=size[1],
                seed=seed,
            )
            result = await self.image_backend.generate(image_request)
        except GenerationError as error:
            LOGGER.warning("video_first_frame_refused image_code=%s", error.code)
            if error.code == "image_busy":
                raise GenerationError("video_busy") from None
            raise GenerationError("video_first_frame_failed") from None
        except asyncio.CancelledError:
            raise
        except Exception:
            raise GenerationError("video_first_frame_failed") from None
        if (
            type(result) is not GeneratedMedia
            or result.mime_type != "image/png"
            or type(result.content) is not bytes
            or not 1 <= len(result.content) <= MAX_FIRST_FRAME_BYTES
        ):
            raise GenerationError("video_first_frame_failed")
        return result.content, str(result.model_id)[:64]

    async def release_grant(self, grant):
        """Return an exclusive grant to the broker; a broker failure is logged, not raised."""
        if grant is None:
            return
        try:
            await asyncio.wait_for(self.exclusive_broker.release(grant), 30)
            LOGGER.info("video_gpu_exclusive_released")
        except TimeoutError:
            LOGGER.error("video_gpu_exclusive_release_failed reason=timeout")
        except Exception:
            LOGGER.error("video_gpu_exclusive_release_failed")

    def release_late_grant(self, task):
        """Release a grant that arrived after its caller was cancelled."""
        if task.cancelled() or task.exception() is not None or task.result() is None:
            return
        LOGGER.info("video_gpu_exclusive_late_grant_released")
        late = asyncio.ensure_future(self.release_grant(task.result()))
        self.late_releases.add(late)
        late.add_done_callback(self.late_releases.discard)

    async def acquire_grant(self):
        """Ask the broker for an exclusive grant without ever losing one to a cancellation."""
        task = asyncio.ensure_future(self.exclusive_broker.acquire("video"))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(self.release_late_grant)
            raise

    def release_lease(self, lease):
        """Return a held voice-coordinator lease; a coordinator failure is logged, not raised."""
        if lease is None:
            return
        try:
            self.gpu_coordinator.release_image_lease(lease)
            LOGGER.info("video_gpu_lease_released")
        except Exception:
            LOGGER.error("video_gpu_lease_release_failed")

    async def hold_gpu(self, config):
        """Take the exclusive grant (if a broker is wired) and the voice lease, then check room.

        Returns (gpu index, free MiB, lease, grant). Raises video_exclusive_required (CORE still
        resident: too little free VRAM, or the broker refused), video_busy (voice holds the GPU)
        or video_memory_insufficient. Anything held is returned before a refusal leaves here.
        """
        lease = grant = None
        try:
            if self.exclusive_broker is not None:
                grant = await self.acquire_grant()
                if grant is None:
                    raise GenerationError("video_exclusive_required")
                LOGGER.info("video_gpu_exclusive_granted")
            if self.gpu_coordinator is not None:
                lease = self.gpu_coordinator.try_image_lease()
                if lease is None:
                    raise GenerationError("video_busy")
            gpus = await self.gpu_probe()
            if not gpus:
                raise GenerationError("video_exclusive_required")
            index, free = max(gpus, key=lambda item: (item[1], -item[0]))
            if free < config.envelope["min_free_vram_mib"]:
                LOGGER.warning(
                    "video_generation_refused reason=vram free_mib=%d need_mib=%d",
                    free,
                    config.envelope["min_free_vram_mib"],
                )
                raise GenerationError("video_exclusive_required")
            available = self.memory_probe()
            if available is None or available < config.envelope["min_available_mib"]:
                LOGGER.warning(
                    "video_generation_refused reason=memory available_mib=%s", available
                )
                raise GenerationError("video_memory_insufficient")
            return index, free, lease, grant
        except BaseException:
            self.release_lease(lease)
            if grant is not None:
                await join_task(asyncio.ensure_future(self.release_grant(grant)))
            raise

    def child_env(self, gpu_index, workdir):
        """Build the worker's minimal environment: offline, frozen, no proxies or credentials."""
        home = self.environ.get("HOME") or str(Path.home())
        return dict(
            PATH=self.path(),
            HOME=home,
            LANG="C.UTF-8",
            TMPDIR=str(workdir),
            UV_CACHE_DIR=str(Path(home) / ".cache/uv"),
            UV_PYTHON_DOWNLOADS="never",
            UV_OFFLINE="1",
            UV_FROZEN="1",
            UV_NO_PROGRESS="1",
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            HF_HUB_DISABLE_TELEMETRY="1",
            HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
            HF_HOME=str(Path(workdir) / "hf"),
            PYTHONDONTWRITEBYTECODE="1",
            OMP_NUM_THREADS="4",
            MKL_NUM_THREADS="4",
            PYTORCH_CUDA_ALLOC_CONF="expandable_segments:True",
            CUDA_DEVICE_ORDER="PCI_BUS_ID",
            CUDA_VISIBLE_DEVICES=str(gpu_index),
        )

    def argv(self, command, dirs, config, first_frames, frames_out):
        """Return the fixed worker command line; only host-chosen paths appear in it.

        ``first_frames`` is one path, or one per shot in order.
        """
        if not isinstance(first_frames, (list, tuple)):
            first_frames = (first_frames,)
        role = {
            name: str(dirs[component] / relative)
            for name, (component, relative) in config.roles.items()
        }
        return (
            command,
            "run",
            "--offline",
            "--frozen",
            "--script",
            str(self.worker),
            "--base-dir",
            str(dirs["base"]),
            "--high-noise",
            role["high_noise"],
            "--low-noise",
            role["low_noise"],
            "--high-lora",
            role["high_lora"],
            "--low-lora",
            role["low_lora"],
            *(part for path in first_frames for part in ("--first-frame", str(path))),
            "--frames-out",
            str(frames_out),
            "--device",
            "cuda",
        )

    @staticmethod
    def fixed_sampling(config):
        """Return the host-fixed sampling fields of every worker request."""
        sampling = config.sampling
        return dict(
            steps=sampling["steps"],
            guidance=sampling["guidance"],
            shift=sampling["shift"],
            sigmas=list(sampling["sigmas"]),
            boundary_ratio=sampling["boundary_ratio"],
            max_sequence_length=sampling["max_sequence_length"],
        )

    def request_body(self, request, config, frames, seed):
        """Build the exact worker request with host-fixed sampling the user cannot set."""
        return dict(
            self.fixed_sampling(config),
            prompt=request.prompt,
            width=request.width,
            height=request.height,
            frames=frames,
            fps=request.fps,
            seed=seed,
        )

    def shots_body(self, config, width, height, shots):
        """Build the worker request of a clip of several shots; refuse one outside the envelope.

        ``shots`` are {"prompt", "frames", "seed"} rows. The app and scripts/video_job_run.py
        both build it, so the host accepts exactly what the app may write.
        """
        envelope = config.envelope
        longest = frame_count(envelope["max_seconds"], envelope["fps"])
        rows = list(shots) if type(shots) in (list, tuple) else []
        if (
            (width, height) not in config.sizes()
            or not 1 <= len(rows) <= MAX_SHOTS
            or any(
                type(row) is not dict
                or set(row) != {"prompt", "frames", "seed"}
                or type(row["prompt"]) is not str
                or not 1 <= len(row["prompt"].strip())
                or len(row["prompt"]) > MAX_SHOT_PROMPT_CHARS
                or type(row["frames"]) is not int
                or not 5 <= row["frames"] <= longest
                or (row["frames"] - 1) % 4
                or type(row["seed"]) is not int
                or not 0 <= row["seed"] < 2**32
                for row in rows
            )
            or sum(row["frames"] for row in rows) > MAX_SHOT_FRAMES_TOTAL
        ):
            raise GenerationError("video_request_invalid")
        return dict(
            self.fixed_sampling(config),
            width=width,
            height=height,
            fps=envelope["fps"],
            frames=sum(row["frames"] for row in rows),
            shots=[dict(row) for row in rows],
        )

    async def exchange(self, child, body, progress):
        """Send the request, stream progress lines, return the receipt and wait for the exit."""
        try:
            child.stdin.write(body)
            await child.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                child.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
        receipt, total = None, 0
        while True:
            try:
                line = await child.stdout.readline()
            except ValueError:
                # A line past the stream limit.
                raise GenerationError("video_output_invalid") from None
            if not line:
                break
            total += len(line)
            if total > STDOUT_BYTES:
                raise GenerationError("video_output_invalid")
            event = parse_event(line)
            if event[0] == "progress":
                if receipt is not None:
                    raise GenerationError("video_output_invalid")
                self.report(progress, *event[1:])
                continue
            if receipt is not None:
                raise GenerationError("video_output_invalid")
            receipt = event[1]
        await child.wait()
        return receipt

    async def run_worker(self, argv, env, body, timeout, progress):
        """Run one worker under its bound; kill and reap its process group on any exit."""
        child = work = None
        launch = asyncio.ensure_future(
            self.spawn(
                *argv,
                cwd=str(self.root),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        )
        try:
            try:
                child = await asyncio.shield(launch)
            except asyncio.CancelledError:
                child = await join_task(launch)
                raise
            work = asyncio.ensure_future(self.exchange(child, body, progress))
            try:
                receipt = await asyncio.wait_for(asyncio.shield(work), timeout)
            except (TimeoutError, asyncio.TimeoutError):
                raise GenerationError("video_timeout") from None
            return receipt, child.returncode
        except OSError:
            raise GenerationError("video_worker_failed") from None
        finally:
            kill_group(child)
            await reap(child, work)
            # Shielded like the other joins so repeated cancellation cannot skip it.
            await join_task(asyncio.ensure_future(wait_group_gone(child)))

    def check_disk(self, root, frames_bytes):
        """Refuse when root's filesystem lacks the disk floor plus this job's frames."""
        try:
            free = self.disk_probe(root)
        except OSError:
            free = 0
        if free < DISK_FLOOR_BYTES + 2 * frames_bytes:
            LOGGER.warning("video_generation_refused reason=disk")
            raise GenerationError("video_disk_insufficient")

    def check_work_root(self, frames_bytes):
        """Return the media work root once it is private and has room for this job."""
        from src.infrastructure.media_mux import MediaMuxError, private_dir

        root = self.media_work_root()
        try:
            descriptor = private_dir(root)
        except MediaMuxError:
            LOGGER.warning("video_generation_refused reason=workdir")
            raise GenerationError("video_workdir_unavailable") from None
        os.close(descriptor)
        self.check_disk(root, frames_bytes)
        return root

    def make_job_dir(self, frames_bytes):
        """Create a private job directory under the media work root after the disk floor check."""
        root = self.check_work_root(frames_bytes)
        workdir = Path(tempfile.mkdtemp(prefix="video-", dir=root))
        os.chmod(workdir, 0o700)
        return workdir

    async def label_frames(self, path, width, height, frames):
        """Paint the AI label on every raw frame off the event loop; the write is joined on cancel."""
        labeler = self.labeler
        if labeler is None:
            from src.infrastructure.media_label import label_raw_frames as labeler
        task = asyncio.ensure_future(
            asyncio.to_thread(labeler, path, width, height, frames)
        )
        try:
            count = await join_task(task)
        except ValueError:
            raise GenerationError("video_output_invalid") from None
        if count != frames:
            raise GenerationError("video_output_invalid")

    async def encode(
        self,
        frames_path,
        request,
        config,
        frames,
        *,
        audio=None,
        subtitles=None,
        music=None,
    ):
        """Mux the raw frames into a validated MP4 in the FFmpeg sandbox; return (bytes, receipt).

        ``audio`` (WAV) and ``subtitles`` (ASS) are host-written files of a spoken clip;
        ``music`` is the WAV of its background music, which is written next to the frames.
        """
        from src.infrastructure.media_mux import MediaMux, MediaMuxError, MuxSpec

        mux = self.mux if self.mux is not None else MediaMux(self.media_work_root())
        spec = MuxSpec(
            width=request.width,
            height=request.height,
            fps=request.fps,
            frames=frames,
            audio=audio is not None,
            subtitles=subtitles is not None,
            music=music is not None,
            # The AI comment rides with the painted label (mode visible); off writes none and
            # metadata leaves the disclosure to the review hook (ADR-227 §7).
            comment=f"AI-generated by Aevra {config.model_id}@{config.revision[:12]}"
            if self.label
            else "",
        )
        files = [] if subtitles is None and music is None else [subtitles]
        if music is not None:
            files.append(frames_path.parent / MUSIC_NAME)
            write_private(files[-1], music)
        try:
            result = await mux.mux(frames_path, audio, spec, *files)
        except MediaMuxError as error:
            LOGGER.warning("video_mux_refused code=%s", error.code)
            if error.code == "media_disk_insufficient":
                raise GenerationError("video_disk_insufficient") from None
            raise GenerationError("video_mux_failed") from None
        return result.content, result.receipt

    async def plan(self, request, inputs=()):
        """Check the request, the pinned files, uv and the first-frame source; draw nothing yet."""
        try:
            config = self.config()
        except ConfigError:
            config = None
        if config is None:
            raise GenerationError("video_unavailable")
        frames, frame_input = self.check_request(request, config, inputs)
        if frame_input is None and (
            self.image_backend is None
            or config.first_frame_size(request.width, request.height) is None
        ):
            raise GenerationError("video_first_frame_unavailable")
        dirs = await asyncio.to_thread(self.find_files, config)
        if dirs is None:
            LOGGER.warning("video_generation_refused reason=video_weights_missing")
            raise GenerationError("video_unavailable")
        command = self.uv()
        if not command:
            raise GenerationError("video_unavailable")
        return VideoPlan(
            request=request,
            config=config,
            dirs=dirs,
            command=command,
            frames=frames,
            seed=request.seed if request.seed is not None else self.randbelow(2**32),
            mode="t2v" if frame_input is None else "i2v",
            picture=None if frame_input is None else frame_input.content,
        )

    async def exclusive_plan(self, request, inputs, job_root):
        """Plan a job for the host broker; every refusal known before drawing leaves here."""
        readiness = await asyncio.to_thread(self.readiness)
        if not readiness.ready:
            LOGGER.warning("video_generation_refused reason=%s", readiness.reason)
            raise GenerationError("video_unavailable")
        plan = await self.plan(request, inputs)
        # The frames are written under job_root and muxed under the media work root.
        self.check_disk(job_root, plan.frames_bytes)
        self.check_work_root(plan.frames_bytes)
        return plan

    async def with_first_frame(self, plan, progress=None):
        """Return the plan with its first frame, drawn by the image backend for text to video."""
        if plan.picture is not None:
            return plan
        picture, image_model = await self.first_frame(
            plan.request, plan.config, plan.seed, progress
        )
        return replace(plan, picture=picture, image_model=image_model)

    def body(self, plan):
        """Return the exact worker request of a plan."""
        return self.request_body(plan.request, plan.config, plan.frames, plan.seed)

    def write_inputs(self, plan, job_dir):
        """Write the first frame and the worker request into a private job directory."""
        write_private(job_dir / JOB_FIRST_FRAME, plan.picture)
        write_private(
            job_dir / JOB_REQUEST,
            json.dumps(self.body(plan), ensure_ascii=False).encode("utf-8"),
        )

    async def finish(self, plan, job_dir, progress=None):
        """Build the MP4 from the job directory of a worker that exited with success."""
        receipt = self.check_receipt(job_dir / JOB_RECEIPT, self.body(plan))
        return await self.package(plan, receipt, job_dir / JOB_FRAMES, progress)

    def check_receipt(self, path, body):
        """Accept the exact success receipt of this request, else raise its finite failure."""
        return parse_receipt(read_receipt(path), 0, body, "cuda")

    @staticmethod
    def failure_code(job_dir):
        """Return the finite code a failed worker or its host wrapper left, or None."""
        try:
            receipt = read_receipt(job_dir / JOB_RECEIPT)
        except GenerationError:
            return None
        code = receipt.get("code") if receipt is not None else None
        return code if isinstance(code, str) and code in CODES else None

    def offer(self):
        """Return the sizes, longest clip and frame rate a request may ask for."""
        envelope = self.config().envelope
        return dict(
            sizes=[list(size) for size in envelope["sizes"]],
            seconds=envelope["max_seconds"],
            fps=envelope["fps"],
        )

    async def package(self, plan, receipt, frames_path, progress):
        """Check, label and mux the raw frames; return the media with its run details."""
        request, frames = plan.request, plan.frames
        if not frames_ready(frames_path, plan.frames_bytes):
            raise GenerationError("video_output_invalid")
        if self.label:
            await self.label_frames(frames_path, request.width, request.height, frames)
        self.report(progress, "muxing")
        loop = asyncio.get_running_loop()
        started = loop.time()
        content, mux_receipt = await self.encode(
            frames_path, request, plan.config, frames, music=plan.music
        )
        details = dict(
            width=request.width,
            height=request.height,
            frames=frames,
            fps=request.fps,
            duration_seconds=round(frames / request.fps, 4),
            mode=plan.mode,
            steps=plan.config.sampling["steps"],
            seed=plan.seed,
            device="cuda",
            seconds=round(float(receipt["seconds"]), 3),
            mux_seconds=round(loop.time() - started, 3),
            ai_label=bool(self.label),
            peak_cuda_reserved_mib=receipt["peak_cuda_reserved_mib"],
            peak_rss_mib=receipt["peak_rss_mib"],
            mp4_bytes=int(mux_receipt.get("bytes", len(content))),
        )
        if plan.image_model is not None:
            details["first_frame_model"] = plan.image_model
        return GeneratedMedia(
            content,
            "video/mp4",
            plan.config.model_id,
            plan.config.revision,
            details=details,
        )

    async def run_job(self, request, inputs, progress):
        """Prepare the first frame, hold the GPU, run the worker, label and mux; return the media."""
        plan = await self.plan(request, inputs)
        config = plan.config
        workdir = self.make_job_dir(plan.frames_bytes)
        loop = asyncio.get_running_loop()
        started = loop.time()
        code = "video_worker_failed"
        try:
            plan = await self.with_first_frame(plan, progress)
            write_private(workdir / JOB_FIRST_FRAME, plan.picture)
            body = self.body(plan)
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            index, free, lease, grant = await self.hold_gpu(config)
            LOGGER.info(
                "video_generation_started mode=%s gpu=%s free_mib=%d width=%d height=%d frames=%d steps=%d",
                plan.mode,
                index,
                free,
                request.width,
                request.height,
                plan.frames,
                body["steps"],
            )
            try:
                self.report(progress, "loading")
                stdout, returncode = await self.run_worker(
                    self.argv(
                        plan.command,
                        plan.dirs,
                        config,
                        workdir / JOB_FIRST_FRAME,
                        workdir / JOB_FRAMES,
                    ),
                    self.child_env(index, workdir),
                    encoded,
                    config.envelope["worker_seconds"],
                    progress,
                )
            finally:
                # The worker group is already killed and reaped here (run_worker's finally).
                self.release_lease(lease)
                if grant is not None:
                    await join_task(asyncio.ensure_future(self.release_grant(grant)))
            receipt = parse_receipt(stdout, returncode, body, "cuda")
            media = await self.package(plan, receipt, workdir / JOB_FRAMES, progress)
            code = "ok"
            return media
        except GenerationError as error:
            code = error.code
            raise
        except asyncio.CancelledError:
            code = "cancelled"
            raise
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            if workdir.exists():
                LOGGER.warning("video_job_cleanup_incomplete")
            LOGGER.info(
                "video_generation_finished code=%s mode=%s ms=%d",
                code,
                plan.mode,
                int((loop.time() - started) * 1000),
            )

    async def generate(self, request, *, inputs=(), progress=None):
        """Generate one verified MP4 or raise a finite GenerationError; cancellation kills the worker."""
        if not isinstance(request, GenerationRequest) or request.kind != "video":
            raise GenerationError("video_request_invalid")
        if self.admission.locked():
            raise GenerationError("video_busy")
        async with self.admission:
            readiness = self.readiness()
            if not readiness.ready:
                LOGGER.warning("video_generation_refused reason=%s", readiness.reason)
                raise GenerationError("video_unavailable")
            return await self.run_job(request, tuple(inputs), progress)


def create_video_backend(environ=None, **options):
    """Build the backend only when its readiness passes; otherwise return None and the reason.

    With ASSISTANT_VIDEO_GENERATION_ENABLED unset or 0 nothing is read besides the flag.
    """
    backend = WanVideoBackend(environ=environ, **options)
    readiness = backend.readiness()
    LOGGER.info(
        "video_generation_readiness ready=%s reason=%s",
        readiness.ready,
        readiness.reason,
    )
    return (backend if readiness.ready else None), readiness
