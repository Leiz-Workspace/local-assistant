"""Run FLUX.2 [klein] 4B image jobs in their own locked uv worker, one process per job (ADR-226).

This backend is chosen only with ASSISTANT_IMAGE_MODEL=flux2-klein-4b; the default stays the
ADR-204 SD 1.5 backend. It reuses that backend's process handling (offline minimal environment,
process-group kill and reap, bounded receipt, PNG verification) and changes four things:

- the snapshot is pinned by configs/image-model-flux2-klein-4b.json (safetensors and JSON only);
- every output is post-filtered in the worker by two pinned filters: the SD 1.5 safety checker
  (files verified against configs/image-model-selected.json) and the NSFW classifier of BFL's
  FLUX.2 reference code (configs/image-filter-falconsai-nsfw.json); without both nothing runs;
- the device modes, their VRAM and RAM floors, size bounds and worker bounds come from the
  measured envelope configs/image-envelope-flux2-klein-4b.json. IMG-001 (ADR-226 §10.6) filled
  it with one shared cuda-sequential mode; an envelope whose status is not "measured" makes
  readiness refuse with image_envelope_unmeasured;
- there is no CPU fallback. A mode marked "exclusive" (CORE must leave the GPU) runs only when
  an exclusive broker grants the GPU; without one the job is refused with
  image_exclusive_required, and the live stack is never paused from here.

With ASSISTANT_IMAGE_EDIT=1 the same backend also serves ``image_edit`` jobs (ADR-227 WP14):
one to ``max_references`` host-resolved reference images (written into the private job
directory as ref0..), and an optional mask composited on the host (image_edit_compose). The
backend paints no AI label: like every other kind, an edit is labelled only by the media review
when ASSISTANT_MEDIA_AI_LABEL is metadata or visible (ADR-227 §7, owner decision O5). The
text-to-image request bytes are unchanged. Every reference
is downscaled on the host to at most a 1 MP token canvas before it is written, and an edit runs
in a shared mode only when that mode carries a measured ``edit_max_references``; otherwise it
needs an exclusive mode and grant (ADR-227 §9.2.1).
"""

import asyncio
import json
import logging
import math
from pathlib import Path

from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
    ResolvedInput,
)
from src.infrastructure.image_generation import (
    MANIFEST as SAFETY_MANIFEST,
    MODEL_DIR as SAFETY_DIR,
    ROOT,
    DevicePlan,
    ImageReadiness,
    LocalImageBackend,
    TOTAL_SECONDS,
    flag_enabled,
    join_task,
    regular_file,
    weights_present,
    worker_present,
)
from src.infrastructure.model_store import store_root

