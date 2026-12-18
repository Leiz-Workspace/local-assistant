"""Verify the local image backend with fake processes and fake PNGs; no model, GPU or uv worker runs."""

import asyncio
import hashlib
import importlib
import io
import json
import logging
import os
from pathlib import Path

from types import SimpleNamespace

import pytest
from PIL import Image

from src.application.ports.media_generation import GenerationError, GenerationRequest
from src.infrastructure import image_generation as module
from src.infrastructure.image_generation import (
    DevicePlan,
    LocalImageBackend,
    choose_device,
    create_image_backend,
    parse_gpus,
)

UV = "/opt/fake/bin/uv"
PROMPT = "PRIVATE-PROMPT con mèo ngồi trên bậu cửa sổ"
SECRETS = {
    "HTTP_PROXY": "http://proxy.invalid:3128",
    "HTTPS_PROXY": "http://proxy.invalid:3128",
    "ALL_PROXY": "socks5://proxy.invalid",
    "NO_PROXY": "*",
    "HF_TOKEN": "hf_PRIVATE",
    "HUGGING_FACE_HUB_TOKEN": "hf_PRIVATE",
    "AWS_SECRET_ACCESS_KEY": "PRIVATE",
    "VAULT_TOKEN": "PRIVATE",
    "DATABASE_URL": "postgresql+psycopg://PRIVATE",
    "PYTHONPATH": "/evil",
    "LD_PRELOAD": "/evil.so",
}


def png_bytes(width=512, height=512):
    """Encode a small synthetic PNG of the given size."""
    stream = io.BytesIO()
    Image.new("RGB", (width, height), (12, 34, 56)).save(stream, format="PNG")
    return stream.getvalue()


def manifest_path(model):
    """Return where make_model writes the fake pinned manifest for a model directory."""
    return model.parent / (model.name + "-selected.json")


def make_model(root):
    """Lay out small fake snapshot files and a manifest pinning them; nothing is a real model.

    Weight files are sparse (size-checked only); every other file has distinct content whose
    SHA-256 the manifest pins, like configs/image-model-selected.json does for the real one.
    """
    files = {}
    for number, relative in enumerate(module.REQUIRED_FILES):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith(".safetensors"):
            with open(path, "wb") as stream:
                stream.truncate(4096 + number)
            content = path.read_bytes()
        else:
            content = json.dumps({"file": relative}).encode()
            path.write_bytes(content)
        files[relative] = dict(
            bytes=len(content), sha256=hashlib.sha256(content).hexdigest()
        )
    manifest_path(root).write_text(
        json.dumps(
            dict(
                model_id=module.MODEL_ID,
                revision=module.MODEL_REVISION,
                files=files,
            )
        )
    )
    return root


@pytest.fixture
def layout(tmp_path):
    """Return a fake model directory, its manifest, worker, lock, root and temp root."""
    model = make_model(tmp_path / "model")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    worker = scripts / "image_generation_worker.py"
    worker.write_text("# fake worker\n")
    lock = scripts / "image_generation_worker.py.lock"
    lock.write_text("version = 1\n")
    temp = tmp_path / "tmp"
    temp.mkdir()
    return dict(
        model=model,
        manifest=manifest_path(model),
        worker=worker,
        lock=lock,
        root=tmp_path,
        temp=temp,
    )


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

    count = 40000
    # Every fake child by pid, so the fake killpg can end one whose script has not run yet.
    live = {}

    def __init__(self):
        FakeChild.count += 1
        self.pid = FakeChild.count
        FakeChild.live[self.pid] = self
        self.returncode = None
        self.stdin = FakeWriter()
        self.stdout = asyncio.StreamReader()
        self.done = asyncio.Event()

    def finish(self, code, output=b""):
        """Emit the receipt bytes, close stdout and exit with code."""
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


@pytest.fixture
def killed(monkeypatch):
    """Replace os.killpg in the module: record the group and end the fake child."""
    groups = []
    registry = FakeChild.live

    def killpg(pid, signal_number):
        if signal_number == 0:
            # Liveness probe from wait_group_gone: a killed fake child has no group left.
            raise ProcessLookupError
        groups.append((pid, signal_number))
        child = registry.get(pid)
        if child is not None:
            child.finish(-9)

    monkeypatch.setattr(module.os, "killpg", killpg)
    return groups, registry


def output_path(argv):
    """Return the --output argument of a worker command line."""
    return Path(argv[argv.index("--output") + 1])


def success(content=None, *, width=512, height=512, device="cuda", receipt=None):
    """Script a worker that reads the request, writes a PNG and prints a success receipt."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        output = output_path(argv)
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(png_bytes(width, height) if content is None else content)
        body = receipt or dict(
            ok=True, width=width, height=height, seconds=1.234, device=device
        )
        child.finish(0, (json.dumps(body) + "\n").encode())

    return script


def failure(code, returncode=2):
    """Script a worker that prints a finite failure receipt."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        child.finish(
            returncode, (json.dumps(dict(ok=False, code=code)) + "\n").encode()
        )

    return script


def hang(registry):
    """Script a worker that never answers until its group is killed."""

    async def script(child, argv):
        registry[child.pid] = child
        await child.done.wait()

    return script


def backend_for(layout, spawn, *, environ=None, gpus=((0, 8000),), which=None, **extra):
    """Build a backend over the fake layout with an injected probe, spawner and PATH lookup."""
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

    # Host RAM is not under test unless a case injects it; never read the real host.
    extra.setdefault("memory_probe", lambda: 65536)
    return LocalImageBackend(
        model_dir=layout["model"],
        manifest=layout["manifest"],
        worker=layout["worker"],
        lock=layout["lock"],
        root=layout["root"],
        environ=environment,
        which=which or (lambda name, path=None: UV if name == "uv" else None),
        gpu_probe=probe,
        spawn=spawn,
        temp_root=layout["temp"],
        **extra,
    )


