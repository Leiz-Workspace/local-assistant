"""Verify the Wan2.2 video backend (ADR-227 WP15) with fake processes, fake files and a fake mux.

No model, GPU, uv worker, CORE or app runs: the worker is a scripted fake child, the model files
are small sparse stand-ins pinned by a test config, and the FFmpeg mux is an in-process fake
(the real mux has its own tests in test_media_mux.py).
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import re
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
from src.application.services.media_safety import label_rects
from src.infrastructure import video_generation as module
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.media_mux import MediaMuxError, MuxResult
from src.infrastructure.video_generation import (
    ConfigError,
    VideoReadiness,
    WanVideoBackend,
    create_video_backend,
    load_config,
    parse_config,
    parse_event,
    resolve_files,
)

ROOT = Path(__file__).resolve().parents[1]
UV = "/opt/fake/bin/uv"
PROMPT = "PRIVATE-PROMPT a red kite over the rice fields"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
SECRETS = {
    "HTTP_PROXY": "http://proxy.invalid:3128",
    "HF_TOKEN": "hf_PRIVATE",
    "VAULT_TOKEN": "PRIVATE",
    "DATABASE_URL": "postgresql+psycopg://PRIVATE",
    "PYTHONPATH": "/evil",
    "LD_PRELOAD": "/evil.so",
}
WIDTH, HEIGHT, FPS = 256, 256, 4
REVISIONS = {
    "base": "1" * 40,
    "experts": "2" * 40,
    "loras": "3" * 40,
}


async def keep_request(owner, request, inputs):
    """Stand in for the L0 prepare hook (marked with ``screening``): keep the request."""
    return request


def png_bytes(width=64, height=48, color=(12, 34, 56)):
    """Encode a small synthetic PNG."""
    stream = io.BytesIO()
    Image.new("RGB", (width, height), color).save(stream, format="PNG")
    return stream.getvalue()


FIRST_PNG = png_bytes()


def write_file(path, *, sparse=0, text=None):
    """Write one stand-in file and return its pinned entry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if sparse:
        with open(path, "wb") as stream:
            stream.truncate(sparse)
    else:
        path.write_text(text, encoding="utf-8")
    data = path.read_bytes()
    return dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


def make_layout(tmp_path, subdir="candidates/video"):
    """Lay out stand-in model files under models/<subdir> and a config pinning them."""
    models = tmp_path / "models"
    files = {
        "base": {
            name: (4096 + index if name.endswith(".safetensors") else 0)
            for index, name in enumerate(module.BASE_REQUIRED)
        },
        "experts": {"High/high.gguf": 8192, "Low/low.gguf": 8193},
        "loras": {"high.safetensors": 2048, "low.safetensors": 2049},
    }
    dirs = {"base": "fake-base", "experts": "fake-gguf", "loras": "fake-loras"}
    components = {}
    for name, table in files.items():
        directory = models / subdir / dirs[name]
        pinned = {}
        for relative, sparse in table.items():
            pinned[relative] = write_file(
                directory / relative,
                sparse=sparse,
                text=None if sparse else json.dumps({"file": relative}),
            )
        components[name] = dict(
            repository=f"fixture/{name}",
            revision=REVISIONS[name],
            dir=dirs[name],
            files=pinned,
        )
    config = dict(
        schema=1,
        model_id=module.DEFAULT_MODEL,
        name="fixture",
        license="fixture",
        components=components,
        roles=dict(
            high_noise=["experts", "High/high.gguf"],
            low_noise=["experts", "Low/low.gguf"],
            high_lora=["loras", "high.safetensors"],
            low_lora=["loras", "low.safetensors"],
        ),
        sampling=dict(
            steps=4,
            sigmas=[1.0, 0.75, 0.5, 0.25],
            shift=5.0,
            guidance=1.0,
            boundary_ratio=0.9,
            max_sequence_length=512,
        ),
        envelope=dict(
            measured=False,
            fps=FPS,
            sizes=[[WIDTH, HEIGHT], [320, 256]],
            max_seconds=2,
            first_frame_sizes={f"{WIDTH}x{HEIGHT}": [256, 256]},
            min_free_vram_mib=14336,
            min_available_mib=20480,
            worker_seconds=60,
        ),
    )
    config_dir = tmp_path / "configs"
    config_dir.mkdir()
    (config_dir / module.MODELS[module.DEFAULT_MODEL]).write_text(json.dumps(config))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    worker = scripts / "video_generation_worker.py"
    worker.write_text("# fake worker\n")
    lock = scripts / "video_generation_worker.py.lock"
    lock.write_text("version = 1\n")
    work = tmp_path / "jobs"
    return dict(
        models=models,
        config_dir=config_dir,
        config=config,
        worker=worker,
        lock=lock,
        root=tmp_path,
        work=work,
    )


@pytest.fixture
def layout(tmp_path):
    """Return the fake model tree, config, worker files and job root of one test."""
    return make_layout(tmp_path)


class FakeWriter:
    """Collect what the host writes to the worker's stdin."""

    def __init__(self):
        self.data, self.closed = b"", False
        self.wrote = asyncio.Event()

    def write(self, data):
        self.data += data

    async def drain(self):
        return None

    def close(self):
        self.closed = True
        self.wrote.set()


class FakeChild:
    """Stand in for an asyncio subprocess whose behaviour a test scripts."""

    count = 60000
    live = {}

    def __init__(self):
        FakeChild.count += 1
        self.pid = FakeChild.count
        FakeChild.live[self.pid] = self
        self.returncode = None
        self.stdin = FakeWriter()
        self.stdout = asyncio.StreamReader()
        self.done = asyncio.Event()

    def send(self, value):
        """Write one JSON line to stdout."""
        self.stdout.feed_data((json.dumps(value) + "\n").encode())

    def finish(self, code, output=b""):
        """Emit trailing bytes, close stdout and exit with code."""
        if self.returncode is not None:
            return
        if output:
            self.stdout.feed_data(output)
        self.stdout.feed_eof()
        self.returncode = code
        self.done.set()

    async def wait(self):
        await self.done.wait()
        return self.returncode


