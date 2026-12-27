"""Run LatentSync 1.6 lip sync through a pinned audio.cpp build in a per-job bubblewrap sandbox (ADR-227 WP17).

Two modes share one pipeline:

- dub: the owner's face video (``face`` input, video/mp4) is re-synced to a voice;
- talk: the owner's face picture (``face`` input, image) first becomes a short Wan2.2 I2V clip of
  the person talking (the wired video backend, fixed English prompt or the job's translated
  prompt), which is then re-synced to the voice.

The voice is a WAV input (``audio``) or the job's ``speech_text`` read by the speech backend
(WP16, preset voice only). Both are normalized in the FFmpeg sandbox: the voice to 48 kHz mono
s16 WAV (at most 30 s) and the face to a silent 25 fps H.264 reference that fits 1280x720 without
upscaling and is trimmed to the voice. When the voice is longer than the reference, audio.cpp
repeats the reference forward and backward (ping-pong) up to the voice length (docs at the pinned
commit), so a 3 s talking clip covers 30 s of speech.

The audio.cpp CLI (built by scripts/build_audio_cpp.sh at the pinned commit, never at run time)
runs once per job inside bubblewrap: no network, no host environment, /usr, the build and the
GGUF read-only, inputs read-only under /in, a fresh writable /out, the NVIDIA device nodes only,
and kernel limits on CPU time, open files and file size. A timeout or a cancellation retires the
whole sandbox PID namespace before the GPU is handed back; the job directory under
ASSISTANT_MEDIA_JOB_DIR (never /tmp) is always removed. The raw frames are trimmed to the voice,
labelled ("AI", only with ASSISTANT_MEDIA_AI_LABEL=visible) and muxed with the voice into an MP4
that the review hook then checks.
Consent is required by the request schema and the prepare hook; logs carry codes and sizes only.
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
import struct
import tempfile
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from src.application.ports.media_generation import (
    KIND_LIMITS,
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.services.media_audio import wav_info
from src.infrastructure.image_generation import (
    available_memory_mib,
    join_task,
    regular_file,
)

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
MODELS_ROOT = ROOT / "models"
CONFIG_DIR = ROOT / "configs"
FLAG = "ASSISTANT_LIPSYNC_ENABLED"
MODEL_ENV = "ASSISTANT_LIPSYNC_MODEL"
DEFAULT_MODEL = "latentsync-1.6"
MODELS = {DEFAULT_MODEL: "lipsync-model-latentsync-1.6.json"}
MODEL_SUBDIRS = ("lipsync", "candidates/lipsync")
RUNTIME_DIR = Path(".cache") / "aevra" / "audio-cpp"
BUILD_RECEIPT = "BUILD.json"
MIB = 1024 * 1024
CONFIG_BYTES = 64 * 1024
RECEIPT_BYTES = 64 * 1024
METADATA_BYTES = 4096
REVISION = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DIR_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
DISK_FLOOR_BYTES = 42 * 1024**3
MAX_JOB_SECONDS = KIND_LIMITS["lipsync"].max_job_seconds
MAX_AUDIO_SECONDS = KIND_LIMITS["lipsync"].max_media_seconds
MIN_AUDIO_SECONDS = 0.5
FRAMES_NAME = "latentsync_video_rgb24.rgb"
METADATA_NAME = "latentsync_video.json"
METADATA_KEYS = frozenset({"format", "width", "height", "frames", "fps", "file"})
MUX_TOOLS = (
    "/usr/bin/bwrap",
    "/usr/bin/ffmpeg",
    "/usr/bin/ffprobe",
    "/usr/bin/prlimit",
)
SANDBOX_TMP_BYTES = 256 * MIB
OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
READINESS_REASONS = (
    "lipsync_disabled",
    "lipsync_model_unknown",
    "lipsync_config_invalid",
    "lipsync_weights_missing",
    "lipsync_runtime_missing",
    "lipsync_mux_unavailable",
)
CODES = frozenset(
    {
        "lipsync_unavailable",
        "lipsync_busy",
        "lipsync_request_invalid",
        "lipsync_consent_required",
        "lipsync_audio_invalid",
        "lipsync_audio_too_long",
        "lipsync_voice_unavailable",
        "lipsync_voice_failed",
        "lipsync_face_invalid",
        "lipsync_talk_unavailable",
        "lipsync_talk_failed",
        "lipsync_exclusive_required",
        "lipsync_gpu_unavailable",
        "lipsync_memory_insufficient",
        "lipsync_disk_insufficient",
        "lipsync_workdir_unavailable",
        "lipsync_worker_failed",
        "lipsync_timeout",
        "lipsync_output_invalid",
        "lipsync_mux_failed",
    }
)


class ConfigError(ValueError):
    """The pinned lip-sync config or the audio.cpp build receipt is absent or malformed."""


@dataclass(frozen=True)
class LipsyncConfig:
    """Hold one validated pinned lip-sync model: GGUF, audio.cpp build, request, talk and envelope."""

    model_id: str
    revision: str
    model: dict
    runtime: dict
    request: dict
    talk: dict
    envelope: dict


def finite(value, low, high):
    """Return whether value is a non-bool int or float within [low, high]."""
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and low <= value <= high
    )


def whole(value, low, high):
    """Return whether value is a non-bool int within [low, high]."""
    return type(value) is int and low <= value <= high


def check_model(item):
    """Validate the pinned GGUF entry: repository, full revision, directory, file, size, SHA-256."""
    if (
        not isinstance(item, dict)
        or set(item) != {"repository", "revision", "dir", "file", "bytes", "sha256"}
        or not isinstance(item["repository"], str)
        or "/" not in item["repository"]
        or not isinstance(item["revision"], str)
        or REVISION.fullmatch(item["revision"]) is None
        or not isinstance(item["dir"], str)
        or DIR_NAME.fullmatch(item["dir"]) is None
        or not isinstance(item["file"], str)
        or FILE_NAME.fullmatch(item["file"]) is None
        or not item["file"].endswith(".gguf")
        or not whole(item["bytes"], 1, 64 * 1024**3)
        or not isinstance(item["sha256"], str)
        or SHA256.fullmatch(item["sha256"]) is None
    ):
        raise ConfigError("model")


def check_runtime(item):
    """Validate the pinned audio.cpp source: repository, full commit, backend, arch and binary name."""
    if (
        not isinstance(item, dict)
        or set(item)
        != {"repository", "commit", "backend", "cuda_architectures", "binary"}
        or item["repository"] != "https://github.com/0xShug0/audio.cpp"
        or not isinstance(item["commit"], str)
        or REVISION.fullmatch(item["commit"]) is None
        or item["backend"] != "cuda"
        or not isinstance(item["cuda_architectures"], str)
        or re.fullmatch(r"[0-9]{2,3}", item["cuda_architectures"]) is None
        or item["binary"] != "audiocpp_cli"
    ):
        raise ConfigError("runtime")


def check_request_options(item):
    """Validate the host-fixed LatentSync request options the owner can never set."""
    if (
        not isinstance(item, dict)
        or set(item)
        != {
            "num_inference_steps",
            "guidance_scale",
            "cache_interval",
            "frames_per_chunk",
            "fps",
        }
        or not whole(item["num_inference_steps"], 1, 50)
        or not finite(item["guidance_scale"], 0.0, 5.0)
        or not whole(item["cache_interval"], 1, 10)
        or not whole(item["frames_per_chunk"], 1, 24)
        or item["fps"] != 25
        or type(item["fps"]) is not int
    ):
        raise ConfigError("request")


def check_talk(item):
    """Validate the talking-clip settings handed to the video backend in talk mode."""
    if not isinstance(item, dict) or set(item) != {"sizes", "seconds", "fps", "prompt"}:
        raise ConfigError("talk")
    sizes = item["sizes"]
    if not isinstance(sizes, list) or len(sizes) != 2:
        raise ConfigError("talk")
    for size in sizes:
        if (
            not isinstance(size, list)
            or len(size) != 2
            or any(not whole(side, 256, 1280) or side % 32 for side in size)
        ):
            raise ConfigError("talk")
    landscape, portrait = sizes
    if landscape[0] < landscape[1] or portrait[0] > portrait[1]:
        raise ConfigError("talk")
    if (
        not whole(item["seconds"], 1, 8)
        or not whole(item["fps"], 1, 24)
        or not isinstance(item["prompt"], str)
        or not 1 <= len(item["prompt"]) <= 1000
        or not item["prompt"].isascii()
    ):
        raise ConfigError("talk")


def check_envelope(item):
    """Validate the resource envelope: audio length, face size, VRAM, RAM, bound and threads."""
    keys = {
        "measured",
        "max_audio_seconds",
        "max_long_side",
        "max_short_side",
        "min_free_vram_mib",
        "min_available_mib",
        "worker_seconds",
        "threads",
    }
    if not isinstance(item, dict) or set(item) != keys:
        raise ConfigError("envelope")
    if (
        type(item["measured"]) is not bool
        or not whole(item["max_audio_seconds"], 1, MAX_AUDIO_SECONDS)
        or not whole(item["max_long_side"], 64, 1920)
        or not whole(item["max_short_side"], 64, 1080)
        or item["max_long_side"] % 2
        or item["max_short_side"] % 2
        or item["max_short_side"] > item["max_long_side"]
        or not whole(item["min_free_vram_mib"], 1, 65536)
        or not whole(item["min_available_mib"], 1, 131072)
        or not whole(item["worker_seconds"], 60, MAX_JOB_SECONDS - 300)
        or not whole(item["threads"], 1, 16)
    ):
        raise ConfigError("envelope")


def parse_config(value, model_id):
    """Validate a decoded config and return a LipsyncConfig; raise ConfigError otherwise."""
    if not isinstance(value, dict) or set(value) != {
        "schema",
        "model_id",
        "name",
        "license",
        "model",
        "runtime",
        "request",
        "talk",
        "envelope",
    }:
        raise ConfigError("keys")
    if value["schema"] != 1 or value["model_id"] != model_id:
        raise ConfigError("model_id")
    check_model(value["model"])
    check_runtime(value["runtime"])
    check_request_options(value["request"])
    check_talk(value["talk"])
    check_envelope(value["envelope"])
    revision = (
        f"{value['model']['revision'][:12]}+audiocpp-{value['runtime']['commit'][:12]}"
    )
    return LipsyncConfig(
        model_id,
        revision,
        value["model"],
        value["runtime"],
        value["request"],
        value["talk"],
        value["envelope"],
    )


def read_json(path, limit):
    """Read one small JSON file without following a symlink."""
    descriptor = os.open(path, OPEN_FLAGS)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 2 <= info.st_size <= limit:
            raise ValueError("json_file")
        return json.loads(stream.read(limit + 1))


def load_config(path, model_id):
    """Read and validate one pinned config file without following a symlink."""
    try:
        value = read_json(path, CONFIG_BYTES)
    except (OSError, ValueError):
        raise ConfigError("config_file") from None
    return parse_config(value, model_id)


def plain_dir(path):
    """Return whether path is a real directory reached without a final symlink."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def sha256_file(path, limit):
    """Hash a file opened without following links; refuse it when it is longer than limit."""
    digest, read = hashlib.sha256(), 0
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        while chunk := stream.read(8 * MIB):
            read += len(chunk)
            if read > limit:
                raise ValueError("file_too_long")
            digest.update(chunk)
    return digest.hexdigest()


