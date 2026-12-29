"""Stand-ins shared by the tests of the audio.cpp programs: a build with its receipt, a GPU lease."""

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest

COMMIT = "cc4fc23255d8184e4d1ce1a4a20fe79a17cc8ae4"
REAL = all(
    os.path.isfile(tool)
    for tool in (
        "/usr/bin/bwrap",
        "/usr/bin/ffmpeg",
        "/usr/bin/ffprobe",
        "/usr/bin/prlimit",
    )
)
needs_real = pytest.mark.skipif(not REAL, reason="bwrap, ffmpeg or prlimit missing")


def sha(data):
    return hashlib.sha256(data).hexdigest()


BUILD_FLAGS = (
    "-G",
    "Ninja",
    "-DCMAKE_BUILD_TYPE=Release",
    "-DCMAKE_C_COMPILER=/usr/bin/gcc-13",
    "-DCMAKE_CXX_COMPILER=/usr/bin/g++-13",
    "-DCMAKE_CUDA_COMPILER=/usr/bin/nvcc",
    "-DCMAKE_CUDA_HOST_COMPILER=/usr/bin/g++-13",
    "-DCMAKE_CUDA_ARCHITECTURES=89-real",
    "-DENGINE_ENABLE_CUDA=ON",
    "-DENGINE_ENABLE_CUDA_GRAPHS=ON",
    "-DENGINE_ENABLE_NATIVE_CPU=OFF",
    "-DGGML_AVX=ON",
    "-DGGML_AVX2=ON",
    "-DGGML_FMA=ON",
    "-DGGML_F16C=ON",
    "-DGGML_BMI2=ON",
    "-DGGML_AVX512=OFF",
    "-DGGML_CUDA_NCCL=OFF",
    "-DGGML_CUDA_CUDNN_CONV2D=OFF",
    "-DENGINE_ENABLE_OPENMP=ON",
    "-DAUDIOCPP_MODEL_SET=custom",
    "-DAUDIOCPP_DEPLOYMENT_BUILD=ON",
    "-DAUDIOCPP_BUILD_NATIVE_MODEL_MANAGER=OFF",
    "-DAUDIOCPP_STATIC_ESPEAK=OFF",
    "-DAUDIOCPP_BUILD_C_API=OFF",
    "-DENGINE_BUILD_TESTS=OFF",
    "-DENGINE_BUILD_EXAMPLES=OFF",
)
BUILD_NEEDED = (
    "libc.so.6",
    "libcublas.so.12",
    "libcudart.so.12",
    "libcuda.so.1",
    "libgcc_s.so.1",
    "libgomp.so.1",
    "libm.so.6",
    "libstdc++.so.6",
)
BUILD_FILES = {
    "audiocpp_cli": b"#!/bin/sh\nexit 0\n",
    "libggml-cuda.so": b"\x7fELF fake library",
}


def build_flags(model_set):
    """Return the configure flags scripts/build_audio_cpp.sh records for one model set."""
    return [*BUILD_FLAGS, f"-DAUDIOCPP_MODELS={model_set}"]


def make_build(root, model_set, files=BUILD_FILES, **receipt_over):
    """Lay out a stand-in audio.cpp install with its BUILD.json receipt."""
    root.mkdir(parents=True, exist_ok=True, mode=0o755)
    os.chmod(root, 0o755)
    (root / "bin").mkdir(mode=0o755)
    table = {}
    for name, data in files.items():
        path = root / "bin" / name
        path.write_bytes(data)
        os.chmod(path, 0o755 if name == "audiocpp_cli" else 0o644)
        table[name] = dict(bytes=len(data), sha256=sha(data))
    receipt = dict(
        schema=2,
        repository="https://github.com/0xShug0/audio.cpp",
        commit=COMMIT,
        backend="cuda",
        cuda_architectures="89",
        model_set=model_set,
        build_type="Release",
        configure=build_flags(model_set),
        toolchain=dict(
            cmake="cmake version 4.2.3",
            nvcc="Build cuda_12.4.r12.4/compiler.34097967_0",
            cxx="g++-13 (Ubuntu 13.4.0-10ubuntu1.1) 13.4.0",
        ),
        needed=list(BUILD_NEEDED),
        files=table,
    )
    receipt.update(receipt_over)
    (root / "BUILD.json").write_text(json.dumps(receipt), encoding="utf-8")
    os.chmod(root / "BUILD.json", 0o644)
    return root


def option(command, name):
    """Return the value of one --request-option name=value of an audio.cpp command."""
    for index, item in enumerate(command):
        if item == "--request-option" and command[index + 1].startswith(name + "="):
            return command[index + 1].split("=", 1)[1]
    raise KeyError(name)


def host_path(command, target):
    """Return the host path bound at the given sandbox path."""
    for index, item in enumerate(command):
        if item in ("--bind", "--ro-bind") and command[index + 2] == target:
            return Path(command[index + 1])
    raise KeyError(target)


class FakeCoordinator:
    """The voice admission's non-blocking GPU lease."""

    def __init__(self, grant=True):
        self.grant, self.held, self.events = grant, None, []

    def try_image_lease(self):
        self.events.append("try")
        if not self.grant or self.held is not None:
            return None
        self.held = object()
        return self.held

    def release_image_lease(self, lease):
        self.events.append("release")
        assert lease is self.held
        self.held = None


async def wait_for(condition, task, seconds=10):
    """Poll a condition while the job runs; fail fast if the job ended or time ran out."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        if task.done():
            await task
            raise AssertionError("job ended before the condition held")
        assert asyncio.get_running_loop().time() < deadline, "condition timed out"
        await asyncio.sleep(0.01)


def mutate(value, path, new):
    target = value
    for key in path[:-1]:
        target = target[key]
    if new is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = new
    return value
