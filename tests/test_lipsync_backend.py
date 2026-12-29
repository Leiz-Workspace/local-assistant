"""Verify the LatentSync lip-sync backend (ADR-227 WP17) with fakes and one real sandbox run.

No LatentSync weights, audio.cpp build, GPU, CORE or app are used. The GGUF is a small sparse
stand-in pinned by a test config, the build is a stand-in bin/ with a BUILD.json receipt, the
audio.cpp sandbox is a scripted launcher, and the FFmpeg sandbox is an in-process fake. The last
tests run the real bubblewrap command, real FFmpeg face/mux jobs and the real label painter on a
tiny clip, with a stand-in CLI (a short Python script) in place of audiocpp_cli and no device
nodes; they are skipped when bwrap, FFmpeg or prlimit is missing.
"""

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from PIL import Image

from apps.harness.generation import GenerationJobs, screening
from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.services.media_audio import pcm16_wav, wav_info
from src.infrastructure import lipsync as module
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.lipsync import (
    ConfigError,
    LatentSyncLipsyncBackend,
    audiocpp_command,
    create_lipsync_backend,
    frame_window,
    load_config,
    model_path,
    parse_config,
    parse_metadata,
    picture_size,
    runtime_bin,
    talk_size,
)
from src.infrastructure.media_mux import MediaMuxError, MuxResult

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "cc4fc23255d8184e4d1ce1a4a20fe79a17cc8ae4"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
FACE_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x01" * 64
TALK_MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x02" * 64
REF_W, REF_H, FPS = 64, 48, 25
FRAME_BYTES = REF_W * REF_H * 3
SPEECH_TEXT = "PRIVATE-TEXT Xin chào các bạn."
PROMPT = "PRIVATE-PROMPT a person talks"
MODEL_BYTES = 8192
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


async def keep_request(owner, request, inputs):
    """Stand in for the L0 prepare hook (marked with ``screening``): keep the request."""
    return request


def wav_of(seconds, rate=16000):
    """Return a silent-ish mono s16 WAV of the given length."""
    return pcm16_wav(b"\x01\x00" * int(rate * seconds), rate)


def png_bytes(width=64, height=48, kind="PNG", **options):
    """Encode a small synthetic picture."""
    stream = io.BytesIO()
    Image.new("RGB", (width, height), (90, 60, 30)).save(stream, format=kind, **options)
    return stream.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def committed_config():
    return json.loads(
        (ROOT / "configs" / module.MODELS[module.DEFAULT_MODEL]).read_text("utf-8")
    )


def write_config(directory, value):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / module.MODELS[module.DEFAULT_MODEL]
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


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
    "-DAUDIOCPP_MODELS=latentsync",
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


def make_build(root, files=BUILD_FILES, **receipt_over):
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
        model_set="latentsync",
        build_type="Release",
        configure=list(BUILD_FLAGS),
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


@pytest.fixture
def layout(tmp_path):
    """Lay out configs/, a sparse pinned GGUF under models/candidates/lipsync and a build."""
    return make_layout(tmp_path)


def make_layout(tmp_path):
    """Build the stand-in layout (also used by benchmarks/tests/test_lipsync_smoke.py)."""
    models = tmp_path / "models"
    directory = models / "candidates" / "lipsync" / "fixture-gguf"
    directory.mkdir(parents=True)
    gguf = directory / "fixture.gguf"
    with open(gguf, "wb") as stream:
        stream.truncate(MODEL_BYTES)
    config = committed_config()
    config["model"].update(
        dir="fixture-gguf",
        file="fixture.gguf",
        bytes=MODEL_BYTES,
        sha256=sha(gguf.read_bytes()),
    )
    config["envelope"]["threads"] = 1
    configs = tmp_path / "configs"
    write_config(configs, config)
    build = make_build(tmp_path / "build")
    jobs = tmp_path / "jobs"
    return dict(
        root=tmp_path,
        models=models,
        configs=configs,
        build=build,
        jobs=jobs,
        gguf=gguf,
        config=config,
    )


class FakeMux:
    """Stand in for MediaMux: to_wav, face and mux, recording what they were given."""

    def __init__(self, *, wav_error=None, face_error=None, mux_error=None, face=None):
        self.wav_error, self.face_error, self.mux_error = (
            wav_error,
            face_error,
            mux_error,
        )
        self.face_receipt = dict(width=REF_W, height=REF_H, fps=FPS, frames=75)
        if face is not None:
            self.face_receipt.update(face)
        self.calls = []

    async def to_wav(self, content, *, sample_rate, channels, max_seconds):
        self.calls.append(("wav", sample_rate, channels, max_seconds))
        if self.wav_error is not None:
            raise MediaMuxError(self.wav_error)
        info = wav_info(content)
        seconds = min(info.duration, max_seconds)
        normalized = pcm16_wav(b"\x00\x00" * round(seconds * sample_rate), sample_rate)
        return MuxResult(normalized, dict(duration=seconds, sample_rate=sample_rate))

    async def face(self, source, *, fps, max_seconds, max_long, max_short):
        self.calls.append(("face", source, fps, max_seconds, max_long, max_short))
        if self.face_error is not None:
            raise MediaMuxError(self.face_error)
        return MuxResult(b"REFERENCE-MP4", dict(self.face_receipt))

    async def mux(self, frames_path, audio_path, spec):
        self.calls.append(
            (
                "mux",
                Path(frames_path).stat().st_size,
                Path(audio_path).read_bytes()[:4],
                spec,
            )
        )
        if self.mux_error is not None:
            raise MediaMuxError(self.mux_error)
        return MuxResult(MP4, dict(bytes=len(MP4)))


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


class FakeLauncher:
    """Stand in for run_cancellable: write the CLI's frames and sidecar into the job's /out."""

    def __init__(
        self,
        *,
        frames=None,
        metadata=None,
        extra_bytes=0,
        returncode=0,
        hang=False,
        timeout=False,
        error=None,
        symlink=False,
    ):
        self.frames, self.metadata, self.extra_bytes = frames, metadata, extra_bytes
        self.returncode, self.hang, self.timeout = returncode, hang, timeout
        self.error, self.symlink = error, symlink
        self.commands, self.options = [], []
        self.started = threading.Event()
        self.inputs = None

    def __call__(self, command, *, timeout, cancel, **options):
        self.commands.append(command)
        self.options.append(dict(options, timeout=timeout))
        job_in, out = host_path(command, "/in"), host_path(command, "/out")
        self.inputs = {
            entry.name: (entry.stat().st_size, stat.S_IMODE(entry.stat().st_mode))
            for entry in os.scandir(job_in)
        }
        self.started.set()
        if self.hang:
            deadline = time.monotonic() + 20
            while not cancel.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            raise MediaMuxError("media_mux_cancelled")
        if self.timeout:
            raise subprocess.TimeoutExpired(command, timeout)
        if self.error is not None:
            raise self.error
        audio = wav_info((job_in / "voice.wav").read_bytes()).duration
        frames = self.frames if self.frames is not None else math.ceil(audio * FPS) + 2
        metadata = dict(
            format="rgb24",
            width=REF_W,
            height=REF_H,
            frames=frames,
            fps=FPS,
            file=module.FRAMES_NAME,
        )
        if self.metadata is not None:
            metadata = self.metadata(metadata)
        payload = bytes([7]) * (FRAME_BYTES * frames + self.extra_bytes)
        if self.symlink:
            target = out.parent / "elsewhere.rgb"
            target.write_bytes(payload)
            (out / module.FRAMES_NAME).symlink_to(target)
        else:
            (out / module.FRAMES_NAME).write_bytes(payload)
        (out / module.METADATA_NAME).write_text(
            metadata if isinstance(metadata, str) else json.dumps(metadata)
        )
        return self.returncode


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


class FakeBroker:
    """The INFRA-4 exclusive GPU broker seam."""

    def __init__(self, grant="grant-1", block=False):
        self.grant, self.events = grant, []
        self.gate = asyncio.Event() if block else None

    async def acquire(self, kind):
        self.events.append(("acquire", kind))
        if self.gate is not None:
            await self.gate.wait()
        return self.grant

    async def release(self, grant):
        self.events.append(("release", grant))


class FakeVideo:
    """The Wan I2V backend (v2 call signature)."""

    def __init__(self, error=None, mime="video/mp4", hang=False):
        self.error, self.mime, self.hang, self.calls = error, mime, hang, []

    async def generate(self, request, *, inputs=(), progress=None):
        self.calls.append((request, inputs))
        if self.hang:
            await asyncio.Event().wait()
        if self.error is not None:
            raise GenerationError(self.error)
        return GeneratedMedia(TALK_MP4, self.mime, "wan22-i2v-a14b", "rev", {})


class FakeSpeech:
    """The speech backend (WP16)."""

    def __init__(self, seconds=1.0, error=None, raw=None):
        self.seconds, self.error, self.raw, self.calls = seconds, error, raw, []

    async def generate(self, request, *, inputs=(), progress=None):
        self.calls.append(request)
        if self.error is not None:
            raise GenerationError(self.error)
        if self.raw is not None:
            return self.raw
        return GeneratedMedia(
            wav_of(self.seconds, 48000), "audio/wav", "vieneu", "rev", {}
        )


def counting_labeler(path, width, height, frames):
    assert Path(path).stat().st_size == width * height * 3 * frames
    return frames