class FakeSpawner:
    """Record each launch and run a scripted coroutine as the worker."""

    def __init__(self, script):
        self.script, self.calls, self.children, self.tasks = script, [], [], []

    async def __call__(self, *argv, **kwargs):
        self.calls.append((argv, kwargs))
        child = FakeChild()
        self.children.append(child)
        self.tasks.append(asyncio.ensure_future(self.script(child, argv)))
        return child


@pytest.fixture(autouse=True)
def killed(monkeypatch):
    """Replace os.killpg: record the group and end the fake child; never signal a real process."""
    groups = []

    def killpg(pid, signal_number):
        if signal_number == 0:
            raise ProcessLookupError
        groups.append((pid, signal_number))
        child = FakeChild.live.get(pid)
        if child is not None:
            child.finish(-9)

    monkeypatch.setattr(module.os, "killpg", killpg)
    return groups


def arg(argv, name):
    """Return the value after a flag in a worker command line."""
    return argv[argv.index(name) + 1]


def receipt_for(body, **over):
    """Return a success receipt matching a worker request."""
    value = dict(
        ok=True,
        width=body["width"],
        height=body["height"],
        frames=body["frames"],
        fps=body["fps"],
        steps=body["steps"],
        device="cuda",
        seconds=12.5,
        peak_rss_mib=9000,
        text_seconds=1.0,
        condition_seconds=1.0,
        high_seconds=4.0,
        low_seconds=4.0,
        decode_seconds=2.0,
        high_steps=2,
        low_steps=2,
        high_lora_dropped=0,
        low_lora_dropped=82,
        peak_cuda_reserved_mib=12000,
    )
    value.update(over)
    return value


def success(*, frame_bytes=None, receipt=None, events=True, seen=None):
    """Script a worker: read the request, stream progress, write the frames and print a receipt."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        body = json.loads(child.stdin.data)
        if seen is not None:
            seen.update(
                body=body,
                argv=argv,
                first=Path(arg(argv, "--first-frame")).read_bytes(),
                first_mode=os.stat(arg(argv, "--first-frame")).st_mode & 0o777,
            )
        if events:
            child.send({"event": "progress", "phase": "encoding_prompt"})
            for step in range(1, body["steps"] + 1):
                child.send(
                    {
                        "event": "progress",
                        "phase": "denoising",
                        "step": step,
                        "total": body["steps"],
                    }
                )
            child.send({"event": "progress", "phase": "decoding"})
        size = body["width"] * body["height"] * 3 * body["frames"]
        data = bytes([90]) * (size if frame_bytes is None else frame_bytes)
        out = Path(arg(argv, "--frames-out"))
        descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        child.finish(0, (json.dumps(receipt or receipt_for(body)) + "\n").encode())

    return script


def failure(code, returncode=2):
    """Script a worker that prints a finite failure receipt."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        child.finish(
            returncode, (json.dumps(dict(ok=False, code=code)) + "\n").encode()
        )

    return script


