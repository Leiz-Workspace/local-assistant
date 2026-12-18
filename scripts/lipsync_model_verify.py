"""Hash the pinned LatentSync GGUF and audio.cpp build, and probe the CLI without the GPU (ADR-227 WP17).

The app checks the GGUF's exact size on every job and hashes the audio.cpp build files; this tool
also hashes the 2.1 GB GGUF against configs/lipsync-model-<id>.json, so run it once after a
download, a move or a build, never during a registered measurement. It never downloads, never
builds and never follows a symlink.

--cli adds checks that never touch the GPU: the GGUF header (audio.cpp LatentSync package with the
U-Net, VAE, Whisper encoder, SCRFD, landmarks, face mask and both face configs inside), then the
pinned CLI in the job sandbox with no device node and no visible GPU: --version (commit and CUDA
backend compiled in), --list-loaders (latentsync registered) and --inspect (the GGUF loads as
family latentsync, task gen offline, two embedded configs). --gpu-probe also lists the CUDA
devices from inside the job sandbox with the job's device nodes; it opens a CUDA context, so it
runs only in the exclusive GPU window with CORE stopped by `aevra-stack down core` (ADR-227
§11.6a): it takes the CORE measurement lock (benchmarks/gpu_measurement_lock.py, which refuses
core_paused while an ADR-228 pause record exists) for the probe and refuses core_not_paused while
CORE answers its health probe, before any device node is looked up or bound. Prints one JSON line
per part and exits 0 only when every part passes.

    uv run --no-sync python scripts/lipsync_model_verify.py [--models-root models]
        [--runtime-dir DIR] [--cli] [--gpu-probe [--gpu N]]
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from benchmarks import measurement_lock as mlock  # noqa: E402
from benchmarks.gpu_measurement_lock import MeasurementLock  # noqa: E402
from src.infrastructure import lipsync  # noqa: E402

PROBE_SECONDS = 60
OUTPUT_BYTES = 64 * 1024
FRAMEWORK_LOADERS = frozenset({"silero_vad", "marblenet_vad"})


def verify(config, models_root, runtime_dir):
    """Return the GGUF record and the build record."""
    model = lipsync.model_path(config, models_root, full=True)
    build = lipsync.runtime_bin(config, runtime_dir, full=True)
    return [
        dict(
            part="model",
            repository=config.model["repository"],
            revision=config.model["revision"],
            file=config.model["file"],
            ok=model is not None,
        ),
        dict(
            part="audio_cpp",
            repository=config.runtime["repository"],
            commit=config.runtime["commit"],
            ok=build is not None,
        ),
    ]


def run_probe(command, runner=subprocess.run):
    """Run one sandboxed probe with an empty host environment; return (returncode, text)."""
    try:
        completed = runner(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=PROBE_SECONDS,
            env={},
            close_fds=True,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return None, ""
    except OSError:
        return None, ""
    return completed.returncode, completed.stdout[:OUTPUT_BYTES].decode(
        "utf-8", "replace"
    )


def pairs(text):
    """Return the key=value lines of the CLI's plain output as a list of (key, value)."""
    found = []
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            found.append((key.strip(), value.strip()))
    return found


def check_version(text, commit):
    """The build prints its short commit and both backends."""
    lines = {
        line.split(":", 1)[0]: line.split(":", 1)[-1] for line in text.splitlines()
    }
    git = lines.get("git", "").split()
    backends = lines.get("backends", "").strip().split(",")
    return (
        bool(git)
        and len(git[0]) >= 7
        and commit.startswith(git[0])
        and ("cuda" in backends)
    )


