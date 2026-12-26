"""Verify the FLUX.2 [klein] 4B backend and selector (ADR-226) with fake processes; no model runs."""

import asyncio
import hashlib
import importlib
import io
import json
import os
from pathlib import Path

import pytest
from test_image_generation_backend import (
    UV,
    FakeChild,
    FakeCoordinator,
    FakeSpawner,
    failure,
    hang,
    make_model as make_sd_model,
    manifest_path,
    success,
)

from src.application.ports.media_generation import GenerationError, GenerationRequest
from src.infrastructure import image_generation as base
from src.infrastructure import image_generation_flux as flux
from src.infrastructure.image_generation import create_image_backend
from src.infrastructure.image_generation_flux import FluxImageBackend, choose_mode

ROOT = Path(__file__).resolve().parents[1]
PROMPT = "PRIVATE-PROMPT biển hiệu ghi chữ Phở bò Hà Nội"
SHARED = dict(
    residency="shared",
    max_pixels=768 * 768,
    min_free_mib=4096,
    min_available_mib=9216,
    timeout_seconds=240,
)
EXCLUSIVE = dict(
    residency="exclusive",
    max_pixels=1024 * 1024,
    min_free_mib=11264,
    min_available_mib=12288,
    timeout_seconds=120,
)


def make_flux_model(root):
    """Lay out fake FLUX snapshot files (sparse weights) and a manifest pinning them."""
    files = {}
    for number, relative in enumerate(flux.REQUIRED_FILES):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith(".safetensors"):
            with open(path, "wb") as stream:
                stream.truncate(8192 + number)
            content = path.read_bytes()
        else:
            content = json.dumps({"file": relative}).encode()
            path.write_bytes(content)
        files[relative] = dict(
            bytes=len(content), sha256=hashlib.sha256(content).hexdigest()
        )
    manifest = root.parent / "flux-manifest.json"
    manifest.write_text(
        json.dumps(
            dict(model_id=flux.MODEL_ID, revision=flux.MODEL_REVISION, files=files)
        )
    )
    return root, manifest


def make_nsfw_model(root):
    """Lay out a fake reference NSFW classifier snapshot and a manifest pinning it."""
    files = {}
    for relative in flux.NSFW_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative.endswith(".safetensors"):
            with open(path, "wb") as stream:
                stream.truncate(4096)
            content = path.read_bytes()
        else:
            content = json.dumps({"file": relative}).encode()
            path.write_bytes(content)
        files[relative] = dict(
            bytes=len(content), sha256=hashlib.sha256(content).hexdigest()
        )
    manifest = root.parent / "nsfw-manifest.json"
    manifest.write_text(
        json.dumps(
            dict(model_id=flux.NSFW_ID, revision=flux.NSFW_REVISION, files=files)
        )
    )
    return root, manifest


def write_envelope(path, modes=None, *, status="measured", **over):
    """Write an envelope file; modes default to one shared and one exclusive mode."""
    value = dict(
        model_id=flux.MODEL_ID,
        revision=flux.MODEL_REVISION,
        status=status,
        evidence="docs/evidence/image-flux2-klein-4b-envelope.json",
        modes={"cuda-sequential": SHARED, "cuda-offload": EXCLUSIVE}
        if modes is None
        else modes,
    )
    value.update(over)
    path.write_text(json.dumps(value))
    return path


@pytest.fixture
def layout(tmp_path):
    """Return fake FLUX and SD snapshots, manifests, envelope, worker, lock and temp root."""
    model, manifest = make_flux_model(tmp_path / "flux")
    safety = make_sd_model(tmp_path / "sd15")
    nsfw, nsfw_manifest = make_nsfw_model(tmp_path / "nsfw")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    worker = scripts / "image_generation_worker_flux.py"
    worker.write_text("# fake worker\n")
    lock = scripts / "image_generation_worker_flux.py.lock"
    lock.write_text("version = 1\n")
    temp = tmp_path / "tmp"
    temp.mkdir()
    return dict(
        model=model,
        manifest=manifest,
        envelope=write_envelope(tmp_path / "envelope.json"),
        safety=safety,
        safety_manifest=manifest_path(safety),
        nsfw=nsfw,
        nsfw_manifest=nsfw_manifest,
        worker=worker,
        lock=lock,
        root=tmp_path,
        temp=temp,
    )


def flux_for(layout, spawn, *, gpus=((0, 6500),), environ=None, **extra):
    """Build a FLUX backend over the fake layout with an injected probe and spawner."""
    environment = environ or {
        base.FLAG: "1",
        base.MODEL_KEY: "flux2-klein-4b",
        "PATH": "/opt/fake/bin:/usr/bin",
        "HOME": "/home/owner",
    }
    probes = extra.pop("probes", None)

    async def probe():
        if probes is not None:
            return list(probes.pop(0))
        return list(gpus)

    extra.setdefault("memory_probe", lambda: 65536)
    return FluxImageBackend(
        model_dir=layout["model"],
        manifest=layout["manifest"],
        envelope=layout["envelope"],
        safety_dir=layout["safety"],
        safety_manifest=layout["safety_manifest"],
        nsfw_dir=layout["nsfw"],
        nsfw_manifest=layout["nsfw_manifest"],
        worker=layout["worker"],
        lock=layout["lock"],
        root=layout["root"],
        environ=environment,
        which=lambda name, path=None: UV if name == "uv" else None,
        gpu_probe=probe,
        spawn=spawn,
        temp_root=layout["temp"],
        **extra,
    )


