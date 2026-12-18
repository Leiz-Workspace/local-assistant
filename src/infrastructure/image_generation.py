"""Run local Stable Diffusion 1.5 image jobs in a separate locked uv environment, one process per job.

The app never imports torch or diffusers. Each job launches ``scripts/image_generation_worker.py``
offline with a minimal environment in its own process group, writes one JSON request to its stdin
and accepts only a small JSON receipt plus a PNG that matches the request. A timeout or a
cancellation kills the whole process group and waits for it to be reaped; the private temporary
directory is always removed. The model directory is fixed by the host and never comes from a
request. Logs carry codes, devices, sizes and durations only, never prompts.

When voice is composed, an optional GPU coordinator (the voice residency admission) lends the job
a short non-blocking GPU lease before the device is chosen: while it is held voice cannot reserve
the GPU, and while voice holds the GPU the job runs on the CPU (or is refused as busy when RAM is
short). The lease is returned on every exit path, after the worker has been reaped.
"""

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import secrets
import shutil
import signal
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from src.application.ports.media_generation import (
    GeneratedMedia,
    GenerationError,
    GenerationRequest,
)

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "scripts/image_generation_worker.py"
WORKER_LOCK = ROOT / "scripts/image_generation_worker.py.lock"
MODEL_DIR = ROOT / "models/image/stable-diffusion-v1-5"
MODEL_ID = "stable-diffusion-v1-5"
MODEL_REVISION = "451f4fe16113bff5a5d2269ed5ad43b0592e9a14"
FLAG = "ASSISTANT_IMAGE_GENERATION_ENABLED"
# Which local image model serves jobs (ADR-226): unset or empty means "sd15", the ADR-204
# backend, built exactly as before. Any other value leaves image generation unavailable.
MODEL_KEY = "ASSISTANT_IMAGE_MODEL"
DEFAULT_MODEL = "sd15"
IMAGE_MODELS = ("sd15", "flux2-klein-4b", "flux3-klein")
MIB = 1024 * 1024
MANIFEST = ROOT / "configs/image-model-selected.json"
MANIFEST_BYTES = 64 * 1024
# Every file the fp16 pipeline loads; the pinned manifest must list each one.
REQUIRED_FILES = (
    "model_index.json",
    "scheduler/scheduler_config.json",
    "feature_extractor/preprocessor_config.json",
    "tokenizer/tokenizer_config.json",
    "tokenizer/special_tokens_map.json",
    "tokenizer/vocab.json",
    "tokenizer/merges.txt",
    "text_encoder/config.json",
    "text_encoder/model.fp16.safetensors",
    "unet/config.json",
    "unet/diffusion_pytorch_model.fp16.safetensors",
    "vae/config.json",
    "vae/diffusion_pytorch_model.fp16.safetensors",
    "safety_checker/config.json",
    "safety_checker/model.fp16.safetensors",
)
# Large weight files are checked by exact size only; every other pinned file (a few MiB in
# total: configs, tokenizer, model_index.json) is also hashed against the manifest.
SIZE_ONLY_SUFFIX = ".safetensors"
HASH_MAX_BYTES = 8 * MIB
# Free VRAM (MiB, from nvidia-smi) needed for full-GPU and model-offload inference.
# Measured 2026-12-03 at 512x512: full GPU peaks +4.1 GB, offload +2.8 GB; plus margin.
CUDA_MIN_FREE_MIB = 4608
OFFLOAD_MIN_FREE_MIB = 3072
# MemAvailable (MiB) needed before launching: CPU inference measured 7.3 GB RSS, GPU
# modes 2.6-4.5 GB. Refusing early beats an out-of-memory kill of the host.
MIN_AVAILABLE_MIB = {"cuda": 5120, "cuda-offload": 5120, "cpu": 9216}
DEVICE_TIMEOUTS = {"cuda": 180, "cuda-offload": 300, "cpu": 900}
DEVICE_STEPS = {"cuda": 25, "cuda-offload": 25, "cpu": 15}
GUIDANCE = 7.5
PROBE_SECONDS = 10
# Slack over the worker bound for the GPU probe (two waits of PROBE_SECONDS) and the
# readiness, PNG read and verify steps; TOTAL_SECONDS bounds one whole job.
VERIFY_SECONDS = 10
TOTAL_SECONDS = max(DEVICE_TIMEOUTS.values()) + 2 * PROBE_SECONDS + VERIFY_SECONDS
# Only sizes up to 512x512 pixels are measured (time, VRAM, RAM); larger ones are refused.
MAX_PIXELS = 512 * 512
PROBE_BYTES = 4096
RECEIPT_BYTES = 4096
MAX_PNG_BYTES = 8 * MIB
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
RECEIPT_KEYS = frozenset({"ok", "width", "height", "seconds", "device"})
# Finite codes the worker may print; anything else from it is image_worker_failed.
WORKER_CODES = frozenset(
    {
        "image_request_invalid",
        "image_worker_paths_invalid",
        "image_safety_refused",
        "image_safety_unavailable",
        "image_vram_insufficient",
        "image_worker_failed",
    }
)
# Every code the image adapters raise (image_exclusive_required only from FLUX, ADR-226).
CODES = WORKER_CODES | {
    "image_timeout",
    "image_output_invalid",
    "image_unavailable",
    "image_busy",
    "image_memory_insufficient",
    "image_exclusive_required",
}
# Codes only the FLUX edit path (image_edit generation jobs, never /image) adds (ADR-227 WP14).
EDIT_CODES = frozenset({"edit_reference_limit", "edit_mask_invalid"})
READINESS_REASONS = (
    "image_generation_disabled",
    "image_model_invalid",
    "image_envelope_invalid",
    "image_envelope_unmeasured",
    "image_weights_missing",
    "image_safety_weights_missing",
    "image_worker_missing",
    "uv_missing",
)