def model_path(config, models_root, full=False, subdirs=MODEL_SUBDIRS):
    """Return the pinned GGUF under models/lipsync or models/candidates/lipsync, or None.

    The file must be a regular non-symlink file of exactly its pinned size, reached without
    symlinked directories; ``full`` also checks its SHA-256 (scripts/lipsync_model_verify.py).
    """
    entry = config.model
    root = Path(models_root)
    for subdir in subdirs:
        directory, ok = root, plain_dir(root)
        for part in (*subdir.split("/"), entry["dir"]):
            directory = directory / part
            ok = ok and plain_dir(directory)
        if not ok:
            continue
        path = directory / entry["file"]
        try:
            if not regular_file(path, entry["bytes"], entry["bytes"]):
                return None
            if full and sha256_file(path, entry["bytes"]) != entry["sha256"]:
                return None
        except (OSError, ValueError):
            return None
        return path
    return None


def runtime_root(config, environ):
    """Return the build directory of the pinned commit: ~/.cache/aevra/audio-cpp/<commit>."""
    home = environ.get("HOME") or str(Path.home())
    return Path(home) / RUNTIME_DIR / config.runtime["commit"]


def owner_only_writable(info):
    """Return whether a file or directory is owned by this user and not writable by others."""
    return info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o022


BUILD_KEYS = frozenset(
    {
        "schema",
        "repository",
        "commit",
        "backend",
        "cuda_architectures",
        "model_set",
        "build_type",
        "configure",
        "toolchain",
        "needed",
        "files",
    }
)
SONAME = re.compile(r"lib[A-Za-z0-9_+-]+(\.[A-Za-z0-9_+-]+)*\.so(\.[0-9]+)*")


def required_flags(config, model_set="latentsync"):
    """Return the configure flags a usable build must have been made with (see the build script)."""
    arch = config.runtime["cuda_architectures"]
    return (
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DCMAKE_CUDA_ARCHITECTURES={arch}-real",
        "-DENGINE_ENABLE_CUDA=ON",
        "-DAUDIOCPP_MODEL_SET=custom",
        f"-DAUDIOCPP_MODELS={model_set}",
        "-DAUDIOCPP_DEPLOYMENT_BUILD=ON",
        "-DAUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF",
    )


