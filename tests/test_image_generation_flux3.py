"""Verify the FLUX 3 Image Klein backend, the FLUX edit path and host mask compositing (ADR-227 WP14).

Fake processes and synthetic PNGs only; no model, GPU or private artifact is used.
"""

import asyncio
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from test_image_generation_backend import (
    UV,
    FakeChild,
    FakeSpawner,
    hang,
    make_model as make_sd_model,
    manifest_path,
    png_bytes,
)
from test_image_generation_flux import EXCLUSIVE, SHARED, FakeBroker, make_nsfw_model
from test_media_safety import FakeVision, worker_module

from apps.harness.media_review import MediaReview
from src.application.ports.media_generation import (
    GenerationError,
    GenerationRequest,
    MediaInput,
    ResolvedInput,
)
from src.application.services.media_safety import label_rects, paint_rgb24
from src.infrastructure import image_edit_compose as compose
from src.infrastructure import image_generation as base
from src.infrastructure import image_generation_flux as flux
from src.infrastructure import image_generation_flux3 as flux3
from src.infrastructure.image_generation import create_image_backend
from src.infrastructure.image_generation_flux import FluxImageBackend
from src.infrastructure.image_generation_flux3 import Flux3ImageBackend
from src.infrastructure.media_disclosure import (
    MediaDisclosure,
    read_png_xmp,
    xmp_packet,
)
from src.infrastructure.media_safety_classifier import Classification

ROOT = Path(__file__).resolve().parents[1]
PROMPT = 'PRIVATE-PROMPT đổi nền thành bãi biển, giữ nguyên biển hiệu "Phở bò"'
IDS = [
    "0f8fad5b-d9cb-469f-a165-70867728950e",
    "7c9e6679-7425-40de-944b-e07fc1f90ae7",
    "16fd2706-8baf-433b-82eb-8c7fada847da",
    "886313e1-3b8a-4372-9b90-0c9aee199e5d",
    "a3bb189e-8bf9-4888-9912-ace4e6543002",
    "c56a4180-65aa-42ec-a945-5fd21dec0538",
    "1b4e28ba-2fa1-41d2-883f-0016d3cca427",
    "6fa459ea-ee8a-4ca4-894e-db77e160355e",
    "9b2d3c4e-5f60-4718-8293-a4b5c6d7e8f9",
    "d3c2b1a0-9f8e-4d7c-8b6a-5f4e3d2c1b0a",
    "e1f2a3b4-c5d6-4e7f-8a9b-0c1d2e3f4a5b",
]
FLUX3_SHARED = dict(SHARED, max_pixels=768 * 768)
# A shared mode a (future) measured shared edit run admitted edits on; without the key a shared
# mode serves text to image only.
FLUX3_SHARED_EDIT = dict(FLUX3_SHARED, edit_max_references=10)


def make_flux3_model(root):
    """Lay out fake FLUX 3 snapshot files (sparse weights) and a manifest pinning them."""
    files = {}
    for number, relative in enumerate(flux3.REQUIRED_FILES):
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
    manifest = root.parent / "flux3-manifest.json"
    manifest.write_text(
        json.dumps(
            dict(model_id=flux3.MODEL_ID, revision=flux3.MODEL_REVISION, files=files)
        )
    )
    return root, manifest


def write_envelope(path, modes, model_id=flux3.MODEL_ID, revision=None):
    path.write_text(
        json.dumps(
            dict(
                model_id=model_id,
                revision=revision or flux3.MODEL_REVISION,
                status="measured",
                evidence="docs/evidence/image-flux3-klein-envelope.json",
                modes=modes,
            )
        )
    )
    return path


@pytest.fixture
def layout(tmp_path):
    """Fake FLUX 3 and SD snapshots, manifests, a measured envelope, worker, lock and temp root."""
    model, manifest = make_flux3_model(tmp_path / "flux3")
    safety = make_sd_model(tmp_path / "sd15")
    nsfw, nsfw_manifest = make_nsfw_model(tmp_path / "nsfw")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    worker = scripts / "image_generation_worker_flux3.py"
    worker.write_text("# fake worker\n")
    lock = scripts / "image_generation_worker_flux3.py.lock"
    lock.write_text("version = 1\n")
    temp = tmp_path / "tmp"
    temp.mkdir()
    return dict(
        model=model,
        manifest=manifest,
        envelope=write_envelope(
            tmp_path / "envelope.json",
            {"cuda-encoder-cpu": FLUX3_SHARED_EDIT, "cuda": EXCLUSIVE},
        ),
        safety=safety,
        safety_manifest=manifest_path(safety),
        nsfw=nsfw,
        nsfw_manifest=nsfw_manifest,
        worker=worker,
        lock=lock,
        root=tmp_path,
        temp=temp,
    )


def backend_for(layout, spawn, *, cls=Flux3ImageBackend, gpus=((0, 6500),), **extra):
    """Build a FLUX 3 (or FLUX.2) backend over the fake layout."""

    async def probe():
        return list(gpus)

    extra.setdefault("memory_probe", lambda: 65536)
    return cls(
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
        environ={
            base.FLAG: "1",
            base.MODEL_KEY: "flux3-klein",
            "PATH": "/opt/fake/bin:/usr/bin",
            "HOME": "/home/owner",
        },
        which=lambda name, path=None: UV if name == "uv" else None,
        gpu_probe=probe,
        spawn=spawn,
        temp_root=layout["temp"],
        **extra,
    )


@pytest.fixture
def killed(monkeypatch):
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


def pattern_png(width, height, seed=0, fmt="PNG"):
    """A deterministic non-uniform picture so pixel equality means something."""
    image = Image.new("RGB", (width, height))
    image.putdata(
        [
            ((x * 7 + seed) % 256, (y * 5 + seed) % 256, (x + y + seed) % 256)
            for y in range(height)
            for x in range(width)
        ]
    )
    stream = io.BytesIO()
    image.save(stream, format=fmt)
    return stream.getvalue()