@dataclass(frozen=True)
class ImageReadiness:
    """Report whether the backend may run, with one finite reason ("configured" when it may)."""

    ready: bool
    reason: str


@dataclass(frozen=True)
class DevicePlan:
    """Hold the device chosen for one job and the GPU it is pinned to, if any."""

    device: str
    gpu_index: int | None = None
    free_mib: int | None = None


def flag_enabled(environ=None):
    """Read the opt-in flag; only exactly "1" turns image generation on."""
    source = os.environ if environ is None else environ
    return source.get(FLAG, "0") == "1"


def selected_model(environ=None):
    """Return the configured image model key, "sd15" when unset or empty, None when unknown."""
    source = os.environ if environ is None else environ
    value = source.get(MODEL_KEY, "")
    if value == "":
        return DEFAULT_MODEL
    return value if value in IMAGE_MODELS else None


def regular_file(path, low, high):
    """Report whether path is a regular non-symlink file whose size lies in [low, high]."""
    info = os.lstat(path)
    return stat.S_ISREG(info.st_mode) and low <= info.st_size <= high


def load_manifest(
    path,
    model_id=MODEL_ID,
    revision=MODEL_REVISION,
    required=REQUIRED_FILES,
    suffixes=None,
):
    """Read the pinned snapshot manifest; None when it is absent, oversized or malformed.

    ``suffixes``, when given, is the only file endings the manifest may list (for example
    safetensors and JSON, so no pickle checkpoint can ever be pinned).
    """
    try:
        if not regular_file(path, 2, MANIFEST_BYTES):
            return None
        with open(path, "rb") as stream:
            value = json.loads(stream.read(MANIFEST_BYTES + 1))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("model_id") != model_id
        or value.get("revision") != revision
        or not isinstance(value.get("files"), dict)
        or not set(required) <= set(value["files"])
    ):
        return None
    files = {}
    for relative, entry in value["files"].items():
        parts = relative.split("/") if isinstance(relative, str) else []
        if (
            not parts
            or relative.startswith("/")
            or any(part in ("", ".", "..") for part in parts)
            or (suffixes is not None and not relative.endswith(tuple(suffixes)))
            or not isinstance(entry, dict)
            or type(entry.get("bytes")) is not int
            or entry["bytes"] <= 0
            or not isinstance(entry.get("sha256"), str)
            or len(entry["sha256"]) != 64
            or any(character not in "0123456789abcdef" for character in entry["sha256"])
        ):
            return None
        files[relative] = (entry["bytes"], entry["sha256"])
    return files