def raw(output, returncode=0):
    """Script a worker that prints exactly the given bytes."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        child.finish(returncode, output)

    return script


def hang():
    """Script a worker that never answers until its group is killed."""

    async def script(child, argv):
        await child.done.wait()

    return script


class FakeMux:
    """Stand in for MediaMux: record the spec and the frame bytes it was given."""

    def __init__(self, error=None, content=MP4):
        self.error, self.content, self.calls = error, content, []

    async def mux(self, frames_path, audio_path, spec):
        self.calls.append(
            dict(data=Path(frames_path).read_bytes(), audio=audio_path, spec=spec)
        )
        if self.error is not None:
            raise MediaMuxError(self.error)
        return MuxResult(self.content, dict(bytes=len(self.content)))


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


class FakeImage:
    """A first-frame image backend (v1 call signature)."""

    def __init__(self, content=None, mime="image/png", error=None):
        self.content = png_bytes(256, 256) if content is None else content
        self.mime, self.error, self.calls = mime, error, []

    async def generate(self, request):
        self.calls.append(request)
        if self.error is not None:
            raise GenerationError(self.error)
        return GeneratedMedia(self.content, self.mime, "fixture-image", "rev", {})


def backend_for(layout, spawn, *, environ=None, gpus=((0, 15800),), **extra):
    """Build a backend over the fake layout with injected probes, spawner, mux and PATH lookup."""
    environment = {
        module.FLAG: "1",
        "PATH": "/opt/fake/bin:/usr/bin",
        "HOME": "/home/owner",
        **SECRETS,
    }
    if environ is not None:
        environment = environ

    async def probe():
        return list(gpus)

    extra.setdefault("memory_probe", lambda: 65536)
    extra.setdefault("disk_probe", lambda path: 500 * 1024**3)
    extra.setdefault("mux", FakeMux())
    extra.setdefault("mux_tools", lambda: True)
    extra.setdefault("labeler", lambda path, width, height, frames: frames)
    return WanVideoBackend(
        environ=environment,
        config_dir=layout["config_dir"],
        models_root=layout["models"],
        worker=layout["worker"],
        lock=layout["lock"],
        root=layout["root"],
        which=lambda name, path=None: UV if name == "uv" else None,
        gpu_probe=probe,
        spawn=spawn,
        work_root=layout["work"],
        **extra,
    )


def video(**over):
    """Build a video request inside the test envelope."""
    values = dict(
        kind="video", prompt=PROMPT, width=WIDTH, height=HEIGHT, seconds=1, fps=FPS
    )
    values.update(over)
    return GenerationRequest(**values)


def first_frame(content=FIRST_PNG):
    """Return one resolved first-frame input."""
    return ResolvedInput(
        "first_frame",
        str(uuid4()),
        "image/png",
        hashlib.sha256(content).hexdigest(),
        content,
    )


def i2v(**over):
    """Build an image-to-video request with one first-frame input id and its resolved input."""
    item = first_frame()
    request = video(
        inputs=[MediaInput(artifact_id=item.artifact_id, role="first_frame")], **over
    )
    return request, (item,)


def job_dirs(layout):
    """List what is left in the job root (only video-* directories are the backend's)."""
    root = layout["work"]
    return sorted(path.name for path in root.iterdir()) if root.exists() else []


# --- pinned config --------------------------------------------------------------------------


def test_the_committed_config_pins_the_planned_wan22_files():
    config = load_config(
        ROOT / "configs/video-model-wan22-i2v-a14b.json", "wan22-i2v-a14b"
    )
    base, experts, loras = (config.components[name] for name in module.COMPONENTS)
    assert base["repository"] == "Wan-AI/Wan2.2-I2V-A14B-Diffusers"
    assert base["revision"] == "596658fd9ca6b7b71d5057529bbf319ecbc61d74"
    assert experts["repository"] == "QuantStack/Wan2.2-I2V-A14B-GGUF"
    assert experts["revision"] == "6c6717459277b9cd1f72579d78a0fd62a79e57dc"
    assert loras["revision"] == "57adea585d1d21085e2dfc91ce3c7b646cdd9345"
    assert experts["files"]["HighNoise/Wan2.2-I2V-A14B-HighNoise-Q4_K_M.gguf"] == {
        "bytes": 9651728896,
        "sha256": "836250abfaa3411694e2c9cf3a0cc18265329d5156d81aa116d5366b0f8f02e7",
    }
    assert experts["files"]["LowNoise/Wan2.2-I2V-A14B-LowNoise-Q4_K_M.gguf"][
        "sha256"
    ] == ("e2f98d834af009d035c6b0918268f2eba0aa8a63025ce942277e2384d40b0866")
    names = [name for item in config.components.values() for name in item["files"]]
    # Safetensors, GGUF, JSON and the tokenizer only: never a pickle.
    assert not [
        name for name in names if name.endswith((".bin", ".pt", ".pth", ".ckpt"))
    ]
    assert config.revision == "596658fd9ca6+6c6717459277+57adea585d1d"
    assert config.sizes() == {(832, 480), (480, 832)}
    assert config.envelope["fps"] == 16 and config.envelope["max_seconds"] == 5
    assert module.frame_count(5, 16) == 81
    assert config.first_frame_size(832, 480) == (832, 512)
    assert config.sampling["sigmas"] == [1.0, 0.75, 0.5, 0.25]
    assert config.envelope["measured"] is False


def mutate(config, path, value):
    """Return a deep copy of a config with one nested key replaced (None deletes it)."""
    copy = json.loads(json.dumps(config))
    target = copy
    for key in path[:-1]:
        target = target[key]
    if value is None:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return copy


@pytest.mark.parametrize(
    "path,value",
    [
        (("schema",), 2),
        (("model_id",), "other"),
        (("extra",), 1),
        (("components", "base", "revision"), "596658fd"),
        (("components", "base", "dir"), "../escape"),
        (
            ("components", "loras", "files"),
            {"lora.bin": {"bytes": 1, "sha256": "0" * 64}},
        ),
        (
            ("components", "loras", "files"),
            {"../x.safetensors": {"bytes": 1, "sha256": "0" * 64}},
        ),
        (
            ("components", "loras", "files"),
            {"x.safetensors": {"bytes": 0, "sha256": "0" * 64}},
        ),
        (
            ("components", "loras", "files"),
            {"x.safetensors": {"bytes": 1, "sha256": "ZZ"}},
        ),
        (("components", "base", "files", "vae/config.json"), None),
        (("roles", "high_noise"), ["loras", "high.safetensors"]),
        (("roles", "low_lora"), ["experts", "missing.safetensors"]),
        (("sampling", "sigmas"), [1.0, 0.5, 0.75, 0.25]),
        (("sampling", "sigmas"), [1.0, 0.5]),
        (("sampling", "boundary_ratio"), 1.0),
        (("sampling", "guidance"), True),
        (("envelope", "fps"), 15),
        (("envelope", "sizes"), [[250, 256]]),
        (("envelope", "sizes"), [[1280, 736]]),
        (("envelope", "first_frame_sizes"), {"999x999": [256, 256]}),
        (("envelope", "first_frame_sizes"), {"256x256": [250, 256]}),
        (("envelope", "worker_seconds"), 2400),
        (("envelope", "measured"), "no"),
    ],
)
def test_config_refuses_every_malformed_field(layout, path, value):
    with pytest.raises(ConfigError):
        parse_config(mutate(layout["config"], path, value), module.DEFAULT_MODEL)


def test_config_file_must_be_a_bounded_regular_file(layout, tmp_path):
    name = module.MODELS[module.DEFAULT_MODEL]
    target = layout["config_dir"] / name
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(ConfigError):
        load_config(link, module.DEFAULT_MODEL)
    target.write_text("{not json")
    with pytest.raises(ConfigError):
        load_config(target, module.DEFAULT_MODEL)
    target.write_text(" " * (module.CONFIG_BYTES + 1))
    with pytest.raises(ConfigError):
        load_config(target, module.DEFAULT_MODEL)


# --- pinned files ---------------------------------------------------------------------------


def config_of(layout):
    return load_config(
        layout["config_dir"] / module.MODELS[module.DEFAULT_MODEL], module.DEFAULT_MODEL
    )


def test_files_resolve_and_weights_are_size_checked_only_per_job(layout):
    config = config_of(layout)
    dirs = resolve_files(config, layout["models"])
    assert dirs["base"] == layout["models"] / "candidates/video/fake-base"
    # A weight file with the right size but other bytes passes the per-job check ...
    gguf = dirs["experts"] / "High/high.gguf"
    with open(gguf, "r+b") as stream:
        stream.write(b"\x01")
    assert resolve_files(config, layout["models"]) is not None
    # ... but not the full hash the verify tool runs.
    assert resolve_files(config, layout["models"], full=True) is None


def test_small_files_are_hashed_and_sizes_are_exact(layout):
    config = config_of(layout)
    dirs = resolve_files(config, layout["models"])
    vae = dirs["base"] / "vae/config.json"
    original = vae.read_text()
    vae.write_text(original.replace("vae", "vaf"))
    assert resolve_files(config, layout["models"]) is None
    vae.write_text(original)
    lora = dirs["loras"] / "low.safetensors"
    with open(lora, "ab") as stream:
        stream.write(b"\x00")
    assert resolve_files(config, layout["models"]) is None


def test_symlinked_files_and_directories_are_refused(layout, tmp_path):
    config = config_of(layout)
    dirs = resolve_files(config, layout["models"])
    vae_dir = dirs["base"] / "vae"
    moved = tmp_path / "moved-vae"
    vae_dir.rename(moved)
    vae_dir.symlink_to(moved, target_is_directory=True)
    assert resolve_files(config, layout["models"]) is None
    vae_dir.unlink()
    moved.rename(vae_dir)
    target = dirs["experts"] / "Low/low.gguf"
    real = tmp_path / "real.gguf"
    target.rename(real)
    target.symlink_to(real)
    assert resolve_files(config, layout["models"]) is None


def test_the_promoted_directory_wins_over_the_candidate_one(tmp_path):
    layout = make_layout(tmp_path)
    config = config_of(layout)
    promoted = layout["models"] / "video/fake-base"
    promoted.parent.mkdir(parents=True)
    (layout["models"] / "candidates/video/fake-base").rename(promoted)
    dirs = resolve_files(config, layout["models"])
    assert dirs["base"] == promoted
    assert dirs["experts"] == layout["models"] / "candidates/video/fake-gguf"


def test_verify_tool_reports_mismatches_per_component(layout):
    from scripts import video_model_verify as verify

    config = config_of(layout)
    records = verify.verify(config, layout["models"])
    assert [record["ok"] for record in records] == [True, True, True]
    target = layout["models"] / "candidates/video/fake-gguf/Low/low.gguf"
    with open(target, "r+b") as stream:
        stream.write(b"\x07")
    records = verify.verify(config, layout["models"])
    assert records[1]["mismatched"] == ["Low/low.gguf"] and not records[1]["ok"]
    assert records[0]["ok"] and records[2]["ok"]


# --- readiness ------------------------------------------------------------------------------


def test_readiness_reports_each_missing_prerequisite_in_order(layout):
    spawn = FakeSpawner(success())
    assert backend_for(layout, spawn).readiness() == VideoReadiness(True, "configured")
    for value in (None, "0", "", "true", "yes", " 1"):
        environ = {"PATH": "/usr/bin"} if value is None else {module.FLAG: value}
        assert backend_for(layout, spawn, environ=environ).readiness().reason == (
            "video_generation_disabled"
        ), value
    base = {module.FLAG: "1", "PATH": "/usr/bin"}
    unknown = backend_for(layout, spawn, environ={**base, module.MODEL_ENV: "wan99"})
    assert unknown.readiness().reason == "video_model_unknown"
    explicit = backend_for(
        layout, spawn, environ={**base, module.MODEL_ENV: "wan22-i2v-a14b"}
    )
    assert explicit.readiness().reason == "uv_missing" or explicit.readiness().ready
    no_uv = backend_for(layout, spawn)
    no_uv.which = lambda name, path=None: None
    assert no_uv.readiness().reason == "uv_missing"
    assert backend_for(layout, spawn, mux_tools=lambda: False).readiness().reason == (
        "video_mux_unavailable"
    )
    layout["lock"].unlink()
    assert backend_for(layout, spawn).readiness().reason == "video_worker_missing"
    (layout["models"] / "candidates/video/fake-gguf/High/high.gguf").unlink()
    assert backend_for(layout, spawn).readiness().reason == "video_weights_missing"
    (layout["config_dir"] / module.MODELS[module.DEFAULT_MODEL]).write_text("[]")
    assert backend_for(layout, spawn).readiness().reason == "video_config_invalid"
    assert set(module.READINESS_REASONS) == {
        "video_generation_disabled",
        "video_model_unknown",
        "video_config_invalid",
        "video_weights_missing",
        "video_worker_missing",
        "video_mux_unavailable",
        "uv_missing",
    }


def test_create_backend_is_off_by_default_and_reads_nothing(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    backend, readiness = create_video_backend(
        environ={"PATH": "/usr/bin"}, config_dir=tmp_path / "absent"
    )
    assert backend is None and readiness.reason == "video_generation_disabled"
    assert (
        "video_generation_readiness ready=False reason=video_generation_disabled"
        in (caplog.text)
    )


def test_create_backend_builds_a_ready_backend(layout):
    backend, readiness = create_video_backend(
        environ={module.FLAG: "1", "PATH": "/usr/bin"},
        config_dir=layout["config_dir"],
        models_root=layout["models"],
        worker=layout["worker"],
        lock=layout["lock"],
        which=lambda name, path=None: UV,
        mux_tools=lambda: True,
    )
    assert readiness.ready and isinstance(backend, WanVideoBackend)
    assert backend.kinds == ("video",) and backend.prompt_language == "en"
    assert backend.prompt_words == 200 and backend.timeout_seconds("video") == 2400


# --- happy paths ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_to_video_runs_the_worker_labels_and_muxes(layout, caplog):
    caplog.set_level(logging.DEBUG)
    seen, labelled, events = {}, [], []
    spawn = FakeSpawner(success(seen=seen))
    coordinator = FakeCoordinator()
    mux = FakeMux()

    def labeler(path, width, height, frames):
        labelled.append((Path(path).name, width, height, frames))
        return frames

    backend = backend_for(
        layout,
        spawn,
        gpu_coordinator=coordinator,
        mux=mux,
        labeler=labeler,
        randbelow=lambda bound: 4242,
    )
    request, inputs = i2v()
    result = await backend.generate(
        request,
        inputs=inputs,
        progress=lambda phase, step=None, total=None: events.append(
            (phase, step, total)
        ),
    )
    assert result.content == MP4 and result.mime_type == "video/mp4"
    assert result.model_id == "wan22-i2v-a14b"
    assert result.model_revision == "111111111111+222222222222+333333333333"
    frames = FPS + 1
    assert result.details == dict(
        width=WIDTH,
        height=HEIGHT,
        frames=frames,
        fps=FPS,
        duration_seconds=round(frames / FPS, 4),
        mode="i2v",
        steps=4,
        seed=4242,
        device="cuda",
        seconds=12.5,
        mux_seconds=result.details["mux_seconds"],
        ai_label=True,
        peak_cuda_reserved_mib=12000,
        peak_rss_mib=9000,
        mp4_bytes=len(MP4),
    )
    assert len(result.details) <= 16
    # The worker got the exact host request: sampling from the config, never from the user.
    assert seen["body"] == dict(
        prompt=PROMPT,
        width=WIDTH,
        height=HEIGHT,
        frames=frames,
        fps=FPS,
        steps=4,
        guidance=1.0,
        shift=5.0,
        sigmas=[1.0, 0.75, 0.5, 0.25],
        boundary_ratio=0.9,
        seed=4242,
        max_sequence_length=512,
    )
    assert seen["first"] == FIRST_PNG and seen["first_mode"] == 0o600
    argv, kwargs = spawn.calls[0]
    models = layout["models"] / "candidates/video"
    assert argv == (
        UV,
        "run",
        "--offline",
        "--frozen",
        "--script",
        str(layout["worker"]),
        "--base-dir",
        str(models / "fake-base"),
        "--high-noise",
        str(models / "fake-gguf/High/high.gguf"),
        "--low-noise",
        str(models / "fake-gguf/Low/low.gguf"),
        "--high-lora",
        str(models / "fake-loras/high.safetensors"),
        "--low-lora",
        str(models / "fake-loras/low.safetensors"),
        "--first-frame",
        arg(argv, "--first-frame"),
        "--frames-out",
        arg(argv, "--frames-out"),
        "--device",
        "cuda",
    )
    workdir = Path(arg(argv, "--frames-out")).parent
    assert workdir.parent == layout["work"] and workdir.name.startswith("video-")
    env = kwargs["env"]
    assert not set(SECRETS) & set(env)
    assert env["CUDA_VISIBLE_DEVICES"] == "0" and env["UV_OFFLINE"] == "1"
    assert env["HF_HUB_OFFLINE"] == "1" and env["TMPDIR"] == str(workdir)
    assert env["OMP_NUM_THREADS"] == "4"
    assert kwargs["start_new_session"] is True
    assert labelled == [("frames.rgb", WIDTH, HEIGHT, frames)]
    spec = mux.calls[0]["spec"]
    assert (spec.width, spec.height, spec.fps, spec.frames, spec.audio) == (
        WIDTH,
        HEIGHT,
        FPS,
        frames,
        False,
    )
    assert spec.comment == "AI-generated by Aevra wan22-i2v-a14b@111111111111"
    assert mux.calls[0]["audio"] is None
    assert events == [
        ("loading", None, None),
        ("encoding_prompt", None, None),
        ("denoising", 1, 4),
        ("denoising", 2, 4),
        ("denoising", 3, 4),
        ("denoising", 4, 4),
        ("decoding", None, None),
        ("muxing", None, None),
    ]
    assert coordinator.events == ["try", "release"] and coordinator.held is None
    assert job_dirs(layout) == []
    assert "PRIVATE-PROMPT" not in caplog.text
    assert "video_generation_finished code=ok mode=i2v" in caplog.text


@pytest.mark.asyncio
async def test_text_to_video_asks_the_image_backend_for_the_first_frame(layout):
    seen, events = {}, []
    image = FakeImage()
    backend = backend_for(
        layout,
        FakeSpawner(success(seen=seen)),
        image_backend=image,
        randbelow=lambda bound: 77,
    )
    result = await backend.generate(
        video(), progress=lambda phase, step=None, total=None: events.append(phase)
    )
    (asked,) = image.calls
    assert (asked.kind, asked.prompt, asked.width, asked.height, asked.seed) == (
        "image",
        PROMPT,
        256,
        256,
        77,
    )
    assert asked.inputs == []
    assert seen["first"] == image.content and seen["body"]["seed"] == 77
    assert result.details["mode"] == "t2v"
    assert result.details["first_frame_model"] == "fixture-image"
    assert events[0] == "first_frame"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "image,size,code",
    [
        (None, (WIDTH, HEIGHT), "video_first_frame_unavailable"),
        (FakeImage(), (320, 256), "video_first_frame_unavailable"),
        (FakeImage(error="image_busy"), (WIDTH, HEIGHT), "video_busy"),
        (
            FakeImage(error="image_safety_refused"),
            (WIDTH, HEIGHT),
            "video_first_frame_failed",
        ),
        (FakeImage(mime="image/jpeg"), (WIDTH, HEIGHT), "video_first_frame_failed"),
        (FakeImage(content=b""), (WIDTH, HEIGHT), "video_first_frame_failed"),
    ],
)
async def test_first_frame_failures_never_start_the_worker(layout, image, size, code):
    spawn = FakeSpawner(success())
    coordinator = FakeCoordinator()
    backend = backend_for(
        layout, spawn, image_backend=image, gpu_coordinator=coordinator
    )
    with pytest.raises(GenerationError) as caught:
        await backend.generate(video(width=size[0], height=size[1]))
    assert caught.value.code == code
    assert spawn.calls == [] and coordinator.events == []
    assert job_dirs(layout) == []


# --- request envelope -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [
        dict(width=832, height=480),
        dict(width=1280, height=704),
        dict(fps=8),
        dict(seconds=3),
    ],
)
async def test_requests_outside_the_measured_envelope_are_refused(layout, over):
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, image_backend=FakeImage())
    with pytest.raises(GenerationError) as caught:
        await backend.generate(video(**over))
    assert caught.value.code == "video_request_invalid" and spawn.calls == []