def request(**over):
    """Build an image request."""
    return GenerationRequest(kind="image", prompt=PROMPT, **over)


# --- readiness -------------------------------------------------------------------------------


def test_readiness_reports_each_missing_prerequisite_in_order(layout):
    """Flag, weights, worker and uv are checked in that order with finite reasons."""
    spawn = FakeSpawner(success())
    assert backend_for(layout, spawn).readiness() == module.ImageReadiness(
        True, "configured"
    )
    for value in (None, "0", "", "true", "yes", " 1"):
        environ = {"PATH": "/usr/bin"} if value is None else {module.FLAG: value}
        assert backend_for(layout, spawn, environ=environ).readiness().reason == (
            "image_generation_disabled"
        ), value
    no_uv = backend_for(layout, spawn, which=lambda name, path=None: None)
    assert no_uv.readiness() == module.ImageReadiness(False, "uv_missing")
    layout["lock"].unlink()
    assert backend_for(layout, spawn).readiness().reason == "image_worker_missing"
    (layout["model"] / "unet/diffusion_pytorch_model.fp16.safetensors").unlink()
    assert backend_for(layout, spawn).readiness().reason == "image_weights_missing"
    assert set(module.READINESS_REASONS) == {
        "image_generation_disabled",
        "image_model_invalid",
        "image_envelope_invalid",
        "image_envelope_unmeasured",
        "image_weights_missing",
        "image_safety_weights_missing",
        "image_worker_missing",
        "uv_missing",
    }


@pytest.mark.parametrize(
    "damage",
    [
        "truncated",
        "oversized",
        "one_byte_longer_weight",
        "symlink_file",
        "symlink_dir",
        "directory",
        "missing_root",
        "changed_model_index",
        "changed_config_same_size",
        "changed_tokenizer",
        "missing_safety_checker",
    ],
)
def test_weights_must_match_the_pinned_manifest(tmp_path, damage):
    """A snapshot whose files differ from the manifest in size or small-file digest is not ready."""
    model = make_model(tmp_path / "model")
    manifest = manifest_path(model)
    assert module.weights_present(model, manifest)
    target = model / "vae/diffusion_pytorch_model.fp16.safetensors"
    size = target.stat().st_size
    if damage == "truncated":
        os.truncate(target, size - 1)
    elif damage == "oversized":
        os.truncate(target, 300 * module.MIB)
    elif damage == "one_byte_longer_weight":
        os.truncate(target, size + 1)
    elif damage == "symlink_file":
        real = tmp_path / "elsewhere.safetensors"
        os.replace(target, real)
        target.symlink_to(real)
    elif damage == "symlink_dir":
        os.replace(model / "vae", tmp_path / "vae-real")
        (model / "vae").symlink_to(tmp_path / "vae-real")
    elif damage == "directory":
        target.unlink()
        target.mkdir()
    elif damage == "missing_root":
        model = tmp_path / "absent"
    elif damage == "changed_model_index":
        index = model / "model_index.json"
        index.write_bytes(index.read_bytes()[:-1] + b" ")
    elif damage == "changed_config_same_size":
        config = model / "safety_checker/config.json"
        raw = config.read_bytes()
        config.write_bytes(raw.replace(b"safety", b"SAFETY"))
        assert len(config.read_bytes()) == len(raw)
    elif damage == "changed_tokenizer":
        (model / "tokenizer/vocab.json").write_bytes(b"{}")
    else:
        (model / "safety_checker/model.fp16.safetensors").unlink()
    assert not module.weights_present(model, manifest)


@pytest.mark.parametrize(
    "change",
    [
        "absent",
        "symlink",
        "not_json",
        "wrong_revision",
        "wrong_model",
        "missing_required_file",
        "bad_digest",
        "zero_size",
        "escaping_path",
        "oversized",
    ],
)
def test_manifest_must_be_the_pinned_one(tmp_path, change):
    """An absent, redirected or malformed manifest never reports the weights as present."""
    model = make_model(tmp_path / "model")
    manifest = manifest_path(model)
    value = json.loads(manifest.read_text())
    if change == "absent":
        manifest.unlink()
    elif change == "symlink":
        real = tmp_path / "real.json"
        os.replace(manifest, real)
        manifest.symlink_to(real)
    elif change == "not_json":
        manifest.write_text("{")
    elif change == "oversized":
        manifest.write_text(" " * (module.MANIFEST_BYTES + 1))
    else:
        if change == "wrong_revision":
            value["revision"] = "0" * 40
        elif change == "wrong_model":
            value["model_id"] = "other-model"
        elif change == "missing_required_file":
            del value["files"]["safety_checker/model.fp16.safetensors"]
        elif change == "bad_digest":
            value["files"]["model_index.json"]["sha256"] = "Z" * 64
        elif change == "zero_size":
            value["files"]["unet/config.json"]["bytes"] = 0
        else:
            value["files"]["../outside.json"] = dict(bytes=2, sha256="0" * 64)
        manifest.write_text(json.dumps(value))
    assert not module.weights_present(model, manifest)


def test_readiness_reports_a_mismatched_snapshot_as_weights_missing(layout):
    """A per-job readiness check refuses a snapshot changed after startup."""
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn)
    assert backend.readiness().ready
    index = layout["model"] / "model_index.json"
    index.write_bytes(index.read_bytes().upper())
    assert backend.readiness() == module.ImageReadiness(False, "image_weights_missing")


def test_real_manifest_pins_every_required_file():
    """The checked-in manifest parses and pins exact sizes and digests for every loaded file."""
    files = module.load_manifest(module.MANIFEST)
    assert files is not None and set(module.REQUIRED_FILES) <= set(files)
    assert files["unet/diffusion_pytorch_model.fp16.safetensors"][0] == 1719125304