LOGGER = logging.getLogger(__name__)
MODEL_KEY_VALUE = "flux2-klein-4b"
MODEL_ID = "flux2-klein-4b"
MODEL_REPOSITORY = "black-forest-labs/FLUX.2-klein-4B"
MODEL_REVISION = "e7b7dc27f91deacad38e78976d1f2b499d76a294"
MODEL_DIR = ROOT / "models/image/flux2-klein-4b"
MANIFEST = ROOT / "configs/image-model-flux2-klein-4b.json"
ENVELOPE = ROOT / "configs/image-envelope-flux2-klein-4b.json"
WORKER = ROOT / "scripts/image_generation_worker_flux.py"
WORKER_LOCK = ROOT / "scripts/image_generation_worker_flux.py.lock"
# Every file the bf16 pipeline loads; the pinned manifest must list each one.
REQUIRED_FILES = (
    "model_index.json",
    "scheduler/scheduler_config.json",
    "text_encoder/config.json",
    "text_encoder/generation_config.json",
    "text_encoder/model.safetensors.index.json",
    "text_encoder/model-00001-of-00002.safetensors",
    "text_encoder/model-00002-of-00002.safetensors",
    "tokenizer/added_tokens.json",
    "tokenizer/chat_template.jinja",
    "tokenizer/merges.txt",
    "tokenizer/special_tokens_map.json",
    "tokenizer/tokenizer.json",
    "tokenizer/tokenizer_config.json",
    "tokenizer/vocab.json",
    "transformer/config.json",
    "transformer/diffusion_pytorch_model.safetensors",
    "vae/config.json",
    "vae/diffusion_pytorch_model.safetensors",
)
# BFL's FLUX.2 reference NSFW classifier, the second post-filter (refuses above 0.85).
NSFW_ID = "falconsai-nsfw-image-detection"
NSFW_REVISION = "96cb0d0342c7afb80cab76ecc58b265fa44da256"
NSFW_DIR = ROOT / "models/image/falconsai-nsfw-image-detection"
NSFW_MANIFEST = ROOT / "configs/image-filter-falconsai-nsfw.json"
NSFW_FILES = ("config.json", "preprocessor_config.json", "model.safetensors")
# No pickle checkpoint (.bin, .pt, .ckpt) can ever be pinned.
ALLOWED_SUFFIXES = (".json", ".safetensors", ".txt", ".jinja")
# The step-distilled model is trained for 4 steps; guidance is ignored when distilled.
STEPS = 4
GUIDANCE = 1.0
# Host-offered device modes in preference order: faster first. The worker also has "cpu",
# used only by the benchmark smoke; the host never offers it for FLUX.
DEVICES = ("cuda-offload", "cuda-sequential")
RESIDENCIES = ("shared", "exclusive")
ENVELOPE_BYTES = 16 * 1024
MODE_KEYS = frozenset(
    {"residency", "max_pixels", "min_free_mib", "min_available_mib", "timeout_seconds"}
)
# Optional key of a shared mode: the most references an edit may condition on in that mode
# beside CORE. Text-to-image measurements (IMG-001) say nothing about edits, whose transformer
# sequence grows with every reference, so without this key a shared mode never serves an edit
# and edits wait for an exclusive mode (ADR-227 §9.2.1). Only a measured shared edit run may
# set it.
EDIT_REFERENCES_KEY = "edit_max_references"
MAX_EDIT_REFERENCES = 10
MIN_PIXELS = 256 * 256
MAX_PIXELS = 1024 * 1024
# ADR-226: MemAvailable must never fall below 5 GiB, so no floor may be set under it.
MIN_AVAILABLE_FLOOR_MIB = 5120
MAX_WORKER_SECONDS = 900
# Bound on returning an exclusive grant; a broker that hangs must not hold the image admission.
RELEASE_SECONDS = 30
SIZE_STEP = 64


def bounded_int(value, low, high):
    """Report whether value is a plain int (not bool) within [low, high]."""
    return type(value) is int and low <= value <= high


def parse_mode(entry):
    """Validate one envelope mode entry; None when anything is missing or out of range."""
    if not isinstance(entry, dict) or not (
        MODE_KEYS <= set(entry) <= MODE_KEYS | {EDIT_REFERENCES_KEY}
    ):
        return None
    if EDIT_REFERENCES_KEY in entry and (
        entry.get("residency") != "shared"
        or not bounded_int(entry[EDIT_REFERENCES_KEY], 1, MAX_EDIT_REFERENCES)
    ):
        return None
    if (
        entry["residency"] not in RESIDENCIES
        or not bounded_int(entry["max_pixels"], MIN_PIXELS, MAX_PIXELS)
        or not bounded_int(entry["min_free_mib"], 512, 65536)
        or not bounded_int(entry["min_available_mib"], MIN_AVAILABLE_FLOOR_MIB, 65536)
        or not bounded_int(entry["timeout_seconds"], 30, MAX_WORKER_SECONDS)
    ):
        return None
    return dict(entry)