@pytest.mark.asyncio
async def test_inputs_must_be_one_first_frame(layout):
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn)
    request, inputs = i2v()
    other = ResolvedInput(
        "reference", inputs[0].artifact_id, "image/png", "0" * 64, FIRST_PNG
    )
    for bad in ((other,), inputs + (first_frame(),), ()):
        with pytest.raises(GenerationError) as caught:
            await backend.generate(request, inputs=bad)
        assert caught.value.code == "video_request_invalid"
    with pytest.raises(GenerationError) as caught:
        await backend.generate(GenerationRequest(kind="image", prompt="x"))
    assert caught.value.code == "video_request_invalid"
    assert spawn.calls == []


@pytest.mark.asyncio
async def test_a_disabled_backend_refuses_as_unavailable(layout):
    backend = backend_for(layout, FakeSpawner(success()), environ={"PATH": "/usr/bin"})
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_unavailable"


# --- GPU, RAM and disk gates ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gpus,memory,code",
    [
        (((0, 3500),), 65536, "video_exclusive_required"),
        (((0, 14335),), 65536, "video_exclusive_required"),
        ((), 65536, "video_exclusive_required"),
        (((0, 15800),), 20479, "video_memory_insufficient"),
        (((0, 15800),), None, "video_memory_insufficient"),
    ],
)
async def test_resident_core_or_low_ram_refuses_before_the_worker(
    layout, gpus, memory, code, caplog
):
    caplog.set_level(logging.INFO)
    spawn = FakeSpawner(success())
    coordinator = FakeCoordinator()
    backend = backend_for(
        layout,
        spawn,
        gpus=gpus,
        memory_probe=lambda: memory,
        gpu_coordinator=coordinator,
    )
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == code and spawn.calls == []
    assert coordinator.held is None and job_dirs(layout) == []