def test_worker_and_lock_must_be_regular_files(layout, tmp_path):
    """A symlinked worker or an empty lock is not a worker."""
    assert module.worker_present(layout["worker"], layout["lock"])
    layout["lock"].write_text("")
    assert not module.worker_present(layout["worker"], layout["lock"])
    layout["lock"].write_text("x")
    link = tmp_path / "link.py"
    link.symlink_to(layout["worker"])
    assert not module.worker_present(link, layout["lock"])


def test_create_image_backend_is_off_by_default_and_loads_nothing(layout, caplog):
    """Without the flag no backend exists; the reason is logged without any path or prompt."""
    caplog.set_level(logging.INFO)
    backend, readiness = create_image_backend(environ={"PATH": "/usr/bin"})
    assert backend is None
    assert readiness == module.ImageReadiness(False, "image_generation_disabled")
    assert "reason=image_generation_disabled" in caplog.text
    ready, readiness = create_image_backend(
        environ={module.FLAG: "1", "PATH": "/usr/bin"},
        model_dir=layout["model"],
        manifest=layout["manifest"],
        worker=layout["worker"],
        lock=layout["lock"],
        which=lambda name, path=None: UV,
    )
    assert isinstance(ready, LocalImageBackend) and readiness.ready


def test_default_paths_are_host_fixed_under_the_repository():
    """The model directory and worker come from the checkout, never from a request."""
    root = Path(module.__file__).resolve().parents[2]
    assert module.MODEL_DIR == root / "models/image/stable-diffusion-v1-5"
    assert module.WORKER == root / "scripts/image_generation_worker.py"
    assert module.WORKER_LOCK == root / "scripts/image_generation_worker.py.lock"
    assert module.MANIFEST == root / "configs/image-model-selected.json"
    assert module.MODEL_REVISION == "451f4fe16113bff5a5d2269ed5ad43b0592e9a14"
    with pytest.raises(ValueError):
        GenerationRequest.model_validate(
            {"kind": "image", "prompt": "x", "model_dir": "/tmp/evil"}
        )


# --- device choice ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "gpus, plan",
    [
        ([(0, 4608)], DevicePlan("cuda", 0, 4608)),
        ([(0, 4607)], DevicePlan("cuda-offload", 0, 4607)),
        ([(0, 3072)], DevicePlan("cuda-offload", 0, 3072)),
        ([(0, 3071)], DevicePlan("cpu", None, 3071)),
        ([], DevicePlan("cpu")),
        ([(0, 3000), (1, 9000)], DevicePlan("cuda", 1, 9000)),
        ([(0, 5000), (1, 5000)], DevicePlan("cuda", 0, 5000)),
    ],
)
def test_device_thresholds_pick_the_gpu_with_most_free_memory(gpus, plan):
    """Measured: >= 4608 MiB is cuda, >= 3072 MiB is cuda-offload, otherwise cpu."""
    assert choose_device(gpus) == plan


def test_nvidia_smi_output_is_parsed_strictly():
    """Only `index, free` integer pairs count; anything else is skipped."""
    assert parse_gpus("0, 15800\n1, 7000\n") == [(0, 15800), (1, 7000)]
    assert parse_gpus("0, [N/A]\nGPU 0\n2,  512 \n-1, 5\n") == [(2, 512)]
    assert parse_gpus("") == []


@pytest.mark.asyncio
async def test_gpu_probe_reads_nvidia_smi_and_falls_back_to_cpu(layout, killed):
    """A real probe call runs nvidia-smi with a minimal env; failures and absence mean no GPU."""

    async def answer(child, argv):
        child.finish(0, b"0, 3000\n1, 9000\n")

    spawn = FakeSpawner(answer)
    backend = LocalImageBackend(
        model_dir=layout["model"],
        environ={"PATH": "/usr/bin", **SECRETS},
        which=lambda name, path=None: "/usr/bin/nvidia-smi",
        spawn=spawn,
    )
    assert await backend.probe_gpus() == [(0, 3000), (1, 9000)]
    argv, kwargs = spawn.calls[0]
    assert argv == (
        "/usr/bin/nvidia-smi",
        "--query-gpu=index,memory.free",
        "--format=csv,noheader,nounits",
    )
    assert kwargs["env"] == {"PATH": "/usr/bin", "LANG": "C.UTF-8"}
    assert kwargs["start_new_session"] is True

    async def broken(child, argv):
        child.finish(9, b"0, 9000\n")

    backend.spawn = FakeSpawner(broken)
    assert await backend.probe_gpus() == []

    async def refuse(*argv, **kwargs):
        raise FileNotFoundError("nvidia-smi")

    backend.spawn = refuse
    assert await backend.probe_gpus() == []
    backend.which = lambda name, path=None: None
    assert await backend.probe_gpus() == []


