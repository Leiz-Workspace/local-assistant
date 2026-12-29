"""Pin the shared checks of the audio.cpp programs: weights, builds, build script and sandbox (ADR-227 WP17).

No weights, audio.cpp build, GPU or app are used: the GGUF is a small sparse stand-in and the build a
stand-in bin/ with a BUILD.json receipt. The songs' config stands for every model set.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from src.infrastructure import audio_cpp as module
from src.infrastructure import expressive_voices, music_generation
from src.infrastructure.audio_cpp import ConfigError, model_path, runtime_bin
from tests.audio_cpp_fixtures import BUILD_FILES, host_path, make_build, mutate, sha

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "configs" / music_generation.CONFIG_NAME
MODEL_SET = music_generation.MODEL_SET
MODEL_BYTES = 8192
SUBDIRS = ("music", "candidates/music")


@pytest.fixture
def layout(tmp_path):
    """Lay out a pinned config, its sparse GGUF under models/candidates and a build."""
    directory = tmp_path / "models/candidates/music/fixture-gguf"
    directory.mkdir(parents=True)
    gguf = directory / "fixture.gguf"
    gguf.write_bytes(bytes(MODEL_BYTES))
    value = json.loads(CONFIG.read_text("utf-8"))
    value["model"].update(
        dir="fixture-gguf",
        file="fixture.gguf",
        bytes=MODEL_BYTES,
        sha256=sha(bytes(MODEL_BYTES)),
    )
    path = tmp_path / "config.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return dict(
        root=tmp_path,
        config=music_generation.load_config(path),
        models=tmp_path / "models",
        gguf=gguf,
        build=make_build(tmp_path / "build", MODEL_SET),
    )


# ---------------------------------------------------------------- the build script


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--model-set", "ace_music", "--jobs", "5"],
        ["--model-set", "ace_music", "--jobs", "0"],
        ["--model-set", "ace_music", "--jobs", "4x"],
        ["--model-set", "ace_music", "--jobs"],
        ["--model-set", "ace_music", "--cuda-arch", "native"],
        ["--model-set", "ace_music", "--cuda-arch", "8"],
        ["--model-set", "ace_music", "--cuda-arch"],
        ["--model-set", "ace_music", "--offline"],
        ["--model-set", "all"],
        ["--model-set", "latentsync"],
        ["--model-set"],
    ],
)
def test_the_build_script_refuses_bad_arguments_before_any_work(argv, tmp_path):
    completed = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts" / "build_audio_cpp.sh"), "--dry-run", *argv],
        capture_output=True,
        text=True,
        timeout=30,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode == 2 and completed.stdout == ""
    assert list(tmp_path.iterdir()) == []


def test_the_build_script_keeps_every_model_set_in_its_own_root():
    """ADR-234, ADR-244: the model set changes one flag and the root, nothing else."""

    def printed(*argv):
        return subprocess.run(
            ["/bin/bash", str(ROOT / "scripts/build_audio_cpp.sh"), *argv, "--dry-run"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            env={"HOME": "/home/fixture", "PATH": "/usr/bin:/bin"},
        ).stdout

    music, voice = (
        printed("--model-set", "ace_music"),
        printed("--model-set", "voxcpm2"),
    )
    for backend, text in ((music_generation, music), (expressive_voices, voice)):
        assert f"install /home/fixture/{backend.RUNTIME_DIR}/" in text
        assert f"-DAUDIOCPP_MODELS={backend.MODEL_SET}" in text
    assert voice == music.replace(
        "/aevra/audio-cpp-music/", "/aevra/audio-cpp-voice/"
    ).replace("AUDIOCPP_MODELS=ace_music", "AUDIOCPP_MODELS=voxcpm2")


# ---------------------------------------------------------------- pinned entries


@pytest.mark.parametrize(
    "check, path, new",
    [
        ("model", ("revision",), "main"),
        ("model", ("dir",), "../escape"),
        ("model", ("file",), "model.safetensors"),
        ("model", ("file",), "../x.gguf"),
        ("model", ("bytes",), 0),
        ("model", ("bytes",), True),
        ("model", ("sha256",), "A" * 64),
        ("runtime", ("repository",), "https://example.invalid/fork"),
        ("runtime", ("commit",), "cc4fc23"),
        ("runtime", ("backend",), "cpu"),
        ("runtime", ("binary",), "sh"),
        ("runtime", ("cuda_architectures",), 89),
    ],
)
def test_a_malformed_pinned_entry_is_refused(check, path, new):
    entry = json.loads(CONFIG.read_text("utf-8"))[check]
    checked = getattr(module, f"check_{check}")
    checked(entry)
    with pytest.raises(ConfigError):
        checked(mutate(entry, path, new))


def test_json_files_are_bounded_regular_files(tmp_path):
    target = tmp_path / "real.json"
    target.write_text('{"a": 1}')
    (tmp_path / "link.json").symlink_to(target)
    (tmp_path / "big.json").write_text(" " * (module.CONFIG_BYTES + 1))
    assert module.read_json(target, module.CONFIG_BYTES) == {"a": 1}
    for name in ("link.json", "big.json"):
        with pytest.raises((OSError, ValueError)):
            module.read_json(tmp_path / name, module.CONFIG_BYTES)


def test_the_gguf_is_size_checked_and_hashed_only_on_request(layout):
    def found(**options):
        return model_path(
            layout["config"], layout["models"], subdirs=SUBDIRS, **options
        )

    assert found() == found(full=True) == layout["gguf"]
    with open(layout["gguf"], "r+b") as stream:
        stream.write(b"x")
    assert found() == layout["gguf"] and found(full=True) is None
    with open(layout["gguf"], "ab") as stream:
        stream.write(b"x")
    assert found() is None


def test_the_promoted_directory_wins_and_symlinks_are_refused(layout):
    models = layout["models"]

    def found():
        return model_path(layout["config"], models, subdirs=SUBDIRS)

    promoted = models / "music" / "fixture-gguf"
    promoted.mkdir(parents=True)
    shutil.copy(layout["gguf"], promoted / "fixture.gguf")
    assert found() == promoted / "fixture.gguf"
    (promoted / "fixture.gguf").unlink()
    (promoted / "fixture.gguf").symlink_to(layout["gguf"])
    assert found() is None
    shutil.rmtree(models / "music")
    (models / "music").symlink_to(models / "candidates" / "music")
    # A symlinked promoted directory is skipped, the candidate one still resolves.
    assert found() == layout["gguf"]


# ---------------------------------------------------------------- builds


def test_the_build_must_match_its_receipt(layout):
    config, build = layout["config"], layout["build"]
    assert runtime_bin(config, build, full=True, model_set=MODEL_SET) == build / "bin"
    # A build of another model set is not this one.
    assert runtime_bin(config, build, model_set="voxcpm2") is None
    # A changed byte with the same size only fails the full check.
    cli = build / "bin" / "audiocpp_cli"
    data = bytearray(cli.read_bytes())
    data[-2] ^= 1
    cli.write_bytes(bytes(data))
    assert runtime_bin(config, build, model_set=MODEL_SET) is not None
    assert runtime_bin(config, build, full=True, model_set=MODEL_SET) is None


RECEIPT_CHANGES = {
    "receipt_schema_1": lambda receipt: receipt.update(schema=1),
    "receipt_debug": lambda receipt: receipt.update(build_type="Debug"),
    "receipt_no_cuda_flag": lambda receipt: receipt["configure"].remove(
        "-DENGINE_ENABLE_CUDA=ON"
    ),
    "receipt_wrong_arch_flag": lambda receipt: receipt.update(
        configure=[
            "-DCMAKE_CUDA_ARCHITECTURES=86-real" if "ARCHITECTURES" in flag else flag
            for flag in receipt["configure"]
        ]
    ),
    "receipt_flag_not_text": lambda receipt: receipt["configure"].append(7),
    "receipt_toolchain_extra": lambda receipt: receipt["toolchain"].update(cc="x"),
    "receipt_needed_path": lambda receipt: receipt["needed"].append("/tmp/libx.so"),
    "receipt_needed_empty": lambda receipt: receipt.update(needed=[]),
    "receipt_extra_key": lambda receipt: receipt.update(source="elsewhere"),
}


@pytest.mark.parametrize(
    "change",
    [
        "extra_file",
        "missing_file",
        "group_writable",
        "symlink",
        "receipt_commit",
        "receipt_arch",
        "receipt_model_set",
        "receipt_missing",
        "not_executable",
        "dir_writable",
        "receipt_schema_1",
        "receipt_debug",
        "receipt_no_cuda_flag",
        "receipt_wrong_arch_flag",
        "receipt_flag_not_text",
        "receipt_toolchain_extra",
        "receipt_needed_path",
        "receipt_needed_empty",
        "receipt_extra_key",
    ],
)
def test_runtime_refuses_every_tampered_build(layout, change):
    config, build = layout["config"], layout["build"]
    assert runtime_bin(config, build, model_set=MODEL_SET) is not None
    if change == "extra_file":
        (build / "bin" / "libextra.so").write_bytes(b"x")
    elif change == "missing_file":
        (build / "bin" / "libggml-cuda.so").unlink()
    elif change == "group_writable":
        os.chmod(build / "bin" / "libggml-cuda.so", 0o664)
    elif change == "symlink":
        target = layout["root"] / "lib.so"
        target.write_bytes(BUILD_FILES["libggml-cuda.so"])
        (build / "bin" / "libggml-cuda.so").unlink()
        (build / "bin" / "libggml-cuda.so").symlink_to(target)
    elif change in RECEIPT_CHANGES:
        receipt = json.loads((build / "BUILD.json").read_text())
        RECEIPT_CHANGES[change](receipt)
        (build / "BUILD.json").write_text(json.dumps(receipt))
    elif change.startswith("receipt_"):
        if change == "receipt_missing":
            (build / "BUILD.json").unlink()
        else:
            receipt = json.loads((build / "BUILD.json").read_text())
            key = {
                "receipt_commit": "commit",
                "receipt_arch": "cuda_architectures",
                "receipt_model_set": "model_set",
            }[change]
            receipt[key] = "0" * 40 if key == "commit" else "86"
            (build / "BUILD.json").write_text(json.dumps(receipt))
    elif change == "not_executable":
        os.chmod(build / "bin" / "audiocpp_cli", 0o644)
    elif change == "dir_writable":
        os.chmod(build / "bin", 0o777)
    assert runtime_bin(config, build, model_set=MODEL_SET) is None


# ---------------------------------------------------------------- sandbox


def sandbox(tmp_path, **options):
    """Return the shared command prefix over fixture paths."""
    return module.sandbox_prefix(
        **dict(
            bin_dir=tmp_path / "bin",
            model=tmp_path / "m.gguf",
            devices=("/dev/nvidia0", "/dev/nvidiactl"),
            gpu_index=0,
            threads=4,
            cpu_seconds=6000,
            max_file_bytes=1000,
            binds=(
                ("--ro-bind", tmp_path / "in", "/in"),
                ("--bind", tmp_path / "out", "/out"),
            ),
            workdir="/out",
            model_target="/model/fixture.gguf",
        )
        | options
    )


def environment(command):
    """Return the variables the sandbox sets."""
    return {
        command[i + 1]: command[i + 2]
        for i, item in enumerate(command)
        if item == "--setenv"
    }


def test_the_sandbox_command_is_fixed_and_isolated(tmp_path):
    command = sandbox(tmp_path)
    assert command[:6] == [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
    ]
    assert "--share-net" not in command and "--clearenv" in command
    assert host_path(command, "/model/fixture.gguf") == tmp_path / "m.gguf"
    assert command[command.index("/model/fixture.gguf") - 2] == "--ro-bind"
    assert command[command.index("/opt/audiocpp") - 2] == "--ro-bind"
    assert command[command.index("/in") - 2] == "--ro-bind"
    assert command[command.index("/out") - 2] == "--bind"
    devices = [command[i + 1] for i, item in enumerate(command) if item == "--dev-bind"]
    assert devices == ["/dev/nvidia0", "/dev/nvidiactl"]
    # The CUDA driver reads PCI/NUMA topology: /sys is bound read-only, only with a GPU.
    assert command[command.index("/sys") - 1] == "--ro-bind"
    assert command[command.index("/tmp") - 1] == "--tmpfs"
    assert command[command.index("--chdir") + 1] == "/out"
    env = environment(command)
    assert env["PATH"] == "/usr/bin" and env["CUDA_VISIBLE_DEVICES"] == "0"
    assert set(env) == {
        "PATH",
        "HOME",
        "LANG",
        "LD_LIBRARY_PATH",
        "CUDA_DEVICE_ORDER",
        "CUDA_VISIBLE_DEVICES",
        "OMP_NUM_THREADS",
    }
    assert "--fsize=1000" in command and "--core=0" in command
    assert command[-1] == "/opt/audiocpp/audiocpp_cli"


def test_a_run_without_a_gpu_sees_none(tmp_path):
    command = sandbox(tmp_path, devices=(), gpu_index=None)
    assert "--dev-bind" not in command and "/sys" not in command
    assert environment(command)["CUDA_VISIBLE_DEVICES"] == ""


def test_nvidia_devices_requires_the_control_nodes(monkeypatch):
    present = {"/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm"}
    monkeypatch.setattr(module.os.path, "exists", lambda path: path in present)
    assert module.nvidia_devices(0) == (
        "/dev/nvidia0",
        "/dev/nvidiactl",
        "/dev/nvidia-uvm",
    )
    assert module.nvidia_devices(1) is None
    present.add("/dev/nvidia-uvm-tools")
    assert module.nvidia_devices(0)[-1] == "/dev/nvidia-uvm-tools"