def backend_for(layout, launcher=None, *, environ=None, gpus=((0, 20000),), **extra):
    """Build a ready backend over the fake layout with every seam injected."""

    async def probe():
        return list(gpus)

    options = dict(
        environ={module.FLAG: "1"} if environ is None else environ,
        config_dir=layout["configs"],
        models_root=layout["models"],
        runtime_dir=layout["build"],
        gpu_probe=probe,
        memory_probe=lambda: 40000,
        disk_probe=lambda path: 100 * 1024**3,
        mux=FakeMux(),
        work_root=layout["jobs"],
        labeler=counting_labeler,
        devices=lambda index: ("/dev/null",),
        launcher=launcher if launcher is not None else FakeLauncher(),
        randbelow=lambda bound: 1234,
        tools=lambda: True,
    )
    options.update(extra)
    return LatentSyncLipsyncBackend(**options)


FACE_ID = str(uuid4())
AUDIO_ID = str(uuid4())


def lipsync(*, audio=True, **over):
    inputs = [MediaInput(artifact_id=FACE_ID, role="face")]
    if audio:
        inputs.append(MediaInput(artifact_id=AUDIO_ID, role="audio"))
    values = dict(kind="lipsync", consent=True, inputs=inputs)
    if not audio:
        values["speech_text"] = SPEECH_TEXT
    values.update(over)
    return GenerationRequest(**values)


def face_input(content=FACE_MP4, media_type="video/mp4"):
    return ResolvedInput("face", FACE_ID, media_type, sha(content), content)


def audio_input(content=None, media_type="audio/wav"):
    content = wav_of(3.0) if content is None else content
    return ResolvedInput("audio", AUDIO_ID, media_type, sha(content), content)