# --- launch contract -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_launch_uses_offline_frozen_uv_with_a_minimal_env(layout, caplog):
    """argv, cwd, session, stdio and env are fixed; no proxy, token or credential reaches the child."""
    caplog.set_level(logging.INFO)
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, randbelow=lambda bound: 4242)
    media = await backend.generate(request())
    argv, kwargs = spawn.calls[0]
    output = output_path(argv)
    assert argv == (
        UV,
        "run",
        "--offline",
        "--frozen",
        "--script",
        str(layout["worker"]),
        "--model-dir",
        str(layout["model"]),
        "--output",
        str(output),
        "--device",
        "cuda",
    )
    assert output.name == "image.png" and output.parent.parent == layout["temp"]
    assert kwargs["cwd"] == str(layout["root"])
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] == asyncio.subprocess.PIPE
    assert kwargs["stdout"] == asyncio.subprocess.PIPE
    assert kwargs["stderr"] == asyncio.subprocess.DEVNULL
    env = kwargs["env"]
    assert env == dict(
        PATH="/opt/fake/bin:/usr/bin",
        HOME="/home/owner",
        LANG="C.UTF-8",
        TMPDIR=str(output.parent),
        UV_CACHE_DIR="/home/owner/.cache/uv",
        UV_PYTHON_DOWNLOADS="never",
        UV_OFFLINE="1",
        UV_FROZEN="1",
        UV_NO_PROGRESS="1",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
        HF_HOME=str(output.parent / "hf"),
        PYTHONDONTWRITEBYTECODE="1",
        CUDA_DEVICE_ORDER="PCI_BUS_ID",
        CUDA_VISIBLE_DEVICES="0",
    )
    assert not set(SECRETS) & set(env)
    assert "PRIVATE" not in json.dumps(env)
    assert media.mime_type == "image/png" and media.content.startswith(b"\x89PNG")
    assert (media.model_id, media.model_revision) == (
        "stable-diffusion-v1-5",
        "451f4fe16113bff5a5d2269ed5ad43b0592e9a14",
    )
    assert media.details == dict(
        width=512,
        height=512,
        steps=25,
        guidance=7.5,
        seed=4242,
        device="cuda",
        seconds=1.234,
    )
    # The private job directory is gone and no prompt reached the logs.
    assert list(layout["temp"].iterdir()) == []
    assert "PRIVATE-PROMPT" not in caplog.text
    assert "image_generation_finished code=ok device=cuda" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gpus, device, steps, visible",
    [
        ([(1, 8000)], "cuda", 25, "1"),
        ([(0, 3500)], "cuda-offload", 25, "0"),
        ([(0, 1000)], "cpu", 15, ""),
        ([], "cpu", 15, ""),
    ],
)
async def test_stdin_request_has_exactly_the_worker_fields(
    layout, gpus, device, steps, visible
):
    """The worker gets prompt, empty negative prompt, size, device steps, guidance 7.5 and seed."""
    spawn = FakeSpawner(success(width=320, height=448, device=device))
    backend = backend_for(layout, spawn, gpus=gpus)
    media = await backend.generate(request(width=320, height=448, seed=0))
    child = spawn.children[0]
    sent = json.loads(child.stdin.data.decode("utf-8"))
    assert sent == dict(
        prompt=PROMPT,
        negative_prompt="",
        width=320,
        height=448,
        steps=steps,
        guidance=7.5,
        seed=0,
    )
    assert child.stdin.closed
    argv, kwargs = spawn.calls[0]
    assert argv[-1] == device and kwargs["env"]["CUDA_VISIBLE_DEVICES"] == visible
    assert media.details["device"] == device and media.details["seed"] == 0


@pytest.mark.asyncio
async def test_seed_is_random_32_bit_when_not_given(layout):
    """An absent seed is drawn below 2**32 by the host."""
    bounds = []

    def randbelow(bound):
        bounds.append(bound)
        return 2**32 - 1

    spawn = FakeSpawner(success())
    media = await backend_for(layout, spawn, randbelow=randbelow).generate(request())
    assert bounds == [2**32] and media.details["seed"] == 2**32 - 1


# --- timeout, cancellation and busy ---------------------------------------------------------


@pytest.mark.asyncio
async def test_timeout_kills_the_process_group_and_reaps_it(
    layout, killed, monkeypatch
):
    """A worker past its device bound is killed as a group, reaped, and its directory removed."""
    groups, registry = killed
    monkeypatch.setitem(module.DEVICE_TIMEOUTS, "cuda", 0.05)
    spawn = FakeSpawner(hang(registry))
    backend = backend_for(layout, spawn)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_timeout"
    child = spawn.children[0]
    assert groups == [(child.pid, module.signal.SIGKILL)]
    assert child.returncode == -9 and child.done.is_set()
    assert list(layout["temp"].iterdir()) == []
    assert not backend.admission.locked()


@pytest.mark.asyncio
async def test_cancellation_kills_the_worker_and_cleans_up(layout, killed):
    """Cancelling the caller kills the group, waits for the reap and removes the temp directory."""
    groups, registry = killed
    spawn = FakeSpawner(hang(registry))
    backend = backend_for(layout, spawn)
    task = asyncio.ensure_future(backend.generate(request()))
    for _ in range(50):
        await asyncio.sleep(0)
        if spawn.children and spawn.children[0].stdin.closed:
            break
    assert list(layout["temp"].iterdir())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    child = spawn.children[0]
    assert groups == [(child.pid, module.signal.SIGKILL)] and child.returncode == -9
    assert list(layout["temp"].iterdir()) == []
    assert not backend.admission.locked()


@pytest.mark.asyncio
async def test_a_second_job_is_refused_as_busy_without_launching(layout, killed):
    """The backend never queues: a concurrent call gets image_busy and starts no process."""
    _, registry = killed
    spawn = FakeSpawner(hang(registry))
    backend = backend_for(layout, spawn)
    first = asyncio.ensure_future(backend.generate(request()))
    await asyncio.sleep(0)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_busy"
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert len(spawn.calls) == 1


@pytest.mark.asyncio
async def test_unready_backend_and_wrong_kind_never_launch(layout):
    """Readiness is checked again per job; a video request is refused."""
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn)
    layout["lock"].unlink()
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_unavailable"
    video = GenerationRequest(kind="video", prompt="x", seconds=2, fps=12)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(video)
    assert caught.value.code == "image_request_invalid"
    assert spawn.calls == []


@pytest.mark.asyncio
async def test_launch_failure_is_a_worker_failure(layout):
    """uv that cannot start is image_worker_failed and leaves no temp directory."""

    async def refuse(*argv, **kwargs):
        raise PermissionError("uv")

    backend = backend_for(layout, refuse)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_worker_failed"
    assert list(layout["temp"].iterdir()) == []