def load_envelope(path, model_id=MODEL_ID, revision=MODEL_REVISION, devices=DEVICES):
    """Read the measured resource envelope; None when absent, oversized or malformed.

    Returns {"status": "unmeasured"} or {"status": "measured", "evidence": str, "modes": {...}}.
    A measured envelope must name its evidence file and at least one valid device mode.
    """
    try:
        if not regular_file(path, 2, ENVELOPE_BYTES):
            return None
        with open(path, "rb") as stream:
            value = json.loads(stream.read(ENVELOPE_BYTES + 1))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("model_id") != model_id
        or value.get("revision") != revision
        or value.get("status") not in ("unmeasured", "measured")
    ):
        return None
    if value["status"] == "unmeasured":
        return {"status": "unmeasured"}
    evidence, modes = value.get("evidence"), value.get("modes")
    if (
        not isinstance(evidence, str)
        or not evidence
        or evidence.startswith("/")
        or ".." in evidence.split("/")
        or not isinstance(modes, dict)
        or not modes
        or not set(modes) <= set(devices)
    ):
        return None
    parsed = {}
    for device, entry in modes.items():
        mode = parse_mode(entry)
        if mode is None:
            return None
        parsed[device] = mode
    return {"status": "measured", "evidence": evidence, "modes": parsed}


def nsfw_present(nsfw_dir, manifest=NSFW_MANIFEST):
    """Check the reference NSFW classifier snapshot against its pinned manifest."""
    return weights_present(
        nsfw_dir,
        manifest,
        model_id=NSFW_ID,
        revision=NSFW_REVISION,
        required=NSFW_FILES,
        suffixes=ALLOWED_SUFFIXES,
    )


def choose_mode(gpus, modes, pixels, exclusive, devices=DEVICES, references=0):
    """Pick the first mode (fastest first) that fits the size, the residency and free VRAM.

    Shared modes run beside CORE; exclusive modes only while an exclusive grant is held. An
    edit (``references`` > 0) runs in a shared mode only when that mode carries a measured
    ``edit_max_references`` covering it. Returns a DevicePlan or None.
    """
    if not gpus:
        return None
    index, free = max(gpus, key=lambda item: (item[1], -item[0]))
    for device in devices:
        mode = modes.get(device)
        if mode is None or pixels > mode["max_pixels"]:
            continue
        if mode["residency"] == "exclusive" and not exclusive:
            continue
        if (
            references
            and mode["residency"] == "shared"
            and references > mode.get(EDIT_REFERENCES_KEY, 0)
        ):
            continue
        if free >= mode["min_free_mib"]:
            return DevicePlan(device, index, free)
    return None


def square_side(pixels):
    """Return the largest square side (a multiple of 64, at most 1024) within pixels."""
    side = int(math.isqrt(pixels)) // SIZE_STEP * SIZE_STEP
    return max(256, min(1024, side))