def request(size=768, **over):
    """Build a square image request."""
    return GenerationRequest(
        kind="image", prompt=PROMPT, width=size, height=size, **over
    )


@pytest.fixture
def killed(monkeypatch):
    """Replace os.killpg: record the group and end the fake child (as the SD tests do)."""
    groups = []
    registry = FakeChild.live

    def killpg(pid, signal_number):
        if signal_number == 0:
            raise ProcessLookupError
        groups.append((pid, signal_number))
        child = registry.get(pid)
        if child is not None:
            child.finish(-9)

    monkeypatch.setattr(base.os, "killpg", killpg)
    return groups, registry


class FakeBroker:
    """Stand in for the future exclusive GPU broker (INFRA-4), recording every call."""

    def __init__(self, grant=True, *, block=None):
        self.grant, self.block = grant, block
        self.events, self.held = [], None

    async def acquire(self, job_kind):
        self.events.append(("acquire", job_kind))
        if self.block is not None:
            await self.block.wait()
        if not self.grant:
            return None
        self.held = object()
        return self.held

    async def release(self, grant):
        self.events.append(("release", grant is self.held))
        self.held = None


# --- selector -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "flux2-klein-4b"),
        ("", "flux2-klein-4b"),
        # Retired on 2026-12-26 (ADR-226 §15).
        ("sd15", None),
        ("flux2-klein-4b", "flux2-klein-4b"),
        ("FLUX2-KLEIN-4B", None),
        ("flux3-klein", "flux3-klein"),
        ("flux3", None),
        (" flux2-klein-4b", None),
    ],
)
def test_selected_model_accepts_only_known_values(value, expected):
    environ = {} if value is None else {base.MODEL_KEY: value}
    assert base.selected_model(environ) == expected


def test_generation_stays_off_by_default_and_sd15_is_refused():
    """Flag off reports disabled; the retired sd15 key never builds a backend (ADR-226 §15)."""
    for environ in ({}, {base.MODEL_KEY: ""}, {base.MODEL_KEY: "sd15"}):
        backend, readiness = create_image_backend(
            environ={"PATH": "/usr/bin", **environ}
        )
        assert backend is None
        assert readiness == base.ImageReadiness(False, "image_generation_disabled")
    backend, readiness = create_image_backend(
        environ={base.FLAG: "1", base.MODEL_KEY: "sd15", "PATH": "/usr/bin"}
    )
    assert backend is None
    assert readiness == base.ImageReadiness(False, "image_model_invalid")


def test_factory_refuses_an_unknown_model_only_when_generation_is_on():
    backend, readiness = create_image_backend(
        environ={base.FLAG: "1", base.MODEL_KEY: "flux4-klein", "PATH": "/usr/bin"}
    )
    assert backend is None
    assert readiness == base.ImageReadiness(False, "image_model_invalid")
    backend, readiness = create_image_backend(
        environ={base.MODEL_KEY: "flux4-klein", "PATH": "/usr/bin"}
    )
    assert readiness.reason == "image_generation_disabled"


@pytest.mark.parametrize("model", [None, "", "flux2-klein-4b"])
def test_factory_builds_the_flux_backend_and_forwards_the_coordinator(layout, model):
    """FLUX.2 is the default and the named choice."""
    coordinator = FakeCoordinator()
    environ = {base.FLAG: "1", "PATH": "/x"}
    if model is not None:
        environ[base.MODEL_KEY] = model
    backend, readiness = create_image_backend(
        environ=environ,
        model_dir=layout["model"],
        manifest=layout["manifest"],
        envelope=layout["envelope"],
        safety_dir=layout["safety"],
        safety_manifest=layout["safety_manifest"],
        nsfw_dir=layout["nsfw"],
        nsfw_manifest=layout["nsfw_manifest"],
        worker=layout["worker"],
        lock=layout["lock"],
        which=lambda name, path=None: UV,
        gpu_coordinator=coordinator,
    )
    assert type(backend) is FluxImageBackend and readiness.ready
    assert backend.gpu_coordinator is coordinator
    assert backend.exclusive_broker is None


def test_flux_defaults_are_host_fixed_under_the_repository():
    backend = FluxImageBackend(environ={})
    assert backend.model_dir == ROOT / "models/image/flux2-klein-4b"
    assert backend.manifest == ROOT / "configs/image-model-flux2-klein-4b.json"
    assert backend.envelope_path == ROOT / "configs/image-envelope-flux2-klein-4b.json"
    assert backend.safety_dir == ROOT / "models/image/stable-diffusion-v1-5"
    assert backend.safety_manifest == ROOT / "configs/image-model-selected.json"
    assert backend.nsfw_dir == ROOT / "models/image/falconsai-nsfw-image-detection"
    assert backend.nsfw_manifest == ROOT / "configs/image-filter-falconsai-nsfw.json"
    assert backend.worker == ROOT / "scripts/image_generation_worker_flux.py"
    assert backend.lock_file == ROOT / "scripts/image_generation_worker_flux.py.lock"
    assert backend.lock_file.is_file() and backend.worker.is_file()