# --- receipt and output validation ----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        "image_request_invalid",
        "image_worker_paths_invalid",
        "image_safety_refused",
        "image_safety_unavailable",
        "image_vram_insufficient",
        "image_worker_failed",
    ],
)
async def test_worker_failure_codes_are_kept(layout, code):
    """Each finite worker code reaches the caller unchanged."""
    backend = backend_for(layout, FakeSpawner(failure(code)))
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == code
    assert list(layout["temp"].iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stdout, returncode, code",
    [
        (b"", 1, "image_worker_failed"),
        (b"", 0, "image_worker_failed"),
        (b"Traceback: PRIVATE\n", 1, "image_worker_failed"),
        (b'{"ok":false,"code":"PRIVATE_detail"}\n', 2, "image_worker_failed"),
        (b'{"ok":false,"code":"image_timeout"}\n', 2, "image_worker_failed"),
        (
            b'{"ok":false,"code":"image_safety_refused","x":1}\n',
            2,
            "image_worker_failed",
        ),
        (b"not json\n", 0, "image_output_invalid"),
        (b"[1, 2]\n", 0, "image_output_invalid"),
        (b'{"ok":true}\n{"ok":true}\n', 0, "image_output_invalid"),
        (b"x" * (module.RECEIPT_BYTES + 1), 0, "image_output_invalid"),
    ],
)
async def test_malformed_receipts_are_refused(layout, stdout, returncode, code):
    """Missing, oversize, multi-line or unknown receipts never become an image."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        child.finish(returncode, stdout)

    backend = backend_for(layout, FakeSpawner(script))
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipt",
    [
        dict(ok=True, width=256, height=512, seconds=1.0, device="cuda"),
        dict(ok=True, width=512, height=512, seconds=1.0, device="cpu"),
        dict(ok=True, width=512, height=512, seconds=float("nan"), device="cuda"),
        dict(ok=True, width=512, height=512, seconds=-1, device="cuda"),
        dict(ok=True, width=512, height=512, seconds=True, device="cuda"),
        dict(ok=True, width="512", height=512, seconds=1.0, device="cuda"),
        dict(ok=True, width=512, height=512, seconds=1.0, device="cuda", extra=1),
        dict(ok="yes", width=512, height=512, seconds=1.0, device="cuda"),
    ],
)
async def test_success_receipt_must_match_the_request_exactly(layout, receipt):
    """Size, device, seconds and keys of the receipt are checked against the job."""
    backend = backend_for(layout, FakeSpawner(success(receipt=receipt)))
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_output_invalid"
    assert list(layout["temp"].iterdir()) == []


@pytest.mark.asyncio
async def test_success_receipt_with_a_nonzero_exit_is_refused(layout):
    """A worker that claims success but exits nonzero is not trusted."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        output_path(argv).write_bytes(png_bytes())
        body = dict(ok=True, width=512, height=512, seconds=1.0, device="cuda")
        child.finish(3, json.dumps(body).encode())

    with pytest.raises(GenerationError) as caught:
        await backend_for(layout, FakeSpawner(script)).generate(request())
    assert caught.value.code == "image_output_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content",
    [
        b"GIF89a not a png",
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
        png_bytes(256, 256),
        b"\x89PNG\r\n\x1a\n" + b"\x00" * module.MAX_PNG_BYTES,
        b"",
    ],
    ids=["not-png", "corrupt", "wrong-size", "oversize", "empty"],
)
async def test_invalid_png_output_is_refused(layout, content):
    """Signature, Pillow verify, exact dimensions and the 8 MiB cap all hold."""
    backend = backend_for(layout, FakeSpawner(success(content)))
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_output_invalid"
    assert list(layout["temp"].iterdir()) == []


@pytest.mark.asyncio
async def test_missing_or_symlinked_output_is_refused(layout, tmp_path):
    """The output must be the regular file the worker created, not a link elsewhere."""
    elsewhere = tmp_path / "elsewhere.png"
    elsewhere.write_bytes(png_bytes())

    async def link(child, argv):
        await child.stdin.wrote.wait()
        output_path(argv).symlink_to(elsewhere)
        body = dict(ok=True, width=512, height=512, seconds=1.0, device="cuda")
        child.finish(0, json.dumps(body).encode())

    async def nothing(child, argv):
        await child.stdin.wrote.wait()
        body = dict(ok=True, width=512, height=512, seconds=1.0, device="cuda")
        child.finish(0, json.dumps(body).encode())

    for script in (link, nothing):
        with pytest.raises(GenerationError) as caught:
            await backend_for(layout, FakeSpawner(script)).generate(request())
        assert caught.value.code == "image_output_invalid"
    assert elsewhere.exists()
    assert list(layout["temp"].iterdir()) == []


def test_generation_error_keeps_only_well_formed_codes():
    """A malformed code collapses to the generic failure code."""
    assert GenerationError("image_timeout").code == "image_timeout"
    for bad in ("Bad Code", "", None, "x" * 80, "../etc"):
        assert GenerationError(bad).code == "generation_failed"


# --- worker request validation (pure, no torch) ---------------------------------------------


def worker_module():
    """Import the worker script; it imports torch only inside main()."""
    return importlib.import_module("scripts.image_generation_worker")


def valid_request(**over):
    """Return a valid worker request."""
    value = dict(
        prompt="a cat",
        negative_prompt="",
        width=512,
        height=512,
        steps=25,
        guidance=7.5,
        seed=1,
    )
    value.update(over)
    return value