def check_build_details(value, config, model_set="latentsync"):
    """Validate the schema-2 build facts: build type, configure flags, toolchain and needed libraries."""
    configure, toolchain, needed = (
        value["configure"],
        value["toolchain"],
        value["needed"],
    )
    if (
        value["build_type"] != "Release"
        or not isinstance(configure, list)
        or not 1 <= len(configure) <= 64
        or any(
            not isinstance(flag, str) or not 1 <= len(flag) <= 256 or not flag.isascii()
            for flag in configure
        )
        or any(flag not in configure for flag in required_flags(config, model_set))
        or not isinstance(toolchain, dict)
        or set(toolchain) != {"cmake", "nvcc", "cxx"}
        or any(
            not isinstance(item, str) or not 1 <= len(item) <= 200
            for item in toolchain.values()
        )
        or not isinstance(needed, list)
        or not 1 <= len(needed) <= 64
        or any(
            not isinstance(name, str) or SONAME.fullmatch(name) is None
            for name in needed
        )
    ):
        raise ConfigError("build_details")


def parse_build(value, config, model_set="latentsync"):
    """Validate the build receipt scripts/build_audio_cpp.sh wrote (schema 2); return its file table."""
    runtime = config.runtime
    if (
        not isinstance(value, dict)
        or set(value) != BUILD_KEYS
        or value["schema"] != 2
        or value["repository"] != runtime["repository"]
        or value["commit"] != runtime["commit"]
        or value["backend"] != runtime["backend"]
        or value["cuda_architectures"] != runtime["cuda_architectures"]
        or value["model_set"] != model_set
    ):
        raise ConfigError("build")
    check_build_details(value, config, model_set)
    files = value["files"]
    if (
        not isinstance(files, dict)
        or runtime["binary"] not in files
        or not 1 <= len(files) <= 64
    ):
        raise ConfigError("build_files")
    for name, entry in files.items():
        if (
            not isinstance(name, str)
            or FILE_NAME.fullmatch(name) is None
            or not isinstance(entry, dict)
            or set(entry) != {"bytes", "sha256"}
            or not whole(entry["bytes"], 1, 4 * 1024**3)
            or not isinstance(entry["sha256"], str)
            or SHA256.fullmatch(entry["sha256"]) is None
        ):
            raise ConfigError("build_files")
    return files


def runtime_bin(config, root, full=False, model_set="latentsync"):
    """Return the verified bin/ directory of the pinned audio.cpp build, or None.

    BUILD.json must match the config's commit, backend and arch; bin/ must hold exactly the
    listed regular files (no symlinks, nothing extra), owned by this user, not writable by
    others, each of its recorded size and (``full``) SHA-256.
    """
    root = Path(root)
    try:
        if not plain_dir(root) or not owner_only_writable(os.lstat(root)):
            return None
        receipt = read_json(root / BUILD_RECEIPT, RECEIPT_BYTES)
        files = parse_build(receipt, config, model_set)
        directory = root / "bin"
        if not plain_dir(directory) or not owner_only_writable(os.lstat(directory)):
            return None
        present = {entry.name for entry in os.scandir(directory)}
        if present != set(files):
            return None
        for name, entry in files.items():
            path = directory / name
            info = os.lstat(path)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size != entry["bytes"]
                or not owner_only_writable(info)
            ):
                return None
            if full and sha256_file(path, entry["bytes"]) != entry["sha256"]:
                return None
        if not os.access(directory / config.runtime["binary"], os.X_OK):
            return None
        return directory
    except (OSError, ValueError):
        return None


def tools_present(paths=MUX_TOOLS):
    """Check the sandbox, FFmpeg and prlimit binaries are present."""
    return all(os.path.isfile(path) for path in paths)


def nvidia_devices(index):
    """Return the NVIDIA device nodes one job needs: the GPU, the control and the UVM nodes."""
    nodes = [f"/dev/nvidia{index}", "/dev/nvidiactl", "/dev/nvidia-uvm"]
    if not all(os.path.exists(node) for node in nodes):
        return None
    if os.path.exists("/dev/nvidia-uvm-tools"):
        nodes.append("/dev/nvidia-uvm-tools")
    return tuple(nodes)


def model_choice(environ):
    """Return the configured model id, or None when ASSISTANT_LIPSYNC_MODEL names no known model."""
    value = environ.get(MODEL_ENV, "") or DEFAULT_MODEL
    return value if value in MODELS else None


def flag_enabled(environ):
    """Read the opt-in flag; only exactly "1" turns lip sync on."""
    return environ.get(FLAG, "0") == "1"