@pytest.mark.asyncio
async def test_the_gpu_with_the_most_free_memory_is_pinned(layout):
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, gpus=((0, 4000), (1, 15900), (2, 15000)))
    request, inputs = i2v()
    await backend.generate(request, inputs=inputs)
    assert spawn.calls[0][1]["env"]["CUDA_VISIBLE_DEVICES"] == "1"


@pytest.mark.asyncio
async def test_voice_holding_the_gpu_answers_busy(layout):
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, gpu_coordinator=FakeCoordinator(grant=False))
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_busy" and spawn.calls == []


@pytest.mark.asyncio
async def test_low_disk_refuses_before_anything_is_written(layout):
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, disk_probe=lambda path: 42 * 1024**3)
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_disk_insufficient" and spawn.calls == []
    assert job_dirs(layout) == []


@pytest.mark.asyncio
async def test_an_unsafe_work_root_is_refused(layout):
    layout["work"].mkdir(mode=0o755)
    os.chmod(layout["work"], 0o755)
    backend = backend_for(layout, FakeSpawner(success()))
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_workdir_unavailable"


@pytest.mark.asyncio
async def test_the_exclusive_broker_grant_is_taken_first_and_always_returned(layout):
    broker = FakeBroker()
    coordinator = FakeCoordinator()
    backend = backend_for(
        layout,
        FakeSpawner(failure("video_vram_insufficient")),
        exclusive_broker=broker,
        gpu_coordinator=coordinator,
    )
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_vram_insufficient"
    assert broker.events == [("acquire", "video"), ("release", "grant-1")]
    assert coordinator.held is None
    refused = FakeBroker(grant=None)
    backend = backend_for(layout, FakeSpawner(success()), exclusive_broker=refused)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_exclusive_required"
    assert refused.events == [("acquire", "video")]


