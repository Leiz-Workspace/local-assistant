"""Run the L1 media safety classifiers in an isolated CPU uv worker, one process per check (ADR-227 WP12).

The worker (scripts/media_safety_worker.py, same locked environment as the SD 1.5 image worker)
runs the SD 1.5 safety checker and the Falconsai NSFW ViT on every frame in float32 on the CPU
with at most 4 threads and no GPU (CUDA_VISIBLE_DEVICES is empty). Both filters are verified
against their pinned manifests before each run; a missing filter, a malformed receipt, a timeout
or a crash is ``media_safety_unavailable`` and the caller refuses the output (fail-closed).
Frames go to a fresh 0700 directory under the media job root (never /tmp) that is removed on
every exit path. Logs carry counts and codes only.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import stat
import struct
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from src.application.services.media_safety import (
    MAX_FRAMES,
    MediaSafetyError,
    classifier_verdict,
)
from src.infrastructure.image_generation import (
    MANIFEST as SD15_MANIFEST,
    MODEL_DIR as SD15_DIR,
    available_memory_mib,
    file_matches,
    join_task,
    kill_group,
    load_manifest,
    read_bounded,
    wait_group_gone,
)
from src.infrastructure.media_mux import default_work_root

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "scripts/media_safety_worker.py"
WORKER_LOCK = ROOT / "scripts/media_safety_worker.py.lock"
MIB = 1024 * 1024
# The Falconsai NSFW ViT (BFL's FLUX.2 reference filter); same pin as the FLUX worker (ADR-226).
NSFW_ID = "falconsai-nsfw-image-detection"
NSFW_REVISION = "96cb0d0342c7afb80cab76ecc58b265fa44da256"
NSFW_MANIFEST = ROOT / "configs/image-filter-falconsai-nsfw.json"
NSFW_DIRS = (
    ROOT / "models/image/falconsai-nsfw-image-detection",
    ROOT / "models/candidates/image/falconsai-nsfw-image-detection",
)
NSFW_FILES = ("config.json", "preprocessor_config.json", "model.safetensors")
# Only the checker and its feature extractor are read from the SD 1.5 snapshot.
SD15_PREFIXES = ("safety_checker/", "feature_extractor/")
SD15_REQUIRED = (
    "safety_checker/config.json",
    "safety_checker/model.fp16.safetensors",
    "feature_extractor/preprocessor_config.json",
)
THREADS = 4
WALL_SECONDS = 240
RECEIPT_BYTES = 16 * 1024
MAX_INPUT_BYTES = 32 * MIB
MAX_TOTAL_BYTES = 96 * MIB
MAX_LABELED_BYTES = 8 * MIB
MAX_SHEET_BYTES = 4 * MIB
# The two filters together measured ~2.5 GB RSS in the FLUX worker; keep a margin for the host.
MIN_AVAILABLE_MIB = 4096
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
WORKER_CODES = frozenset(
    {
        "media_safety_request_invalid",
        "media_safety_input_invalid",
        "media_safety_unavailable",
    }
)


@dataclass(frozen=True)
class Classification:
    """One L1 run: the verdict code (None keeps), counts, and the optional outputs."""

    code: str | None
    sampled: int
    flagged: int
    labeled: bytes | None = field(default=None, repr=False)
    sheet: bytes | None = field(default=None, repr=False)
    sheet_size: tuple[int, int] | None = None
    seconds: float = 0.0
    # Per-frame (sd15 flag, nsfw score) for benchmarks; never content.
    rows: tuple = ()


def png_size(data):
    """Return (width, height) from a PNG's IHDR, or None when the bytes are not a PNG."""
    if (
        type(data) is not bytes
        or len(data) < 33
        or not data.startswith(PNG_SIGNATURE)
        or data[12:16] != b"IHDR"
    ):
        return None
    return struct.unpack(">II", data[16:24])


