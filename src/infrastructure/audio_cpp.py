"""Run the pinned audio.cpp programs: checked model and build files, one bubblewrap sandbox (ADR-227 WP17).

Songs (ADR-234) and the voices with feeling (ADR-244) are builds of audio.cpp made by
scripts/build_audio_cpp.sh, one per model set. This module checks a pinned GGUF and a build against
its BUILD.json receipt, and gives the command prefix every run shares: no network, no host
environment, everything read-only but the job's own output, and kernel limits. The sounds of a clip
and the talking film use the small checks of tools and device nodes.
"""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from src.infrastructure.image_generation import regular_file

ROOT = Path(__file__).resolve().parents[2]
MODELS_ROOT = ROOT / "models"
CONFIG_DIR = ROOT / "configs"
BUILD_RECEIPT = "BUILD.json"
MIB = 1024 * 1024
CONFIG_BYTES = 64 * 1024
RECEIPT_BYTES = 64 * 1024
REVISION = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
DIR_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
SANDBOX_TMP_BYTES = 256 * MIB
OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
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


class ConfigError(ValueError):
    """The pinned model config or the audio.cpp build receipt is absent or malformed."""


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


def read_json(path, limit):
    """Read one small JSON file without following a symlink."""
    descriptor = os.open(path, OPEN_FLAGS)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 2 <= info.st_size <= limit:
            raise ValueError("json_file")
        return json.loads(stream.read(limit + 1))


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


def model_path(config, models_root, full=False, *, subdirs):
    """Return the pinned GGUF from the first subdirectory of models_root that holds it, or None.

    The file must be a regular non-symlink file of exactly its pinned size, reached without
    symlinked directories; ``full`` also checks its SHA-256.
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


def owner_only_writable(info):
    """Return whether a file or directory is owned by this user and not writable by others."""
    return info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o022


def required_flags(config, model_set):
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


def check_build_details(value, config, model_set):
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


def parse_build(value, config, model_set):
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


def runtime_bin(config, root, full=False, *, model_set):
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


def tools_present(paths):
    """Check that the named host binaries are present."""
    return all(os.path.isfile(path) for path in paths)


def nvidia_devices(index):
    """Return the NVIDIA device nodes one job needs: the GPU, the control and the UVM nodes."""
    nodes = [f"/dev/nvidia{index}", "/dev/nvidiactl", "/dev/nvidia-uvm"]
    if not all(os.path.exists(node) for node in nodes):
        return None
    if os.path.exists("/dev/nvidia-uvm-tools"):
        nodes.append("/dev/nvidia-uvm-tools")
    return tuple(nodes)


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
    model_target,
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