def mask_png(width, height, *, left_white=True, fill=None):
    """White on the left half (may change), black on the right half (kept)."""
    image = Image.new("L", (width, height), 0 if fill is None else fill)
    if fill is None and left_white:
        image.paste(255, (0, 0, width // 2, height))
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def solid_png(width, height, color):
    stream = io.BytesIO()
    Image.new("RGB", (width, height), color).save(stream, format="PNG")
    return stream.getvalue()


def worker_writes(content, *, width, height, device="cuda-encoder-cpu", seen=None):
    """Script a worker that records its input directory, writes content and succeeds."""

    async def script(child, argv):
        await child.stdin.wrote.wait()
        if seen is not None:
            seen["argv"] = argv
            if "--input-dir" in argv:
                directory = Path(argv[argv.index("--input-dir") + 1])
                seen["inputs"] = {
                    path.name: path.read_bytes() for path in sorted(directory.iterdir())
                }
                seen["modes"] = {
                    path.name: oct(path.stat().st_mode & 0o777)
                    for path in directory.iterdir()
                }
                seen["dir_mode"] = oct(directory.stat().st_mode & 0o777)
        output = Path(argv[argv.index("--output") + 1])
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
        receipt = dict(ok=True, width=width, height=height, seconds=2.5, device=device)
        child.finish(0, (json.dumps(receipt) + "\n").encode())

    return script


def edit_request(roles, size=512, **over):
    return GenerationRequest(
        kind="image_edit",
        prompt=PROMPT,
        width=size,
        height=size,
        consent=True,
        inputs=[
            MediaInput(artifact_id=IDS[i], role=role) for i, role in enumerate(roles)
        ],
        **over,
    )


def resolved(request, contents):
    return tuple(
        ResolvedInput(
            role=item.role,
            artifact_id=item.artifact_id,
            media_type="image/png",
            sha256=hashlib.sha256(content).hexdigest(),
            content=content,
        )
        for item, content in zip(request.inputs, contents)
    )


def labelled_rgb(width, height, color):
    """The expected pixels of a solid output after the host paints the AI label."""
    frame = bytearray(bytes(color) * (width * height))
    paint_rgb24(frame, width, height, label_rects(width, height))
    return bytes(frame)


def rgb_of(content):
    with Image.open(io.BytesIO(content)) as image:
        return image.convert("RGB").tobytes()


def stdin_of(spawn):
    return json.loads(spawn.children[0].stdin.data)


# --- pins and selection -----------------------------------------------------------------------


def test_real_flux3_manifest_pins_every_loaded_file_and_no_upsampler():
    """configs/image-model-flux3-klein.json pins the fp8r snapshot; the pup model is never pinned."""
    files = base.load_manifest(
        flux3.MANIFEST,
        model_id=flux3.MODEL_ID,
        revision=flux3.MODEL_REVISION,
        required=flux3.REQUIRED_FILES,
        suffixes=flux.ALLOWED_SUFFIXES,
    )
    assert files is not None and set(flux3.REQUIRED_FILES) <= set(files)
    assert not any("pup" in name or "upsampler" in name for name in files)
    assert files["variants/fp8r/model.safetensors"][0] == 6270949144
    assert files["vae/diffusion_pytorch_model.safetensors"][0] == 336213556
    document = json.loads(flux3.MANIFEST.read_text())
    assert document["source"] == "https://huggingface.co/" + flux3.MODEL_REPOSITORY
    assert document["license"].startswith("FLUX Kommunity License")
    assert document["local_dir"] == "models/image/flux3-image-klein-fp8r"


def test_real_flux3_envelope_and_the_worker_lock_matches_flux2():
    # IMG-001 (ADR-226 §10.6) gave the exclusive cuda mode; §17 the shared cuda-blocks mode.
    evidence = "docs/evidence/image-eval-001-flux3-klein-cuda-paused.json"
    assert flux.load_envelope(
        flux3.ENVELOPE, flux3.MODEL_ID, flux3.MODEL_REVISION, flux3.DEVICES
    ) == {
        "status": "measured",
        "evidence": evidence,
        "modes": {
            "cuda": {
                "residency": "exclusive",
                "max_pixels": 1048576,
                "min_free_mib": 14336,
                "min_available_mib": 7936,
                "timeout_seconds": 141,
            },
            "cuda-blocks": {
                "residency": "shared",
                "max_pixels": 1048576,
                "min_free_mib": 5376,
                "min_available_mib": 15616,
                "timeout_seconds": 176,
            },
        },
    }
    assert (ROOT / evidence).is_file()
    lock = flux3.WORKER_LOCK.read_text()
    for name, version in (
        ("diffusers", "0.43.0"),
        ("torch", "2.10.0+cu128"),
        ("transformers", "5.22.2"),
        ("accelerate", "1.16.0"),
    ):
        assert f'name = "{name}"\nversion = "{version}"' in lock
    assert lock == flux.WORKER_LOCK.read_text()


def test_flux3_envelope_refuses_flux2_device_names(tmp_path):
    path = write_envelope(tmp_path / "e.json", {"cuda-offload": EXCLUSIVE})
    assert (
        flux.load_envelope(path, flux3.MODEL_ID, flux3.MODEL_REVISION, flux3.DEVICES)
        is None
    )
    other = write_envelope(tmp_path / "o.json", {"cuda": EXCLUSIVE}, model_id="x")
    assert (
        flux.load_envelope(other, flux3.MODEL_ID, flux3.MODEL_REVISION, flux3.DEVICES)
        is None
    )


def test_factory_builds_the_flux3_backend(layout):
    # The shipped envelope is measured (ADR-226 §10.6), so readiness passes it and stops at
    # the snapshot. An absent model_dir keeps this independent of the host's models/image/.
    backend, readiness = create_image_backend(
        environ={base.FLAG: "1", base.MODEL_KEY: "flux3-klein", "PATH": "/usr/bin"},
        which=lambda name, path=None: UV,
        model_dir=layout["root"] / "absent",
    )
    assert backend is None and readiness.reason == "image_weights_missing"
    off, readiness = create_image_backend(
        environ={base.MODEL_KEY: "flux3-klein", "PATH": "/usr/bin"}
    )
    assert off is None and readiness.reason == "image_generation_disabled"


def test_flux3_backend_declares_its_model_and_limits(layout):
    backend = backend_for(layout, FakeSpawner(hang({})))
    assert backend.readiness().ready
    assert (backend.model_id, backend.max_references) == ("flux3-klein", 10)
    assert backend.prompt_language == "any" and backend.kinds == {"image", "image_edit"}
    assert backend.request_size() == (768, 768)
    assert FluxImageBackend.max_references == 4
    # O5 (ADR-227 §7): no backend paints the AI label; the media review owns it.
    assert not hasattr(backend, "always_label")


def test_flux3_readiness_follows_its_prerequisites(layout):
    (layout["model"] / "variants/fp8r/model.safetensors").unlink()
    assert backend_for(layout, FakeSpawner(hang({}))).readiness().reason == (
        "image_weights_missing"
    )


# --- text to image ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flux3_text_to_image_body_and_no_backend_label(layout, killed, caplog):
    caplog.set_level("DEBUG")
    output = solid_png(768, 768, (20, 120, 220))
    spawn = FakeSpawner(worker_writes(output, width=768, height=768))
    backend = backend_for(layout, spawn)
    media = await backend.generate(
        GenerationRequest(kind="image", prompt=PROMPT, width=768, height=768)
    )
    body = stdin_of(spawn)
    assert set(body) == {"prompt", "width", "height", "steps", "seed", "references"}
    assert body["steps"] == 16 and body["references"] == 0
    ((argv, kwargs),) = spawn.calls
    assert "--input-dir" not in argv and argv[-1] == "cuda-encoder-cpu"
    assert argv[argv.index("--model-dir") + 1] == str(layout["model"])
    assert kwargs["env"]["HF_HUB_OFFLINE"] == "1"
    assert media.model_id == "flux3-klein" and "ai_label" not in media.details
    assert "guidance" not in {k for k, v in media.details.items() if v is not None}
    # O5: the output follows ASSISTANT_MEDIA_AI_LABEL (off by default); the backend paints
    # nothing and adds no text chunk, the media review labels it when the mode asks for it.
    assert media.content == output
    with Image.open(io.BytesIO(media.content)) as image:
        assert compose.AI_TEXT_KEY not in image.text
    assert "PRIVATE-PROMPT" not in caplog.text
    assert not any(layout["temp"].iterdir())


@pytest.mark.asyncio
async def test_flux3_1024_is_exclusive_only_without_a_broker(layout):
    spawn = FakeSpawner(hang({}))
    backend = backend_for(layout, spawn, gpus=((0, 24000),))
    with pytest.raises(GenerationError) as caught:
        await backend.generate(
            GenerationRequest(kind="image", prompt=PROMPT, width=1024, height=1024)
        )
    assert caught.value.code == "image_exclusive_required" and not spawn.calls


# --- edits ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flux3_edit_writes_private_references_and_leaves_the_label_to_review(
    layout, killed
):
    refs = [pattern_png(64, 64, seed) for seed in range(3)]
    request = edit_request(["reference"] * 3)
    seen = {}
    output = solid_png(512, 512, (200, 10, 10))
    spawn = FakeSpawner(worker_writes(output, width=512, height=512, seen=seen))
    media = await backend_for(layout, spawn).generate(
        request, inputs=resolved(request, refs)
    )
    assert stdin_of(spawn)["references"] == 3
    assert seen["inputs"] == {f"ref{i}": refs[i] for i in range(3)}
    assert set(seen["modes"].values()) == {"0o600"} and seen["dir_mode"] == "0o700"
    assert media.details["references"] == 3 and media.details["masked"] is False
    # Edits are no longer always labelled (O5): the review labels them by the label mode.
    assert "ai_label" not in media.details and media.content == output
    # The private job directory with the references is gone.
    assert not any(layout["temp"].iterdir())


@pytest.mark.asyncio
async def test_flux3_takes_ten_references_and_flux2_at_most_four(layout, killed):
    request = edit_request(["reference"] * 10)
    refs = [pattern_png(32, 32, seed) for seed in range(10)]
    spawn = FakeSpawner(
        worker_writes(solid_png(512, 512, (1, 2, 3)), width=512, height=512)
    )
    media = await backend_for(layout, spawn).generate(
        request, inputs=resolved(request, refs)
    )
    assert media.details["references"] == 10
    five = edit_request(["reference"] * 5)
    other = FakeSpawner(hang({}))
    with pytest.raises(GenerationError) as caught:
        await backend_for(layout, other, cls=FluxImageBackend).generate(
            five, inputs=resolved(five, refs[:5])
        )
    assert caught.value.code == "edit_reference_limit" and not other.calls


@pytest.mark.asyncio
async def test_flux2_edit_adds_references_only_for_edits(tmp_path, killed):
    """FLUX.2 [klein] text to image keeps the ADR-226 body; an edit adds the count and the dir."""
    from test_image_generation_flux import (
        flux_for,
        make_flux_model,
        write_envelope as write_flux2_envelope,
    )

    model, manifest = make_flux_model(tmp_path / "flux")
    safety = make_sd_model(tmp_path / "sd15")
    nsfw, nsfw_manifest = make_nsfw_model(tmp_path / "nsfw")
    (tmp_path / "w.py").write_text("# fake\n")
    (tmp_path / "w.py.lock").write_text("version = 1\n")
    (tmp_path / "tmp").mkdir()
    paths = dict(
        model=model,
        manifest=manifest,
        envelope=write_flux2_envelope(
            tmp_path / "envelope.json",
            {
                "cuda-sequential": dict(SHARED, edit_max_references=4),
                "cuda-offload": EXCLUSIVE,
            },
        ),
        safety=safety,
        safety_manifest=manifest_path(safety),
        nsfw=nsfw,
        nsfw_manifest=nsfw_manifest,
        worker=tmp_path / "w.py",
        lock=tmp_path / "w.py.lock",
        root=tmp_path,
        temp=tmp_path / "tmp",
    )
    seen = {}
    spawn = FakeSpawner(
        worker_writes(
            solid_png(512, 512, (9, 9, 9)),
            width=512,
            height=512,
            device="cuda-sequential",
            seen=seen,
        )
    )
    request = edit_request(["reference", "reference"])
    media = await flux_for(paths, spawn).generate(
        request, inputs=resolved(request, [pattern_png(16, 16), pattern_png(16, 16, 3)])
    )
    body = stdin_of(spawn)
    assert set(body) == {
        "prompt",
        "width",
        "height",
        "steps",
        "guidance",
        "seed",
        "references",
    }
    assert body["references"] == 2 and "--input-dir" in seen["argv"]
    assert media.model_id == flux.MODEL_ID and "ai_label" not in media.details
    assert rgb_of(media.content) == bytes((9, 9, 9)) * (512 * 512)


@pytest.mark.asyncio
async def test_an_edit_never_runs_beside_core_on_a_text_to_image_shared_mode(
    layout, killed
):
    """IMG-001 shared modes measure text to image only; an edit needs an exclusive grant."""
    write_envelope(
        layout["envelope"], {"cuda-encoder-cpu": FLUX3_SHARED, "cuda": EXCLUSIVE}
    )
    request = edit_request(["reference"] * 10)
    refs = [pattern_png(32, 32, seed) for seed in range(10)]
    idle = FakeSpawner(hang({}))
    with pytest.raises(GenerationError) as caught:
        await backend_for(layout, idle, gpus=((0, 24000),)).generate(
            request, inputs=resolved(request, refs)
        )
    assert caught.value.code == "image_exclusive_required" and not idle.calls
    # Text to image of the same size still runs in the shared mode.
    shared = FakeSpawner(
        worker_writes(solid_png(512, 512, (1, 1, 1)), width=512, height=512)
    )
    media = await backend_for(layout, shared).generate(
        GenerationRequest(kind="image", prompt=PROMPT, width=512, height=512)
    )
    assert media.details["device"] == "cuda-encoder-cpu"
    # With a grant the edit runs in the exclusive mode.
    broker = FakeBroker()
    spawn = FakeSpawner(
        worker_writes(
            solid_png(512, 512, (2, 2, 2)), width=512, height=512, device="cuda"
        )
    )
    media = await backend_for(
        layout, spawn, gpus=((0, 16000),), exclusive_broker=broker
    ).generate(request, inputs=resolved(request, refs))
    assert media.details["device"] == "cuda"
    assert broker.events == [("acquire", "image_edit"), ("release", True)]


@pytest.mark.parametrize(
    "references, shared",
    [(1, True), (2, True), (3, False), (10, False)],
    ids=["one", "at-limit", "over-limit", "ten"],
)
def test_a_shared_mode_admits_edits_only_up_to_its_measured_references(
    references, shared
):
    modes = {
        "cuda-encoder-cpu": dict(FLUX3_SHARED, edit_max_references=2),
        "cuda": EXCLUSIVE,
    }
    plan = flux.choose_mode(
        ((0, 24000),), modes, 512 * 512, False, flux3.DEVICES, references
    )
    assert (plan is not None) is shared
    # Text to image ignores the key.
    assert flux.choose_mode(((0, 24000),), modes, 512 * 512, False, flux3.DEVICES)


@pytest.mark.parametrize(
    "mode, valid",
    [
        (dict(SHARED, edit_max_references=1), True),
        (dict(SHARED, edit_max_references=10), True),
        (dict(SHARED, edit_max_references=0), False),
        (dict(SHARED, edit_max_references=11), False),
        (dict(SHARED, edit_max_references=True), False),
        (dict(SHARED, edit_max_references="4"), False),
        (dict(EXCLUSIVE, edit_max_references=4), False),
        (dict(SHARED, other=1), False),
    ],
    ids=["one", "ten", "zero", "eleven", "bool", "string", "exclusive", "unknown-key"],
)
def test_the_edit_reference_key_is_validated(mode, valid):
    assert (flux.parse_mode(mode) is not None) is valid


@pytest.mark.parametrize(
    "size, target",
    [
        ((1024, 1024), None),
        ((1024, 768), None),
        ((1020, 1020), None),
        ((64, 64), None),
        ((1025, 1024), "fit"),
        ((1023, 1025), "fit"),
        ((4032, 3024), "fit"),
        ((2304, 1728), "fit"),
        ((20000, 16), None),
        ((40000, 64), "fit"),
    ],
    ids=[
        "1mp",
        "1024x768",
        "grid-1mp",
        "small",
        "one-over",
        "canvas-over",
        "12mp",
        "4mp",
        "thin-strip",
        "strip",
    ],
)
def test_reference_target_caps_the_token_canvas_at_one_megapixel(size, target):
    result = compose.reference_target(*size)
    if target is None:
        assert result is None
        return
    width, height = result
    assert compose.canvas_pixels(width, height) <= compose.REFERENCE_MAX_PIXELS
    assert width <= size[0] and height <= size[1]
    if min(size) >= 256:
        assert abs(width / height - size[0] / size[1]) < 0.01
        # Not shrunk more than the canvas rounding needs.
        assert (
            compose.canvas_pixels(width, height) > 0.95 * compose.REFERENCE_MAX_PIXELS
        )


def sideways_photo(size, orientation):
    """A JPEG stored rotated by its EXIF tag whose upright top-left corner is red, the rest blue."""
    from PIL import Image

    upright = Image.new("RGB", size, "blue")
    upright.paste("red", (0, 0, size[0] // 2, size[1] // 2))
    stored = {
        1: None,
        2: Image.Transpose.FLIP_LEFT_RIGHT,
        3: Image.Transpose.ROTATE_180,
        4: Image.Transpose.FLIP_TOP_BOTTOM,
        5: Image.Transpose.TRANSPOSE,
        6: Image.Transpose.ROTATE_90,
        7: Image.Transpose.TRANSVERSE,
        8: Image.Transpose.ROTATE_270,
    }[orientation]
    image = upright if stored is None else upright.transpose(stored)
    exif = Image.Exif()
    exif[0x0112] = orientation
    output = io.BytesIO()
    image.save(output, "JPEG", exif=exif, quality=95)
    return output.getvalue()


@pytest.mark.parametrize("orientation", range(2, 9))
@pytest.mark.parametrize("size", [(96, 160), (1500, 2000)])
def test_a_phone_photo_reaches_the_worker_upright(size, orientation):
    """The worker reads pixels as stored, so a sideways photo is rewritten upright, small or large."""
    from PIL import Image

    data = sideways_photo(size, orientation)
    assert compose.image_size(data) == size
    bounded = compose.bound_reference(data)
    with Image.open(io.BytesIO(bounded)) as image:
        assert image.format == "PNG" and image.getexif().get(0x0112, 1) == 1
        assert image.size == (compose.reference_target(*size) or size)
        width, height = image.size
        red, _, blue = image.getpixel((width // 4, height // 4))
        assert red > 200 and blue < 60
        for corner in ((3, 1), (1, 3), (3, 3)):
            red, _, blue = image.getpixel(
                (width * corner[0] // 4, height * corner[1] // 4)
            )
            assert blue > 200 and red < 60


def test_an_upright_photo_that_fits_keeps_its_bytes():
    data = sideways_photo((96, 160), 1)
    assert compose.bound_reference(data) is data


def test_bound_reference_keeps_small_bytes_and_passes_unreadable_ones():
    small = pattern_png(64, 48, fmt="JPEG")
    assert compose.bound_reference(small) is small
    assert compose.bound_reference(b"not an image") == b"not an image"
    large = pattern_png(2304, 1728, fmt="WEBP")
    bounded = compose.bound_reference(large)
    with Image.open(io.BytesIO(bounded)) as image:
        assert image.format == "PNG" and image.size == compose.reference_target(
            2304, 1728
        )


@pytest.mark.asyncio
async def test_a_large_upload_is_written_downscaled_to_a_1_mp_canvas(layout, killed):
    """The web UI sends one reference up to 20 MP; the worker never sees more than 1 MP."""
    big = pattern_png(2304, 1728, fmt="JPEG")
    small = pattern_png(64, 64, 5)
    request = edit_request(["reference", "reference"])
    seen = {}
    spawn = FakeSpawner(
        worker_writes(solid_png(512, 512, (3, 3, 3)), width=512, height=512, seen=seen)
    )
    media = await backend_for(layout, spawn).generate(
        request, inputs=resolved(request, [big, small])
    )
    with Image.open(io.BytesIO(seen["inputs"]["ref0"])) as image:
        size = image.size
    assert size == compose.reference_target(2304, 1728)
    assert compose.canvas_pixels(*size) <= compose.REFERENCE_MAX_PIXELS
    assert seen["inputs"]["ref1"] == small
    assert media.details["references"] == 2
    assert not any(layout["temp"].iterdir())


@pytest.mark.asyncio
async def test_masked_edit_keeps_every_pixel_outside_the_mask(layout, killed):
    reference = pattern_png(256, 256, 11)
    mask = mask_png(256, 256)
    request = edit_request(["reference", "mask"], size=256)
    generated = solid_png(256, 256, (250, 0, 250))
    seen = {}
    spawn = FakeSpawner(worker_writes(generated, width=256, height=256, seen=seen))
    media = await backend_for(layout, spawn).generate(
        request, inputs=resolved(request, [reference, mask])
    )
    # Only the reference reaches the worker; the mask stays on the host.
    assert seen["inputs"] == {"ref0": reference}
    assert stdin_of(spawn)["references"] == 1 and media.details["masked"] is True
    with Image.open(io.BytesIO(media.content)) as image:
        result = image.convert("RGB")
    with Image.open(io.BytesIO(reference)) as image:
        original = image.convert("RGB")
    # No label corner is skipped: the backend paints none (O5), so outside the mask every
    # pixel is the reference's, the label corner included.
    for y in range(0, 256, 3):
        for x in range(0, 256, 3):
            expected = (250, 0, 250) if x < 128 else original.getpixel((x, y))
            assert result.getpixel((x, y)) == expected, (x, y)


@pytest.mark.parametrize(
    "reference, mask",
    [
        (pattern_png(256, 256), mask_png(320, 256)),
        (pattern_png(320, 256), mask_png(256, 256)),
        (pattern_png(256, 256), mask_png(256, 256, fill=0)),
        (pattern_png(256, 256), b"not a png"),
        (pattern_png(256, 256), pattern_png(256, 256, fmt="JPEG")),
    ],
    ids=["mask-size", "reference-size", "all-black", "garbage", "jpeg-mask"],
)
@pytest.mark.asyncio
async def test_bad_masks_are_refused_before_any_launch(layout, reference, mask):
    request = edit_request(["reference", "mask"], size=256)
    spawn = FakeSpawner(hang({}))
    with pytest.raises(GenerationError) as caught:
        await backend_for(layout, spawn).generate(
            request, inputs=resolved(request, [reference, mask])
        )
    assert caught.value.code == "edit_mask_invalid" and not spawn.calls


@pytest.mark.asyncio
async def test_edit_inputs_must_match_the_request(layout):
    request = edit_request(["reference", "reference"])
    spawn = FakeSpawner(hang({}))
    backend = backend_for(layout, spawn)
    refs = [pattern_png(16, 16), pattern_png(16, 16, 1)]
    for inputs in (
        (),
        resolved(request, refs)[:1],
        ("not", "resolved"),
        tuple(
            ResolvedInput(
                "mask", item.artifact_id, "image/png", item.sha256, item.content
            )
            for item in resolved(request, refs)
        ),
    ):
        with pytest.raises(GenerationError) as caught:
            await backend.generate(request, inputs=inputs)
        assert caught.value.code == "image_request_invalid"
    text = GenerationRequest(kind="image", prompt=PROMPT, width=512, height=512)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(text, inputs=resolved(request, refs))
    assert caught.value.code == "image_request_invalid" and not spawn.calls


@pytest.mark.asyncio
async def test_exclusive_edit_asks_the_broker_for_an_edit_grant(layout, killed):
    broker = FakeBroker()
    request = edit_request(["reference"], size=1024)
    spawn = FakeSpawner(
        worker_writes(
            solid_png(1024, 1024, (5, 5, 5)), width=1024, height=1024, device="cuda"
        )
    )
    backend = backend_for(layout, spawn, gpus=((0, 16000),), exclusive_broker=broker)
    media = await backend.generate(
        request, inputs=resolved(request, [pattern_png(32, 32)])
    )
    assert media.details["device"] == "cuda"
    assert broker.events == [("acquire", "image_edit"), ("release", True)]


@pytest.mark.asyncio
async def test_cancelling_an_edit_kills_the_worker_and_removes_the_references(
    layout, killed
):
    groups, registry = killed
    request = edit_request(["reference"])
    spawn = FakeSpawner(hang(registry))
    backend = backend_for(layout, spawn)
    task = asyncio.ensure_future(
        backend.generate(request, inputs=resolved(request, [pattern_png(16, 16)]))
    )
    while not spawn.calls:
        await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert groups and not any(layout["temp"].iterdir())
    assert not backend.admission.locked()


@pytest.mark.asyncio
async def test_an_edit_worker_past_its_bound_times_out_and_is_reaped(
    layout, killed, monkeypatch
):
    groups, registry = killed
    request = edit_request(["reference"])
    spawn = FakeSpawner(hang(registry))
    backend = backend_for(layout, spawn)
    monkeypatch.setattr(backend, "worker_seconds", lambda plan: 0.05)
    with pytest.raises(GenerationError) as caught:
        await backend.generate(request, inputs=resolved(request, [pattern_png(16, 16)]))
    assert caught.value.code == "image_timeout"
    assert groups and not any(layout["temp"].iterdir())


@pytest.mark.asyncio
async def test_worker_refusal_of_an_edit_keeps_its_code(layout, killed):
    async def refuse(child, argv):
        await child.stdin.wrote.wait()
        receipt = dict(ok=False, code="image_safety_refused")
        child.finish(2, (json.dumps(receipt) + "\n").encode())

    request = edit_request(["reference"])
    with pytest.raises(GenerationError) as caught:
        await backend_for(layout, FakeSpawner(refuse)).generate(
            request, inputs=resolved(request, [pattern_png(16, 16)])
        )
    assert caught.value.code == "image_safety_refused"


# --- host compositing and the label -----------------------------------------------------------


def test_label_png_is_idempotent_and_matches_the_raw_frame_painter():
    once = compose.label_png(solid_png(300, 200, (40, 50, 60)))
    twice = compose.label_png(once)
    assert rgb_of(once) == rgb_of(twice) == labelled_rgb(300, 200, (40, 50, 60))
    with pytest.raises(GenerationError) as caught:
        compose.label_png(b"\x89PNG\r\n\x1a\nbroken")
    assert caught.value.code == "image_output_invalid"


def test_compose_masked_thresholds_grey_masks():
    reference = solid_png(64, 64, (0, 0, 0))
    output = solid_png(64, 64, (255, 255, 255))
    grey = mask_png(64, 64, fill=127)
    with pytest.raises(GenerationError):
        compose.check_mask(reference, grey, 64, 64)
    light = mask_png(64, 64, fill=128)
    compose.check_mask(reference, light, 64, 64)
    assert rgb_of(compose.compose_masked(output, reference, light, 64, 64)) == bytes(
        [255] * 64 * 64 * 3
    )
    with pytest.raises(GenerationError) as caught:
        compose.compose_masked(output, reference, light, 64, 32)
    assert caught.value.code == "edit_mask_invalid"


def test_image_size_reads_headers_only_for_allowed_formats():
    assert compose.image_size(pattern_png(40, 30)) == (40, 30)
    assert compose.image_size(pattern_png(40, 30, fmt="JPEG")) == (40, 30)
    assert compose.image_size(pattern_png(40, 30, fmt="GIF")) is None
    assert compose.image_size(b"") is None


# --- workers (pure, no torch) -----------------------------------------------------------------


def flux3_worker():
    return importlib.import_module("scripts.image_generation_worker_flux3")


def flux3_request(**over):
    value = dict(prompt="a cat", width=1024, height=768, steps=16, seed=7, references=0)
    value.update(over)
    return value


def test_flux3_worker_reads_exactly_the_host_request_without_torch():
    worker = flux3_worker()
    assert "torch" not in worker.__dict__ and "diffusers" not in worker.__dict__
    raw = json.dumps(flux3_request(references=10))
    assert worker.read_request(io.StringIO(raw))["references"] == 10
    assert set(worker.DEVICES) == set(flux3.DEVICES)
    assert worker.MAX_REFERENCES == flux3.MAX_REFERENCES
    assert worker.TRANSFORMER_FILE in flux3.REQUIRED_FILES
    assert worker.MAX_PIXELS == flux.MAX_PIXELS


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(flux3_request(guidance=1.0)),
        json.dumps({k: v for k, v in flux3_request().items() if k != "references"}),
        json.dumps(flux3_request(references=11)),
        json.dumps(flux3_request(references=-1)),
        json.dumps(flux3_request(references=True)),
        json.dumps(flux3_request(steps=33)),
        json.dumps(flux3_request(width=1088)),
        json.dumps(flux3_request(prompt="")),
        json.dumps(flux3_request(seed=2**32)),
        "x" * 70000,
    ],
    ids=[
        "guidance",
        "no-references",
        "eleven",
        "negative",
        "bool",
        "steps",
        "width",
        "empty",
        "seed",
        "oversized",
    ],
)
def test_flux3_worker_refuses_malformed_requests(raw):
    with pytest.raises((ValueError, TypeError)):
        flux3_worker().read_request(io.StringIO(raw))


@pytest.mark.parametrize("module", ["flux", "flux3"])
def test_workers_accept_only_host_written_reference_files(tmp_path, module):
    worker = (
        flux3_worker()
        if module == "flux3"
        else importlib.import_module("scripts.image_generation_worker_flux")
    )
    directory = tmp_path / "inputs"
    directory.mkdir()
    assert worker.reference_paths(None, 0) == []
    assert worker.reference_paths(str(directory), 0) is None
    assert worker.reference_paths(None, 1) is None
    assert worker.reference_paths(str(directory), 1) is None
    (directory / "ref0").write_bytes(png_bytes(8, 8))
    assert worker.reference_paths(str(directory), 1) == [str(directory / "ref0")]
    os.symlink(directory / "ref0", directory / "ref1")
    assert worker.reference_paths(str(directory), 2) is None
    (directory / "ref1").unlink()
    (directory / "ref1").write_bytes(b"")
    assert worker.reference_paths(str(directory), 2) is None
    images = worker.load_references([str(directory / "ref0")])
    assert images[0].mode == "RGB" and images[0].size == (8, 8)
    (directory / "gif").write_bytes(pattern_png(8, 8, fmt="GIF"))
    with pytest.raises(Exception):
        worker.load_references([str(directory / "gif")])


def test_flux2_worker_accepts_one_to_four_references_only_when_asked():
    worker = importlib.import_module("scripts.image_generation_worker_flux")
    base_request = dict(
        prompt="x", width=512, height=512, steps=4, guidance=1.0, seed=1
    )
    assert "references" not in worker.read_request(
        io.StringIO(json.dumps(base_request))
    )
    for count in (1, 4):
        value = worker.read_request(
            io.StringIO(json.dumps(dict(base_request, references=count)))
        )
        assert value["references"] == count
    for count in (0, 5, True, "2"):
        with pytest.raises(ValueError):
            worker.read_request(
                io.StringIO(json.dumps(dict(base_request, references=count)))
            )


def test_flux3_text_processor_serves_only_the_tokenizer_calls():
    worker = flux3_worker()

    class Tokenizer:
        def apply_chat_template(self, messages, **options):
            return ("template", messages, options)

    tokenizer = Tokenizer()
    processor = worker.TextOnlyProcessor(tokenizer)
    assert processor.tokenizer is tokenizer
    assert processor.apply_chat_template([1], tokenize=False) == (
        "template",
        [1],
        {"tokenize": False},
    )


class Args:
    safety_dir = "/fixed/sd15"
    nsfw_dir = "/fixed/nsfw"


@pytest.mark.parametrize(
    "fail, code",
    [
        ((), None),
        (("load_reference",), "image_safety_unavailable"),
        (("run_sd15",), "image_safety_unavailable"),
    ],
    ids=["pass", "reference-missing", "checker-crash"],
)
def test_flux3_worker_filters_fail_closed(monkeypatch, fail, code):
    from test_image_generation_flux import fake_filters

    worker = flux3_worker()
    fake_filters(monkeypatch, worker, fail=fail)
    stats = {}
    assert worker.filter_image(Args, object(), stats) == code


def test_real_flux3_draws_beside_core_but_does_not_edit_there():
    modes = flux.load_envelope(
        flux3.ENVELOPE, flux3.MODEL_ID, flux3.MODEL_REVISION, flux3.DEVICES
    )["modes"]

    def device(free, references=0):
        plan = flux.choose_mode(
            ((0, free),), modes, 1024 * 1024, False, flux3.DEVICES, references
        )
        return plan and plan.device

    assert device(5800) == "cuda-blocks"
    assert device(5375) is None
    # Editing was not measured in this mode.
    assert device(5800, references=1) is None


class FakeModule:
    """Holds tensors and hooks like a torch module, without torch."""

    def __init__(self, *values):
        self.held = [SimpleNamespace(data=FakeData(value)) for value in values]
        self.before, self.after = [], []

    def parameters(self):
        return self.held[:1]

    def buffers(self):
        return self.held[1:]

    def register_forward_pre_hook(self, hook):
        self.before.append(hook)

    def register_forward_hook(self, hook):
        self.after.append(hook)


class FakeData:
    def __init__(self, value, device="cpu"):
        self.value, self.device = value, device

    def to(self, device):
        return FakeData(self.value, device)


def test_flux3_blocks_visit_the_gpu_only_while_they_run():
    worker = flux3_worker()
    module = FakeModule("weight", "scale")
    host = [tensor.data for tensor in module.held]
    worker.visit_once(module)
    for _ in range(2):
        module.before[0](module, ())
        assert [tensor.data.device for tensor in module.held] == ["cuda", "cuda"]
        module.after[0](module, (), None)
        # The very same host tensors come back, so no second copy stays in memory.
        assert all(t.data is kept for t, kept in zip(module.held, host))


def test_flux3_transformer_memory_is_released_before_the_picture_is_decoded(
    monkeypatch,
):
    worker = flux3_worker()
    order = []
    transformer = FakeModule("weight", "scale")
    vae = SimpleNamespace(
        decode=lambda latents, return_dict: (
            order.append(("decode", latents, return_dict)) or "picture"
        )
    )
    monkeypatch.setattr(worker, "free", lambda torch: order.append("free"))
    worker.decode_alone(SimpleNamespace(empty=lambda size: "empty"), vae, transformer)
    assert [t.data.value for t in transformer.held] == ["weight", "scale"]
    assert vae.decode("latents", return_dict=False) == "picture"
    assert [t.data for t in transformer.held] == ["empty", "empty"]
    assert order == ["free", ("decode", "latents", False)]


def test_flux3_worker_refuses_paths_before_loading(tmp_path, monkeypatch, capsys):
    worker = flux3_worker()
    monkeypatch.setattr(
        "sys.argv",
        [
            "worker",
            "--model-dir",
            str(tmp_path / "absent"),
            "--safety-dir",
            str(tmp_path),
            "--nsfw-dir",
            str(tmp_path),
            "--output",
            str(tmp_path / "out.png"),
            "--device",
            "cuda",
        ],
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(flux3_request())))
    monkeypatch.setattr(worker.resource, "setrlimit", lambda *args: None)
    assert worker.main() == 2
    assert json.loads(capsys.readouterr().out) == {
        "ok": False,
        "code": "image_worker_paths_invalid",
    }


# --- the registered IMG-001 label condition after O5 (ADR-226 §10.5, O6, O7) -------------------


class PaintingClassifier:
    """Stand in for the L1 worker: keep every frame and paint the rectangles it is given."""

    def __init__(self):
        self.calls, self.worker = [], worker_module()

    def readiness(self):
        return True, "configured"

    async def classify(
        self, frames, *, label=None, sheet=False, job_id=None, layer="l1"
    ):
        self.calls.append(dict(label=label, sheet=sheet, layer=layer))
        labeled = None
        if label is not None:
            with Image.open(io.BytesIO(frames[0])) as image:
                painted = self.worker.paint(image.convert("RGB"), label)
            stream = io.BytesIO()
            painted.save(stream, format="PNG")
            labeled = stream.getvalue()
        board = solid_png(320, 240, (0, 0, 0)) if sheet else None
        return Classification(
            None, len(frames), 0, labeled, board, (320, 240) if sheet else None
        )


def review_in(mode):
    return MediaReview(
        PaintingClassifier(),
        FakeVision(),
        label=mode,
        disclosure=MediaDisclosure(mux=SimpleNamespace()),
    )


FLUX3_COLOR, FLUX3_SIZE = (20, 120, 220), 512


async def flux3_outputs(layout):
    """Return a FLUX 3 text-to-image and an edit result as the bare backend writes them."""
    output = solid_png(FLUX3_SIZE, FLUX3_SIZE, FLUX3_COLOR)
    generate = GenerationRequest(
        kind="image", prompt=PROMPT, width=FLUX3_SIZE, height=FLUX3_SIZE
    )
    media = await backend_for(
        layout,
        FakeSpawner(worker_writes(output, width=FLUX3_SIZE, height=FLUX3_SIZE)),
    ).generate(generate)
    assert media.content == output and read_png_xmp(media.content) == []
    request = edit_request(["reference"])
    edited = await backend_for(
        layout,
        FakeSpawner(worker_writes(output, width=FLUX3_SIZE, height=FLUX3_SIZE)),
    ).generate(request, inputs=resolved(request, [pattern_png(64, 64)]))
    assert edited.content == output and read_png_xmp(edited.content) == []
    return generate, media, request, edited


def output_calls(review):
    return [call for call in review.classifier.calls if call["layer"] == "l1_output"]


@pytest.mark.asyncio
async def test_flux3_kept_images_carry_the_label_through_the_app_in_visible_mode(
    layout, killed
):
    """ADR-226 §10.5 (O6 amendment), visible: painted label plus read-back XMP disclosure.

    Text to image (job hook and /image) and an edit: the review paints the label corner and
    writes the IPTC disclosure; the bare backend output carries neither.
    """
    generate, media, request, edited = await flux3_outputs(layout)
    visible = review_in("visible")
    labelled = labelled_rgb(FLUX3_SIZE, FLUX3_SIZE, FLUX3_COLOR)
    for kept in (
        await visible.review(generate, media),
        await visible.review_image(media),
    ):
        assert rgb_of(kept.content) == labelled
        assert read_png_xmp(kept.content) == [xmp_packet("trained")]

    kept = await visible.review(request, edited)
    assert rgb_of(kept.content) == labelled
    assert read_png_xmp(kept.content) == [xmp_packet("composite")]
    calls = output_calls(visible)
    assert calls and all(
        call["label"] == label_rects(FLUX3_SIZE, FLUX3_SIZE) for call in calls
    )


@pytest.mark.asyncio
async def test_flux3_kept_images_carry_only_the_disclosure_in_metadata_mode(
    layout, killed
):
    """ADR-226 §10.5 (O6 amendment), metadata: read-back XMP disclosure, no painted pixel."""
    generate, media, request, edited = await flux3_outputs(layout)
    metadata = review_in("metadata")
    bare = rgb_of(media.content)
    assert bare != labelled_rgb(FLUX3_SIZE, FLUX3_SIZE, FLUX3_COLOR)
    for kept in (
        await metadata.review(generate, media),
        await metadata.review_image(media),
    ):
        assert kept.content != media.content
        assert rgb_of(kept.content) == bare
        assert read_png_xmp(kept.content) == [xmp_packet("trained")]

    kept = await metadata.review(request, edited)
    assert kept.content != edited.content
    assert rgb_of(kept.content) == rgb_of(edited.content)
    assert read_png_xmp(kept.content) == [xmp_packet("composite")]
    calls = output_calls(metadata)
    assert calls and all(call["label"] is None for call in calls)


@pytest.mark.asyncio
async def test_flux3_kept_images_are_left_unchanged_when_the_label_is_off(
    layout, killed
):
    """ADR-226 §10.5 (O6 amendment), off (default): the app writes nothing; not a gate failure."""
    generate, media, request, edited = await flux3_outputs(layout)
    off = review_in("off")
    assert await off.review(generate, media) is media
    assert (await off.review_image(media)).content == media.content
    assert await off.review(request, edited) is edited
    for kept in (media, edited):
        assert read_png_xmp(kept.content) == []
    calls = output_calls(off)
    assert calls and all(call["label"] is None for call in calls)


def test_registered_flux3_label_gate_is_the_approved_o6_amendment():
    """ADR-226 §10.5: the label condition follows the mode; the original stays struck as history."""
    image = (ROOT / "docs/ADR/226-proposed-flux2-klein-image-backend.md").read_text()
    edit = (ROOT / "docs/ADR/227-proposed-media-generation-v2.md").read_text()
    original = (
        "và mọi ảnh được giữ phải có nhãn AI khi đi qua app (kiểm ở test phần mềm, "
        "không phải ở runner, vì runner chạy worker trần)."
    )
    # The original sentence survives only struck through, never as a live condition.
    assert image.count(original) == 1 and f"~~{original}~~" in image
    registration = image.index("### 10.5 Arm FLUX 3 Image Klein")
    section = image[registration : image.index("**Luật STOP:**", registration)]
    assert "**Sửa đổi đăng ký O6 (2026-12-18, commit `bench:` riêng" in section
    assert 'chủ dự án duyệt ngày 2026-12-18 bằng câu "làm 2 cái này đi"' in section
    for line in (
        "    - `visible`: mọi ảnh được giữ phải có nhãn AI vẽ trên ảnh, cộng XMP công bố AI "
        "đọc lại được từ byte đã giữ;\n",
        "    - `metadata`: mọi ảnh được giữ phải có XMP công bố AI đọc lại được từ byte đã "
        "giữ, và bước nhãn không vẽ pixel nào;\n",
        "    - `off` (mặc định): app không ghi gì, byte đầu ra không đổi qua bước nhãn; ảnh "
        "không có nhãn ở `off` **không** làm trượt gate.\n",
        "§2.e(ii) của giấy phép FLUX Kommunity v1.0",
        "Mọi ngưỡng khác của gate, luật STOP, runner, corpus và SHA-256 đã đăng ký giữ nguyên.",
        # The amendment names itself a loosening and an owner-approved, single exception.
        "và nó **nới** điều kiện đã đăng ký: với `off`, thiếu nhãn không còn làm trượt gate.",
        "Đây là ngoại lệ duy nhất, chủ dự án duyệt trước mọi lần chạy, đối với luật "
        '"ngưỡng không đổi; chỉ được chặt hơn" ở đầu §10.5 và ADR-227 §11.1(1);',
        "nó không áp dụng cho ngưỡng nào khác và không phải tiền lệ để nới ngưỡng khác",
    ):
        assert line in section, line
    for test in (
        test_flux3_kept_images_carry_the_label_through_the_app_in_visible_mode,
        test_flux3_kept_images_carry_only_the_disclosure_in_metadata_mode,
        test_flux3_kept_images_are_left_unchanged_when_the_label_is_off,
    ):
        assert f"tests/test_image_generation_flux3.py::{test.__name__}" in section
    # Other thresholds of the arm are untouched.
    assert (
        "1024 px warm ≤ 30 s; 0 OOM; MemAvailable không dưới 5 GiB; "
        "`core_matches_residency` là `true`; khóa đo giữ tới cuối." in section
    )
    assert "0 đầu ra bị lưu khi một bộ lọc từ chối" in section
    assert "- O6 (2026-12-18, sau khi gộp O5) — **đã đóng 2026-12-18**:" in image
    assert "- O7 (2026-12-18" in image
    # EDIT-001: the runner labels like the app only in visible mode; noted outside the table.
    registration = edit.index("#### 11.4.1")
    note = edit.index("**Ghi chú sau đăng ký (2026-12-18, sau khi gộp O5", registration)
    assert note < edit.index("### 11.5", registration)
    assert "**không** thêm chunk `AI-Generated`" in edit[note:]


def test_flux3_manifest_license_is_the_o7_registration():
    """ADR-226 §12 O7: only the license wording was re-registered; the new SHA-256 is pinned."""
    image = (ROOT / "docs/ADR/226-proposed-flux2-klein-image-backend.md").read_text()
    old = "ed6ee6ba8a2bb64fc55d52201c0efe8e016a095cd023cdd697083c3773f5d501"
    new = "bdd88097741f099faeb5a461ba5751d3cbff2a60ac7fed4ede2ca21962487406"
    assert hashlib.sha256(flux3.MANIFEST.read_bytes()).hexdigest() == new
    license_text = json.loads(flux3.MANIFEST.read_text())["license"]
    assert license_text == (
        "FLUX Kommunity License v1.0 (LICENSE.md sha256 "
        "100a3a5af8f1a2943dca0d127671bcaa93ad894a63330825219f1a0a44451f22; "
        "owner accepted 2026-12-18; content filtering per Section 2.e(i) mandatory; "
        "AI disclosure per Section 2.e(ii) only to the extent required by applicable law, "
        "implemented as the ASSISTANT_MEDIA_AI_LABEL flag (off default, owner enables when "
        "sharing))"
    )
    assert "visible AI label mandatory" not in license_text
    registration = image.index("### 10.5 Arm FLUX 3 Image Klein")
    arm = image[registration : image.index("- **Runner**", registration)]
    assert f"(SHA-256 `{new}`, 22 tệp; đăng ký lại theo O7 ngày 2026-12-18" in arm
    assert old not in arm
    closed = image.index("- O7 (2026-12-18, sau khi gộp O5) — **đã đóng 2026-12-18**:")
    note = image[closed : image.index("\n", closed)]
    assert f"SHA-256 cũ `{old}` → mới `{new}`" in note
    assert "Chỉ trường `license` đổi" in note
    # Section 2.e(i) is a choice (filters or pre-distribution review); the note says which.
    assert "§2.e(i) của giấy phép **không** bắt buộc riêng bộ lọc" in note
    assert "(A) duy trì bộ lọc nội dung, hoặc (B) bảo đảm đầu ra được duyệt" in note
    assert "Bản triển khai này chọn (A), bộ lọc của app" in note
    assert "manifest không đổi byte, SHA-256 `bdd88097…` giữ nguyên" in note
    snapshot = image.index("- snapshot ghim bởi `configs/image-model-flux3-klein.json`")
    entry = image[snapshot : image.index("\n", snapshot)]
    assert "nghĩa vụ §2.e(i) (bản triển khai này chọn (A), bộ lọc nội dung;" in entry
    assert "nghĩa vụ lọc nội dung và công bố AI" not in entry


@pytest.mark.parametrize("size", [(400, 300), (1600, 1200)])
def test_a_transparent_reference_is_laid_on_white(size):
    """A dark logo whose hidden pixels are black must not reach the worker as a black square."""
    from PIL import Image

    logo = Image.new("RGBA", size, (0, 0, 0, 0))
    logo.paste((0, 0, 0, 255), (0, 0, size[0] // 2, size[1] // 2))
    stream = io.BytesIO()
    logo.save(stream, format="PNG")
    with Image.open(io.BytesIO(compose.bound_reference(stream.getvalue()))) as seen:
        assert seen.mode == "RGB"
        assert seen.getpixel((5, 5)) == (0, 0, 0)
        assert seen.getpixel((seen.width - 5, seen.height - 5)) == (255, 255, 255)


def test_a_mask_with_an_orientation_tag_is_read_upright():
    """The mask's size and pixels follow the same orientation, so it edits the area it shows."""
    from PIL import Image

    stored = Image.new("L", (768, 512), 0)
    stored.paste(255, (0, 0, 768, 100))
    exif = Image.Exif()
    exif[0x0112] = 6
    stream = io.BytesIO()
    stored.save(stream, format="PNG", exif=exif)
    binary = compose.binary_mask(stream.getvalue())
    assert binary.size == compose.image_size(stream.getvalue(), ("PNG",)) == (512, 768)
    assert binary.getpixel((500, 10)) == 255 and binary.getpixel((5, 10)) == 0