def check_loaders(text):
    """The LatentSync loader (task gen, offline) is compiled in.

    The two framework VAD loaders (silero_vad, marblenet_vad) are always linked by audio.cpp;
    no other model family may be present in the custom latentsync build.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    families = {line.split(":", 1)[0] for line in lines[1:]}
    return (
        lines[:1] == [f"registered_loaders={len(lines) - 1}"]
        and "latentsync: gen (offline)" in lines
        and families <= {"latentsync"} | FRAMEWORK_LOADERS
    )


def check_inspect(text):
    """The GGUF loads as family latentsync with task gen offline and both face configs."""
    found = pairs(text)
    table = dict(found)
    tasks = [value for key, value in found if key == "task"]
    configs = [value.split(":", 1)[0] for key, value in found if key == "config"]
    return (
        table.get("family") == "latentsync"
        and tasks == ["gen modes=offline"]
        and sorted(configs) == ["detector_config", "landmark_config"]
        and table.get("weights") == "1"
        and table.get("weight") == "weights:/model/latentsync.gguf"
    )


def cli_records(config, model, bin_dir, runner=subprocess.run):
    """Return the GGUF header record and the three GPU-free CLI probe records."""
    records = []
    try:
        summary = lipsync.check_latentsync_gguf(model)
        records.append(dict(part="gguf_header", ok=True, **summary))
    except (OSError, ValueError) as error:
        records.append(dict(part="gguf_header", ok=False, reason=str(error)))
    checks = (
        ("version", lambda text: check_version(text, config.runtime["commit"])),
        ("loaders", check_loaders),
        ("inspect", check_inspect),
    )
    for kind, check in checks:
        command = lipsync.probe_command(bin_dir=bin_dir, model=model, kind=kind)
        returncode, text = run_probe(command, runner)
        ok = returncode == 0 and check(text)
        record = dict(part=f"cli_{kind}", ok=ok, returncode=returncode)
        if kind == "version":
            record["output"] = text.strip().splitlines()[:4]
        records.append(record)
    return records


def gpu_record(model, bin_dir, gpu, devices=lipsync.nvidia_devices, runner=None):
    """List CUDA devices from inside the job sandbox (exclusive GPU window only)."""
    nodes = devices(gpu)
    if not nodes:
        return dict(part="cli_devices", ok=False, reason="device_nodes_missing")
    command = lipsync.probe_command(
        bin_dir=bin_dir, model=model, kind="devices", devices=nodes, gpu_index=gpu
    )
    returncode, text = run_probe(command, runner or subprocess.run)
    return dict(
        part="cli_devices",
        ok=returncode == 0 and "CUDA" in text,
        returncode=returncode,
        output=text.strip()[:2000],
    )


def guarded_gpu_record(
    model,
    bin_dir,
    gpu,
    *,
    lock_factory=MeasurementLock,
    health=mlock.probe_core,
    devices=lipsync.nvidia_devices,
    runner=None,
):
    """Run the device probe under the CORE measurement lock and only while CORE does not answer."""
    try:
        lock = lock_factory(
            "core",
            owner="lipsync-verify",
            purpose="ADR-227 11.6a audio.cpp cuda device probe core-down",
            expected_seconds=PROBE_SECONDS + 60,
        )
        lock.acquire()
    except mlock.MeasurementLockRefused as refused:
        return dict(part="cli_devices", ok=False, reason=refused.code)
    try:
        if health().ok:
            return dict(part="cli_devices", ok=False, reason="core_not_paused")
        return gpu_record(model, bin_dir, gpu, devices=devices, runner=runner)
    finally:
        lock.release()


def main(argv=None, runner=None, *, lock_factory=MeasurementLock, health=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--model", default=lipsync.DEFAULT_MODEL, choices=lipsync.MODELS
    )
    parser.add_argument("--models-root", default=str(lipsync.MODELS_ROOT))
    parser.add_argument("--runtime-dir", default=None)
    parser.add_argument("--cli", action="store_true")
    parser.add_argument("--gpu-probe", action="store_true")
    parser.add_argument("--gpu", type=int, default=0)
    args = parser.parse_args(argv)
    config = lipsync.load_config(
        lipsync.CONFIG_DIR / lipsync.MODELS[args.model], args.model
    )
    runtime_dir = (
        Path(args.runtime_dir)
        if args.runtime_dir
        else lipsync.runtime_root(config, os.environ)
    )
    records = verify(config, Path(args.models_root), runtime_dir)
    if (args.cli or args.gpu_probe) and all(record["ok"] for record in records):
        model = lipsync.model_path(config, Path(args.models_root))
        bin_dir = lipsync.runtime_bin(config, runtime_dir)
        if args.cli:
            records += cli_records(config, model, bin_dir, runner or subprocess.run)
        if args.gpu_probe:
            records.append(
                guarded_gpu_record(
                    model,
                    bin_dir,
                    args.gpu,
                    lock_factory=lock_factory,
                    health=health or mlock.probe_core,
                    runner=runner,
                )
            )
    for record in records:
        print(json.dumps(record, ensure_ascii=False))
    return 0 if all(record["ok"] for record in records) else 1


if __name__ == "__main__":
    sys.exit(main())