class FluxImageBackend(LocalImageBackend):
    """Generate one PNG per job with the pinned FLUX.2 [klein] 4B snapshot in an isolated uv worker."""

    timeout_seconds = TOTAL_SECONDS
    model_id = MODEL_ID
    model_revision = MODEL_REVISION
    model_label = "FLUX.2 [klein] 4B"
    # The Qwen3 text encoder is multilingual, so the description is sent as written.
    prompt_language = "any"
    model_repository = MODEL_REPOSITORY
    # Where the same snapshot lies in the optional model store (ADR-226 §16).
    store_subdir = "image/flux2-klein-4b"
    required_files = REQUIRED_FILES
    devices = DEVICES
    steps = STEPS
    guidance = GUIDANCE
    # Kinds this backend can serve; main wires image_edit only with ASSISTANT_IMAGE_EDIT=1.
    kinds = frozenset({"image", "image_edit"})
    # FLUX.2 [klein] 4B conditions on one to four reference images.
    max_references = 4

    def __init__(
        self,
        *,
        model_dir=MODEL_DIR,
        manifest=MANIFEST,
        envelope=ENVELOPE,
        safety_dir=SAFETY_DIR,
        safety_manifest=SAFETY_MANIFEST,
        nsfw_dir=NSFW_DIR,
        nsfw_manifest=NSFW_MANIFEST,
        worker=WORKER,
        lock=WORKER_LOCK,
        exclusive_broker=None,
        **options,
    ):
        """Bind host-fixed paths; ``exclusive_broker`` is the future INFRA-4 seam (None today).

        A broker offers ``async acquire(job_kind)`` returning a grant or None (CORE paused and
        the GPU handed over) and ``async release(grant)``. Without one, exclusive modes are
        refused with image_exclusive_required. ``acquire`` runs as its own task: a caller
        cancelled while it waits does not cancel it, and a grant it returns afterwards is
        released at once. ``release`` is bounded by RELEASE_SECONDS.
        """
        super().__init__(
            model_dir=model_dir, manifest=manifest, worker=worker, lock=lock, **options
        )
        self.local_model_dir = self.model_dir
        self.envelope_path = Path(envelope)
        self.safety_dir = Path(safety_dir)
        self.safety_manifest = Path(safety_manifest)
        self.nsfw_dir = Path(nsfw_dir)
        self.nsfw_manifest = Path(nsfw_manifest)
        self.exclusive_broker = exclusive_broker
        self.modes = {}
        self.late_releases = set()
        self.weights_source = None

    def find_weights(self):
        """Point ``model_dir`` at the first complete snapshot: the model store, then models/.

        Runs with every readiness check, so before every job: a store drive that is not mounted
        falls back to the local copy, and is used again once it is back.
        """
        store = store_root(self.environ)
        candidates = [("local", self.local_model_dir)]
        if store is not None:
            candidates.insert(0, ("store", store / self.store_subdir))
        for source, directory in candidates:
            if weights_present(
                directory,
                self.manifest,
                model_id=self.model_id,
                revision=self.model_revision,
                required=self.required_files,
                suffixes=ALLOWED_SUFFIXES,
            ):
                self.model_dir = directory
                # Every /status asks; only a change of place is worth a line.
                if source != self.weights_source:
                    self.weights_source = source
                    LOGGER.info("image_weights_found source=%s", source)
                return True
        self.model_dir = self.local_model_dir
        self.weights_source = None
        return False

    def readiness(self):
        """Report the first unmet prerequisite as a finite reason, or "configured"."""
        envelope = None
        if not flag_enabled(self.environ):
            reason = "image_generation_disabled"
        elif (
            envelope := load_envelope(
                self.envelope_path, self.model_id, self.model_revision, self.devices
            )
        ) is None:
            reason = "image_envelope_invalid"
        elif envelope["status"] != "measured":
            reason = "image_envelope_unmeasured"
        elif not self.find_weights():
            reason = "image_weights_missing"
        elif not weights_present(
            self.safety_dir, self.safety_manifest
        ) or not nsfw_present(self.nsfw_dir, self.nsfw_manifest):
            reason = "image_safety_weights_missing"
        elif not worker_present(self.worker, self.lock_file):
            reason = "image_worker_missing"
        elif not self.uv():
            reason = "uv_missing"
        else:
            self.modes = envelope["modes"]
            return ImageReadiness(True, "configured")
        self.modes = {}
        return ImageReadiness(False, reason)

    def max_pixels(self, exclusive=None):
        """Return the largest measured size in pixels; by default over the modes usable now."""
        if exclusive is None:
            exclusive = self.exclusive_broker is not None
        sizes = [
            mode["max_pixels"]
            for mode in self.modes.values()
            if exclusive or mode["residency"] == "shared"
        ]
        return max(sizes, default=0)

    def request_size(self):
        """Return the square size /image asks for: the largest measured one usable now."""
        pixels = self.max_pixels()
        if pixels < MIN_PIXELS:
            return None
        side = square_side(pixels)
        return side, side

    def worker_seconds(self, plan):
        """Return the measured worker bound of the chosen mode."""
        return self.modes[plan.device]["timeout_seconds"]

    def memory_floor_mib(self, plan):
        """Return the measured MemAvailable floor of the chosen mode."""
        return self.modes[plan.device]["min_available_mib"]

    def argv(self, command, plan, output, input_dir=None):
        """Return the fixed worker command line; an edit adds the private reference directory."""
        argv = (
            command,
            "run",
            "--offline",
            "--frozen",
            "--script",
            str(self.worker),
            "--model-dir",
            str(self.model_dir),
            "--safety-dir",
            str(self.safety_dir),
            "--nsfw-dir",
            str(self.nsfw_dir),
            "--output",
            str(output),
            "--device",
            plan.device,
        )
        if input_dir is not None:
            argv += ("--input-dir", str(input_dir))
        return argv

    def request_body(self, request, plan, seed, references=0):
        """Build the exact worker request; steps and guidance are fixed for the distilled model.

        Text to image keeps the ADR-226 fields exactly; an edit adds the reference count.
        """
        body = dict(
            prompt=request.prompt,
            width=request.width,
            height=request.height,
            steps=self.steps,
            guidance=self.guidance,
            seed=seed,
        )
        if references:
            body["references"] = references
        return body

    async def release_grant(self, grant):
        """Return an exclusive grant to the broker; a broker failure is logged, not raised."""
        if grant is None:
            return
        try:
            await asyncio.wait_for(
                self.exclusive_broker.release(grant), RELEASE_SECONDS
            )
            LOGGER.info("image_gpu_exclusive_released")
        except TimeoutError:
            LOGGER.error("image_gpu_exclusive_release_failed reason=timeout")
        except Exception:
            LOGGER.error("image_gpu_exclusive_release_failed")

    async def acquire_grant(self, kind="image"):
        """Ask the broker for a grant without ever losing one to a cancellation.

        The broker call runs as its own task. If the caller is cancelled while it waits, the
        task is left to finish and any grant it then returns is released straight away.
        """
        task = asyncio.ensure_future(self.exclusive_broker.acquire(kind))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(self.release_late_grant)
            raise

    def release_late_grant(self, task):
        """Release a grant that arrived after its caller was cancelled."""
        if task.cancelled() or task.exception() is not None or task.result() is None:
            return
        LOGGER.info("image_gpu_exclusive_late_grant_released")
        late = asyncio.ensure_future(self.release_grant(task.result()))
        self.late_releases.add(late)
        late.add_done_callback(self.late_releases.discard)

    async def plan_flux(self, pixels, kind="image", references=0):
        """Choose a GPU mode, holding the voice lease and, if needed, an exclusive grant.

        ``references`` is the reference count of an edit (0 for text to image); see choose_mode.

        Returns (plan, lease, grant). Raises image_busy (voice holds the GPU),
        image_exclusive_required (only an exclusive mode fits and no grant is available) or
        image_vram_insufficient (no GPU or too little free VRAM). Anything held is returned
        before a refusal leaves this method.
        """
        lease = grant = None
        if self.gpu_coordinator is not None:
            lease = self.gpu_coordinator.try_image_lease()
            if lease is None:
                LOGGER.info("image_gpu_lease_unavailable model=%s", self.model_id)
                raise GenerationError("image_busy")
        try:
            plan = choose_mode(
                await self.gpu_probe(),
                self.modes,
                pixels,
                False,
                self.devices,
                references,
            )
            if plan is not None:
                return plan, lease, None
            exclusive_fits = any(
                mode["residency"] == "exclusive" and pixels <= mode["max_pixels"]
                for mode in self.modes.values()
            )
            if not exclusive_fits:
                raise GenerationError("image_vram_insufficient")
            if self.exclusive_broker is None:
                raise GenerationError("image_exclusive_required")
            grant = await self.acquire_grant(kind)
            if grant is None:
                raise GenerationError("image_exclusive_required")
            LOGGER.info("image_gpu_exclusive_granted")
            plan = choose_mode(
                await self.gpu_probe(),
                self.modes,
                pixels,
                True,
                self.devices,
                references,
            )
            if plan is None:
                raise GenerationError("image_vram_insufficient")
            return plan, lease, grant
        except BaseException:
            # Shielded release so a cancellation here cannot leave the GPU held.
            await self.join_release(grant)
            self.release_lease(lease)
            raise

    async def join_release(self, grant):
        """Release a grant even while the caller is being cancelled."""
        if grant is not None:
            await join_task(asyncio.ensure_future(self.release_grant(grant)))

    def edit_inputs(self, request, inputs):
        """Return (reference bytes, mask bytes or None) of an edit; text to image takes none.

        The inputs must be the host-resolved ones of the request, in its order. More references
        than this model takes are refused with edit_reference_limit.
        """
        inputs = tuple(inputs or ())
        if request.kind != "image_edit":
            if inputs:
                raise GenerationError("image_request_invalid")
            return (), None
        if len(inputs) != len(request.inputs) or any(
            type(item) is not ResolvedInput or item.role != wanted.role
            for item, wanted in zip(inputs, request.inputs)
        ):
            raise GenerationError("image_request_invalid")
        references = tuple(item.content for item in inputs if item.role == "reference")
        masks = [item.content for item in inputs if item.role == "mask"]
        if not 1 <= len(references) <= self.max_references or len(masks) > 1:
            raise GenerationError("edit_reference_limit")
        return references, (masks[0] if masks else None)

    async def finish_output(self, content, request, references, mask):
        """Composite a masked edit on the host; the AI label is left to the media review (O5)."""
        from src.infrastructure import image_edit_compose

        if mask is not None:
            content = await asyncio.to_thread(
                image_edit_compose.compose_masked,
                content,
                references[0],
                mask,
                request.width,
                request.height,
            )
        return content

    async def generate(
        self, request: GenerationRequest, *, inputs=(), progress=None
    ) -> GeneratedMedia:
        """Generate one verified PNG or raise a finite GenerationError; cancellation kills the worker.

        ``inputs`` are the resolved references (and mask) of an ``image_edit`` request;
        ``progress`` is accepted for the v2 port and not used (one opaque worker step).
        """
        if (
            not isinstance(request, GenerationRequest)
            or request.kind not in self.kinds
            or request.width * request.height > MAX_PIXELS
        ):
            raise GenerationError("image_request_invalid")
        references, mask = self.edit_inputs(request, inputs)
        if self.admission.locked():
            raise GenerationError("image_busy")
        async with self.admission:
            readiness = self.readiness()
            if not readiness.ready:
                LOGGER.warning("image_generation_refused reason=%s", readiness.reason)
                raise GenerationError("image_unavailable")
            pixels = request.width * request.height
            if pixels > self.max_pixels(exclusive=True):
                # Larger than any measured size: refused before any probe or launch.
                raise GenerationError("image_request_invalid")
            if mask is not None:
                from src.infrastructure.image_edit_compose import check_mask

                await asyncio.to_thread(
                    check_mask, references[0], mask, request.width, request.height
                )
            # Every reference is conditioned on at most a 1 MP canvas, the size EDIT-001
            # measures; larger uploads are downscaled here, before any GPU is planned.
            written = references
            if references:
                from src.infrastructure.image_edit_compose import bound_references

                written = await asyncio.to_thread(bound_references, references)
            command = self.uv()
            plan, lease, grant = await self.plan_flux(
                pixels, request.kind, len(references)
            )
            try:
                content, body, seed, receipt = await self.run_job(
                    command, request, plan, False, written
                )
            finally:
                # After run_job returns or raises the worker group is already killed and reaped.
                await self.join_release(grant)
                self.release_lease(lease)
        content = await self.finish_output(content, request, references, mask)
        details = dict(
            width=request.width,
            height=request.height,
            steps=body["steps"],
            guidance=self.guidance,
            seed=seed,
            device=plan.device,
            seconds=round(float(receipt["seconds"]), 3),
        )
        if request.kind == "image_edit":
            details.update(references=len(references), masked=mask is not None)
        return GeneratedMedia(
            content,
            "image/png",
            self.model_id,
            self.model_revision,
            details=details,
        )