def picture_size(content):
    """Return (width, height) of a PNG, JPEG or WEBP from its header, or None."""
    try:
        if content.startswith(b"\x89PNG\r\n\x1a\n") and content[12:16] == b"IHDR":
            return struct.unpack(">II", content[16:24])
        if content.startswith(b"\xff\xd8"):
            offset = 2
            while offset + 9 < len(content):
                if content[offset] != 0xFF:
                    return None
                marker = content[offset + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    offset += 2
                    continue
                size = struct.unpack(">H", content[offset + 2 : offset + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    height, width = struct.unpack(
                        ">HH", content[offset + 5 : offset + 9]
                    )
                    return width, height
                offset += 2 + size
            return None
        if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            chunk = content[12:16]
            if chunk == b"VP8 " and content[23:26] == b"\x9d\x01\x2a":
                width, height = struct.unpack("<HH", content[26:30])
                return width & 0x3FFF, height & 0x3FFF
            if chunk == b"VP8L" and content[20] == 0x2F:
                bits = int.from_bytes(content[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if chunk == b"VP8X":
                width = int.from_bytes(content[24:27], "little") + 1
                height = int.from_bytes(content[27:30], "little") + 1
                return width, height
    except (IndexError, struct.error):
        return None
    return None


def talk_size(picture, sizes):
    """Return the talking-clip size whose orientation matches the picture."""
    width, height = picture
    landscape, portrait = sizes
    return tuple(landscape if width >= height else portrait)


def frame_window(audio_seconds, fps, chunk):
    """Return (lowest, highest) frame counts audio.cpp may report for this voice length.

    The CLI's frame count follows the audio-feature windowing and can run past the voice by up
    to about one temporal chunk; it never falls short by more than one frame.
    """
    expected = audio_seconds * fps
    return max(1, math.floor(expected) - 1), math.ceil(expected) + chunk


def sandbox_prefix(
    *,
    bin_dir,
    model,
    devices,
    gpu_index,
    threads,
    cpu_seconds,
    max_file_bytes,
    binds=(),
    workdir="/tmp",
    model_target="/model/latentsync.gguf",
):
    """Return the bubblewrap + prlimit prefix that every audio.cpp run shares; only host paths appear.

    No network (--unshare-all), no host environment (--clearenv), read-only /usr, build and model,
    a 256 MiB tmpfs /tmp (the CLI unpacks the GGUF's embedded detector/landmark configs into
    /tmp/audiocpp-gguf), only the named NVIDIA device nodes, read-only /sys only when a GPU is
    bound (the CUDA driver reads PCI and NUMA topology there), and prlimit on CPU time, open files,
    file size and core dumps. ``gpu_index`` None hides every GPU (CUDA_VISIBLE_DEVICES empty).
    FFmpeg (spawned by name by the CLI to decode the reference) comes from /usr/bin on PATH.
    """
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
    ]
    for node in devices:
        command += ["--dev-bind", node, node]
    if devices:
        command += ["--ro-bind", "/sys", "/sys"]
    command += [
        "--size",
        str(SANDBOX_TMP_BYTES),
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(bin_dir),
        "/opt/audiocpp",
        "--ro-bind",
        str(model),
        model_target,
    ]
    for flag, source, target in binds:
        command += [flag, str(source), target]
    command += ["--chdir", workdir]
    environment = dict(
        PATH="/usr/bin",
        HOME="/tmp",
        LANG="C.UTF-8",
        LD_LIBRARY_PATH="/opt/audiocpp",
        CUDA_DEVICE_ORDER="PCI_BUS_ID",
        CUDA_VISIBLE_DEVICES="" if gpu_index is None else str(gpu_index),
        OMP_NUM_THREADS=str(threads),
    )
    for name, value in environment.items():
        command += ["--setenv", name, value]
    return command + [
        "--remount-ro",
        "/",
        "--",
        "/usr/bin/prlimit",
        f"--cpu={cpu_seconds}",
        "--nofile=256",
        f"--fsize={max_file_bytes}",
        "--core=0",
        "--",
        "/opt/audiocpp/audiocpp_cli",
    ]


def audiocpp_command(
    *,
    bin_dir,
    model,
    job_in,
    job_out,
    devices,
    gpu_index,
    threads,
    cpu_seconds,
    max_file_bytes,
    options,
    seed,
):
    """Return the fixed sandboxed command of one audio.cpp LatentSync job (flags read from the source).

    The pinned CLI (app/cli/main.cpp, docs/models/latentsync.md at the pinned commit) runs task
    ``gen`` (AudioGeneration, offline) for family ``latentsync``: ``--audio`` is the 16-bit WAV the
    CLI reads itself, ``reference_video_file`` is decoded by FFmpeg at ``fps``, every other request
    option is one of the spec's (num_inference_steps, guidance_scale, cache_interval,
    frames_per_chunk, fps, seed), and ``--out-dir`` receives latentsync_video.json and
    latentsync_video_rgb24.rgb (written as .tmp, then renamed). Inputs are read-only under /in and
    only /out is writable.
    """
    command = sandbox_prefix(
        bin_dir=bin_dir,
        model=model,
        devices=devices,
        gpu_index=gpu_index,
        threads=threads,
        cpu_seconds=cpu_seconds,
        max_file_bytes=max_file_bytes,
        binds=(("--ro-bind", job_in, "/in"), ("--bind", job_out, "/out")),
        workdir="/out",
    )
    command += [
        "--task",
        "gen",
        "--family",
        "latentsync",
        "--model",
        "/model/latentsync.gguf",
        "--backend",
        "cuda",
        "--threads",
        str(threads),
        "--audio",
        "/in/voice.wav",
        "--request-option",
        "reference_video_file=/in/face.mp4",
    ]
    for name in (
        "num_inference_steps",
        "guidance_scale",
        "cache_interval",
        "frames_per_chunk",
        "fps",
    ):
        command += ["--request-option", f"{name}={options[name]}"]
    command += ["--request-option", f"seed={seed}", "--out-dir", "/out"]
    return command


PROBES = {
    # Build facts only; returns before any registry, backend or model is touched.
    "version": ("--version",),
    # Reads the GGUF header and unpacks the embedded configs into /tmp; no weights, no backend.
    "inspect": (
        "--inspect",
        "--family",
        "latentsync",
        "--model",
        "/model/latentsync.gguf",
    ),
    # Lists the model loaders compiled in; no backend and no model.
    "loaders": ("--list-loaders",),
    # Opens the CUDA driver and lists devices (a CUDA context): exclusive GPU window only.
    "devices": ("--list-devices", "--json"),
}


def probe_command(*, bin_dir, model, kind, devices=(), gpu_index=None):
    """Return the sandboxed command of one short CLI probe (version, inspect or devices).

    ``version`` and ``inspect`` run with no device node and no visible GPU, so they never touch
    the GPU that CORE is using; ``devices`` binds the job's device nodes like a real job.
    """
    if kind not in PROBES or (kind == "devices") != bool(devices):
        raise ValueError("probe")
    return sandbox_prefix(
        bin_dir=bin_dir,
        model=model,
        devices=devices,
        gpu_index=gpu_index,
        threads=1,
        cpu_seconds=60,
        max_file_bytes=4 * MIB,
    ) + list(PROBES[kind])


GGUF_MAGIC = b"GGUF"
GGUF_HEADER_BYTES = 4 * MIB
GGUF_SCALARS = {
    0: "<B",
    1: "<b",
    2: "<H",
    3: "<h",
    4: "<I",
    5: "<i",
    6: "<f",
    7: "<?",
    10: "<Q",
    11: "<q",
    12: "<d",
}
GGUF_STRING, GGUF_ARRAY = 8, 9
LATENTSYNC_TENSOR_GROUPS = (
    "weights/face.mask",
    "weights/face.scrfd.",
    "weights/face.landmarks.",
    "weights/unet.",
    "weights/vae.encoder.",
    "weights/vae.decoder.",
    "weights/whisper.encoder.",
)
LATENTSYNC_EMBEDDED = ("detector_config.json", "landmark_config.json")


class GgufReader:
    """Read GGUF key/value metadata from a bounded header without loading any tensor data."""

    def __init__(self, data):
        self.data, self.offset = data, 0

    def take(self, size):
        if size < 0 or self.offset + size > len(self.data):
            raise ValueError("gguf_truncated")
        chunk = self.data[self.offset : self.offset + size]
        self.offset += size
        return chunk

    def scalar(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def string(self):
        return self.take(self.scalar("<Q")).decode("utf-8")

    def value(self, kind, depth=0):
        if kind == GGUF_STRING:
            return self.string()
        if kind in GGUF_SCALARS:
            return self.scalar(GGUF_SCALARS[kind])
        if kind != GGUF_ARRAY or depth:
            raise ValueError("gguf_type")
        inner, count = self.scalar("<I"), self.scalar("<Q")
        if count > len(self.data):
            raise ValueError("gguf_truncated")
        if inner != GGUF_STRING:
            # Numeric arrays (shapes, offsets, embedded bytes) are skipped, not decoded.
            if inner not in GGUF_SCALARS:
                raise ValueError("gguf_type")
            self.take(count * struct.calcsize(GGUF_SCALARS[inner]))
            return count
        return [self.string() for _ in range(count)]


def gguf_header(path, limit=GGUF_HEADER_BYTES):
    """Return (version, tensor count, metadata dict) from the first ``limit`` bytes of a GGUF.

    The file is opened without following a symlink; only the header is read (the LatentSync
    package's header is about 0.55 MB of its 2.1 GB). Raises ValueError on anything malformed.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("gguf_file")
        reader = GgufReader(stream.read(limit))
    try:
        if reader.take(4) != GGUF_MAGIC:
            raise ValueError("gguf_magic")
        version = reader.scalar("<I")
        tensors, pairs = reader.scalar("<Q"), reader.scalar("<Q")
        if version != 3 or pairs > 4096:
            raise ValueError("gguf_version")
        metadata = {}
        for _ in range(pairs):
            key = reader.string()
            metadata[key] = reader.value(reader.scalar("<I"))
    except (struct.error, UnicodeDecodeError):
        raise ValueError("gguf_header") from None
    return version, tensors, metadata


def check_latentsync_gguf(path):
    """Check the GGUF header is an audio.cpp LatentSync package with every part it needs inside.

    The package must embed the U-Net, the SD VAE encoder and decoder, the Whisper encoder, the
    SCRFD detector, the 106-point landmark net and the face mask, plus the detector and landmark
    configs; nothing else (no face detector, audio encoder or config) is fetched or read at run
    time. Returns a small summary dict; raises ValueError naming the first missing part.
    """
    version, tensors, metadata = gguf_header(path)
    if (
        metadata.get("general.architecture") != "audiocpp"
        or metadata.get("audiocpp.model_spec.family") != "latentsync"
    ):
        raise ValueError("gguf_family")
    names = metadata.get("audiocpp.tensor_names")
    embedded = metadata.get("audiocpp.embedded_files.names")
    if not isinstance(names, list) or len(names) != tensors:
        raise ValueError("gguf_tensor_names")
    groups = {}
    for prefix in LATENTSYNC_TENSOR_GROUPS:
        groups[prefix] = sum(
            name == prefix or name.startswith(prefix) for name in names
        )
        if not groups[prefix]:
            raise ValueError("gguf_missing_tensors")
    if not isinstance(embedded, list) or any(
        item not in embedded for item in LATENTSYNC_EMBEDDED
    ):
        raise ValueError("gguf_missing_configs")
    return dict(
        version=version,
        tensors=tensors,
        groups=groups,
        embedded=sorted(embedded),
        spec_version=metadata.get("audiocpp.model_spec.version"),
    )


def integral(value):
    """Return an int from a JSON number that is a whole value, else raise ValueError."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("number")
    if not math.isfinite(value) or value != int(value):
        raise ValueError("number")
    return int(value)


def parse_metadata(value, width, height, fps, window):
    """Accept the CLI's frame sidecar only when it matches the reference and the voice window."""
    if not isinstance(value, dict) or set(value) != METADATA_KEYS:
        raise GenerationError("lipsync_output_invalid")
    try:
        frames = integral(value["frames"])
        if (
            value["format"] != "rgb24"
            or value["file"] != FRAMES_NAME
            or integral(value["width"]) != width
            or integral(value["height"]) != height
            or integral(value["fps"]) != fps
            or not window[0] <= frames <= window[1]
        ):
            raise ValueError("metadata")
    except ValueError:
        raise GenerationError("lipsync_output_invalid") from None
    return frames


def write_private(path, data):
    """Write bytes to a new 0600 file without following links."""
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)


def trim_frames(path, frame_bytes, frames, keep):
    """Check the frame file is exactly ``frames`` frames, then cut it to the first ``keep``."""
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise GenerationError("lipsync_output_invalid") from None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size != frame_bytes * frames:
            raise GenerationError("lipsync_output_invalid")
        os.ftruncate(descriptor, frame_bytes * keep)
    finally:
        os.close(descriptor)


class LatentSyncLipsyncBackend:
    """Make one labelled lip-synced MP4 per job with the pinned LatentSync GGUF in a sandboxed audio.cpp."""

    kinds = ("lipsync",)
    # An optional prompt (talk mode) is one short English line (media_prompt target "lipsync").
    prompt_language = "en"
    prompt_words = 60

    def __init__(
        self,
        *,
        environ=None,
        config_dir=CONFIG_DIR,
        models_root=MODELS_ROOT,
        runtime_dir=None,
        gpu_probe=None,
        memory_probe=None,
        disk_probe=None,
        gpu_coordinator=None,
        exclusive_broker=None,
        video_backend=None,
        speech_backend=None,
        mux=None,
        work_root=None,
        label=True,
        labeler=None,
        devices=nvidia_devices,
        launcher=None,
        randbelow=secrets.randbelow,
        tools=tools_present,
    ):
        """Bind host-fixed paths and injectable seams; nothing is started or loaded here.

        ``video_backend`` makes the talking clip (None: dub mode only); ``speech_backend`` reads
        ``speech_text`` (None: WAV inputs only); ``exclusive_broker`` is the INFRA-4 seam and
        ``gpu_coordinator`` the voice admission's non-blocking GPU lease, as for video.
        """
        self.environ = os.environ if environ is None else environ
        self.config_dir, self.models_root = Path(config_dir), Path(models_root)
        self.runtime_dir = runtime_dir
        self.gpu_probe = gpu_probe
        self.memory_probe = (
            memory_probe if memory_probe is not None else available_memory_mib
        )
        self.disk_probe = disk_probe if disk_probe is not None else self.free_bytes
        self.gpu_coordinator = gpu_coordinator
        self.exclusive_broker = exclusive_broker
        self.video_backend = video_backend
        self.speech_backend = speech_backend
        self.mux = mux
        self.work_root = work_root
        self.label = label
        self.labeler = labeler
        self.devices = devices
        self.launcher = launcher
        self.randbelow = randbelow
        self.tools = tools
        self.admission = asyncio.Lock()
        self.late_releases = set()

    def timeout_seconds(self, kind="lipsync"):
        """Return the whole-job bound the job manager applies (the kind's 2400 s)."""
        return MAX_JOB_SECONDS

    def config(self):
        """Load the selected pinned config; raise ConfigError (or return None for an unknown id)."""
        model_id = model_choice(self.environ)
        if model_id is None:
            return None
        return load_config(self.config_dir / MODELS[model_id], model_id)

    def build_dir(self, config):
        """Return the audio.cpp build directory of the pinned commit."""
        if self.runtime_dir is not None:
            return Path(self.runtime_dir)
        return runtime_root(config, self.environ)

    def readiness(self):
        """Report the first unmet prerequisite as a finite reason, or "configured"."""
        if not flag_enabled(self.environ):
            return False, "lipsync_disabled"
        if model_choice(self.environ) is None:
            return False, "lipsync_model_unknown"
        try:
            config = self.config()
        except ConfigError:
            return False, "lipsync_config_invalid"
        if model_path(config, self.models_root) is None:
            return False, "lipsync_weights_missing"
        if runtime_bin(config, self.build_dir(config)) is None:
            return False, "lipsync_runtime_missing"
        if not self.tools():
            return False, "lipsync_mux_unavailable"
        return True, "configured"

    def media_work_root(self):
        """Return the media job directory (ASSISTANT_MEDIA_JOB_DIR or ~/.cache/aevra/media-jobs)."""
        if self.work_root is not None:
            return Path(self.work_root)
        from src.infrastructure.media_mux import default_work_root

        return default_work_root(self.environ)

    def media_mux(self, config):
        """Return the FFmpeg sandbox for this job (injected in tests)."""
        if self.mux is not None:
            return self.mux
        from src.infrastructure.media_mux import MediaMux

        return MediaMux(self.media_work_root(), threads=config.envelope["threads"])

    @staticmethod
    def free_bytes(path):
        """Return the free bytes of the filesystem holding path."""
        return shutil.disk_usage(path).free

    def report(self, progress, phase, step=None, total=None):
        """Forward one progress event; a failing sink never fails the job."""
        if progress is None:
            return
        try:
            progress(phase, step, total)
        except Exception:
            LOGGER.warning("lipsync_progress_sink_failed")

    def check_request(self, request, inputs):
        """Return (face input, audio input or None); refuse anything else before work starts."""
        if (
            not isinstance(request, GenerationRequest)
            or request.kind != "lipsync"
            or len(inputs) != len(request.inputs)
        ):
            raise GenerationError("lipsync_request_invalid")
        if request.consent is not True:
            raise GenerationError("lipsync_consent_required")
        faces = [item for item in inputs if item.role == "face"]
        voices = [item for item in inputs if item.role == "audio"]
        if (
            len(faces) != 1
            or len(faces) + len(voices) != len(inputs)
            or len(voices) > 1
            or (len(voices) == 1) == (request.speech_text is not None)
        ):
            raise GenerationError("lipsync_request_invalid")
        return faces[0], (voices[0] if voices else None)

    async def voice(self, request, audio, progress):
        """Return (WAV bytes, source) of the voice: the owner's WAV or the speech backend's reading."""
        if audio is not None:
            if audio.media_type != "audio/wav":
                raise GenerationError("lipsync_audio_invalid")
            return audio.content, "audio"
        if self.speech_backend is None:
            raise GenerationError("lipsync_voice_unavailable")
        self.report(progress, "synthesizing")
        try:
            result = await self.speech_backend.generate(
                GenerationRequest(kind="speech", speech_text=request.speech_text)
            )
        except GenerationError as error:
            LOGGER.warning("lipsync_voice_refused speech_code=%s", error.code)
            if error.code == "speech_busy":
                raise GenerationError("lipsync_busy") from None
            if error.code == "speech_too_long":
                raise GenerationError("lipsync_audio_too_long") from None
            raise GenerationError("lipsync_voice_failed") from None
        except asyncio.CancelledError:
            raise
        except Exception:
            raise GenerationError("lipsync_voice_failed") from None
        if (
            type(result) is not GeneratedMedia
            or result.mime_type != "audio/wav"
            or type(result.content) is not bytes
        ):
            raise GenerationError("lipsync_voice_failed")
        return result.content, "speech"

    async def normalize_voice(self, mux, content, config):
        """Measure and normalize the voice to 48 kHz mono s16 WAV; return (bytes, seconds)."""
        limit = config.envelope["max_audio_seconds"]
        try:
            info = wav_info(content)
        except ValueError:
            raise GenerationError("lipsync_audio_invalid") from None
        if info.duration > limit:
            raise GenerationError("lipsync_audio_too_long")
        if info.duration < MIN_AUDIO_SECONDS:
            raise GenerationError("lipsync_audio_invalid")
        from src.infrastructure.media_mux import MediaMuxError

        try:
            result = await mux.to_wav(
                content,
                sample_rate=48000,
                channels=1,
                max_seconds=min(limit, math.ceil(info.duration)),
            )
        except MediaMuxError as error:
            LOGGER.warning("lipsync_voice_normalize_refused code=%s", error.code)
            raise GenerationError("lipsync_audio_invalid") from None
        seconds = result.receipt.get("duration")
        if not finite(seconds, MIN_AUDIO_SECONDS, limit + 0.05):
            raise GenerationError("lipsync_audio_invalid")
        return result.content, float(seconds)

    async def talking_clip(self, request, face, config, seed, progress):
        """Make the short talking clip from the face picture with the wired video backend."""
        if self.video_backend is None:
            raise GenerationError("lipsync_talk_unavailable")
        picture = picture_size(face.content)
        if picture is None or min(picture) < 32:
            raise GenerationError("lipsync_face_invalid")
        talk = config.talk
        width, height = talk_size(picture, talk["sizes"])
        prompt = request.prompt if request.prompt is not None else talk["prompt"]
        try:
            video_request = GenerationRequest(
                kind="video",
                prompt=prompt,
                width=width,
                height=height,
                seconds=talk["seconds"],
                fps=talk["fps"],
                seed=seed,
                inputs=[MediaInput(artifact_id=face.artifact_id, role="first_frame")],
            )
            frame = ResolvedInput(
                "first_frame",
                face.artifact_id,
                face.media_type,
                face.sha256,
                face.content,
            )
            result = await self.video_backend.generate(
                video_request, inputs=(frame,), progress=progress
            )
        except GenerationError as error:
            LOGGER.warning("lipsync_talk_refused video_code=%s", error.code)
            if error.code == "video_busy":
                raise GenerationError("lipsync_busy") from None
            if error.code == "video_exclusive_required":
                raise GenerationError("lipsync_exclusive_required") from None
            raise GenerationError("lipsync_talk_failed") from None
        except asyncio.CancelledError:
            raise
        except Exception:
            raise GenerationError("lipsync_talk_failed") from None
        if (
            type(result) is not GeneratedMedia
            or result.mime_type != "video/mp4"
            or type(result.content) is not bytes
        ):
            raise GenerationError("lipsync_talk_failed")
        return result.content, str(result.model_id)[:64]

    async def reference(self, mux, source, audio_seconds, config):
        """Normalize the face video to the silent 25 fps reference; return (bytes, receipt)."""
        from src.infrastructure.media_mux import MediaMuxError

        envelope = config.envelope
        try:
            result = await mux.face(
                source,
                fps=config.request["fps"],
                max_seconds=min(
                    envelope["max_audio_seconds"], math.ceil(audio_seconds) + 1
                ),
                max_long=envelope["max_long_side"],
                max_short=envelope["max_short_side"],
            )
        except MediaMuxError as error:
            LOGGER.warning("lipsync_reference_refused code=%s", error.code)
            if error.code in ("media_input_invalid", "media_spec_invalid"):
                raise GenerationError("lipsync_face_invalid") from None
            if error.code == "media_disk_insufficient":
                raise GenerationError("lipsync_disk_insufficient") from None
            raise GenerationError("lipsync_mux_failed") from None
        receipt = result.receipt
        if (
            not whole(receipt.get("width"), 16, envelope["max_long_side"])
            or not whole(receipt.get("height"), 16, envelope["max_long_side"])
            or not whole(receipt.get("frames"), 1, MAX_AUDIO_SECONDS * 25 + 1)
            or receipt.get("fps") != config.request["fps"]
        ):
            raise GenerationError("lipsync_face_invalid")
        return result.content, receipt

    async def release_grant(self, grant):
        """Return an exclusive grant to the broker; a broker failure is logged, not raised."""
        if grant is None:
            return
        try:
            await asyncio.wait_for(self.exclusive_broker.release(grant), 30)
            LOGGER.info("lipsync_gpu_exclusive_released")
        except TimeoutError:
            LOGGER.error("lipsync_gpu_exclusive_release_failed reason=timeout")
        except Exception:
            LOGGER.error("lipsync_gpu_exclusive_release_failed")

    def release_late_grant(self, task):
        """Release a grant that arrived after its caller was cancelled."""
        if task.cancelled() or task.exception() is not None or task.result() is None:
            return
        LOGGER.info("lipsync_gpu_exclusive_late_grant_released")
        late = asyncio.ensure_future(self.release_grant(task.result()))
        self.late_releases.add(late)
        late.add_done_callback(self.late_releases.discard)

    async def acquire_grant(self):
        """Ask the broker for an exclusive grant without ever losing one to a cancellation."""
        task = asyncio.ensure_future(self.exclusive_broker.acquire("lipsync"))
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
            LOGGER.info("lipsync_gpu_lease_released")
        except Exception:
            LOGGER.error("lipsync_gpu_lease_release_failed")

    async def probe_gpus(self):
        """Read per-GPU free memory with the video backend's nvidia-smi probe."""
        if self.gpu_probe is not None:
            return await self.gpu_probe()
        from src.infrastructure.video_generation import WanVideoBackend

        return await WanVideoBackend(environ=self.environ).probe_gpus()

    async def hold_gpu(self, config):
        """Take the exclusive grant (if wired) and the voice lease, then check VRAM and RAM.

        Returns (gpu index, free MiB, lease, grant). With CORE resident there is too little free
        VRAM and the job is refused as lipsync_exclusive_required, never squeezed in.
        """
        lease = grant = None
        try:
            if self.exclusive_broker is not None:
                grant = await self.acquire_grant()
                if grant is None:
                    raise GenerationError("lipsync_exclusive_required")
                LOGGER.info("lipsync_gpu_exclusive_granted")
            if self.gpu_coordinator is not None:
                lease = self.gpu_coordinator.try_image_lease()
                if lease is None:
                    raise GenerationError("lipsync_busy")
            gpus = await self.probe_gpus()
            if not gpus:
                raise GenerationError("lipsync_exclusive_required")
            index, free = max(gpus, key=lambda item: (item[1], -item[0]))
            if free < config.envelope["min_free_vram_mib"]:
                LOGGER.warning(
                    "lipsync_refused reason=vram free_mib=%d need_mib=%d",
                    free,
                    config.envelope["min_free_vram_mib"],
                )
                raise GenerationError("lipsync_exclusive_required")
            available = self.memory_probe()
            if available is None or available < config.envelope["min_available_mib"]:
                LOGGER.warning(
                    "lipsync_refused reason=memory available_mib=%s", available
                )
                raise GenerationError("lipsync_memory_insufficient")
            return index, free, lease, grant
        except BaseException:
            self.release_lease(lease)
            if grant is not None:
                await join_task(asyncio.ensure_future(self.release_grant(grant)))
            raise

    def make_job_dir(self, frames_bytes):
        """Create a private job directory with in/ and out/ after the disk floor check."""
        from src.infrastructure.media_mux import MediaMuxError, private_dir

        root = self.media_work_root()
        try:
            os.close(private_dir(root))
        except MediaMuxError:
            LOGGER.warning("lipsync_refused reason=workdir")
            raise GenerationError("lipsync_workdir_unavailable") from None
        try:
            free = self.disk_probe(root)
        except OSError:
            free = 0
        if free < DISK_FLOOR_BYTES + 2 * frames_bytes:
            LOGGER.warning("lipsync_refused reason=disk")
            raise GenerationError("lipsync_disk_insufficient")
        workdir = Path(tempfile.mkdtemp(prefix="lipsync-", dir=root))
        os.chmod(workdir, 0o700)
        for name in ("in", "out"):
            (workdir / name).mkdir(mode=0o700)
        return workdir

    def run_sandbox(self, command, timeout, cancel):
        """Run the audio.cpp sandbox to completion; the PID namespace is always retired."""
        import subprocess

        launcher = self.launcher
        if launcher is None:
            from src.infrastructure.media_mux import run_cancellable as launcher
        return launcher(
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

    async def run_worker(self, command, timeout):
        """Run the sandbox in a thread; cancellation retires the namespace before it propagates."""
        import subprocess

        from src.infrastructure.media_mux import MediaMuxError, joined

        try:
            returncode = await joined(partial(self.run_sandbox, command, timeout))
        except subprocess.TimeoutExpired:
            raise GenerationError("lipsync_timeout") from None
        except MediaMuxError:
            # Only the cancel signal raises this inside the thread; joined re-raises the cancel.
            raise GenerationError("lipsync_worker_failed") from None
        except (OSError, ValueError):
            raise GenerationError("lipsync_worker_failed") from None
        if returncode != 0:
            LOGGER.warning("lipsync_worker_exit returncode=%s", returncode)
            raise GenerationError("lipsync_worker_failed")

    def read_metadata(self, out, width, height, fps, window):
        """Read the CLI's frame sidecar without following links and check it."""
        try:
            value = read_json(out / METADATA_NAME, METADATA_BYTES)
        except (OSError, ValueError):
            raise GenerationError("lipsync_output_invalid") from None
        return parse_metadata(value, width, height, fps, window)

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
            raise GenerationError("lipsync_output_invalid") from None
        if count != frames:
            raise GenerationError("lipsync_output_invalid")

    async def encode(self, mux, frames_path, audio_path, config, width, height, frames):
        """Mux the labelled frames with the voice into a validated MP4; return (bytes, receipt)."""
        from src.infrastructure.media_mux import MediaMuxError, MuxSpec

        spec = MuxSpec(
            width=width,
            height=height,
            fps=config.request["fps"],
            frames=frames,
            audio=True,
            # The AI comment rides with the painted label (mode visible), as for video.
            comment=f"AI-generated by Aevra {config.model_id}@{config.revision[:12]}"
            if self.label
            else "",
        )
        try:
            result = await mux.mux(frames_path, audio_path, spec)
        except MediaMuxError as error:
            LOGGER.warning("lipsync_mux_refused code=%s", error.code)
            if error.code == "media_disk_insufficient":
                raise GenerationError("lipsync_disk_insufficient") from None
            raise GenerationError("lipsync_mux_failed") from None
        return result.content, result.receipt

    async def run_job(self, request, inputs, progress):
        """Prepare the voice and reference, run audio.cpp sandboxed, trim, label and mux the result."""
        try:
            config = self.config()
        except ConfigError:
            config = None
        if config is None:
            raise GenerationError("lipsync_unavailable")
        face, audio = self.check_request(request, inputs)
        model = await asyncio.to_thread(model_path, config, self.models_root)
        bin_dir = await asyncio.to_thread(
            runtime_bin, config, self.build_dir(config), True
        )
        if model is None or bin_dir is None:
            LOGGER.warning("lipsync_refused reason=files")
            raise GenerationError("lipsync_unavailable")
        seed = request.seed if request.seed is not None else self.randbelow(2**32)
        mux = self.media_mux(config)
        loop = asyncio.get_running_loop()
        started = loop.time()
        code, mode, workdir = "lipsync_worker_failed", "dub", None
        talk_model = None
        try:
            content, voice_source = await self.voice(request, audio, progress)
            voice_wav, audio_seconds = await self.normalize_voice(mux, content, config)
            if face.media_type == "video/mp4":
                source = face.content
            else:
                mode = "talk"
                source, talk_model = await self.talking_clip(
                    request, face, config, seed, progress
                )
            reference, receipt = await self.reference(
                mux, source, audio_seconds, config
            )
            width, height = receipt["width"], receipt["height"]
            fps = config.request["fps"]
            window = frame_window(
                audio_seconds, fps, config.request["frames_per_chunk"]
            )
            keep = min(window[1], math.floor(audio_seconds * fps))
            if keep < 1:
                raise GenerationError("lipsync_audio_invalid")
            frame_bytes = width * height * 3
            workdir = self.make_job_dir(frame_bytes * window[1])
            job_in, job_out = workdir / "in", workdir / "out"
            write_private(job_in / "face.mp4", reference)
            write_private(job_in / "voice.wav", voice_wav)
            index, free, lease, grant = await self.hold_gpu(config)
            devices = self.devices(index)
            envelope = config.envelope
            LOGGER.info(
                "lipsync_started mode=%s gpu=%s free_mib=%d width=%d height=%d "
                "audio_ms=%d",
                mode,
                index,
                free,
                width,
                height,
                int(audio_seconds * 1000),
            )
            try:
                if devices is None:
                    raise GenerationError("lipsync_gpu_unavailable")
                command = audiocpp_command(
                    bin_dir=bin_dir,
                    model=model,
                    job_in=job_in,
                    job_out=job_out,
                    devices=devices,
                    gpu_index=index,
                    threads=envelope["threads"],
                    cpu_seconds=envelope["worker_seconds"] * envelope["threads"],
                    max_file_bytes=frame_bytes * window[1] + MIB,
                    options=config.request,
                    seed=seed,
                )
                self.report(progress, "loading")
                worker_started = loop.time()
                await self.run_worker(command, envelope["worker_seconds"])
                worker_seconds = round(loop.time() - worker_started, 3)
            finally:
                # The sandbox namespace is already retired here (run_worker joins it).
                self.release_lease(lease)
                if grant is not None:
                    await join_task(asyncio.ensure_future(self.release_grant(grant)))
            frames = self.read_metadata(job_out, width, height, fps, window)
            frames_path = job_out / FRAMES_NAME
            keep = min(frames, keep)
            trim_frames(frames_path, frame_bytes, frames, keep)
            if self.label:
                await self.label_frames(frames_path, width, height, keep)
            voice_path = job_in / "voice.wav"
            self.report(progress, "muxing")
            mux_started = loop.time()
            mp4, mux_receipt = await self.encode(
                mux, frames_path, voice_path, config, width, height, keep
            )
            mux_seconds = round(loop.time() - mux_started, 3)
            code = "ok"
        except GenerationError as error:
            code = error.code
            raise
        except asyncio.CancelledError:
            code = "cancelled"
            raise
        except OSError:
            code = "lipsync_worker_failed"
            raise GenerationError(code) from None
        finally:
            if workdir is not None:
                shutil.rmtree(workdir, ignore_errors=True)
                if workdir.exists():
                    LOGGER.warning("lipsync_job_cleanup_incomplete")
            LOGGER.info(
                "lipsync_finished code=%s mode=%s ms=%d",
                code,
                mode,
                int((loop.time() - started) * 1000),
            )
        details = dict(
            width=width,
            height=height,
            frames=keep,
            fps=fps,
            duration_seconds=round(keep / fps, 4),
            audio_seconds=round(audio_seconds, 4),
            mode=mode,
            voice=voice_source,
            ai_label=bool(self.label),
            seed=seed,
            device="cuda",
            steps=config.request["num_inference_steps"],
            seconds=worker_seconds,
            mux_seconds=mux_seconds,
            reference_frames=int(receipt["frames"]),
            mp4_bytes=int(mux_receipt.get("bytes", len(mp4))),
        )
        if talk_model is not None:
            details["talk_model"] = talk_model
        return GeneratedMedia(
            mp4, "video/mp4", config.model_id, config.revision, details=details
        )

    async def generate(self, request, *, inputs=(), progress=None):
        """Generate one verified MP4 or raise a finite GenerationError; cancellation retires the sandbox."""
        if not isinstance(request, GenerationRequest) or request.kind != "lipsync":
            raise GenerationError("lipsync_request_invalid")
        if self.admission.locked():
            raise GenerationError("lipsync_busy")
        async with self.admission:
            ready, reason = self.readiness()
            if not ready:
                LOGGER.warning("lipsync_refused reason=%s", reason)
                raise GenerationError("lipsync_unavailable")
            return await self.run_job(request, tuple(inputs), progress)


def create_lipsync_backend(environ=None, **options):
    """Build the backend only when its readiness passes; otherwise return None and the reason.

    With ASSISTANT_LIPSYNC_ENABLED unset or 0 nothing is read besides the flag.
    """
    backend = LatentSyncLipsyncBackend(environ=environ, **options)
    ready, reason = backend.readiness()
    LOGGER.info("lipsync_readiness ready=%s reason=%s", ready, reason)
    return (backend if ready else None), reason