async def wait_for(condition, task, seconds=10):
    """Poll a condition while the job runs; fail fast if the job ended or time ran out."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not condition():
        if task.done():
            await task
            raise AssertionError("job ended before the condition held")
        assert asyncio.get_running_loop().time() < deadline, "condition timed out"
        await asyncio.sleep(0.01)


def job_dirs(layout):
    root = layout["jobs"]
    return [] if not root.exists() else sorted(root.iterdir())


# ---------------------------------------------------------------- config and files


def test_the_committed_config_pins_the_planned_files():
    config = load_config(
        ROOT / "configs" / module.MODELS[module.DEFAULT_MODEL], module.DEFAULT_MODEL
    )
    assert config.model["repository"] == "audio-cpp/LatentSync-1.6-GGUF"
    assert config.model["revision"] == "937b95aa98518dff8728541a8a38b94985d90dd1"
    assert config.model["file"] == "latentsync-1.6-q8_0-f16.gguf"
    assert config.model["bytes"] == 2097768128
    assert config.runtime["commit"] == COMMIT
    assert config.request["fps"] == 25 and config.envelope["measured"] is False
    assert config.envelope["threads"] <= 4
    assert config.revision == "937b95aa9851+audiocpp-cc4fc23255d8"
    # The build script pins the same commit and the flags the receipt check requires.
    script = (ROOT / "scripts" / "build_audio_cpp.sh").read_text("utf-8")
    assert f'COMMIT="{COMMIT}"' in script
    assert "--unshare-net" in script and "--dev /dev" in script
    assert 'CUDA_VISIBLE_DEVICES ""' in script and "nice -n 10" in script
    assert "-DENGINE_ENABLE_NATIVE_CPU=OFF" in script
    assert "ARCHITECTURES=native" not in script
    # The dry run prints the exact configure flags; they match the receipt fixture and carry
    # every flag the app requires of a build.
    printed = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts" / "build_audio_cpp.sh"), "--dry-run"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        env={"HOME": "/home/fixture", "PATH": "/usr/bin:/bin"},
    ).stdout
    configure = next(
        line for line in printed.splitlines() if line.startswith("configure:")
    ).split()
    assert configure[1:3] == ["bwrap", "--dev-bind"]
    # The operator's environment (CFLAGS, CXXFLAGS, CUDAHOSTCXX, ...) never reaches CMake, and
    # every configure drops a cache a previous configure left behind.
    compile_line = next(
        line for line in printed.splitlines() if line.startswith("compile:")
    ).split()
    for line in (configure, compile_line):
        prefix = line[: line.index("--")]
        assert "--clearenv" in prefix and "--unshare-net" in prefix
        assert prefix[prefix.index("--clearenv") + 1 :].count("--setenv") == 4
        assert ["--setenv", "PATH", "/usr/bin:/bin"] == prefix[
            prefix.index("PATH") - 1 : prefix.index("PATH") + 2
        ]
    assert configure[configure.index("--") + 1 : configure.index("--") + 4] == [
        "cmake",
        "--fresh",
        "-S",
    ]
    flags = configure[configure.index("-B") + 2 :]
    assert tuple(flags) == BUILD_FLAGS
    assert all(flag in flags for flag in module.required_flags(config))
    assert (
        f"src-{COMMIT}" in printed
        and f"/home/fixture/.cache/aevra/audio-cpp/{COMMIT}" in printed
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["--jobs", "5"],
        ["--jobs", "0"],
        ["--jobs", "4x"],
        ["--jobs"],
        ["--cuda-arch", "native"],
        ["--cuda-arch", "8"],
        ["--cuda-arch"],
        ["--offline"],
        ["--model-set", "all"],
        ["--model-set"],
    ],
)
def test_the_build_script_refuses_bad_arguments_before_any_work(argv, tmp_path):
    completed = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts" / "build_audio_cpp.sh"), *argv, "--dry-run"],
        capture_output=True,
        text=True,
        timeout=30,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )
    assert completed.returncode == 2 and completed.stdout == ""
    assert list(tmp_path.iterdir()) == []


def test_the_build_script_keeps_the_music_build_in_its_own_root():
    """ADR-234: the model set changes one flag and the root, nothing else."""

    def printed(*argv):
        return subprocess.run(
            ["/bin/bash", str(ROOT / "scripts/build_audio_cpp.sh"), *argv, "--dry-run"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            env={"HOME": "/home/fixture", "PATH": "/usr/bin:/bin"},
        ).stdout

    default = printed()
    assert printed("--model-set", "latentsync") == default
    assert printed("--model-set", "ace_music") == default.replace(
        "/aevra/audio-cpp/", "/aevra/audio-cpp-music/"
    ).replace("AUDIOCPP_MODELS=latentsync", "AUDIOCPP_MODELS=ace_music")
    assert printed("--model-set", "voxcpm2") == default.replace(
        "/aevra/audio-cpp/", "/aevra/audio-cpp-voice/"
    ).replace("AUDIOCPP_MODELS=latentsync", "AUDIOCPP_MODELS=voxcpm2")


def mutate(value, path, new):
    target = value
    for key in path[:-1]:
        target = target[key]
    if new is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = new
    return value


@pytest.mark.parametrize(
    "path, new",
    [
        (("schema",), 2),
        (("model_id",), "other"),
        (("extra",), 1),
        (("model", "revision"), "main"),
        (("model", "dir"), "../escape"),
        (("model", "file"), "model.safetensors"),
        (("model", "file"), "../x.gguf"),
        (("model", "bytes"), 0),
        (("model", "bytes"), True),
        (("model", "sha256"), "A" * 64),
        (("runtime", "repository"), "https://example.invalid/fork"),
        (("runtime", "commit"), "cc4fc23"),
        (("runtime", "backend"), "cpu"),
        (("runtime", "binary"), "sh"),
        (("runtime", "cuda_architectures"), 89),
        (("request", "num_inference_steps"), 0),
        (("request", "guidance_scale"), float("nan")),
        (("request", "fps"), 24),
        (("request", "fps"), 25.0),
        (("request", "frames_per_chunk"), 25),
        (("request", "seed"), 1),
        (("talk", "sizes"), [[832, 480]]),
        (("talk", "sizes"), [[480, 832], [832, 480]]),
        (("talk", "sizes"), [[830, 480], [480, 832]]),
        (("talk", "seconds"), 0),
        (("talk", "prompt"), ""),
        (("talk", "prompt"), "Người nói"),
        (("envelope", "measured"), 0),
        (("envelope", "max_audio_seconds"), 31),
        (("envelope", "max_long_side"), 1281),
        (("envelope", "max_short_side"), 1300),
        (("envelope", "worker_seconds"), 2400),
        (("envelope", "threads"), 0),
        (("envelope", "min_free_vram_mib"), KeyError),
    ],
)
def test_config_refuses_every_malformed_field(path, new):
    value = mutate(committed_config(), path, new)
    with pytest.raises(ConfigError):
        parse_config(value, module.DEFAULT_MODEL)


def test_config_file_must_be_a_bounded_regular_file(tmp_path):
    target = tmp_path / "real.json"
    target.write_text(json.dumps(committed_config()))
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(ConfigError):
        load_config(link, module.DEFAULT_MODEL)
    big = tmp_path / "big.json"
    big.write_text(" " * (module.CONFIG_BYTES + 1))
    with pytest.raises(ConfigError):
        load_config(big, module.DEFAULT_MODEL)
    assert load_config(target, module.DEFAULT_MODEL).model_id == module.DEFAULT_MODEL


def config_of(layout):
    return parse_config(layout["config"], module.DEFAULT_MODEL)


def test_the_gguf_is_size_checked_and_hashed_only_on_request(layout):
    config = config_of(layout)
    assert model_path(config, layout["models"]) == layout["gguf"]
    assert model_path(config, layout["models"], full=True) == layout["gguf"]
    with open(layout["gguf"], "r+b") as stream:
        stream.write(b"x")
    assert model_path(config, layout["models"]) == layout["gguf"]
    assert model_path(config, layout["models"], full=True) is None
    with open(layout["gguf"], "ab") as stream:
        stream.write(b"x")
    assert model_path(config, layout["models"]) is None


def test_the_promoted_directory_wins_and_symlinks_are_refused(layout):
    config = config_of(layout)
    promoted = layout["models"] / "lipsync" / "fixture-gguf"
    promoted.mkdir(parents=True)
    shutil.copy(layout["gguf"], promoted / "fixture.gguf")
    assert model_path(config, layout["models"]) == promoted / "fixture.gguf"
    (promoted / "fixture.gguf").unlink()
    (promoted / "fixture.gguf").symlink_to(layout["gguf"])
    assert model_path(config, layout["models"]) is None
    shutil.rmtree(layout["models"] / "lipsync")
    (layout["models"] / "lipsync").symlink_to(
        layout["models"] / "candidates" / "lipsync"
    )
    # A symlinked promoted directory is skipped, the candidate one still resolves.
    assert model_path(config, layout["models"]) == layout["gguf"]


def test_the_build_must_match_its_receipt(layout, tmp_path):
    config = config_of(layout)
    assert runtime_bin(config, layout["build"], full=True) == layout["build"] / "bin"
    # A changed byte with the same size only fails the full check.
    cli = layout["build"] / "bin" / "audiocpp_cli"
    data = bytearray(cli.read_bytes())
    data[-2] ^= 1
    cli.write_bytes(bytes(data))
    assert runtime_bin(config, layout["build"]) is not None
    assert runtime_bin(config, layout["build"], full=True) is None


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
    config = config_of(layout)
    build = layout["build"]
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
    assert runtime_bin(config, build) is None


def test_the_runtime_lives_under_the_cache_by_commit(layout):
    config = config_of(layout)
    path = module.runtime_root(config, {"HOME": "/home/fixture"})
    assert path == Path("/home/fixture/.cache/aevra/audio-cpp") / COMMIT


def test_verify_tool_reports_model_and_build(layout, capsys):
    from scripts import lipsync_model_verify as tool

    config = config_of(layout)
    records = tool.verify(config, layout["models"], layout["build"])
    assert [record["ok"] for record in records] == [True, True]
    os.chmod(layout["build"] / "bin" / "audiocpp_cli", 0o775)
    records = tool.verify(config, layout["models"], layout["build"])
    assert [record["ok"] for record in records] == [True, False]


# Output of the pinned binary (cc4fc232, Release, CUDA sm_89) in the GPU-free probe sandbox.
REAL_VERSION = (
    "audio.cpp dev\ngit: cc4fc23 2026-12-17\n"
    "build: Release, gcc 13.4.0, Linux x86_64\nbackends: cpu,cuda\n"
)
REAL_LOADERS = (
    "registered_loaders=3\nlatentsync: gen (offline)\n"
    "marblenet_vad: vad (offline)\nsilero_vad: vad (offline|streaming)\n"
)
REAL_INSPECT = (
    "family=latentsync\nvariant=LatentSync 1.6\n"
    "model_root=/tmp/audiocpp-gguf/cd3c0f6587a3d74a\nsupported_tasks=1\n"
    "task=gen modes=offline\nsupports_speaker_reference=false\n"
    "supports_style_condition=false\nsupports_timestamps=false\nlanguages=auto\n"
    "configs=2\n"
    "config=detector_config:/tmp/audiocpp-gguf/cd3c0f6587a3d74a/detector_config.json\n"
    "config=landmark_config:/tmp/audiocpp-gguf/cd3c0f6587a3d74a/landmark_config.json\n"
    "weights=1\nweight=weights:/model/latentsync.gguf\n"
)


class ProbeRunner:
    """Stand in for subprocess.run: answer each probe by its CLI flag, record the calls."""

    def __init__(self, outputs=None, returncode=0, raises=None):
        self.outputs = dict(
            version=REAL_VERSION, loaders=REAL_LOADERS, inspect=REAL_INSPECT
        )
        self.outputs.update(outputs or {})
        self.returncode, self.raises, self.calls = returncode, raises, []

    def __call__(self, command, **options):
        self.calls.append((command, options))
        if self.raises is not None:
            raise self.raises
        tail = command[command.index("/opt/audiocpp/audiocpp_cli") + 1 :]
        kind = {
            "--version": "version",
            "--list-loaders": "loaders",
            "--inspect": "inspect",
            "--list-devices": "devices",
        }[tail[0]]
        text = self.outputs.get(kind, "")
        return subprocess.CompletedProcess(command, self.returncode, text.encode(), b"")


def gguf_layout(layout):
    """Write a complete stand-in LatentSync header into the pinned fixture GGUF."""
    header = gguf_bytes(latentsync_metadata())
    with open(layout["gguf"], "r+b") as stream:
        stream.write(header)
    layout["config"]["model"]["sha256"] = sha(layout["gguf"].read_bytes())
    write_config(layout["configs"], layout["config"])


def test_cli_checks_pass_on_the_real_binary_output(layout):
    from scripts import lipsync_model_verify as tool

    gguf_layout(layout)
    config = config_of(layout)
    runner = ProbeRunner()
    records = tool.cli_records(config, layout["gguf"], layout["build"] / "bin", runner)
    assert [record["part"] for record in records] == [
        "gguf_header",
        "cli_version",
        "cli_loaders",
        "cli_inspect",
    ]
    assert all(record["ok"] for record in records), records
    assert records[1]["output"][1] == "git: cc4fc23 2026-12-17"
    for command, options in runner.calls:
        assert options["env"] == {} and options["timeout"] == tool.PROBE_SECONDS
        assert "--dev-bind" not in command


@pytest.mark.parametrize(
    "outputs, failed",
    [
        (dict(version=REAL_VERSION.replace("cc4fc23", "deadbee")), "cli_version"),
        (dict(version=REAL_VERSION.replace("cpu,cuda", "cpu")), "cli_version"),
        (dict(version="audio.cpp dev\n"), "cli_version"),
        (dict(loaders=REAL_LOADERS.replace("latentsync", "qwen3_tts")), "cli_loaders"),
        (
            dict(loaders=REAL_LOADERS + "kokoro: tts (offline)\n"),
            "cli_loaders",
        ),
        (
            dict(inspect=REAL_INSPECT.replace("family=latentsync", "family=x")),
            "cli_inspect",
        ),
        (
            dict(
                inspect=REAL_INSPECT.replace("config=landmark_config", "config=other")
            ),
            "cli_inspect",
        ),
        (
            dict(inspect=REAL_INSPECT.replace("modes=offline", "modes=streaming")),
            "cli_inspect",
        ),
    ],
)
def test_cli_checks_fail_on_wrong_output(layout, outputs, failed):
    from scripts import lipsync_model_verify as tool

    gguf_layout(layout)
    records = tool.cli_records(
        config_of(layout), layout["gguf"], layout["build"] / "bin", ProbeRunner(outputs)
    )
    assert [record["part"] for record in records if not record["ok"]] == [failed]


@pytest.mark.parametrize(
    "runner",
    [
        ProbeRunner(returncode=1),
        ProbeRunner(raises=subprocess.TimeoutExpired("bwrap", 60)),
        ProbeRunner(raises=FileNotFoundError("bwrap")),
    ],
)
def test_cli_checks_fail_on_exit_timeout_and_launch_errors(layout, runner):
    from scripts import lipsync_model_verify as tool

    records = tool.cli_records(
        config_of(layout), layout["gguf"], layout["build"] / "bin", runner
    )
    # The sparse fixture GGUF has no header, and no probe can pass.
    assert not any(record["ok"] for record in records)
    assert records[0] == dict(part="gguf_header", ok=False, reason="gguf_magic")


def test_the_device_probe_needs_nodes_and_cuda_in_its_output(layout):
    from scripts import lipsync_model_verify as tool

    bin_dir = layout["build"] / "bin"
    record = tool.gpu_record(layout["gguf"], bin_dir, 0, devices=lambda index: None)
    assert record == dict(part="cli_devices", ok=False, reason="device_nodes_missing")
    nodes = lambda index: ("/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm")  # noqa: E731
    runner = ProbeRunner(dict(devices='{"devices":[{"name":"CUDA0"}]}'))
    record = tool.gpu_record(layout["gguf"], bin_dir, 0, devices=nodes, runner=runner)
    assert record["ok"] is True
    command = runner.calls[0][0]
    assert "--dev-bind" in command and "/sys" in command
    record = tool.gpu_record(
        layout["gguf"],
        bin_dir,
        0,
        devices=nodes,
        runner=ProbeRunner(dict(devices="[]")),
    )
    assert record["ok"] is False


class VerifyLock:
    """Record the device probe's lock; refuse with a code when told."""

    def __init__(self, refuse=None):
        self.refuse, self.calls, self.released = refuse, [], False

    def __call__(self, stack, *, owner, purpose, expected_seconds):
        self.calls.append((stack, owner, expected_seconds))
        return self

    def acquire(self):
        from benchmarks.measurement_lock import MeasurementLockRefused

        if self.refuse:
            raise MeasurementLockRefused(self.refuse)

    def release(self):
        self.released = True


def core_sample(ok):
    from benchmarks import measurement_lock as mlock

    return mlock.HealthSample(
        "core", ok, 200 if ok else None, "ok" if ok else "refused", 1, "t"
    )


DEVICE_NODES = ("/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm")