def test_worker_reads_exactly_the_host_request(monkeypatch):
    """The worker accepts the host's request shape and nothing else, without importing torch."""
    worker = worker_module()
    assert "torch" not in worker.__dict__
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(valid_request())))
    assert worker.read_request() == valid_request()
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps(valid_request(guidance=15, seed=0)))
    )
    assert worker.read_request()["guidance"] == 15


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(valid_request(extra=1)),
        json.dumps({k: v for k, v in valid_request().items() if k != "seed"}),
        json.dumps(valid_request(prompt="   ")),
        json.dumps(valid_request(prompt="x" * 6001)),
        json.dumps(valid_request(negative_prompt=None)),
        json.dumps(valid_request(width=513)),
        json.dumps(valid_request(height=2048)),
        json.dumps(valid_request(width=512.0)),
        json.dumps(valid_request(steps=0)),
        json.dumps(valid_request(steps=True)),
        json.dumps(valid_request(guidance=0.5)),
        json.dumps(valid_request(guidance="7.5")),
        json.dumps(valid_request(seed=-1)),
        json.dumps(valid_request(seed=2**32)),
        json.dumps([valid_request()]),
        "x" * 70000,
    ],
)
def test_worker_refuses_malformed_requests(monkeypatch, raw):
    """Every malformed or oversize request is a ValueError before any model work."""
    worker = worker_module()
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    with pytest.raises((ValueError, TypeError)):
        worker.read_request()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "gpus, available, refused",
    [
        (((0, 8000),), 5120, False),
        (((0, 8000),), 5119, True),
        (((0, 3500),), 5119, True),
        ((), 9216, False),
        ((), 9215, True),
        (((0, 8000),), None, True),
    ],
)
async def test_memory_preflight_refuses_before_launch(layout, gpus, available, refused):
    """MemAvailable below the measured need of the chosen device refuses without spawning."""
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, gpus=gpus, memory_probe=lambda: available)
    if refused:
        with pytest.raises(module.GenerationError) as error:
            await backend.generate(request())
        assert error.value.code == "image_memory_insufficient"
        assert spawn.calls == []
    else:
        # The preflight passed and the worker was launched (the fake's receipt is not the
        # subject here, so a later output check may still refuse it).
        try:
            await backend.generate(request())
        except module.GenerationError as error:
            assert error.code != "image_memory_insufficient"
        assert len(spawn.calls) == 1


# --- measured bounds --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "width, height, allowed",
    [
        (512, 512, True),
        (256, 256, True),
        (576, 448, True),
        (448, 576, True),
        (576, 512, False),
        (512, 576, False),
        (640, 640, False),
        (1024, 1024, False),
        (1024, 256, True),
        (1024, 320, False),
    ],
)
async def test_only_measured_sizes_up_to_512_by_512_pixels_run(
    layout, width, height, allowed
):
    """Above 512x512 pixels the adapter refuses before readiness, probe or launch."""
    spawn = FakeSpawner(success(width=width, height=height))
    backend = backend_for(layout, spawn)
    if allowed:
        media = await backend.generate(request(width=width, height=height))
        assert media.details["width"] == width and len(spawn.calls) == 1
    else:
        with pytest.raises(GenerationError) as caught:
            await backend.generate(request(width=width, height=height))
        assert caught.value.code == "image_request_invalid"
        assert spawn.calls == []
    # The request schema itself is unchanged: 1024x1024 still validates.
    assert GenerationRequest(kind="image", prompt="x", width=1024, height=1024)


def test_total_bound_covers_the_worker_probe_and_verify():
    """The job bound is the 900 s CPU worker bound plus probe and verify slack (930 s)."""
    assert module.DEVICE_TIMEOUTS["cpu"] == 900
    assert module.TOTAL_SECONDS == 930
    assert module.TOTAL_SECONDS >= (
        max(module.DEVICE_TIMEOUTS.values()) + 2 * module.PROBE_SECONDS
    )
    assert LocalImageBackend.timeout_seconds == module.TOTAL_SECONDS
    assert "image_safety_unavailable" in module.WORKER_CODES
    assert "image_safety_unavailable" in module.CODES
    assert "image_memory_insufficient" in module.CODES


# --- worker safety checker (pure, no torch) ---------------------------------------------------


def test_worker_fails_closed_without_a_safety_checker():
    """A pipeline loaded without its checker is refused before any generation."""
    worker = worker_module()
    assert worker.checker_code(object()) == "image_safety_unavailable"
    assert (
        worker.checker_code(type("Pipe", (), {"safety_checker": None})())
        == "image_safety_unavailable"
    )
    assert worker.checker_code(type("Pipe", (), {"safety_checker": object()})()) is None


@pytest.mark.parametrize(
    "verdict, code",
    [
        ([False], None),
        ((False,), None),
        ([True], "image_safety_refused"),
        (None, "image_safety_unavailable"),
        ([], "image_safety_unavailable"),
        ([None], "image_safety_unavailable"),
        ([False, False], "image_safety_unavailable"),
        ([0], "image_safety_unavailable"),
        ("False", "image_safety_unavailable"),
    ],
)
def test_worker_refuses_a_missing_or_malformed_safety_verdict(verdict, code):
    """No verdict, or anything but exactly one boolean, means the checker did not run."""
    assert worker_module().verdict_code(verdict) == code


def test_worker_refuses_unmeasured_sizes(monkeypatch):
    """The worker also refuses more than 512x512 pixels, matching the host bound."""
    worker = worker_module()
    assert worker.MAX_PIXELS == module.MAX_PIXELS
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps(valid_request(width=576, height=448)))
    )
    assert worker.read_request()["width"] == 576
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps(valid_request(width=576, height=512)))
    )
    with pytest.raises(ValueError):
        worker.read_request()


def test_worker_accepts_numpy_boolean_verdicts():
    """A NumPy boolean verdict is still a verdict, so a clean image is not refused."""
    numpy = pytest.importorskip("numpy")
    worker = worker_module()
    assert worker.verdict_code([numpy.bool_(False)]) is None
    assert worker.verdict_code([numpy.bool_(True)]) == "image_safety_refused"