@pytest.mark.asyncio
async def test_a_grant_arriving_after_cancellation_is_released(layout):
    broker = FakeBroker(block=True)
    backend = backend_for(layout, FakeSpawner(success()), exclusive_broker=broker)
    request, inputs = i2v()
    task = asyncio.create_task(backend.generate(request, inputs=inputs))
    while not broker.events:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    broker.gate.set()
    for _ in range(50):
        if ("release", "grant-1") in broker.events:
            break
        await asyncio.sleep(0.01)
    assert ("release", "grant-1") in broker.events
    assert job_dirs(layout) == []


# --- worker failures ------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("code", sorted(module.WORKER_CODES))
async def test_finite_worker_codes_pass_through(layout, code):
    backend = backend_for(layout, FakeSpawner(failure(code)))
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == code
    assert job_dirs(layout) == []


def line(value):
    return (json.dumps(value) + "\n").encode()


BODY = dict(width=WIDTH, height=HEIGHT, frames=FPS + 1, fps=FPS, steps=4)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output,returncode,code",
    [
        (line({"ok": False, "code": "video_other"}), 2, "video_worker_failed"),
        (
            line({"ok": False, "code": "video_worker_failed", "x": 1}),
            2,
            "video_worker_failed",
        ),
        (b"", 1, "video_worker_failed"),
        (b"not json\n", 0, "video_output_invalid"),
        (b"[1]\n", 0, "video_output_invalid"),
        (line(receipt_for(BODY)) + line(receipt_for(BODY)), 0, "video_output_invalid"),
        (
            line(receipt_for(BODY)) + line({"event": "progress", "phase": "decoding"}),
            0,
            "video_output_invalid",
        ),
        (line({"event": "progress", "phase": "sleeping"}), 0, "video_output_invalid"),
        (
            line({"event": "progress", "phase": "denoising", "step": 5, "total": 4}),
            0,
            "video_output_invalid",
        ),
        (
            line({"event": "progress", "phase": "denoising", "step": 1}),
            0,
            "video_output_invalid",
        ),
        (line(receipt_for(BODY, frames=9)), 0, "video_output_invalid"),
        (line(receipt_for(BODY, device="cpu")), 0, "video_output_invalid"),
        (line(receipt_for(BODY, high_steps=4, low_steps=0)), 0, "video_output_invalid"),
        (line(receipt_for(BODY, seconds=-1)), 0, "video_output_invalid"),
        (line(receipt_for(BODY, seconds=float("nan"))), 0, "video_output_invalid"),
        (line(receipt_for(BODY, extra=1)), 0, "video_output_invalid"),
        (line(receipt_for(BODY)), 1, "video_output_invalid"),
        (b"x" * (module.LINE_BYTES + 1) + b"\n", 0, "video_output_invalid"),
        (
            (line({"event": "progress", "phase": "loading"}) * 2000),
            0,
            "video_output_invalid",
        ),
    ],
    ids=lambda value: value if isinstance(value, str) else None,
)
async def test_malformed_worker_output_is_refused(layout, output, returncode, code):
    backend = backend_for(layout, FakeSpawner(raw(output, returncode)))
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == code
    assert job_dirs(layout) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("delta", [-1, 1, None])