def test_the_device_probe_runs_only_under_the_lock_with_core_down(layout):
    from scripts import lipsync_model_verify as tool

    bin_dir = layout["build"] / "bin"
    lock = VerifyLock()
    runner = ProbeRunner(dict(devices='{"devices":[{"name":"CUDA0"}]}'))
    record = tool.guarded_gpu_record(
        layout["gguf"],
        bin_dir,
        0,
        lock_factory=lock,
        health=lambda: core_sample(False),
        devices=lambda index: DEVICE_NODES,
        runner=runner,
    )
    assert record["ok"] is True and len(runner.calls) == 1
    assert lock.calls == [("core", "lipsync-verify", tool.PROBE_SECONDS + 60)]
    assert lock.released


@pytest.mark.parametrize(
    "refuse, core_up, reason",
    [
        (None, True, "core_not_paused"),
        ("core_paused", False, "core_paused"),
        ("measurement_lock_held", False, "measurement_lock_held"),
    ],
)
def test_the_device_probe_refuses_before_any_device_node(
    layout, refuse, core_up, reason
):
    from scripts import lipsync_model_verify as tool

    looked_up, runner, lock = [], ProbeRunner(), VerifyLock(refuse)
    record = tool.guarded_gpu_record(
        layout["gguf"],
        layout["build"] / "bin",
        0,
        lock_factory=lock,
        health=lambda: core_sample(core_up),
        devices=lambda index: looked_up.append(index) or DEVICE_NODES,
        runner=runner,
    )
    assert record == dict(part="cli_devices", ok=False, reason=reason)
    assert runner.calls == [] and looked_up == []
    # A refused acquire holds nothing; a taken lock is always released.
    assert lock.released is (refuse is None)


def test_the_device_probe_releases_the_lock_when_the_probe_raises(layout):
    from scripts import lipsync_model_verify as tool

    lock = VerifyLock()

    def broken(index):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        tool.guarded_gpu_record(
            layout["gguf"],
            layout["build"] / "bin",
            0,
            lock_factory=lock,
            health=lambda: core_sample(False),
            devices=broken,
        )
    assert lock.released


def test_verify_main_gpu_probe_refuses_while_core_answers(layout, monkeypatch, capsys):
    from scripts import lipsync_model_verify as tool

    gguf_layout(layout)
    monkeypatch.setattr(tool.lipsync, "CONFIG_DIR", layout["configs"])
    argv = [
        "--models-root",
        str(layout["models"]),
        "--runtime-dir",
        str(layout["build"]),
        "--gpu-probe",
    ]
    runner, lock = ProbeRunner(), VerifyLock()
    code = tool.main(
        argv, runner=runner, lock_factory=lock, health=lambda: core_sample(True)
    )
    assert code == 1 and runner.calls == [] and lock.released
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[-1] == dict(part="cli_devices", ok=False, reason="core_not_paused")


def test_verify_main_runs_the_cli_parts_only_after_the_hashes_pass(
    layout, monkeypatch, capsys
):
    from scripts import lipsync_model_verify as tool

    gguf_layout(layout)
    monkeypatch.setattr(tool.lipsync, "CONFIG_DIR", layout["configs"])
    argv = [
        "--models-root",
        str(layout["models"]),
        "--runtime-dir",
        str(layout["build"]),
        "--cli",
    ]
    runner = ProbeRunner()
    assert tool.main(argv, runner=runner) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["part"] for line in lines] == [
        "model",
        "audio_cpp",
        "gguf_header",
        "cli_version",
        "cli_loaders",
        "cli_inspect",
    ]
    os.chmod(layout["build"] / "bin" / "audiocpp_cli", 0o775)
    runner = ProbeRunner()
    assert tool.main(argv, runner=runner) == 1
    assert runner.calls == []
    assert [
        json.loads(line)["part"] for line in capsys.readouterr().out.splitlines()
    ] == [
        "model",
        "audio_cpp",
    ]


def test_readiness_reports_each_missing_prerequisite_in_order(layout):
    assert backend_for(layout, environ={}).readiness() == (False, "lipsync_disabled")
    assert backend_for(layout, environ={module.FLAG: "true"}).readiness()[1] == (
        "lipsync_disabled"
    )
    assert backend_for(
        layout, environ={module.FLAG: "1", module.MODEL_ENV: "wav2lip"}
    ).readiness() == (False, "lipsync_model_unknown")
    assert backend_for(
        layout, environ={module.FLAG: "1", module.MODEL_ENV: "latentsync-1.6"}
    ).readiness() == (True, "configured")
    assert backend_for(layout, tools=lambda: False).readiness() == (
        False,
        "lipsync_mux_unavailable",
    )
    assert backend_for(layout, runtime_dir=layout["root"] / "none").readiness() == (
        False,
        "lipsync_runtime_missing",
    )
    layout["gguf"].unlink()
    assert backend_for(layout).readiness() == (False, "lipsync_weights_missing")
    write_config(layout["configs"], {"schema": 1})
    assert backend_for(layout).readiness() == (False, "lipsync_config_invalid")