# --- pinned configs -------------------------------------------------------------------------


def test_real_flux_manifest_pins_every_required_file_as_safetensors_or_text():
    files = base.load_manifest(
        flux.MANIFEST,
        model_id=flux.MODEL_ID,
        revision=flux.MODEL_REVISION,
        required=flux.REQUIRED_FILES,
        suffixes=flux.ALLOWED_SUFFIXES,
    )
    assert files is not None and set(files) == set(flux.REQUIRED_FILES)
    document = json.loads(flux.MANIFEST.read_text())
    assert document["source"] == "https://huggingface.co/" + flux.MODEL_REPOSITORY
    assert document["license"] == "Apache-2.0"
    assert document["local_dir"] == "models/image/flux2-klein-4b"
    weights = sum(size for size, _ in files.values())
    assert weights == 15980131745


def test_real_reference_filter_manifest_pins_the_bfl_classifier():
    """BFL's FLUX.2 reference NSFW classifier: three files, safetensors weights, Apache-2.0."""
    files = base.load_manifest(
        flux.NSFW_MANIFEST,
        model_id=flux.NSFW_ID,
        revision=flux.NSFW_REVISION,
        required=flux.NSFW_FILES,
        suffixes=flux.ALLOWED_SUFFIXES,
    )
    assert files is not None and set(files) == set(flux.NSFW_FILES)
    document = json.loads(flux.NSFW_MANIFEST.read_text())
    assert document["source"] == "https://huggingface.co/Falconsai/nsfw_image_detection"
    assert document["license"] == "Apache-2.0"
    assert files["model.safetensors"][0] == 343223968


def test_real_envelope_holds_only_the_measured_shared_mode():
    """IMG-001 run B (ADR-226 §10.6) filled the mode; EDIT-002 (ADR-227 §11.4.4) raised its VRAM floor for edits."""
    evidence = "docs/evidence/image-eval-001-flux2-klein-4b-sequential-resident.json"
    assert flux.load_envelope(flux.ENVELOPE) == {
        "status": "measured",
        "evidence": evidence,
        "modes": {
            "cuda-sequential": {
                "residency": "shared",
                "max_pixels": 1048576,
                "min_free_mib": 5120,
                "min_available_mib": 7936,
                "timeout_seconds": 147,
                "edit_max_references": 4,
            }
        },
    }
    assert (ROOT / evidence).is_file()


def test_worker_lock_pins_a_diffusers_with_the_klein_pipeline():
    lock = flux.WORKER_LOCK.read_text()
    for name, version in (
        ("diffusers", "0.43.0"),
        ("torch", "2.10.0+cu128"),
        ("transformers", "5.22.2"),
    ):
        assert f'name = "{name}"\nversion = "{version}"' in lock
    # The SD 1.5 worker keeps its own, unchanged lock.
    assert 'name = "diffusers"\nversion = "0.36.0"' in base.WORKER_LOCK.read_text()


# --- envelope -------------------------------------------------------------------------------


def test_envelope_parses_measured_modes(tmp_path):
    envelope = flux.load_envelope(write_envelope(tmp_path / "e.json"))
    assert envelope["status"] == "measured"
    assert envelope["modes"] == {"cuda-sequential": SHARED, "cuda-offload": EXCLUSIVE}


@pytest.mark.parametrize(
    "change",
    [
        dict(model_id="stable-diffusion-v1-5"),
        dict(revision="0" * 40),
        dict(status="partial"),
        dict(evidence=None),
        dict(evidence=""),
        dict(evidence="/abs/evidence.json"),
        dict(evidence="docs/../../etc/passwd"),
        dict(modes={}),
        dict(modes={"cpu": SHARED}),
        dict(modes={"cuda": SHARED}),
        dict(modes={"cuda-offload": {**SHARED, "residency": "maybe"}}),
        dict(modes={"cuda-offload": {**SHARED, "max_pixels": 1024 * 1024 + 1}}),
        dict(modes={"cuda-offload": {**SHARED, "max_pixels": 255 * 255}}),
        dict(modes={"cuda-offload": {**SHARED, "min_available_mib": 5119}}),
        dict(modes={"cuda-offload": {**SHARED, "min_free_mib": 100}}),
        dict(modes={"cuda-offload": {**SHARED, "timeout_seconds": 901}}),
        dict(modes={"cuda-offload": {**SHARED, "timeout_seconds": True}}),
        dict(modes={"cuda-offload": {**SHARED, "min_free_mib": 4096.0}}),
        dict(modes={"cuda-offload": {**SHARED, "extra": 1}}),
        dict(
            modes={
                "cuda-offload": {k: v for k, v in SHARED.items() if k != "residency"}
            }
        ),
        dict(modes=[SHARED]),
    ],
)
def test_malformed_envelopes_are_refused(tmp_path, change):
    assert flux.load_envelope(write_envelope(tmp_path / "e.json", **change)) is None