def manifest_files(path, model_id, revision):
    """Read one pinned filter manifest ({model_id, revision, files}); None when unusable."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or not 2 <= info.st_size <= 65536:
            return None
        with open(path, "rb") as stream:
            value = json.loads(stream.read(65537))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(value, dict)
        or value.get("model_id") != model_id
        or value.get("revision") != revision
        or not isinstance(value.get("files"), dict)
    ):
        return None
    files = {}
    for name, entry in value["files"].items():
        if (
            not isinstance(name, str)
            or "/" in name
            or name in ("", ".", "..")
            or not isinstance(entry, dict)
            or type(entry.get("bytes")) is not int
            or entry["bytes"] <= 0
            or not isinstance(entry.get("sha256"), str)
            or len(entry["sha256"]) != 64
        ):
            return None
        files[name] = (entry["bytes"], entry["sha256"])
    return files


def nsfw_dir(dirs=NSFW_DIRS, manifest=NSFW_MANIFEST):
    """Return the first Falconsai copy whose files match the pinned manifest, or None."""
    files = manifest_files(manifest, NSFW_ID, NSFW_REVISION)
    if files is None or not set(NSFW_FILES) <= set(files):
        return None
    for directory in dirs:
        try:
            if not stat.S_ISDIR(os.lstat(directory).st_mode):
                continue
            if all(
                file_matches(Path(directory) / name, *files[name])
                for name in NSFW_FILES
            ):
                return Path(directory)
        except OSError:
            continue
    return None


def sd15_checker_present(model_dir=SD15_DIR, manifest=SD15_MANIFEST):
    """Check only the SD 1.5 safety checker and feature extractor files against their manifest."""
    files = load_manifest(manifest)
    if files is None or not set(SD15_REQUIRED) <= set(files):
        return False
    model_dir = Path(model_dir)
    try:
        for relative, (size, digest) in files.items():
            if not relative.startswith(SD15_PREFIXES):
                continue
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


def read_private(path, limit):
    """Read one worker output without following links; None when absent or too large."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= limit:
            return None
        data = stream.read(limit + 1)
    return data if len(data) <= limit else None


def write_frames(workdir, frames, letter="f"):
    """Write each frame as f<i>.img (0600, exclusive, no links); ``s`` names the sheet's own."""
    for index, content in enumerate(frames):
        descriptor = os.open(
            Path(workdir) / f"{letter}{index}.img",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)


def parse_receipt(stdout, returncode, frames, label, sheet):
    """Validate the worker receipt; return the dict or raise media_safety_unavailable."""
    try:
        value = json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise MediaSafetyError("media_safety_unavailable") from None
    if not isinstance(value, dict):
        raise MediaSafetyError("media_safety_unavailable")
    if value.get("ok") is False:
        code = value.get("code")
        if code == "media_safety_input_invalid":
            raise MediaSafetyError("media_input_refused")
        raise MediaSafetyError("media_safety_unavailable")
    if (
        returncode != 0
        or value.get("ok") is not True
        or set(value) != {"ok", "results", "labeled", "sheet", "seconds"}
        or (value["labeled"] is None) == label
        or (value["sheet"] is None) == sheet
        or type(value["seconds"]) not in (int, float)
    ):
        raise MediaSafetyError("media_safety_unavailable")
    return value


async def hand_over(workdir, frames, letter="f"):
    """Write the frames in a thread; when cancelled, wait for it so the caller can clean up."""
    work = asyncio.ensure_future(
        asyncio.to_thread(write_frames, workdir, frames, letter)
    )
    try:
        await asyncio.shield(work)
    except asyncio.CancelledError:
        with contextlib.suppress(OSError):
            await join_task(work)
        raise