def test_create_backend_is_off_by_default_and_reads_nothing(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    backend, reason = create_lipsync_backend(
        {}, config_dir=tmp_path / "absent", models_root=tmp_path / "absent"
    )
    assert backend is None and reason == "lipsync_disabled"
    assert "lipsync_readiness ready=False reason=lipsync_disabled" in caplog.text


def test_create_backend_builds_a_ready_backend(layout):
    backend, reason = create_lipsync_backend(
        {module.FLAG: "1"},
        config_dir=layout["configs"],
        models_root=layout["models"],
        runtime_dir=layout["build"],
        tools=lambda: True,
    )
    assert isinstance(backend, LatentSyncLipsyncBackend) and reason == "configured"
    assert backend.timeout_seconds() == 2400


# ---------------------------------------------------------------- pure helpers


@pytest.mark.parametrize(
    "content, size",
    [
        (png_bytes(64, 48), (64, 48)),
        (png_bytes(48, 64, "JPEG"), (48, 64)),
        (png_bytes(70, 40, "JPEG", progressive=True), (70, 40)),
        (png_bytes(66, 44, "WEBP"), (66, 44)),
        (png_bytes(66, 44, "WEBP", lossless=True), (66, 44)),
        (b"\x89PNG\r\n\x1a\n" + b"\x00" * 4, None),
        (b"\xff\xd8\xff", None),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", None),
        (b"GIF89a", None),
        (b"", None),
    ],
)
def test_picture_size_reads_png_jpeg_and_webp_headers(content, size):
    assert picture_size(content) == size


def test_picture_size_reads_extended_webp():
    stream = io.BytesIO()
    Image.new("RGBA", (50, 30), (1, 2, 3, 128)).save(stream, format="WEBP")
    assert picture_size(stream.getvalue()) == (50, 30)


def test_talk_size_follows_the_picture_orientation():
    sizes = [[832, 480], [480, 832]]
    assert talk_size((640, 480), sizes) == (832, 480)
    assert talk_size((500, 500), sizes) == (832, 480)
    assert talk_size((480, 640), sizes) == (480, 832)


def test_frame_window_brackets_the_voice():
    assert frame_window(9.6, 25, 16) == (239, 256)
    assert frame_window(0.5, 25, 16) == (11, 29)
    assert frame_window(0.01, 25, 16) == (1, 17)


def test_metadata_must_match_the_reference_and_the_window():
    good = dict(
        format="rgb24", width=32, height=24, frames=80, fps=25, file=module.FRAMES_NAME
    )
    assert parse_metadata(good, 32, 24, 25, (70, 90)) == 80
    assert parse_metadata(dict(good, frames=80.0), 32, 24, 25, (70, 90)) == 80
    for bad in (
        dict(good, format="rgba"),
        dict(good, width=30),
        dict(good, fps=24),
        dict(good, frames=69),
        dict(good, frames=91),
        dict(good, frames=80.5),
        dict(good, frames=True),
        dict(good, file="../frames.rgb"),
        dict(good, extra=1),
        [good],
    ):
        with pytest.raises(GenerationError) as error:
            parse_metadata(bad, 32, 24, 25, (70, 90))
        assert error.value.code == "lipsync_output_invalid"


def test_the_sandbox_command_is_fixed_and_isolated(tmp_path):
    options = dict(committed_config()["request"])
    command = audiocpp_command(
        bin_dir=tmp_path / "bin",
        model=tmp_path / "m.gguf",
        job_in=tmp_path / "in",
        job_out=tmp_path / "out",
        devices=("/dev/nvidia0", "/dev/nvidiactl"),
        gpu_index=0,
        threads=4,
        cpu_seconds=6000,
        max_file_bytes=1000,
        options=options,
        seed=7,
    )
    assert command[:6] == [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
    ]
    assert "--share-net" not in command and "--clearenv" in command
    assert host_path(command, "/model/latentsync.gguf") == tmp_path / "m.gguf"
    index = command.index("/model/latentsync.gguf")
    assert command[index - 2] == "--ro-bind"
    assert command[command.index("/opt/audiocpp") - 2] == "--ro-bind"
    assert command[command.index("/in") - 2] == "--ro-bind"
    assert command[command.index("/out") - 2] == "--bind"
    devices = [command[i + 1] for i, item in enumerate(command) if item == "--dev-bind"]
    assert devices == ["/dev/nvidia0", "/dev/nvidiactl"]
    # The CUDA driver reads PCI/NUMA topology: /sys is bound read-only, only with a GPU.
    assert command[command.index("/sys") - 1] == "--ro-bind"
    assert command[command.index("/tmp") - 1] == "--tmpfs"
    assert command[command.index("--chdir") + 1] == "/out"
    env = {
        command[i + 1]: command[i + 2]
        for i, item in enumerate(command)
        if item == "--setenv"
    }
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
    assert option(command, "num_inference_steps") == "20"
    assert option(command, "reference_video_file") == "/in/face.mp4"
    assert option(command, "seed") == "7"
    assert command[command.index("--audio") + 1] == "/in/voice.wav"
    # Only fixed sandbox paths and host-fixed numbers reach the CLI.
    tail = command[command.index("/opt/audiocpp/audiocpp_cli") :]
    assert not any(str(tmp_path) in item for item in tail)


def setenv_of(command):
    return {
        command[i + 1]: command[i + 2]
        for i, item in enumerate(command)
        if item == "--setenv"
    }


@pytest.mark.parametrize("kind", ["version", "inspect", "loaders"])
def test_cpu_probes_never_see_a_gpu(tmp_path, kind):
    command = module.probe_command(
        bin_dir=tmp_path / "bin", model=tmp_path / "m.gguf", kind=kind
    )
    assert command[:3] == ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent"]
    assert "--dev-bind" not in command and "/sys" not in command
    assert command[command.index("--dev") + 1] == "/dev"
    assert setenv_of(command)["CUDA_VISIBLE_DEVICES"] == ""
    assert "--clearenv" in command and "--cpu=60" in command
    tail = command[command.index("/opt/audiocpp/audiocpp_cli") + 1 :]
    assert tail == list(module.PROBES[kind])
    assert "--task" not in tail and "--backend" not in tail


def test_the_device_probe_binds_the_job_nodes_and_needs_them(tmp_path):
    nodes = ("/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm")
    command = module.probe_command(
        bin_dir=tmp_path / "bin",
        model=tmp_path / "m.gguf",
        kind="devices",
        devices=nodes,
        gpu_index=0,
    )
    assert [
        command[i + 1] for i, item in enumerate(command) if item == "--dev-bind"
    ] == list(nodes)
    assert setenv_of(command)["CUDA_VISIBLE_DEVICES"] == "0"
    assert command[-2:] == ["--list-devices", "--json"]
    with pytest.raises(ValueError):
        module.probe_command(bin_dir="b", model="m", kind="devices")
    with pytest.raises(ValueError):
        module.probe_command(bin_dir="b", model="m", kind="version", devices=nodes)
    with pytest.raises(ValueError):
        module.probe_command(bin_dir="b", model="m", kind="--task")


# ---------------------------------------------------------------- GGUF header

GGUF_TYPES = {str: 8, int: 4}


def gguf_bytes(metadata, tensors=None, *, magic=b"GGUF", version=3, tail=b""):
    """Encode a GGUF v3 header with string, u32, string-array and u8-array values only."""

    def text(value):
        data = value.encode()
        return len(data).to_bytes(8, "little") + data

    def value_of(item):
        if isinstance(item, str):
            return (8).to_bytes(4, "little") + text(item)
        if isinstance(item, int):
            return (4).to_bytes(4, "little") + item.to_bytes(4, "little")
        if isinstance(item, bytes):
            return (
                (9).to_bytes(4, "little")
                + (0).to_bytes(4, "little")
                + len(item).to_bytes(8, "little")
                + item
            )
        return (
            (9).to_bytes(4, "little")
            + (8).to_bytes(4, "little")
            + len(item).to_bytes(8, "little")
            + b"".join(text(entry) for entry in item)
        )

    names = metadata.get("audiocpp.tensor_names", [])
    body = magic + version.to_bytes(4, "little")
    body += (len(names) if tensors is None else tensors).to_bytes(8, "little")
    body += len(metadata).to_bytes(8, "little")
    for key, item in metadata.items():
        body += text(key) + value_of(item)
    return body + tail


def latentsync_metadata(**over):
    names = [
        "weights/face.mask",
        "weights/face.scrfd.conv.weight",
        "weights/face.landmarks.layers.0.conv.weight",
        "weights/unet.conv_in.weight",
        "weights/vae.encoder.conv_in.weight",
        "weights/vae.decoder.conv_in.weight",
        "weights/whisper.encoder.conv1.weight",
    ]
    metadata = {
        "general.architecture": "audiocpp",
        "audiocpp.model_spec.version": 1,
        "audiocpp.model_spec.family": "latentsync",
        "audiocpp.tensor_names": names,
        "audiocpp.embedded_files.names": [
            "detector_config.json",
            "landmark_config.json",
        ],
        "audiocpp.embedded_files.data": b"{}{}",
    }
    metadata.update(over)
    return metadata


def test_the_gguf_header_check_accepts_a_complete_package(tmp_path):
    path = tmp_path / "ok.gguf"
    path.write_bytes(gguf_bytes(latentsync_metadata(), tail=b"\x00" * 4096))
    summary = module.check_latentsync_gguf(path)
    assert summary["version"] == 3 and summary["tensors"] == 7
    assert set(summary["groups"]) == set(module.LATENTSYNC_TENSOR_GROUPS)
    assert summary["embedded"] == ["detector_config.json", "landmark_config.json"]


@pytest.mark.parametrize(
    "content, reason",
    [
        (gguf_bytes(latentsync_metadata(), magic=b"GGML"), "gguf_magic"),
        (gguf_bytes(latentsync_metadata(), version=2), "gguf_version"),
        (gguf_bytes(latentsync_metadata())[:-3], "gguf_truncated"),
        (gguf_bytes(latentsync_metadata(), tensors=8), "gguf_tensor_names"),
        (
            gguf_bytes(latentsync_metadata(**{"audiocpp.model_spec.family": "x"})),
            "gguf_family",
        ),
        (
            gguf_bytes(
                latentsync_metadata(
                    **{"audiocpp.tensor_names": ["weights/face.mask"] * 7}
                )
            ),
            "gguf_missing_tensors",
        ),
        (
            gguf_bytes(
                latentsync_metadata(
                    **{"audiocpp.embedded_files.names": ["detector_config.json"]}
                )
            ),
            "gguf_missing_configs",
        ),
        (b"GGUF" + (3).to_bytes(4, "little"), "gguf_truncated"),
        (
            b"GGUF"
            + (3).to_bytes(4, "little")
            + (0).to_bytes(8, "little")
            + (1).to_bytes(8, "little")
            + (2**62).to_bytes(8, "little"),
            "gguf_truncated",
        ),
    ],
)
def test_the_gguf_header_check_refuses_bad_packages(tmp_path, content, reason):
    path = tmp_path / "bad.gguf"
    path.write_bytes(content)
    with pytest.raises(ValueError) as error:
        module.check_latentsync_gguf(path)
    assert str(error.value) == reason


def test_the_gguf_header_is_bounded_and_never_follows_a_link(tmp_path):
    path = tmp_path / "ok.gguf"
    path.write_bytes(gguf_bytes(latentsync_metadata()))
    link = tmp_path / "link.gguf"
    link.symlink_to(path)
    with pytest.raises(OSError):
        module.check_latentsync_gguf(link)
    # A header longer than the read bound is truncated, never read in full.
    big = latentsync_metadata(**{"audiocpp.embedded_files.data": b"x" * 4096})
    (tmp_path / "big.gguf").write_bytes(gguf_bytes(big))
    with pytest.raises(ValueError):
        module.gguf_header(tmp_path / "big.gguf", limit=1024)
    nested = gguf_bytes(latentsync_metadata())
    # Swap the u8 array's element type for "array": nested arrays are refused.
    marker = (9).to_bytes(4, "little") + (0).to_bytes(4, "little")
    (tmp_path / "nested.gguf").write_bytes(
        nested.replace(marker, (9).to_bytes(4, "little") * 2, 1)
    )
    with pytest.raises(ValueError):
        module.check_latentsync_gguf(tmp_path / "nested.gguf")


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


# ---------------------------------------------------------------- jobs (fakes)


@pytest.mark.asyncio
async def test_dub_mode_runs_the_sandbox_trims_labels_and_muxes(layout, caplog):
    caplog.set_level(logging.INFO)
    launcher = FakeLauncher()
    coordinator, broker = FakeCoordinator(), FakeBroker()
    mux = FakeMux()
    events = []
    backend = backend_for(
        layout, launcher, mux=mux, gpu_coordinator=coordinator, exclusive_broker=broker
    )
    result = await backend.generate(
        lipsync(),
        inputs=(face_input(), audio_input(wav_of(3.0))),
        progress=lambda *event: events.append(event),
    )
    assert isinstance(result, GeneratedMedia) and result.content == MP4
    assert result.mime_type == "video/mp4" and result.model_id == "latentsync-1.6"
    details = result.details
    assert details["mode"] == "dub" and details["voice"] == "audio"
    assert (details["width"], details["height"], details["fps"]) == (REF_W, REF_H, 25)
    assert details["frames"] == 75 and details["duration_seconds"] == 3.0
    assert details["ai_label"] is True and details["seed"] == 1234
    # Voice normalized to 48 kHz mono within ceil(3.0) s, reference trimmed to 4 s.
    assert mux.calls[0] == ("wav", 48000, 1, 3)
    assert mux.calls[1] == ("face", FACE_MP4, 25, 4, 1280, 720)
    kind, size, head, spec = mux.calls[2]
    assert kind == "mux" and size == FRAME_BYTES * 75 and head == b"RIFF"
    assert spec.audio is True and spec.frames == 75 and spec.fps == 25
    assert spec.comment.startswith("AI-generated by Aevra latentsync-1.6@")
    command = launcher.commands[0]
    assert option(command, "seed") == "1234"
    assert host_path(command, "/model/latentsync.gguf") == layout["gguf"]
    assert host_path(command, "/opt/audiocpp") == layout["build"] / "bin"
    assert launcher.options[0]["timeout"] == 1500
    assert launcher.options[0]["env"] == {}
    assert launcher.inputs == {
        "face.mp4": (len(b"REFERENCE-MP4"), 0o600),
        "voice.wav": (len(wav_of(3.0, 48000)), 0o600),
    }
    assert coordinator.events == ["try", "release"]
    assert broker.events == [("acquire", "lipsync"), ("release", "grant-1")]
    assert ("loading", None, None) in events and ("muxing", None, None) in events
    assert job_dirs(layout) == []
    assert "lipsync_finished code=ok mode=dub" in caplog.text
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_talk_mode_makes_a_clip_from_the_picture_first(layout):
    video, launcher = FakeVideo(), FakeLauncher()
    mux = FakeMux()
    backend = backend_for(layout, launcher, video_backend=video, mux=mux)
    picture = png_bytes(48, 64)
    result = await backend.generate(
        lipsync(seed=99),
        inputs=(face_input(picture, "image/png"), audio_input(wav_of(9.6))),
    )
    assert result.details["mode"] == "talk"
    assert result.details["talk_model"] == "wan22-i2v-a14b"
    request, inputs = video.calls[0]
    assert request.kind == "video" and (request.width, request.height) == (480, 832)
    assert request.seconds == 3 and request.fps == 16 and request.seed == 99
    assert request.prompt == layout["config"]["talk"]["prompt"]
    assert inputs[0].role == "first_frame" and inputs[0].content == picture
    assert mux.calls[1][1] == TALK_MP4 and mux.calls[1][3] == 11
    assert result.details["frames"] == 240
    assert job_dirs(layout) == []


@pytest.mark.asyncio
async def test_talk_mode_uses_the_translated_prompt_when_given(layout):
    video = FakeVideo()
    backend = backend_for(layout, video_backend=video)
    await backend.generate(
        lipsync(prompt=PROMPT),
        inputs=(face_input(png_bytes(64, 48), "image/png"), audio_input()),
    )
    assert video.calls[0][0].prompt == PROMPT
    assert (video.calls[0][0].width, video.calls[0][0].height) == (832, 480)


@pytest.mark.parametrize(
    "video_error, code",
    [
        ("video_busy", "lipsync_busy"),
        ("video_exclusive_required", "lipsync_exclusive_required"),
        ("video_worker_failed", "lipsync_talk_failed"),
        ("video_unavailable", "lipsync_talk_failed"),
    ],
)
@pytest.mark.asyncio
async def test_talk_failures_map_to_lipsync_codes(layout, video_error, code):
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher, video_backend=FakeVideo(error=video_error))
    with pytest.raises(GenerationError) as error:
        await backend.generate(
            lipsync(),
            inputs=(face_input(png_bytes(), "image/png"), audio_input()),
        )
    assert error.value.code == code
    assert launcher.commands == [] and job_dirs(layout) == []