# --- GPU lease shared with voice --------------------------------------------------------------


class FakeCoordinator:
    """Lend one non-blocking GPU lease like the voice admission, recording every call."""

    def __init__(self, *, available=True, on_release=None, release_error=None):
        self.available, self.on_release = available, on_release
        self.release_error = release_error
        self.lease, self.events = None, []

    def try_image_lease(self):
        self.events.append("try")
        if not self.available or self.lease is not None:
            return None
        self.lease = object()
        return self.lease

    def release_image_lease(self, lease):
        self.events.append("release")
        assert lease is self.lease
        if self.on_release is not None:
            self.on_release()
        self.lease = None
        if self.release_error is not None:
            raise self.release_error


def held_during(coordinator, seen, script):
    """Wrap a worker script to record whether the lease was held while the worker ran."""

    async def wrapped(child, argv):
        seen.append((coordinator.lease is not None, argv[argv.index("--device") + 1]))
        await script(child, argv)

    return wrapped


@pytest.mark.asyncio
async def test_gpu_job_holds_the_lease_while_the_worker_runs_and_returns_it(
    layout, caplog
):
    """With a coordinator the lease is taken before the probe, held by the worker, then returned."""
    caplog.set_level(logging.INFO)
    coordinator, seen, probed = FakeCoordinator(), [], []
    spawn = FakeSpawner(held_during(coordinator, seen, success()))
    backend = backend_for(layout, spawn, gpu_coordinator=coordinator)
    original = backend.gpu_probe

    async def probe():
        probed.append(coordinator.lease is not None)
        return await original()

    backend.gpu_probe = probe
    media = await backend.generate(request())
    assert media.details["device"] == "cuda"
    assert probed == [True] and seen == [(True, "cuda")]
    assert coordinator.events == ["try", "release"] and coordinator.lease is None
    assert "image_gpu_lease_acquired" in caplog.text
    assert "image_gpu_lease_released" in caplog.text
    assert "PRIVATE-PROMPT" not in caplog.text


@pytest.mark.asyncio
async def test_lease_unavailable_falls_back_to_cpu_without_probing(layout, caplog):
    """While voice holds the GPU the job runs on the CPU with no GPU visible and no probe."""
    caplog.set_level(logging.INFO)
    coordinator = FakeCoordinator(available=False)
    spawn = FakeSpawner(success(device="cpu"))
    backend = backend_for(layout, spawn, gpu_coordinator=coordinator)

    async def probe():
        raise AssertionError("the GPU must not be probed without a lease")

    backend.gpu_probe = probe
    media = await backend.generate(request())
    argv, kwargs = spawn.calls[0]
    assert media.details["device"] == "cpu" and argv[-1] == "cpu"
    assert media.details["steps"] == module.DEVICE_STEPS["cpu"]
    assert kwargs["env"]["CUDA_VISIBLE_DEVICES"] == ""
    assert coordinator.events == ["try"]
    assert "image_gpu_lease_unavailable device=cpu" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [module.MIN_AVAILABLE_MIB["cpu"] - 1, None])
async def test_lease_unavailable_without_cpu_ram_is_busy(layout, available, caplog):
    """No GPU lease and too little RAM for the CPU refuses as image_busy without launching."""
    coordinator = FakeCoordinator(available=False)
    spawn = FakeSpawner(success())
    backend = backend_for(
        layout, spawn, gpu_coordinator=coordinator, memory_probe=lambda: available
    )
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_busy"
    assert spawn.calls == [] and coordinator.events == ["try"]
    assert "reason=gpu_busy device=cpu" in caplog.text
    assert not backend.admission.locked()


@pytest.mark.asyncio
async def test_cpu_plan_returns_the_lease_before_the_worker_starts(layout):
    """A probe that finds no usable GPU returns the lease at once so voice is not blocked."""
    coordinator, seen = FakeCoordinator(), []
    spawn = FakeSpawner(held_during(coordinator, seen, success(device="cpu")))
    backend = backend_for(layout, spawn, gpus=((0, 1000),), gpu_coordinator=coordinator)
    media = await backend.generate(request())
    assert media.details["device"] == "cpu"
    assert seen == [(False, "cpu")]
    assert coordinator.events == ["try", "release"] and coordinator.lease is None


@pytest.mark.asyncio
async def test_ram_refusal_on_a_gpu_plan_returns_the_lease(layout):
    """A leased GPU plan refused for RAM keeps image_memory_insufficient and returns the lease."""
    coordinator = FakeCoordinator()
    spawn = FakeSpawner(success())
    backend = backend_for(
        layout, spawn, gpu_coordinator=coordinator, memory_probe=lambda: 100
    )
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_memory_insufficient"
    assert spawn.calls == [] and coordinator.events == ["try", "release"]


@pytest.mark.asyncio
async def test_worker_failure_returns_the_lease(layout):
    """A finite worker failure keeps its code and returns the lease."""
    coordinator = FakeCoordinator()
    backend = backend_for(
        layout,
        FakeSpawner(failure("image_safety_refused")),
        gpu_coordinator=coordinator,
    )
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_safety_refused"
    assert coordinator.events == ["try", "release"] and coordinator.lease is None


@pytest.mark.asyncio
async def test_timeout_returns_the_lease_only_after_the_reap(
    layout, killed, monkeypatch
):
    """A timed-out GPU job is killed and reaped before its lease goes back to voice."""
    _, registry = killed
    monkeypatch.setitem(module.DEVICE_TIMEOUTS, "cuda", 0.05)
    spawn = FakeSpawner(hang(registry))
    reaped = []
    coordinator = FakeCoordinator(
        on_release=lambda: reaped.append(spawn.children[0].returncode)
    )
    backend = backend_for(layout, spawn, gpu_coordinator=coordinator)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_timeout"
    assert reaped == [-9] and coordinator.lease is None