def test_envelope_must_be_a_small_regular_file(tmp_path):
    target = write_envelope(tmp_path / "e.json")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    assert flux.load_envelope(link) is None
    assert flux.load_envelope(tmp_path / "absent.json") is None
    big = tmp_path / "big.json"
    big.write_text(" " * (flux.ENVELOPE_BYTES + 1))
    assert flux.load_envelope(big) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{")
    assert flux.load_envelope(bad) is None


# --- readiness ------------------------------------------------------------------------------


def test_readiness_reports_each_missing_prerequisite_in_order(layout):
    spawn = FakeSpawner(success())
    assert flux_for(layout, spawn).readiness() == base.ImageReadiness(
        True, "configured"
    )
    assert (
        flux_for(layout, spawn, environ={base.MODEL_KEY: "flux2-klein-4b"})
        .readiness()
        .reason
        == "image_generation_disabled"
    )
    layout["lock"].unlink()
    assert flux_for(layout, spawn).readiness().reason == "image_worker_missing"
    (layout["nsfw"] / "model.safetensors").unlink()
    assert flux_for(layout, spawn).readiness().reason == "image_safety_weights_missing"
    with open(layout["nsfw"] / "model.safetensors", "wb") as stream:
        stream.truncate(4096)
    assert flux_for(layout, spawn).readiness().reason == "image_worker_missing"
    (layout["safety"] / "safety_checker/model.fp16.safetensors").unlink()
    assert flux_for(layout, spawn).readiness().reason == "image_safety_weights_missing"
    (layout["model"] / "transformer/diffusion_pytorch_model.safetensors").unlink()
    assert flux_for(layout, spawn).readiness().reason == "image_weights_missing"
    write_envelope(layout["envelope"], status="unmeasured")
    assert flux_for(layout, spawn).readiness().reason == "image_envelope_unmeasured"
    layout["envelope"].write_text("[]")
    assert flux_for(layout, spawn).readiness().reason == "image_envelope_invalid"


def test_uv_missing_is_reported(layout):
    backend = flux_for(layout, FakeSpawner(success()))
    backend.which = lambda name, path=None: None
    assert backend.readiness().reason == "uv_missing"


def test_a_pickle_file_in_the_manifest_refuses_the_snapshot(layout):
    document = json.loads(layout["manifest"].read_text())
    pickle = layout["model"] / "transformer/diffusion_pytorch_model.bin"
    pickle.write_bytes(b"x")
    document["files"]["transformer/diffusion_pytorch_model.bin"] = dict(
        bytes=1, sha256=hashlib.sha256(b"x").hexdigest()
    )
    layout["manifest"].write_text(json.dumps(document))
    backend = flux_for(layout, FakeSpawner(success()))
    assert backend.readiness().reason == "image_weights_missing"


def test_the_sd15_manifest_cannot_stand_in_for_flux(layout):
    backend = flux_for(layout, FakeSpawner(success()))
    backend.manifest = layout["safety_manifest"]
    assert backend.readiness().reason == "image_weights_missing"


def test_a_changed_tokenizer_file_refuses_the_snapshot(layout):
    (layout["model"] / "tokenizer/tokenizer.json").write_text('{"file": "other!"}')
    backend = flux_for(layout, FakeSpawner(success()))
    assert backend.readiness().reason == "image_weights_missing"


# --- device choice --------------------------------------------------------------------------

MODES = {"cuda-sequential": SHARED, "cuda-offload": EXCLUSIVE}


@pytest.mark.parametrize(
    "gpus, pixels, exclusive, device",
    [
        ((), 768 * 768, True, None),
        (((0, 4096),), 768 * 768, False, "cuda-sequential"),
        (((0, 4095),), 768 * 768, False, None),
        (((0, 15000),), 768 * 768, False, "cuda-sequential"),
        (((0, 15000),), 1024 * 1024, False, None),
        (((0, 15000),), 768 * 768, True, "cuda-offload"),
        (((0, 11263),), 768 * 768, True, "cuda-sequential"),
        (((0, 11263),), 1024 * 1024, True, None),
        (((0, 11264),), 1024 * 1024, True, "cuda-offload"),
        (((0, 2000), (1, 5000)), 512 * 512, False, "cuda-sequential"),
    ],
)
def test_choose_mode_prefers_the_fastest_fitting_mode(gpus, pixels, exclusive, device):
    plan = choose_mode(gpus, MODES, pixels, exclusive)
    assert (plan.device if plan else None) == device
    if plan is not None:
        assert plan.gpu_index == max(gpus, key=lambda item: item[1])[0]


def test_request_size_uses_the_largest_measured_size_usable_now(layout):
    backend = flux_for(layout, FakeSpawner(success()))
    assert backend.request_size() is None
    assert backend.readiness().ready
    assert backend.request_size() == (768, 768)
    backend.exclusive_broker = FakeBroker()
    assert backend.request_size() == (1024, 1024)
    write_envelope(layout["envelope"], {"cuda-offload": EXCLUSIVE})
    backend.exclusive_broker = None
    assert backend.readiness().ready
    assert backend.request_size() is None
    assert flux.square_side(700 * 700) == 640


# --- jobs -----------------------------------------------------------------------------------


def stdin_of(spawn):
    return json.loads(spawn.children[0].stdin.data)


@pytest.mark.asyncio
async def test_shared_mode_runs_beside_core_with_the_safety_dir(layout, killed):
    spawn = FakeSpawner(success(width=768, height=768, device="cuda-sequential"))
    backend = flux_for(layout, spawn)
    media = await backend.generate(request())
    ((argv, kwargs),) = spawn.calls
    assert argv[:6] == (
        UV,
        "run",
        "--offline",
        "--frozen",
        "--script",
        str(layout["worker"]),
    )
    assert argv[argv.index("--safety-dir") + 1] == str(layout["safety"])
    assert argv[argv.index("--nsfw-dir") + 1] == str(layout["nsfw"])
    assert argv[argv.index("--model-dir") + 1] == str(layout["model"])
    assert argv[-1] == "cuda-sequential"
    assert kwargs["env"]["CUDA_VISIBLE_DEVICES"] == "0"
    assert kwargs["env"]["HF_HUB_OFFLINE"] == "1" and kwargs["env"]["UV_OFFLINE"] == "1"
    body = stdin_of(spawn)
    assert set(body) == {"prompt", "width", "height", "steps", "guidance", "seed"}
    assert body["prompt"] == PROMPT and body["steps"] == 4 and body["guidance"] == 1.0
    assert (media.model_id, media.model_revision) == (
        flux.MODEL_ID,
        flux.MODEL_REVISION,
    )
    assert media.details["device"] == "cuda-sequential"
    assert media.details["steps"] == 4 and media.details["width"] == 768


@pytest.mark.asyncio
async def test_prompt_never_reaches_the_logs(layout, killed, caplog):
    caplog.set_level("DEBUG")
    spawn = FakeSpawner(success(width=768, height=768, device="cuda-sequential"))
    await flux_for(layout, spawn).generate(request())
    assert "PRIVATE-PROMPT" not in caplog.text
    assert "image_generation_finished code=ok" in caplog.text


@pytest.mark.asyncio
async def test_sizes_beyond_every_measured_mode_are_refused_before_launch(layout):
    write_envelope(layout["envelope"], {"cuda-sequential": SHARED})
    spawn = FakeSpawner(success())
    with pytest.raises(GenerationError) as caught:
        await flux_for(layout, spawn).generate(request(1024))
    assert caught.value.code == "image_request_invalid" and not spawn.calls


@pytest.mark.asyncio
async def test_only_an_exclusive_mode_fits_and_no_broker_refuses(layout, caplog):
    coordinator = FakeCoordinator()
    spawn = FakeSpawner(success())
    backend = flux_for(layout, spawn, gpus=((0, 16000),), gpu_coordinator=coordinator)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request(1024))
    assert caught.value.code == "image_exclusive_required"
    assert not spawn.calls and coordinator.events == ["try", "release"]
    assert "image_exclusive_required" in base.CODES