@pytest.mark.asyncio
async def test_talk_needs_a_video_backend_and_a_readable_picture(layout):
    backend = backend_for(layout)
    with pytest.raises(GenerationError) as error:
        await backend.generate(
            lipsync(), inputs=(face_input(png_bytes(), "image/png"), audio_input())
        )
    assert error.value.code == "lipsync_talk_unavailable"
    backend = backend_for(layout, video_backend=FakeVideo())
    for picture in (
        b"\x89PNG\r\n\x1a\nbroken",
        png_bytes(40, 30)[:20],
        png_bytes(40, 31),
    ):
        with pytest.raises(GenerationError) as error:
            await backend.generate(
                lipsync(), inputs=(face_input(picture, "image/png"), audio_input())
            )
        assert error.value.code == "lipsync_face_invalid"
    backend = backend_for(layout, video_backend=FakeVideo(mime="image/png"))
    with pytest.raises(GenerationError) as error:
        await backend.generate(
            lipsync(), inputs=(face_input(png_bytes(), "image/png"), audio_input())
        )
    assert error.value.code == "lipsync_talk_failed"


@pytest.mark.asyncio
async def test_speech_text_is_read_by_the_speech_backend(layout):
    speech = FakeSpeech(seconds=2.0)
    backend = backend_for(layout, speech_backend=speech)
    result = await backend.generate(lipsync(audio=False), inputs=(face_input(),))
    assert result.details["voice"] == "speech" and result.details["frames"] == 50
    assert speech.calls[0].kind == "speech"
    assert speech.calls[0].speech_text == SPEECH_TEXT


@pytest.mark.parametrize(
    "speech, code",
    [
        (None, "lipsync_voice_unavailable"),
        (FakeSpeech(error="speech_busy"), "lipsync_busy"),
        (FakeSpeech(error="speech_too_long"), "lipsync_audio_too_long"),
        (FakeSpeech(error="speech_worker_failed"), "lipsync_voice_failed"),
        (FakeSpeech(raw="not media"), "lipsync_voice_failed"),
    ],
)
@pytest.mark.asyncio
async def test_speech_failures_map_to_lipsync_codes(layout, speech, code):
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher, speech_backend=speech)
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(audio=False), inputs=(face_input(),))
    assert error.value.code == code
    assert launcher.commands == [] and job_dirs(layout) == []


@pytest.mark.parametrize(
    "content, code",
    [
        (b"not a wav", "lipsync_audio_invalid"),
        (wav_of(0.49), "lipsync_audio_invalid"),
        (wav_of(30.01), "lipsync_audio_too_long"),
    ],
)
@pytest.mark.asyncio
async def test_voice_bounds_are_checked_before_any_work(layout, content, code):
    launcher, mux = FakeLauncher(), FakeMux()
    backend = backend_for(layout, launcher, mux=mux)
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input(content)))
    assert error.value.code == code
    assert mux.calls == [] and launcher.commands == []


@pytest.mark.asyncio
async def test_exactly_thirty_seconds_and_half_a_second_are_accepted(layout):
    for seconds, frames in ((30.0, 750), (0.5, 12)):
        backend = backend_for(layout)
        result = await backend.generate(
            lipsync(), inputs=(face_input(), audio_input(wav_of(seconds)))
        )
        assert result.details["frames"] == frames


@pytest.mark.asyncio
async def test_a_wav_the_mux_refuses_is_invalid_audio(layout):
    backend = backend_for(layout, mux=FakeMux(wav_error="media_input_invalid"))
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == "lipsync_audio_invalid"


@pytest.mark.parametrize(
    "mux_error, code",
    [
        ("media_input_invalid", "lipsync_face_invalid"),
        ("media_disk_insufficient", "lipsync_disk_insufficient"),
        ("media_encode_failed", "lipsync_mux_failed"),
    ],
)
@pytest.mark.asyncio
async def test_reference_failures_map_to_codes(layout, mux_error, code):
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher, mux=FakeMux(face_error=mux_error))
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == code
    assert launcher.commands == []


@pytest.mark.asyncio
async def test_a_reference_receipt_off_the_envelope_is_refused(layout):
    for face in (dict(fps=24), dict(width=1300), dict(height="24")):
        backend = backend_for(layout, mux=FakeMux(face=face))
        with pytest.raises(GenerationError) as error:
            await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
        assert error.value.code == "lipsync_face_invalid"