@pytest.mark.asyncio
async def test_cancellation_returns_the_lease_only_after_the_reap(layout, killed):
    """Cancelling a GPU job kills and reaps the worker, then returns the lease."""
    groups, registry = killed
    spawn = FakeSpawner(hang(registry))
    reaped = []
    coordinator = FakeCoordinator(
        on_release=lambda: reaped.append(spawn.children[0].returncode)
    )
    backend = backend_for(layout, spawn, gpu_coordinator=coordinator)
    task = asyncio.ensure_future(backend.generate(request()))
    for _ in range(50):
        await asyncio.sleep(0)
        if spawn.children and spawn.children[0].stdin.closed:
            break
    assert coordinator.lease is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert reaped == [-9] and coordinator.lease is None
    assert groups == [(spawn.children[0].pid, module.signal.SIGKILL)]
    assert list(layout["temp"].iterdir()) == []
    assert not backend.admission.locked()


@pytest.mark.asyncio
async def test_cancellation_or_failure_during_the_probe_returns_the_lease(layout):
    """The lease is returned when the probe is cancelled or raises, and nothing launches."""
    coordinator = FakeCoordinator()
    spawn = FakeSpawner(success())
    backend = backend_for(layout, spawn, gpu_coordinator=coordinator)
    started = asyncio.Event()

    async def stalled():
        started.set()
        await asyncio.Event().wait()

    backend.gpu_probe = stalled
    task = asyncio.ensure_future(backend.generate(request()))
    await asyncio.wait_for(started.wait(), 5)
    assert coordinator.lease is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator.events == ["try", "release"] and coordinator.lease is None

    async def broken():
        raise RuntimeError("probe")

    backend.gpu_probe = broken
    with pytest.raises(RuntimeError):
        await backend.generate(request())
    assert coordinator.events[-2:] == ["try", "release"] and coordinator.lease is None
    assert spawn.calls == [] and not backend.admission.locked()


@pytest.mark.asyncio
async def test_a_failing_release_is_logged_and_does_not_mask_the_result(layout, caplog):
    """A coordinator that raises on release cannot turn a finished job into a failure."""
    coordinator = FakeCoordinator(release_error=RuntimeError("PRIVATE"))
    backend = backend_for(layout, FakeSpawner(success()), gpu_coordinator=coordinator)
    media = await backend.generate(request())
    assert media.details["device"] == "cuda"
    assert "image_gpu_lease_release_failed" in caplog.text
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_voice_admission_is_refused_during_a_gpu_image_job(layout, killed):
    """With the real voice admission, Prepare is refused while the GPU job runs, allowed after."""
    from apps.harness.voice import HarnessGPUAdmission
    from src.application.services.gpu_admission import AdmissionBusy

    admission = HarnessGPUAdmission()
    gate, running = asyncio.Event(), asyncio.Event()
    inner = success()

    async def script(child, argv):
        running.set()
        await gate.wait()
        await inner(child, argv)

    backend = backend_for(layout, FakeSpawner(script), gpu_coordinator=admission)
    task = asyncio.ensure_future(backend.generate(request()))
    await asyncio.wait_for(running.wait(), 5)
    with pytest.raises(AdmissionBusy, match="gpu_busy"):
        admission.acquire()
    assert admission.residency is None and not admission.poisoned
    gate.set()
    media = await task
    assert media.details["device"] == "cuda" and admission.image_lease is None
    lease = admission.acquire()
    admission.release(lease)
    assert admission.residency is None and not admission.poisoned


@pytest.mark.asyncio
async def test_resident_voice_sends_the_image_job_to_the_cpu(layout):
    """While voice is resident the real admission lends no lease and the job runs on the CPU."""
    from apps.harness.voice import HarnessGPUAdmission

    admission = HarnessGPUAdmission()
    lease = admission.acquire()
    spawn = FakeSpawner(success(device="cpu"))
    backend = backend_for(layout, spawn, gpu_coordinator=admission)
    media = await backend.generate(request())
    assert media.details["device"] == "cpu" and spawn.calls[0][0][-1] == "cpu"
    assert admission.image_lease is None and admission.residency is lease
    admission.release(lease)
    assert not admission.poisoned


def test_create_image_backend_forwards_the_coordinator(layout):
    """The factory hands the injected coordinator to the backend; without one it stays None."""
    coordinator = FakeCoordinator()
    options = dict(
        model_dir=layout["model"],
        manifest=layout["manifest"],
        worker=layout["worker"],
        lock=layout["lock"],
        environ={module.FLAG: "1", "PATH": "/opt/fake/bin"},
        which=lambda name, path=None: UV,
    )
    backend, readiness = create_image_backend(gpu_coordinator=coordinator, **options)
    assert readiness.ready and backend.gpu_coordinator is coordinator
    backend, _ = create_image_backend(**options)
    assert backend.gpu_coordinator is None


@pytest.mark.asyncio
async def test_group_wait_returns_once_the_worker_group_is_gone(monkeypatch):
    """The lease is returned only after every process of the worker group has exited."""
    probes = []

    def killpg(pid, sig):
        probes.append((pid, sig))
        if len(probes) >= 3:
            raise ProcessLookupError

    monkeypatch.setattr(module.os, "killpg", killpg)
    child = SimpleNamespace(pid=4242)
    await module.wait_group_gone(child, seconds=2)
    assert probes == [(4242, 0)] * 3
    await module.wait_group_gone(None)


@pytest.mark.asyncio
async def test_group_wait_is_bounded(monkeypatch, caplog):
    monkeypatch.setattr(module.os, "killpg", lambda pid, sig: None)
    await module.wait_group_gone(SimpleNamespace(pid=1), seconds=0.12)
    assert "image_worker_group_still_alive" in caplog.text