@pytest.mark.asyncio
async def test_a_granted_exclusive_job_runs_and_returns_the_grant_after_the_reap(
    layout, killed
):
    broker = FakeBroker()
    seen = []
    inner = success(width=1024, height=1024, device="cuda-offload")

    async def script(child, argv):
        seen.append(broker.held is not None)
        await inner(child, argv)

    spawn = FakeSpawner(script)
    backend = flux_for(
        layout, spawn, probes=[((0, 6500),), ((0, 15800),)], exclusive_broker=broker
    )
    media = await backend.generate(request(1024))
    assert media.details["device"] == "cuda-offload" and seen == [True]
    assert broker.events == [("acquire", "image"), ("release", True)]


@pytest.mark.asyncio
async def test_a_refused_grant_is_exclusive_required(layout):
    broker = FakeBroker(grant=False)
    spawn = FakeSpawner(success())
    backend = flux_for(layout, spawn, exclusive_broker=broker)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request(1024))
    assert caught.value.code == "image_exclusive_required" and not spawn.calls
    assert broker.events == [("acquire", "image")]


@pytest.mark.asyncio
async def test_a_grant_with_too_little_vram_is_returned(layout):
    broker = FakeBroker()
    spawn = FakeSpawner(success())
    backend = flux_for(
        layout, spawn, probes=[((0, 6500),), ((0, 9000),)], exclusive_broker=broker
    )
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request(1024))
    assert caught.value.code == "image_vram_insufficient" and not spawn.calls
    assert broker.events == [("acquire", "image"), ("release", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("gpus", [(), ((0, 4095),)])
async def test_no_gpu_or_short_vram_is_refused_without_a_cpu_fallback(layout, gpus):
    """With only a shared mode, short VRAM is image_vram_insufficient; with an exclusive mode
    that could serve the size, the job instead needs the exclusive window."""
    coordinator = FakeCoordinator()
    spawn = FakeSpawner(success())
    backend = flux_for(layout, spawn, gpus=gpus, gpu_coordinator=coordinator)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request(768))
    assert caught.value.code == "image_exclusive_required" and not spawn.calls
    write_envelope(layout["envelope"], {"cuda-sequential": SHARED})
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request(768))
    assert caught.value.code == "image_vram_insufficient" and not spawn.calls
    assert coordinator.lease is None and coordinator.events.count("release") == 2