@pytest.mark.parametrize(
    "request_value, inputs, code",
    [
        (
            GenerationRequest(kind="image", prompt="x"),
            (),
            "lipsync_request_invalid",
        ),
        (None, (), "lipsync_request_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_other_requests_are_invalid(layout, request_value, inputs, code):
    with pytest.raises(GenerationError) as error:
        await backend_for(layout).generate(request_value, inputs=inputs)
    assert error.value.code == code


@pytest.mark.asyncio
async def test_inputs_must_match_the_request(layout):
    backend = backend_for(layout)
    cases = [
        (lipsync(), (face_input(),)),
        (lipsync(), (face_input(), face_input())),
        (lipsync(audio=False), (face_input(), audio_input())),
        (
            lipsync(),
            (
                audio_input(),
                ResolvedInput("audio", AUDIO_ID, "audio/wav", "0" * 64, b""),
            ),
        ),
    ]
    for request, inputs in cases:
        with pytest.raises(GenerationError) as error:
            await backend.generate(request, inputs=inputs)
        assert error.value.code == "lipsync_request_invalid"
    with pytest.raises(GenerationError) as error:
        await backend.generate(
            lipsync(), inputs=(face_input(), audio_input(media_type="audio/mpeg"))
        )
    assert error.value.code == "lipsync_audio_invalid"


@pytest.mark.asyncio
async def test_consent_is_required_by_the_schema_and_the_backend(layout):
    with pytest.raises(ValueError):
        lipsync(consent=False)
    request = lipsync().model_copy(update={"consent": False})
    with pytest.raises(GenerationError) as error:
        await backend_for(layout).generate(
            request, inputs=(face_input(), audio_input())
        )
    assert error.value.code == "lipsync_consent_required"


@pytest.mark.asyncio
async def test_a_disabled_or_broken_backend_refuses_as_unavailable(layout):
    for environ in ({}, {module.FLAG: "0"}):
        backend = backend_for(layout, environ=environ)
        with pytest.raises(GenerationError) as error:
            await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
        assert error.value.code == "lipsync_unavailable"
    # A build that changed after readiness fails the per-job full hash.
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher)
    cli = layout["build"] / "bin" / "audiocpp_cli"
    data = bytearray(cli.read_bytes())
    data[-2] ^= 1
    cli.write_bytes(bytes(data))
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == "lipsync_unavailable" and launcher.commands == []


@pytest.mark.parametrize(
    "extra, code",
    [
        (dict(gpus=((0, 9000),)), "lipsync_exclusive_required"),
        (dict(gpus=()), "lipsync_exclusive_required"),
        (dict(memory_probe=lambda: 1000), "lipsync_memory_insufficient"),
        (dict(memory_probe=lambda: None), "lipsync_memory_insufficient"),
        (dict(gpu_coordinator=FakeCoordinator(grant=False)), "lipsync_busy"),
        (dict(exclusive_broker=FakeBroker(grant=None)), "lipsync_exclusive_required"),
        (dict(devices=lambda index: None), "lipsync_gpu_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_gpu_and_memory_refusals_never_start_the_sandbox(layout, extra, code):
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher, **extra)
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == code
    assert launcher.commands == [] and job_dirs(layout) == []
    coordinator = extra.get("gpu_coordinator")
    if coordinator is not None:
        assert coordinator.held is None


@pytest.mark.asyncio
async def test_the_gpu_with_the_most_free_memory_is_pinned(layout):
    launcher = FakeLauncher()
    seen = []
    backend = backend_for(
        layout,
        launcher,
        gpus=((0, 11000), (1, 30000)),
        devices=lambda index: seen.append(index) or ("/dev/null",),
    )
    await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert seen == [1]
    command = launcher.commands[0]
    env = command.index("CUDA_VISIBLE_DEVICES")
    assert command[env + 1] == "1"


@pytest.mark.asyncio
async def test_low_disk_and_an_unsafe_work_root_are_refused(layout):
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher, disk_probe=lambda path: 40 * 1024**3)
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == "lipsync_disk_insufficient"
    layout["jobs"].mkdir(mode=0o755, exist_ok=True)
    os.chmod(layout["jobs"], 0o755)
    backend = backend_for(layout, launcher)
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == "lipsync_workdir_unavailable"
    assert launcher.commands == []


@pytest.mark.parametrize(
    "launcher, code",
    [
        (FakeLauncher(returncode=1), "lipsync_worker_failed"),
        (FakeLauncher(timeout=True), "lipsync_timeout"),
        (FakeLauncher(error=OSError("exec")), "lipsync_worker_failed"),
        (FakeLauncher(error=ValueError("launcher")), "lipsync_worker_failed"),
        (FakeLauncher(frames=50), "lipsync_output_invalid"),
        (FakeLauncher(frames=200), "lipsync_output_invalid"),
        (FakeLauncher(extra_bytes=1), "lipsync_output_invalid"),
        (FakeLauncher(extra_bytes=-1), "lipsync_output_invalid"),
        (FakeLauncher(symlink=True), "lipsync_output_invalid"),
        (FakeLauncher(metadata=lambda m: "{not json"), "lipsync_output_invalid"),
        (
            FakeLauncher(metadata=lambda m: dict(m, width=REF_W + 2)),
            "lipsync_output_invalid",
        ),
        (FakeLauncher(metadata=lambda m: dict(m, fps=16)), "lipsync_output_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_worker_failures_and_bad_output_are_finite_and_clean_up(
    layout, launcher, code
):
    coordinator, broker = FakeCoordinator(), FakeBroker()
    mux = FakeMux()
    backend = backend_for(
        layout, launcher, mux=mux, gpu_coordinator=coordinator, exclusive_broker=broker
    )
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == code
    assert [call[0] for call in mux.calls] == ["wav", "face"]
    assert coordinator.held is None and coordinator.events == ["try", "release"]
    assert broker.events[-1] == ("release", "grant-1")
    assert job_dirs(layout) == []


@pytest.mark.parametrize(
    "error, code",
    [
        ("media_disk_insufficient", "lipsync_disk_insufficient"),
        ("media_probe_invalid", "lipsync_mux_failed"),
    ],
)
@pytest.mark.asyncio
async def test_mux_failures_map_to_finite_codes(layout, error, code):
    backend = backend_for(layout, mux=FakeMux(mux_error=error))
    with pytest.raises(GenerationError) as raised:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert raised.value.code == code
    assert job_dirs(layout) == []


@pytest.mark.asyncio
async def test_a_labeler_refusal_is_an_invalid_output_and_label_off_skips_it(layout):
    def refuse(path, width, height, frames):
        raise ValueError("label_frames")

    backend = backend_for(layout, labeler=refuse)
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == "lipsync_output_invalid"
    mux = FakeMux()
    backend = backend_for(layout, labeler=refuse, label=False, mux=mux)
    result = await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert result.details["ai_label"] is False
    # Off or metadata: no AI comment from the backend either (ADR-227 §7, O5).
    assert [call[3].comment for call in mux.calls if call[0] == "mux"] == [""]


@pytest.mark.asyncio
async def test_the_real_label_is_painted_on_the_kept_frames(layout):
    from src.infrastructure.media_label import label_raw_frames

    painted = []

    def labeler(path, width, height, frames):
        count = label_raw_frames(path, width, height, frames)
        painted.append(Path(path).read_bytes())
        return count

    backend = backend_for(layout, labeler=labeler)
    await backend.generate(lipsync(), inputs=(face_input(), audio_input(wav_of(1.0))))
    data = painted[0]
    assert len(data) == FRAME_BYTES * 25
    assert data != bytes([7]) * len(data)


@pytest.mark.asyncio
async def test_cancellation_retires_the_sandbox_and_returns_the_gpu(layout, caplog):
    caplog.set_level(logging.INFO)
    launcher = FakeLauncher(hang=True)
    coordinator, broker = FakeCoordinator(), FakeBroker()
    backend = backend_for(
        layout, launcher, gpu_coordinator=coordinator, exclusive_broker=broker
    )
    task = asyncio.create_task(
        backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    )
    await wait_for(launcher.started.is_set, task)
    assert len(job_dirs(layout)) == 1
    task.cancel()
    results = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert coordinator.held is None and coordinator.events == ["try", "release"]
    assert broker.events == [("acquire", "lipsync"), ("release", "grant-1")]
    assert job_dirs(layout) == []
    assert not backend.admission.locked()
    assert "lipsync_finished code=cancelled" in caplog.text


@pytest.mark.asyncio
async def test_cancellation_during_the_talking_clip_cleans_up(layout):
    video, launcher = FakeVideo(hang=True), FakeLauncher()
    backend = backend_for(layout, launcher, video_backend=video)
    task = asyncio.create_task(
        backend.generate(
            lipsync(), inputs=(face_input(png_bytes(), "image/png"), audio_input())
        )
    )
    await wait_for(lambda: video.calls, task)
    task.cancel()
    results = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert launcher.commands == [] and job_dirs(layout) == []


@pytest.mark.asyncio
async def test_a_grant_arriving_after_cancellation_is_released(layout):
    broker = FakeBroker(block=True)
    launcher = FakeLauncher()
    backend = backend_for(layout, launcher, exclusive_broker=broker)
    task = asyncio.create_task(
        backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    )
    await wait_for(lambda: broker.events, task)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    broker.gate.set()
    for _ in range(50):
        if ("release", "grant-1") in broker.events:
            break
        await asyncio.sleep(0.01)
    assert broker.events == [("acquire", "lipsync"), ("release", "grant-1")]
    assert launcher.commands == [] and job_dirs(layout) == []


@pytest.mark.asyncio
async def test_a_second_job_while_one_runs_is_busy(layout):
    launcher = FakeLauncher(hang=True)
    backend = backend_for(layout, launcher)
    first = asyncio.create_task(
        backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    )
    await wait_for(launcher.started.is_set, first)
    with pytest.raises(GenerationError) as error:
        await backend.generate(lipsync(), inputs=(face_input(), audio_input()))
    assert error.value.code == "lipsync_busy"
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert job_dirs(layout) == []


@pytest.mark.asyncio
async def test_a_failing_progress_sink_never_fails_the_job(layout, caplog):
    def sink(*event):
        raise RuntimeError("sink")

    result = await backend_for(layout).generate(
        lipsync(), inputs=(face_input(), audio_input()), progress=sink
    )
    assert result.mime_type == "video/mp4"
    assert "lipsync_progress_sink_failed" in caplog.text


# ---------------------------------------------------------------- job manager


def put(store, owner, content, name):
    return store.put(owner, content, name=name, kind="files", source="upload")


@pytest.mark.asyncio
async def test_the_job_manager_stores_the_reviewed_mp4(layout, tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    try:
        backend = backend_for(layout)
        reviewed = []

        async def review(request, result, inputs):
            reviewed.append(
                (result.details["ai_label"], [item.role for item in inputs])
            )
            return result

        owner = uuid4()
        face = put(store, owner, FACE_MP4, "mat.mp4")
        voice = put(store, owner, wav_of(2.0), "giong.wav")
        jobs = GenerationJobs(
            asyncio.Lock(),
            backends={"lipsync": backend},
            enabled_kinds={"image", "lipsync"},
            store=store,
            prepare=screening(keep_request),
            review=review,
        )
        request = GenerationRequest(
            kind="lipsync",
            consent=True,
            inputs=[
                MediaInput(artifact_id=face["id"], role="face"),
                MediaInput(artifact_id=voice["id"], role="audio"),
            ],
        )
        row = jobs.start(owner, request)
        await asyncio.gather(*jobs.tasks.values(), return_exceptions=True)
        row = jobs.get(owner, UUID(row["id"]))
        assert row["state"] == "succeeded", row
        assert row["mime_type"] == "video/mp4" and row["name"] == "lipsync.mp4"
        assert reviewed == [(True, ["face", "audio"])]
        await jobs.close()
    finally:
        store.close()


@pytest.mark.asyncio
async def test_the_job_manager_timeout_cancels_and_cleans_up(layout, tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    try:
        launcher = FakeLauncher(hang=True)
        coordinator = FakeCoordinator()
        backend = backend_for(layout, launcher, gpu_coordinator=coordinator)
        backend.timeout_seconds = lambda kind="lipsync": 0.5

        async def review(request, result, inputs):
            return result

        owner = uuid4()
        face = put(store, owner, FACE_MP4, "mat.mp4")
        voice = put(store, owner, wav_of(2.0), "giong.wav")
        jobs = GenerationJobs(
            asyncio.Lock(),
            backends={"lipsync": backend},
            enabled_kinds={"image", "lipsync"},
            store=store,
            prepare=screening(keep_request),
            review=review,
        )
        request = GenerationRequest(
            kind="lipsync",
            consent=True,
            inputs=[
                MediaInput(artifact_id=face["id"], role="face"),
                MediaInput(artifact_id=voice["id"], role="audio"),
            ],
        )
        row = jobs.start(owner, request)
        await asyncio.gather(*jobs.tasks.values(), return_exceptions=True)
        row = jobs.get(owner, UUID(row["id"]))
        assert row["state"] == "failed" and row["error"] == {
            "code": "generation_timeout"
        }
        assert launcher.started.is_set() and coordinator.held is None
        assert job_dirs(layout) == []
        await jobs.close()
    finally:
        store.close()


# ---------------------------------------------------------------- real sandbox

FAKE_CLI = r"""#!/usr/bin/python3 -IS
import json, math, subprocess, sys, wave
args = sys.argv[1:]
options = dict(
    args[i + 1].split("=", 1) for i, item in enumerate(args) if item == "--request-option"
)
assert args[args.index("--model") + 1] == "/model/latentsync.gguf"
assert open("/model/latentsync.gguf", "rb").read(4) == b"GGUF"
import os, shutil
# The real CLI spawns "ffmpeg" by name and unpacks the GGUF's configs under /tmp.
assert shutil.which("ffmpeg") == "/usr/bin/ffmpeg"
os.makedirs("/tmp/audiocpp-gguf/fixture")
with open("/tmp/audiocpp-gguf/fixture/detector_config.json", "w") as stream:
    stream.write("{}")
assert args[args.index("--threads") + 1] == os.environ["OMP_NUM_THREADS"]
fps = int(options["fps"])
probe = subprocess.run(
    ["/usr/bin/ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
     "stream=width,height", "-of", "json", options["reference_video_file"]],
    capture_output=True, check=True,
)
stream = json.loads(probe.stdout)["streams"][0]
width, height = stream["width"], stream["height"]
with wave.open(args[args.index("--audio") + 1], "rb") as reader:
    seconds = reader.getnframes() / reader.getframerate()
frames = math.ceil(seconds * fps) + 3
try:
    open("/model/latentsync.gguf", "ab")
    sys.exit(9)
except OSError:
    pass
try:
    open("/in/face.mp4", "ab")
    sys.exit(9)
except OSError:
    pass
import socket
try:
    socket.create_connection(("192.0.2.1", 53), timeout=1)
    sys.exit(8)
except OSError:
    pass
with open("/out/latentsync_video_rgb24.rgb", "wb") as stream:
    for index in range(frames):
        stream.write(bytes([index % 256, 80, 160]) * (width * height))
with open("/out/latentsync_video.json", "w") as stream:
    json.dump(dict(format="rgb24", width=width, height=height, frames=frames,
                   fps=fps, file="latentsync_video_rgb24.rgb"), stream)
"""


def real_layout(layout):
    """Swap in a GGUF-looking stand-in and a stand-in CLI build for the real sandbox run."""
    with open(layout["gguf"], "r+b") as stream:
        stream.write(b"GGUF")
    layout["config"]["model"]["sha256"] = sha(layout["gguf"].read_bytes())
    write_config(layout["configs"], layout["config"])
    shutil.rmtree(layout["build"])
    make_build(layout["build"], files={"audiocpp_cli": FAKE_CLI.encode()})


def tiny_face_mp4(tmp_path):
    """Encode a 2 s 96x64 silent H.264 clip with the host FFmpeg (no sandbox needed for a fixture)."""
    path = tmp_path / "face-source.mp4"
    subprocess.run(
        [
            "/usr/bin/ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-threads",
            "1",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=96x64:rate=10:duration=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-threads",
            "1",
            str(path),
        ],
        check=True,
        timeout=60,
    )
    return path.read_bytes()


@needs_real
@pytest.mark.asyncio
async def test_real_sandbox_dub_run_with_a_stand_in_cli(layout, tmp_path):
    from src.infrastructure.media_mux import MediaMux

    real_layout(layout)
    mux = MediaMux(layout["jobs"], threads=1, min_free_bytes=0)
    backend = backend_for(
        layout,
        launcher=None,
        mux=mux,
        labeler=None,
        devices=lambda index: (),
        disk_probe=lambda path: 100 * 1024**3,
    )
    backend.launcher = None
    face = tiny_face_mp4(tmp_path)
    result = await backend.generate(
        lipsync(seed=5), inputs=(face_input(face), audio_input(wav_of(1.5)))
    )
    details = result.details
    assert result.mime_type == "video/mp4" and result.content[4:8] == b"ftyp"
    assert (details["width"], details["height"], details["fps"]) == (96, 64, 25)
    assert details["frames"] == 37 and details["ai_label"] is True
    assert details["reference_frames"] == 50
    assert job_dirs(layout) == []


@needs_real
@pytest.mark.asyncio
async def test_real_sandbox_cancellation_retires_the_namespace(layout, tmp_path):
    from src.infrastructure.media_mux import MediaMux

    real_layout(layout)
    hanging = FAKE_CLI.replace(
        "frames = math.ceil", "import time\ntime.sleep(60)\nframes = math.ceil"
    )
    shutil.rmtree(layout["build"])
    make_build(layout["build"], files={"audiocpp_cli": hanging.encode()})
    mux = MediaMux(layout["jobs"], threads=1, min_free_bytes=0)
    backend = backend_for(layout, launcher=None, mux=mux, devices=lambda index: ())
    backend.launcher = None
    face = tiny_face_mp4(tmp_path)
    task = asyncio.create_task(
        backend.generate(lipsync(), inputs=(face_input(face), audio_input(wav_of(1.0))))
    )
    marker = "audiocpp_cli .*--request-option seed=1234 --out-dir /out"

    def cli_running():
        found = subprocess.run(["pgrep", "-f", "--", marker], capture_output=True)
        return found.returncode == 0

    await wait_for(cli_running, task, seconds=60)
    started = time.monotonic()
    task.cancel()
    results = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert time.monotonic() - started < 15
    assert not any(entry.name.startswith("lipsync-") for entry in job_dirs(layout))
    assert not cli_running()


PROBE_CLI = r"""#!/usr/bin/python3 -IS
import os, sys
# The GPU-free probes see no NVIDIA node, no GPU, no /sys and no network, and can write /tmp.
assert not [name for name in os.listdir("/dev") if name.startswith("nvidia")]
assert os.environ["CUDA_VISIBLE_DEVICES"] == "" and not os.path.exists("/sys/bus")
os.makedirs("/tmp/audiocpp-gguf/fixture")
import socket
try:
    socket.create_connection(("192.0.2.1", 53), timeout=1)
    sys.exit(8)
except OSError:
    pass
outputs = {"--version": VERSION, "--list-loaders": LOADERS, "--inspect": INSPECT}
sys.stdout.write(outputs[sys.argv[1]])
"""


@needs_real
def test_real_probe_sandbox_hides_the_gpu(layout):
    from scripts import lipsync_model_verify as tool

    gguf_layout(layout)
    cli = (
        PROBE_CLI.replace("VERSION", repr(REAL_VERSION))
        .replace("LOADERS", repr(REAL_LOADERS))
        .replace("INSPECT", repr(REAL_INSPECT))
    )
    shutil.rmtree(layout["build"])
    make_build(layout["build"], files={"audiocpp_cli": cli.encode()})
    records = tool.cli_records(
        config_of(layout), layout["gguf"], layout["build"] / "bin"
    )
    assert all(record["ok"] for record in records), records


# ---------------------------------------------------------------- wiring and texts


def test_every_lipsync_code_has_vietnamese_panel_text():
    source = (ROOT / "apps/harness/static/aevra/codes.js").read_text(encoding="utf-8")
    block = source.split("export const PANEL_ERRORS = Object.freeze({", 1)[1].split(
        "});", 1
    )[0]
    texts = dict(re.findall(r"^\s+([a-z_]+): \"(.+)\",$", block, re.M))
    for code in module.CODES:
        assert code in texts, code
        assert re.search(r"[ăâđêôơưàáảãạ]", texts[code]), code


def test_the_stack_no_longer_accepts_lip_sync():
    """Dropped on 2026-12-26 (ADR-227 §16): only an empty or 0 line passes the preflight."""
    from scripts.aevra_stack import APP_FLAGS

    assert APP_FLAGS["ASSISTANT_LIPSYNC_MODEL"] == frozenset({""})
    assert APP_FLAGS["ASSISTANT_LIPSYNC_ENABLED"] == frozenset({"", "0"})