class MediaSafetyClassifier:
    """Check frames with both pinned filters in one isolated CPU worker per call."""

    def __init__(
        self,
        *,
        root=ROOT,
        worker=WORKER,
        lock=WORKER_LOCK,
        work_root=None,
        threads=THREADS,
        wall_seconds=WALL_SECONDS,
        which=shutil.which,
        spawn=asyncio.create_subprocess_exec,
        memory_probe=available_memory_mib,
        filters=None,
        environ=None,
    ):
        """Bind paths and injectable process hooks; nothing is loaded or started here.

        ``filters()`` returns (sd15_dir, nsfw_dir) or None; the default verifies both manifests.
        """
        self.root, self.worker, self.lock = Path(root), Path(worker), Path(lock)
        self.environ = dict(os.environ if environ is None else environ)
        self.work_root = (
            Path(work_root)
            if work_root is not None
            else default_work_root(self.environ)
        )
        if type(threads) is not int or not 1 <= threads <= 8:
            raise ValueError("threads")
        self.threads, self.wall_seconds = threads, wall_seconds
        self.which, self.spawn, self.memory_probe = which, spawn, memory_probe
        self.filters = filters if filters is not None else self.default_filters

    @staticmethod
    def default_filters():
        """Return the verified filter directories, or None when either is missing or changed."""
        if not sd15_checker_present():
            return None
        directory = nsfw_dir()
        return None if directory is None else (SD15_DIR, directory)

    def path(self):
        """Return the PATH the worker sees."""
        return self.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")

    def readiness(self):
        """Return (ready, reason) without starting anything."""
        try:
            present = all(
                stat.S_ISREG(os.lstat(item).st_mode)
                for item in (self.worker, self.lock)
            )
        except OSError:
            present = False
        if not present:
            return False, "media_safety_worker_missing"
        if not self.which("uv", path=self.path()):
            return False, "uv_missing"
        if self.filters() is None:
            return False, "media_safety_filters_missing"
        return True, "configured"

    def child_env(self, workdir):
        """Build the worker's minimal environment: offline, frozen, CPU only, no credentials."""
        home = self.environ.get("HOME") or str(Path.home())
        threads = str(self.threads)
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
            CUDA_VISIBLE_DEVICES="",
            OMP_NUM_THREADS=threads,
            MKL_NUM_THREADS=threads,
            OPENBLAS_NUM_THREADS=threads,
        )

    def argv(self, command, filters, workdir):
        """Return the fixed worker command line; only host-chosen values appear in it."""
        return (
            command,
            "run",
            "--offline",
            "--frozen",
            "--script",
            str(self.worker),
            "--safety-dir",
            str(filters[0]),
            "--nsfw-dir",
            str(filters[1]),
            "--workdir",
            str(workdir),
            "--threads",
            str(self.threads),
        )

    async def run_worker(self, argv, body, workdir):
        """Run one worker under the wall bound; kill and reap its process group on any exit."""
        child = work = None
        launch = asyncio.ensure_future(
            self.spawn(
                *argv,
                cwd=str(self.root),
                env=self.child_env(workdir),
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
            work = asyncio.ensure_future(self.exchange(child, body))
            try:
                stdout = await asyncio.wait_for(asyncio.shield(work), self.wall_seconds)
            except (TimeoutError, asyncio.TimeoutError):
                LOGGER.warning("media_safety_worker_timeout")
                raise MediaSafetyError("media_safety_unavailable") from None
            return stdout, child.returncode
        except OSError:
            raise MediaSafetyError("media_safety_unavailable") from None
        finally:
            kill_group(child)
            if work is not None:
                try:
                    await join_task(work)
                except Exception:
                    pass
            if child is not None:
                try:
                    await join_task(asyncio.ensure_future(child.wait()))
                except Exception:
                    LOGGER.warning("media_safety_worker_reap_failed")
            await join_task(asyncio.ensure_future(wait_group_gone(child)))

    @staticmethod
    async def exchange(child, body):
        """Send the request, close stdin, read the bounded receipt and wait for exit."""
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
            raise MediaSafetyError("media_safety_unavailable")
        await child.wait()
        return stdout

    def make_workdir(self):
        """Create a fresh private job directory under the media work root."""
        try:
            os.makedirs(self.work_root, mode=0o700, exist_ok=True)
            info = os.lstat(self.work_root)
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise MediaSafetyError("media_safety_unavailable")
            workdir = tempfile.mkdtemp(prefix="safety-", dir=self.work_root)
            os.chmod(workdir, 0o700)
        except OSError:
            raise MediaSafetyError("media_safety_unavailable") from None
        return workdir

    async def classify(
        self, frames, *, label=None, sheet=False, job_id=None, layer="l1", shown=()
    ):
        """Classify 1-24 frames (PNG, JPEG or WebP bytes) and return a Classification.

        ``label`` is the AI label rectangles (media_safety.label_rects) to paint on a single
        frame after it is classified; ``sheet`` asks for a contact sheet, of the ``shown`` frames
        when they are given (the same moments as the viewer sees them). Unavailability raises
        MediaSafetyError; a refusal is returned as the verdict code so the caller can audit it.
        """
        started = time.monotonic()
        code, verdict, result = "media_safety_unavailable", None, None
        count = len(frames) if isinstance(frames, (list, tuple)) else 0
        every = [*frames, *shown] if count else []
        try:
            if (
                not 1 <= count <= MAX_FRAMES
                or any(
                    type(item) is not bytes or not 1 <= len(item) <= MAX_INPUT_BYTES
                    for item in every
                )
                or (shown and (not sheet or len(shown) > MAX_FRAMES))
                or sum(len(item) for item in every) > MAX_TOTAL_BYTES
                or (label is not None and count != 1)
            ):
                raise MediaSafetyError("media_safety_unavailable")
            ready, reason = self.readiness()
            if not ready:
                LOGGER.warning("media_safety_refused reason=%s", reason)
                raise MediaSafetyError("media_safety_unavailable")
            available = self.memory_probe()
            if available is None or available < MIN_AVAILABLE_MIB:
                LOGGER.warning(
                    "media_safety_refused reason=memory available_mib=%s", available
                )
                raise MediaSafetyError("media_safety_unavailable")
            filters = self.filters()
            if filters is None:
                raise MediaSafetyError("media_safety_unavailable")
            command = self.which("uv", path=self.path())
            body = json.dumps(
                dict(
                    frames=count,
                    label=None
                    if label is None
                    else [[list(box), list(color)] for box, color in label],
                    sheet=bool(sheet),
                    shown=len(shown),
                )
            ).encode("utf-8")
            workdir = self.make_workdir()
            try:
                await hand_over(workdir, frames)
                await hand_over(workdir, shown, "s")
                stdout, returncode = await self.run_worker(
                    self.argv(command, filters, workdir), body, workdir
                )
                receipt = parse_receipt(
                    stdout, returncode, count, label is not None, bool(sheet)
                )
                verdict = classifier_verdict(receipt["results"], count)
                labeled = sheet_png = sheet_size = None
                if verdict.code is None and label is not None:
                    labeled = read_private(
                        Path(workdir) / "labeled.png", MAX_LABELED_BYTES
                    )
                    if labeled is None or png_size(labeled) != (
                        receipt["labeled"].get("width"),
                        receipt["labeled"].get("height"),
                    ):
                        raise MediaSafetyError("media_safety_unavailable")
                if verdict.code is None and sheet:
                    sheet_png = read_private(
                        Path(workdir) / "sheet.png", MAX_SHEET_BYTES
                    )
                    sheet_size = png_size(sheet_png) if sheet_png else None
                    if sheet_size is None or sheet_size != (
                        receipt["sheet"].get("width"),
                        receipt["sheet"].get("height"),
                    ):
                        raise MediaSafetyError("media_safety_unavailable")
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
            if verdict.code == "media_safety_unavailable":
                raise MediaSafetyError("media_safety_unavailable")
            code = verdict.code or "ok"
            result = Classification(
                verdict.code,
                verdict.sampled,
                verdict.flagged,
                labeled,
                sheet_png,
                sheet_size,
                round(time.monotonic() - started, 3),
                tuple((row["sd15"], row["nsfw"]) for row in receipt["results"]),
            )
            return result
        except MediaSafetyError as error:
            code = error.code
            raise
        except asyncio.CancelledError:
            code = "cancelled"
            raise
        finally:
            LOGGER.info(
                "media_safety_verdict job_id=%s layer=%s sampled=%d flagged=%d "
                "ms=%d code=%s",
                job_id or "-",
                layer,
                verdict.sampled if verdict else 0,
                verdict.flagged if verdict else 0,
                int((time.monotonic() - started) * 1000),
                code,
            )


def frames_digest(frames):
    """Return one SHA-256 over the frames (for tests and benchmark provenance)."""
    digest = hashlib.sha256()
    for item in frames:
        digest.update(len(item).to_bytes(8, "big"))
        digest.update(item)
    return digest.hexdigest()