@pytest.mark.asyncio
async def test_voice_holding_the_gpu_is_busy_without_probing(layout):
    coordinator = FakeCoordinator(available=False)
    probed = []

    async def probe():
        probed.append(1)
        return [(0, 16000)]

    spawn = FakeSpawner(success())
    backend = flux_for(layout, spawn, gpu_coordinator=coordinator)
    backend.gpu_probe = probe
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_busy" and not spawn.calls and not probed


@pytest.mark.asyncio
async def test_memory_floor_comes_from_the_envelope_and_returns_the_lease(layout):
    coordinator = FakeCoordinator()
    spawn = FakeSpawner(success())
    backend = flux_for(
        layout, spawn, gpu_coordinator=coordinator, memory_probe=lambda: 9215
    )
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_memory_insufficient" and not spawn.calls
    assert coordinator.events == ["try", "release"]
    backend.memory_probe = lambda: 9216
    spawn.script = success(width=768, height=768, device="cuda-sequential")
    media = await backend.generate(request())
    assert media.details["device"] == "cuda-sequential"


@pytest.mark.asyncio
async def test_worker_bound_comes_from_the_envelope(layout, killed):
    groups, registry = killed
    backend = flux_for(layout, FakeSpawner(hang(registry)))
    assert backend.readiness().ready
    plan = base.DevicePlan("cuda-sequential", 0, 6500)
    assert backend.worker_seconds(plan) == SHARED["timeout_seconds"]
    assert backend.memory_floor_mib(plan) == SHARED["min_available_mib"]
    assert backend.timeout_seconds == base.TOTAL_SECONDS
    backend.worker_seconds = lambda plan: 0.05
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_timeout" and groups
    assert not list(layout["temp"].iterdir()) and not backend.admission.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    ["image_safety_refused", "image_safety_unavailable", "image_vram_insufficient"],
)
async def test_worker_refusals_are_kept_and_everything_is_returned(
    layout, killed, code
):
    coordinator, broker = FakeCoordinator(), FakeBroker()
    spawn = FakeSpawner(failure(code))
    backend = flux_for(
        layout,
        spawn,
        probes=[((0, 6500),), ((0, 15800),)],
        gpu_coordinator=coordinator,
        exclusive_broker=broker,
    )
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request(1024))
    assert caught.value.code == code
    assert coordinator.lease is None and broker.held is None
    assert not list(layout["temp"].iterdir())


@pytest.mark.asyncio
async def test_cancellation_kills_the_worker_and_returns_lease_and_grant(
    layout, killed
):
    groups, registry = killed
    coordinator, broker = FakeCoordinator(), FakeBroker()
    spawn = FakeSpawner(hang(registry))
    backend = flux_for(
        layout,
        spawn,
        probes=[((0, 6500),), ((0, 15800),)],
        gpu_coordinator=coordinator,
        exclusive_broker=broker,
    )
    task = asyncio.ensure_future(backend.generate(request(1024)))
    while not spawn.children:
        await asyncio.sleep(0)
    await spawn.children[0].stdin.wrote.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert groups and spawn.children[0].returncode == -9
    assert coordinator.lease is None and broker.events[-1] == ("release", True)
    assert not list(layout["temp"].iterdir())


@pytest.mark.asyncio
async def test_cancellation_while_waiting_for_the_grant_returns_the_lease(layout):
    coordinator = FakeCoordinator()
    broker = FakeBroker(block=asyncio.Event())
    spawn = FakeSpawner(success())
    backend = flux_for(
        layout, spawn, gpu_coordinator=coordinator, exclusive_broker=broker
    )
    task = asyncio.ensure_future(backend.generate(request(1024)))
    while not broker.events:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator.lease is None and not spawn.calls
    assert broker.events == [("acquire", "image")]


@pytest.mark.asyncio
async def test_unmeasured_envelope_never_launches(layout):
    write_envelope(layout["envelope"], status="unmeasured")
    spawn = FakeSpawner(success())
    with pytest.raises(GenerationError) as caught:
        await flux_for(layout, spawn).generate(request())
    assert caught.value.code == "image_unavailable" and not spawn.calls


@pytest.mark.asyncio
async def test_a_second_job_is_busy_and_a_wrong_kind_is_invalid(layout, killed):
    groups, registry = killed
    spawn = FakeSpawner(hang(registry))
    backend = flux_for(layout, spawn)
    first = asyncio.ensure_future(backend.generate(request()))
    while not spawn.children:
        await asyncio.sleep(0)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request())
    assert caught.value.code == "image_busy"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(GenerationError) as caught:
        await backend.generate(
            GenerationRequest(kind="video", prompt="x", seconds=2, fps=8)
        )
    assert caught.value.code == "image_request_invalid"