def file_matches(path, size, digest):
    """Check one pinned file: exact size, and the SHA-256 unless it is a large weight file."""
    if not regular_file(path, size, size):
        return False
    if path.name.endswith(SIZE_ONLY_SUFFIX) or size > HASH_MAX_BYTES:
        return True
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(HASH_MAX_BYTES + 1)
    return len(data) == size and hashlib.sha256(data).hexdigest() == digest


def weights_present(model_dir, manifest=MANIFEST, **pins):
    """Check the snapshot against the pinned manifest (configs/image-model-selected.json).

    Every listed file must be a regular file reached without symlinks with exactly the pinned
    size; model_index.json, configs and tokenizer files must also match their pinned SHA-256.
    The large safetensors are size-checked only, so this stays cheap enough to run per job.
    ``pins`` (model_id, revision, required, suffixes) select another model's manifest rules.
    """
    files = load_manifest(manifest, **pins)
    if files is None:
        return False
    model_dir = Path(model_dir)
    try:
        if not stat.S_ISDIR(os.lstat(model_dir).st_mode):
            return False
        for relative, (size, digest) in files.items():
            path = model_dir
            for part in relative.split("/")[:-1]:
                path = path / part
                if not stat.S_ISDIR(os.lstat(path).st_mode):
                    return False
            if not file_matches(model_dir / relative, size, digest):
                return False
    except OSError:
        return False
    return True


def worker_present(worker, lock):
    """Check the worker script and its uv lock are regular non-symlink files."""
    try:
        return regular_file(worker, 1, MIB) and regular_file(lock, 1, 16 * MIB)
    except OSError:
        return False


def parse_gpus(text):
    """Parse ``index, memory.free`` lines into (index, free MiB) pairs; malformed lines are skipped."""
    gpus = []
    for line in text.splitlines()[:16]:
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 2 or not all(part.isdigit() for part in parts):
            continue
        gpus.append((int(parts[0]), int(parts[1])))
    return gpus