async def test_a_frame_file_of_the_wrong_size_is_refused(layout, delta):
    size = WIDTH * HEIGHT * 3 * (FPS + 1)

    async def script(child, argv):
        await child.stdin.wrote.wait()
        body = json.loads(child.stdin.data)
        if delta is not None:
            Path(arg(argv, "--frames-out")).write_bytes(b"\x00" * (size + delta))
        child.finish(0, line(receipt_for(body)))

    mux = FakeMux()
    backend = backend_for(layout, FakeSpawner(script), mux=mux)
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_output_invalid" and mux.calls == []


@pytest.mark.asyncio
async def test_a_symlinked_frame_file_is_refused(layout, tmp_path):
    size = WIDTH * HEIGHT * 3 * (FPS + 1)
    elsewhere = tmp_path / "elsewhere.rgb"
    elsewhere.write_bytes(b"\x00" * size)

    async def script(child, argv):
        await child.stdin.wrote.wait()
        body = json.loads(child.stdin.data)
        Path(arg(argv, "--frames-out")).symlink_to(elsewhere)
        child.finish(0, line(receipt_for(body)))

    backend = backend_for(layout, FakeSpawner(script))
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_output_invalid"
    assert elsewhere.exists()


@pytest.mark.asyncio
async def test_a_spawn_error_is_a_worker_failure(layout):
    async def spawn(*argv, **kwargs):
        raise OSError("no exec")

    coordinator = FakeCoordinator()
    backend = backend_for(layout, spawn, gpu_coordinator=coordinator)
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_worker_failed" and coordinator.held is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,code",
    [
        ("media_probe_invalid", "video_mux_failed"),
        ("media_mux_timeout", "video_mux_failed"),
        ("media_disk_insufficient", "video_disk_insufficient"),
    ],
)
async def test_mux_failures_map_to_finite_codes(layout, error, code):
    backend = backend_for(layout, FakeSpawner(success()), mux=FakeMux(error=error))
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == code and job_dirs(layout) == []


@pytest.mark.asyncio
async def test_a_labeler_refusal_is_an_invalid_output(layout):
    def labeler(path, width, height, frames):
        raise ValueError("label_file_size")

    mux = FakeMux()
    backend = backend_for(layout, FakeSpawner(success()), labeler=labeler, mux=mux)
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_output_invalid" and mux.calls == []


@pytest.mark.asyncio
async def test_the_real_label_is_painted_before_the_mux(layout):
    mux = FakeMux()
    backend = backend_for(layout, FakeSpawner(success()), mux=mux, labeler=None)
    request, inputs = i2v()
    result = await backend.generate(request, inputs=inputs)
    assert result.details["ai_label"] is True
    data = mux.calls[0]["data"]
    frame = WIDTH * HEIGHT * 3
    (x0, y0, x1, y1), color = label_rects(WIDTH, HEIGHT)[0]
    for index in (0, FPS):
        offset = index * frame + (y0 * WIDTH + x0) * 3
        assert data[offset : offset + 3] == bytes(color)
    # A pixel outside the label keeps the worker's value.
    assert data[:3] == bytes([90, 90, 90])


@pytest.mark.asyncio
async def test_label_off_skips_the_painter(layout):
    """ASSISTANT_MEDIA_AI_LABEL off or metadata: no painted frames and no AI comment."""
    calls = []
    mux = FakeMux()
    backend = backend_for(
        layout,
        FakeSpawner(success()),
        label=False,
        labeler=lambda *args: calls.append(args),
        mux=mux,
    )
    request, inputs = i2v()
    result = await backend.generate(request, inputs=inputs)
    assert calls == [] and result.details["ai_label"] is False
    assert mux.calls[0]["spec"].comment == ""