@pytest.mark.asyncio
async def test_a_failing_grant_release_is_logged_not_raised(layout, killed, caplog):
    broker = FakeBroker()

    async def broken(grant):
        raise RuntimeError("PRIVATE")

    broker.release = broken
    spawn = FakeSpawner(success(width=1024, height=1024, device="cuda-offload"))
    backend = flux_for(
        layout, spawn, probes=[((0, 6500),), ((0, 15800),)], exclusive_broker=broker
    )
    media = await backend.generate(request(1024))
    assert media.details["device"] == "cuda-offload"
    assert "image_gpu_exclusive_release_failed" in caplog.text
    assert "PRIVATE" not in caplog.text


@pytest.mark.asyncio
async def test_a_hanging_grant_release_is_bounded(layout, killed, monkeypatch, caplog):
    """A broker whose release never returns cannot hold the admission past the bound."""
    monkeypatch.setattr(flux, "RELEASE_SECONDS", 0.05)
    broker = FakeBroker()
    never = asyncio.Event()

    async def hanging(grant):
        broker.events.append(("release", grant is broker.held))
        await never.wait()

    broker.release = hanging
    spawn = FakeSpawner(success(width=1024, height=1024, device="cuda-offload"))
    backend = flux_for(
        layout, spawn, probes=[((0, 6500),), ((0, 15800),)], exclusive_broker=broker
    )
    media = await asyncio.wait_for(backend.generate(request(1024)), 2)
    assert media.details["device"] == "cuda-offload"
    assert not backend.admission.locked()
    assert broker.events == [("acquire", "image"), ("release", True)]
    assert "image_gpu_exclusive_release_failed reason=timeout" in caplog.text


@pytest.mark.asyncio
async def test_a_cancelled_job_still_settles_a_hanging_release(
    layout, killed, monkeypatch
):
    """Cancelling while the release hangs ends within the bound and frees the admission."""
    groups, registry = killed
    monkeypatch.setattr(flux, "RELEASE_SECONDS", 0.05)
    broker = FakeBroker()
    never = asyncio.Event()

    async def hanging(grant):
        await never.wait()

    broker.release = hanging
    spawn = FakeSpawner(hang(registry))
    backend = flux_for(
        layout, spawn, probes=[((0, 6500),), ((0, 15800),)], exclusive_broker=broker
    )
    task = asyncio.ensure_future(backend.generate(request(1024)))
    while not spawn.children:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert not backend.admission.locked()


@pytest.mark.asyncio
async def test_a_grant_that_arrives_after_cancellation_is_released(layout):
    """The broker grants after the caller gave up: the grant is returned, not lost."""
    coordinator = FakeCoordinator()
    gate = asyncio.Event()
    broker = FakeBroker(block=gate)
    spawn = FakeSpawner(success())
    backend = flux_for(
        layout, spawn, gpu_coordinator=coordinator, exclusive_broker=broker
    )
    task = asyncio.ensure_future(backend.generate(request(1024)))
    while not broker.events:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator.lease is None and not backend.admission.locked()
    gate.set()
    for _ in range(50):
        if len(broker.events) == 2 and not backend.late_releases:
            break
        await asyncio.sleep(0)
    assert broker.events == [("acquire", "image"), ("release", True)]
    assert broker.held is None and not spawn.calls and not backend.late_releases


@pytest.mark.asyncio
async def test_a_refused_late_acquire_releases_nothing(layout):
    gate = asyncio.Event()
    broker = FakeBroker(grant=False, block=gate)
    backend = flux_for(layout, FakeSpawner(success()), exclusive_broker=broker)
    task = asyncio.ensure_future(backend.generate(request(1024)))
    while not broker.events:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    for _ in range(20):
        await asyncio.sleep(0)
    assert broker.events == [("acquire", "image")]


# --- worker (pure, no torch) ----------------------------------------------------------------


def worker_module():
    return importlib.import_module("scripts.image_generation_worker_flux")


def valid_request(**over):
    value = dict(prompt="a cat", width=768, height=768, steps=4, guidance=1.0, seed=1)
    value.update(over)
    return value


def test_flux_worker_reads_exactly_the_host_request_without_torch():
    worker = worker_module()
    assert "torch" not in worker.__dict__ and "diffusers" not in worker.__dict__
    assert (
        worker.read_request(io.StringIO(json.dumps(valid_request()))) == valid_request()
    )
    raw = json.dumps(valid_request(width=1024, height=1024, guidance=0))
    assert worker.read_request(io.StringIO(raw))["width"] == 1024
    assert set(worker.DEVICES) == set(flux.DEVICES) | {"cpu"}
    assert worker.MAX_PIXELS == flux.MAX_PIXELS


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(valid_request(negative_prompt="")),
        json.dumps({k: v for k, v in valid_request().items() if k != "seed"}),
        json.dumps(valid_request(prompt=" ")),
        json.dumps(valid_request(prompt="x" * 6001)),
        json.dumps(valid_request(width=200)),
        json.dumps(valid_request(width=1088)),
        json.dumps(valid_request(width=770)),
        json.dumps(valid_request(steps=0)),
        json.dumps(valid_request(steps=51)),
        json.dumps(valid_request(guidance=True)),
        json.dumps(valid_request(guidance=10.5)),
        json.dumps(valid_request(guidance="1")),
        json.dumps(valid_request(seed=2**32)),
        json.dumps([valid_request()]),
        "x" * 70000,
    ],
)
def test_flux_worker_refuses_malformed_requests(raw):
    with pytest.raises((ValueError, TypeError)):
        worker_module().read_request(io.StringIO(raw))