def available_memory_mib():
    """Read MemAvailable in MiB from /proc/meminfo; None when it cannot be read."""
    try:
        with open("/proc/meminfo", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def choose_device(gpus):
    """Pick the GPU with the most free memory and the device its free memory allows."""
    if not gpus:
        return DevicePlan("cpu")
    index, free = max(gpus, key=lambda item: (item[1], -item[0]))
    if free >= CUDA_MIN_FREE_MIB:
        return DevicePlan("cuda", index, free)
    if free >= OFFLOAD_MIN_FREE_MIB:
        return DevicePlan("cuda-offload", index, free)
    return DevicePlan("cpu", None, free)


async def join_task(task):
    """Join owned subprocess work despite repeated cancellation, so nothing is left unreaped."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                return task.result()


def kill_group(child):
    """Kill the child's whole process group; a group that already exited is fine."""
    if child is not None and child.returncode is None:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


GROUP_EXIT_SECONDS = 5


async def wait_group_gone(child, seconds=GROUP_EXIT_SECONDS):
    """After a kill, wait (bounded) until no process of the worker's group is left.

    uv runs the Python worker as its own child, and that grandchild holds the CUDA context;
    reaping uv alone does not prove the GPU memory is free before the lease is returned.
    """
    if child is None:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while loop.time() < deadline:
        try:
            os.killpg(child.pid, 0)
        except (ProcessLookupError, PermissionError):
            return
        await asyncio.sleep(0.05)
    LOGGER.warning("image_worker_group_still_alive")


async def reap(child, work):
    """Wait for pipe work and the child itself after a kill, swallowing their own errors."""
    if work is not None:
        try:
            await join_task(work)
        except Exception:
            pass
    if child is not None:
        try:
            await join_task(asyncio.ensure_future(child.wait()))
        except Exception:
            LOGGER.warning("image_worker_reap_failed")


async def read_bounded(stream, limit):
    """Read a pipe to EOF, keeping at most limit + 1 bytes so an overflow is detectable."""
    data = b""
    while len(data) <= limit:
        chunk = await stream.read(limit + 1 - len(data))
        if not chunk:
            break
        data += chunk
    return data


async def exchange(child, body):
    """Send the request, close stdin, read the bounded receipt and wait for the worker to exit."""
    try:
        child.stdin.write(body)
        await child.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            child.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass
    stdout = await read_bounded(child.stdout, RECEIPT_BYTES)
    if len(stdout) > RECEIPT_BYTES:
        raise GenerationError("image_output_invalid")
    await child.wait()
    return stdout


def parse_receipt(stdout, returncode, request, device):
    """Accept one exact success receipt, map finite worker failures, refuse everything else."""
    text = stdout.decode("utf-8", "replace").strip()
    if not text:
        raise GenerationError("image_worker_failed")
    try:
        if "\n" in text:
            raise ValueError("receipt_lines")
        value = json.loads(text)
    except ValueError:
        raise GenerationError(
            "image_worker_failed" if returncode else "image_output_invalid"
        ) from None
    if not isinstance(value, dict):
        raise GenerationError("image_output_invalid")
    if value.get("ok") is False:
        code = value.get("code")
        if set(value) == {"ok", "code"} and code in WORKER_CODES:
            raise GenerationError(code)
        raise GenerationError("image_worker_failed")
    seconds = value.get("seconds")
    if (
        value.get("ok") is not True
        or set(value) != RECEIPT_KEYS
        or returncode != 0
        or type(value["width"]) is not int
        or type(value["height"]) is not int
        or (value["width"], value["height"]) != (request.width, request.height)
        or value["device"] != device
        or isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or seconds < 0
    ):
        raise GenerationError("image_output_invalid")
    return value


def read_output(path):
    """Read the worker's PNG without following a symlink, refusing anything over the size bound."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        raise GenerationError("image_output_invalid") from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_PNG_BYTES:
            raise GenerationError("image_output_invalid")
        data = stream.read(MAX_PNG_BYTES + 1)
    if not data or len(data) > MAX_PNG_BYTES:
        raise GenerationError("image_output_invalid")
    return data


def verify_png(data, width, height):
    """Check the PNG signature, Pillow's structural verify and the exact requested dimensions."""
    from PIL import Image

    if not data.startswith(PNG_SIGNATURE) or len(data) > MAX_PNG_BYTES:
        raise GenerationError("image_output_invalid")
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            if image.format != "PNG" or image.size != (width, height):
                raise ValueError("png_dimensions")
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise GenerationError("image_output_invalid") from None


def write_references(directory, references):
    """Write each reference's bytes as ref0, ref1, ... into a new private directory."""
    os.mkdir(directory, 0o700)
    for index, content in enumerate(references):
        descriptor = os.open(
            Path(directory) / f"ref{index}",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)


def load_output(path, width, height):
    """Read and verify the output file in one worker thread call."""
    data = read_output(path)
    verify_png(data, width, height)
    return data


class LocalImageBackend:
    """Generate one PNG per job with the pinned local SD 1.5 snapshot in an isolated uv worker."""

    # The whole-job bound (longest worker bound plus probe and verify slack); the job manager
    # and the /image chat tool use it as their outer bound.
    timeout_seconds = TOTAL_SECONDS
    model_id = MODEL_ID
    model_revision = MODEL_REVISION
    # Shown in the /image evidence. "english": SD 1.5's CLIP needs the English rewrite.
    model_label = "Stable Diffusion 1.5"
    prompt_language = "english"

    def __init__(
        self,
        *,
        model_dir=MODEL_DIR,
        manifest=MANIFEST,
        worker=WORKER,
        lock=WORKER_LOCK,
        root=ROOT,
        environ=None,
        which=shutil.which,
        gpu_probe=None,
        spawn=None,
        temp_root=None,
        randbelow=secrets.randbelow,
        memory_probe=None,
        gpu_coordinator=None,
    ):
        """Bind host-fixed paths and injectable process seams; nothing is started or loaded here."""
        self.model_dir, self.worker, self.lock_file = (
            Path(model_dir),
            Path(worker),
            Path(lock),
        )
        self.manifest = Path(manifest)
        self.root = Path(root)
        self.environ = os.environ if environ is None else environ
        self.which = which
        self.gpu_probe = gpu_probe if gpu_probe is not None else self.probe_gpus
        self.spawn = spawn if spawn is not None else asyncio.create_subprocess_exec
        self.temp_root = temp_root
        self.randbelow = randbelow
        self.memory_probe = (
            memory_probe if memory_probe is not None else available_memory_mib
        )
        # Optional GPU admission shared with voice: the ADR-204 try_image_lease() and
        # release_image_lease(lease) pair, or the generic short lease try_lease("short") and
        # release_lease(lease) (ADR-228); None (voice disabled) keeps the probe-only device choice.
        self.gpu_coordinator = gpu_coordinator
        self.admission = asyncio.Lock()

    def path(self):
        """Return the PATH the worker and probes receive."""
        return self.environ.get("PATH", "/usr/bin:/bin")

    def uv(self):
        """Resolve uv on the app's PATH, or None."""
        return self.which("uv", path=self.path())

    def readiness(self):
        """Report the first unmet prerequisite as a finite reason, or "configured"."""
        if not flag_enabled(self.environ):
            reason = "image_generation_disabled"
        elif not weights_present(self.model_dir, self.manifest):
            reason = "image_weights_missing"
        elif not worker_present(self.worker, self.lock_file):
            reason = "image_worker_missing"
        elif not self.uv():
            reason = "uv_missing"
        else:
            return ImageReadiness(True, "configured")
        return ImageReadiness(False, reason)

    async def probe_gpus(self):
        """Read per-GPU free memory from nvidia-smi; any failure means no usable GPU (CPU)."""
        command = self.which("nvidia-smi", path=self.path())
        if not command:
            return []
        child = work = None
        try:
            child = await self.spawn(
                command,
                "--query-gpu=index,memory.free",
                "--format=csv,noheader,nounits",
                env=dict(PATH=self.path(), LANG="C.UTF-8"),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            work = asyncio.ensure_future(read_bounded(child.stdout, PROBE_BYTES))
            stdout = await asyncio.wait_for(asyncio.shield(work), PROBE_SECONDS)
            await asyncio.wait_for(child.wait(), PROBE_SECONDS)
            if child.returncode != 0 or len(stdout) > PROBE_BYTES:
                return []
            return parse_gpus(stdout.decode("ascii", "replace"))
        except (OSError, TimeoutError, asyncio.TimeoutError, ValueError):
            LOGGER.warning("image_gpu_probe_failed")
            return []
        finally:
            kill_group(child)
            await reap(child, work)

    async def plan_device(self):
        """Choose the device; with a coordinator, hold its GPU lease before probing for a GPU job.

        Returns (plan, lease, gpu_denied). The lease is None when there is no coordinator, when
        it refused (voice holds the GPU: CPU only, gpu_denied is True) or when the probe chose the
        CPU anyway, in which case the lease is returned at once so voice is not blocked.
        """
        if self.gpu_coordinator is None:
            return choose_device(await self.gpu_probe()), None, False
        lease = self.take_lease()
        if lease is None:
            LOGGER.info("image_gpu_lease_unavailable device=cpu")
            return DevicePlan("cpu"), None, True
        try:
            plan = choose_device(await self.gpu_probe())
        except BaseException:
            self.release_lease(lease)
            raise
        if plan.device == "cpu":
            self.release_lease(lease)
            return plan, None, False
        LOGGER.info("image_gpu_lease_acquired")
        return plan, lease, False

    def take_lease(self):
        """Ask the coordinator for a short lease without waiting; None means CPU only.

        A short lease is refused while voice is resident, guarded inference runs, another job
        holds the GPU, or CORE is paused for an exclusive job (ADR-228).
        """
        take = getattr(self.gpu_coordinator, "try_image_lease", None)
        if take is not None:
            # The ADR-204 name, kept by HarnessGPUAdmission over the same short lease, so the
            # audit lines stay those of ADR-204.
            return take()
        return self.gpu_coordinator.try_lease("short")

    def release_lease(self, lease):
        """Return a held GPU lease to the coordinator; a coordinator failure is logged, not raised."""
        if lease is None:
            return
        try:
            give = getattr(self.gpu_coordinator, "release_image_lease", None)
            if give is not None:
                give(lease)
            else:
                self.gpu_coordinator.release_lease(lease)
            LOGGER.info("image_gpu_lease_released")
        except Exception:
            LOGGER.error("image_gpu_lease_release_failed")

    def child_env(self, plan, workdir):
        """Build the worker's minimal environment: offline, frozen, no proxies or credentials."""
        home = self.environ.get("HOME") or str(Path.home())
        return dict(
            PATH=self.path(),
            HOME=home,
            LANG="C.UTF-8",
            TMPDIR=str(workdir),
            UV_CACHE_DIR=str(Path(home) / ".cache/uv"),
            UV_PYTHON_DOWNLOADS="never",
            UV_OFFLINE="1",
            UV_FROZEN="1",
            UV_NO_PROGRESS="1",
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            HF_HUB_DISABLE_TELEMETRY="1",
            HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
            HF_HOME=str(Path(workdir) / "hf"),
            PYTHONDONTWRITEBYTECODE="1",
            CUDA_DEVICE_ORDER="PCI_BUS_ID",
            CUDA_VISIBLE_DEVICES="" if plan.gpu_index is None else str(plan.gpu_index),
        )

    def argv(self, command, plan, output, input_dir=None):
        """Return the fixed worker command line; only host-chosen values appear in it."""
        return (
            command,
            "run",
            "--offline",
            "--frozen",
            "--script",
            str(self.worker),
            "--model-dir",
            str(self.model_dir),
            "--output",
            str(output),
            "--device",
            plan.device,
        )

    def request_body(self, request, plan, seed):
        """Build the exact worker request with host defaults for every option the user cannot set."""
        return dict(
            prompt=request.prompt,
            negative_prompt="",
            width=request.width,
            height=request.height,
            steps=DEVICE_STEPS[plan.device],
            guidance=GUIDANCE,
            seed=seed,
        )

    def worker_seconds(self, plan):
        """Return the worker bound of the chosen device."""
        return DEVICE_TIMEOUTS[plan.device]

    def memory_floor_mib(self, plan):
        """Return the MemAvailable floor of the chosen device."""
        return MIN_AVAILABLE_MIB[plan.device]

    async def run_worker(self, command, plan, output, body, workdir, input_dir=None):
        """Run one worker under its device bound; kill and reap its process group on any exit."""
        child = work = None
        argv = (
            self.argv(command, plan, output)
            if input_dir is None
            else self.argv(command, plan, output, input_dir=input_dir)
        )
        launch = asyncio.ensure_future(
            self.spawn(
                *argv,
                cwd=str(self.root),
                env=self.child_env(plan, workdir),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        )
        try:
            try:
                child = await asyncio.shield(launch)
            except asyncio.CancelledError:
                child = await join_task(launch)
                raise
            work = asyncio.ensure_future(exchange(child, body))
            try:
                stdout = await asyncio.wait_for(
                    asyncio.shield(work), self.worker_seconds(plan)
                )
            except (TimeoutError, asyncio.TimeoutError):
                raise GenerationError("image_timeout") from None
            return stdout, child.returncode
        except OSError:
            raise GenerationError("image_worker_failed") from None
        finally:
            kill_group(child)
            await reap(child, work)
            # Shielded like the other joins so repeated cancellation cannot skip it.
            await join_task(asyncio.ensure_future(wait_group_gone(child)))

    async def run_job(self, command, request, plan, gpu_denied, references=()):
        """Check RAM for the chosen device, run the worker and verify its PNG; return its parts.

        ``references`` (FLUX edits only) are the reference images' bytes, written as
        ``inputs/ref0``.. into the private job directory; the worker gets that directory only.
        """
        available = self.memory_probe()
        if available is None or available < self.memory_floor_mib(plan):
            LOGGER.warning(
                "image_generation_refused reason=%s device=%s available_mib=%s",
                "gpu_busy" if gpu_denied else "memory",
                plan.device,
                available,
            )
            raise GenerationError(
                "image_busy" if gpu_denied else "image_memory_insufficient"
            )
        seed = request.seed if request.seed is not None else self.randbelow(2**32)
        if references:
            body = self.request_body(request, plan, seed, references=len(references))
        else:
            body = self.request_body(request, plan, seed)
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        loop = asyncio.get_running_loop()
        started = loop.time()
        code = "image_worker_failed"
        LOGGER.info(
            "image_generation_started device=%s gpu=%s free_mib=%s width=%d height=%d steps=%d",
            plan.device,
            plan.gpu_index,
            plan.free_mib,
            request.width,
            request.height,
            body["steps"],
        )
        workdir = tempfile.mkdtemp(prefix="aevra-image-", dir=self.temp_root)
        try:
            os.chmod(workdir, 0o700)
            output = Path(workdir) / "image.png"
            input_dir = None
            if references:
                input_dir = Path(workdir) / "inputs"
                try:
                    await asyncio.to_thread(write_references, input_dir, references)
                except OSError:
                    raise GenerationError("image_worker_failed") from None
            stdout, returncode = await self.run_worker(
                command, plan, output, encoded, workdir, input_dir
            )
            receipt = parse_receipt(stdout, returncode, request, plan.device)
            content = await asyncio.to_thread(
                load_output, output, request.width, request.height
            )
            code = "ok"
        except GenerationError as error:
            code = error.code
            raise
        except asyncio.CancelledError:
            code = "cancelled"
            raise
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
            LOGGER.info(
                "image_generation_finished code=%s device=%s ms=%d",
                code,
                plan.device,
                int((loop.time() - started) * 1000),
            )
        return content, body, seed, receipt

    async def generate(self, request: GenerationRequest) -> GeneratedMedia:
        """Generate one verified PNG or raise a finite GenerationError; cancellation kills the worker."""
        if (
            not isinstance(request, GenerationRequest)
            or request.kind != "image"
            or request.width * request.height > MAX_PIXELS
        ):
            raise GenerationError("image_request_invalid")
        if self.admission.locked():
            raise GenerationError("image_busy")
        async with self.admission:
            readiness = self.readiness()
            if not readiness.ready:
                LOGGER.warning("image_generation_refused reason=%s", readiness.reason)
                raise GenerationError("image_unavailable")
            command = self.uv()
            plan, lease, gpu_denied = await self.plan_device()
            try:
                content, body, seed, receipt = await self.run_job(
                    command, request, plan, gpu_denied
                )
            finally:
                # After run_job returns or raises the worker group is already killed and reaped.
                self.release_lease(lease)
        return GeneratedMedia(
            content,
            "image/png",
            MODEL_ID,
            MODEL_REVISION,
            details=dict(
                width=request.width,
                height=request.height,
                steps=body["steps"],
                guidance=GUIDANCE,
                seed=seed,
                device=plan.device,
                seconds=round(float(receipt["seconds"]), 3),
            ),
        )


def create_image_backend(environ=None, **options):
    """Build the backend only when its readiness passes; otherwise return None and the reason.

    ASSISTANT_IMAGE_MODEL picks the backend (ADR-226). Unset, empty or "sd15" builds the
    ADR-204 SD 1.5 backend exactly as before; "flux2-klein-4b" builds the FLUX.2 backend,
    "flux3-klein" the FLUX 3 Image Klein backend; any other value, with the generation flag on,
    leaves image generation unavailable.
    """
    source = os.environ if environ is None else environ
    model = selected_model(source)
    if model is None and flag_enabled(source):
        readiness = ImageReadiness(False, "image_model_invalid")
        LOGGER.info(
            "image_generation_readiness ready=%s reason=%s",
            readiness.ready,
            readiness.reason,
        )
        return None, readiness
    if model == "flux2-klein-4b":
        from src.infrastructure.image_generation_flux import FluxImageBackend

        backend = FluxImageBackend(environ=environ, **options)
    elif model == "flux3-klein":
        from src.infrastructure.image_generation_flux3 import Flux3ImageBackend

        backend = Flux3ImageBackend(environ=environ, **options)
    else:
        backend = LocalImageBackend(environ=environ, **options)
    readiness = backend.readiness()
    LOGGER.info(
        "image_generation_readiness ready=%s reason=%s",
        readiness.ready,
        readiness.reason,
    )
    return (backend if readiness.ready else None), readiness