# --- timeout, cancellation, admission -------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_kills_the_group_and_cleans_up(layout, killed):
    config = mutate(layout["config"], ("envelope", "worker_seconds"), 1)
    (layout["config_dir"] / module.MODELS[module.DEFAULT_MODEL]).write_text(
        json.dumps(config)
    )
    coordinator = FakeCoordinator()
    broker = FakeBroker()
    spawn = FakeSpawner(hang())
    backend = backend_for(
        layout, spawn, gpu_coordinator=coordinator, exclusive_broker=broker
    )
    request, inputs = i2v()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_timeout"
    assert (spawn.children[0].pid, 9) in killed
    assert coordinator.held is None and ("release", "grant-1") in broker.events
    assert job_dirs(layout) == []


@pytest.mark.asyncio
async def test_cancellation_kills_the_worker_and_returns_the_gpu(layout, killed):
    coordinator = FakeCoordinator()
    spawn = FakeSpawner(hang())
    backend = backend_for(layout, spawn, gpu_coordinator=coordinator)
    request, inputs = i2v()
    task = asyncio.create_task(backend.generate(request, inputs=inputs))
    while not spawn.children:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (spawn.children[0].pid, 9) in killed
    assert coordinator.events == ["try", "release"]
    assert job_dirs(layout) == []
    assert not backend.admission.locked()


@pytest.mark.asyncio
async def test_cancellation_during_the_first_frame_cleans_up(layout):
    class SlowImage(FakeImage):
        async def generate(self, request):
            self.calls.append(request)
            await asyncio.sleep(60)

    image = SlowImage()
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, image_backend=image)
    task = asyncio.create_task(backend.generate(video()))
    while not image.calls:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert spawn.calls == [] and job_dirs(layout) == []


@pytest.mark.asyncio
async def test_a_second_job_while_one_runs_is_busy(layout):
    spawn = FakeSpawner(hang())
    backend = backend_for(layout, spawn)
    request, inputs = i2v()
    first = asyncio.create_task(backend.generate(request, inputs=inputs))
    while not spawn.children:
        await asyncio.sleep(0.01)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=inputs)
    assert caught.value.code == "video_busy"
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_failing_progress_sink_never_fails_the_job(layout, caplog):
    def sink(phase, step=None, total=None):
        raise RuntimeError("ui gone")

    backend = backend_for(layout, FakeSpawner(success()))
    request, inputs = i2v()
    result = await backend.generate(request, inputs=inputs, progress=sink)
    assert result.mime_type == "video/mp4"
    assert "video_progress_sink_failed" in caplog.text


def test_parse_event_accepts_only_the_worker_phases():
    assert parse_event(b'{"event":"progress","phase":"loading"}\n') == (
        "progress",
        "loading",
        None,
        None,
    )
    assert parse_event(
        b'{"event":"progress","phase":"denoising","step":0,"total":4}'
    ) == (
        "progress",
        "denoising",
        0,
        4,
    )
    assert parse_event(b'{"ok":true}')[0] == "receipt"
    for bad in (
        b'{"event":"progress","phase":"muxing"}',
        b'{"event":"progress","phase":"loading","x":1}',
        b'{"event":"progress","phase":"denoising","step":true,"total":4}',
        b'{"event":"progress","phase":"denoising","step":-1,"total":4}',
    ):
        with pytest.raises(GenerationError):
            parse_event(bad)


# --- job manager and app wiring ------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_job_manager_stores_the_labelled_mp4(layout, tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    try:
        backend = backend_for(layout, FakeSpawner(success()))
        reviewed = []

        async def review(request, result, inputs):
            reviewed.append((result.details["ai_label"], result.details["frames"]))
            return result

        owner = uuid4()
        upload = store.put(
            owner, FIRST_PNG, name="khung.png", kind="files", source="upload"
        )
        jobs = GenerationJobs(
            asyncio.Lock(),
            backends={"video": backend},
            enabled_kinds={"image", "video"},
            store=store,
            prepare=screening(keep_request),
            review=review,
        )
        request = video(
            inputs=[MediaInput(artifact_id=upload["id"], role="first_frame")]
        )
        row = jobs.start(owner, request)
        await asyncio.gather(*jobs.tasks.values(), return_exceptions=True)
        row = jobs.get(owner, UUID(row["id"]))
        assert row["state"] == "succeeded", row
        assert row["mime_type"] == "video/mp4" and row["name"].startswith("video-")
        assert row["details"]["mode"] == "i2v" and reviewed == [(True, FPS + 1)]
        meta, stream = store.open(owner, UUID(row["artifact_id"]), "artifacts")
        with stream:
            assert stream.read() == MP4
        await jobs.close()
    finally:
        store.close()


def test_harness_wires_no_video_backend_with_the_flag_off(auth_settings, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_product_harness import FixtureInference, fixture_assets

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        state = client.app.state
        assert state.video_readiness.reason == "video_generation_disabled"
        assert "video" not in state.generation_jobs.backends


def test_every_video_code_has_vietnamese_panel_text():
    source = (ROOT / "apps/harness/static/aevra/codes.js").read_text(encoding="utf-8")
    block = source.split("export const PANEL_ERRORS = Object.freeze({", 1)[1].split(
        "});", 1
    )[0]
    texts = dict(re.findall(r"^\s+([a-z_]+): \"(.+)\",$", block, re.M))
    for code in module.CODES:
        assert code in texts, code
        assert re.search(r"[ăâđêôơưàáảãạ]", texts[code]), code


def test_stack_guard_allows_only_known_video_models():
    from scripts import aevra_stack as guard

    assert guard.APP_FLAGS[module.MODEL_ENV] == frozenset({""} | set(module.MODELS))
    assert guard.app_flag_refusals({module.MODEL_ENV: "wan22-i2v-a14b"}) == []
    refused = guard.app_flag_refusals({module.MODEL_ENV: "sd15"})
    assert [row.line() for row in refused] == [
        f"code=feature_flag_invalid key={module.MODEL_ENV}"
    ]