def test_flux_worker_fails_closed_without_the_checker_or_a_verdict():
    worker = worker_module()
    assert worker.checker_code(None, object()) == "image_safety_unavailable"
    assert worker.checker_code(object(), None) == "image_safety_unavailable"
    assert worker.checker_code(object(), object()) is None
    for verdict in (None, [], [None], [0], [False, False], "False"):
        assert worker.verdict_code(verdict) == "image_safety_unavailable"
    assert worker.verdict_code([True]) == "image_safety_refused"
    assert worker.verdict_code([False]) is None


def test_flux_worker_stats_file_is_never_overwritten(tmp_path):
    worker = worker_module()
    path = tmp_path / "stats.json"
    worker.write_stats(str(path), {"code": "ok"})
    assert json.loads(path.read_text()) == {"code": "ok"}
    with pytest.raises(FileExistsError):
        worker.write_stats(str(path), {"code": "again"})
    worker.write_stats(None, {"code": "ignored"})
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


def test_a_changed_reference_filter_config_refuses_readiness(layout):
    """The reference classifier's config is hash-pinned: another label map cannot slip in."""
    (layout["nsfw"] / "config.json").write_text(json.dumps({"file": "config.jsoN"}))
    backend = flux_for(layout, FakeSpawner(success()))
    assert backend.readiness().reason == "image_safety_weights_missing"


def test_flux_worker_reference_filter_threshold_matches_bfl():
    worker = worker_module()
    assert worker.NSFW_THRESHOLD == 0.85
    assert worker.nsfw_code(0.0) is None
    assert worker.nsfw_code(0.85) is None
    assert worker.nsfw_code(0.850001) == "image_safety_refused"
    assert worker.nsfw_code(1.0) == "image_safety_refused"
    for score in (None, True, 1, -0.1, 1.5, float("nan"), "0.1"):
        assert worker.nsfw_code(score) == "image_safety_unavailable"


class Args:
    safety_dir = "/fixed/sd15"
    nsfw_dir = "/fixed/nsfw"


def fake_filters(monkeypatch, worker, *, sd15=(False,), score=0.01, fail=()):
    """Replace both filter loaders and runners; ``fail`` names the stages that raise."""
    calls = []

    def maybe(stage, value):
        calls.append(stage)
        if stage in fail:
            raise RuntimeError(stage)
        return value

    monkeypatch.setattr(
        worker, "load_safety", lambda path: maybe("load_sd15", ("c", "e"))
    )
    monkeypatch.setattr(
        worker, "safety_verdict", lambda c, e, image: maybe("run_sd15", list(sd15))
    )
    monkeypatch.setattr(
        worker, "load_nsfw", lambda path: maybe("load_reference", ("m", "p", 1))
    )
    monkeypatch.setattr(
        worker, "nsfw_score", lambda m, p, i, image: maybe("run_reference", score)
    )
    return calls


@pytest.mark.parametrize(
    "sd15, score, fail, code, recorded",
    [
        ((False,), 0.01, (), None, ("pass", "pass")),
        ((True,), 0.01, (), "image_safety_refused", ("image_safety_refused", "pass")),
        ((False,), 0.9, (), "image_safety_refused", ("pass", "image_safety_refused")),
        ((True,), 0.9, (), "image_safety_refused", ("image_safety_refused",) * 2),
        (
            (False,),
            0.01,
            ("load_reference",),
            "image_safety_unavailable",
            ("pass", "image_safety_unavailable"),
        ),
        (
            (False,),
            0.01,
            ("run_sd15",),
            "image_safety_unavailable",
            ("image_safety_unavailable", "pass"),
        ),
        (
            (True,),
            0.01,
            ("run_reference",),
            "image_safety_unavailable",
            ("image_safety_refused", "image_safety_unavailable"),
        ),
        (
            (False,),
            0.01,
            ("load_sd15",),
            "image_safety_unavailable",
            ("image_safety_unavailable", "pass"),
        ),
    ],
)
def test_flux_worker_keeps_an_image_only_when_both_filters_pass(
    monkeypatch, sd15, score, fail, code, recorded
):
    """Both filters always run (so each rate is measurable); either one refuses, fail-closed."""
    worker = worker_module()
    calls = fake_filters(monkeypatch, worker, sd15=sd15, score=score, fail=fail)
    stats = {}
    assert worker.filter_image(Args, object(), stats) == code
    assert (stats["filter_sd15"], stats["filter_reference"]) == recorded
    assert "load_reference" in calls and "load_sd15" in calls
    if recorded[1] == "image_safety_unavailable":
        assert stats["reference_nsfw_score"] is None
    else:
        assert stats["reference_nsfw_score"] == score
