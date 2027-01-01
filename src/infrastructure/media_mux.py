"""Mux and review generated media in a bubblewrap FFmpeg sandbox (ADR-227 WP11).

The host owns every file: inputs are opened without following links, checked, and bound read-only
into the sandbox by descriptor; the sandbox may write only into a fresh private output directory,
whose single result is read back without following links, against the worker receipt and a byte
cap. Cancellation and timeouts retire the whole sandbox PID namespace before returning. Review
frames of a finished MP4 come from the VID-1 sampler with its ``review`` profile (<= 8 frames).
"""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from src.infrastructure.media_mux_worker import (
    ERRORS as WORKER_ERRORS,
    MAX_MP4_BYTES,
    OUTPUTS,
    check_mux_spec,
    check_sounds_spec,
)
from src.infrastructure.sandbox_process import Sandbox, wait_launcher

LOGGER = logging.getLogger(__name__)
JOB_DIR_ENV = "ASSISTANT_MEDIA_JOB_DIR"
# Media jobs live on disk, never in the small /tmp tmpfs; refuse below the 40 GB floor + 2 GB.
DISK_FLOOR_BYTES = 42 * 1024**3
MUX_WALL_SECONDS = 600
PROBE_WALL_SECONDS = 180
SOUNDS_WALL_SECONDS = 180
POLL_SECONDS = 0.2
MAX_RECEIPT_BYTES = 64 * 1024
MAX_AUDIO_INPUT_BYTES = 64 * 1024**2
MAX_SUBTITLE_BYTES = 64 * 1024
REVIEW_FRAMES = 6
MAX_REVIEW_FRAMES = 8
HOST_ERRORS = frozenset(
    {
        "media_mux_cancelled",
        "media_disk_insufficient",
        "media_result_invalid",
        "media_workdir_unavailable",
    }
)
CODES = WORKER_ERRORS | HOST_ERRORS
OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class MediaMuxError(Exception):
    """Carry one finite mux failure code; paths and decoder text never ride along."""

    def __init__(self, code):
        """Keep a known code; anything else is the generic unavailable code."""
        self.code = code if code in CODES else "media_mux_unavailable"
        super().__init__(self.code)


@dataclass(frozen=True)
class MuxSpec:
    """Describe one encode: frame geometry and count and the optional sound."""

    width: int
    height: int
    fps: int
    frames: int
    audio: bool = False
    subtitles: bool = False
    music: bool = False
    preset: str = "medium"
    crf: int = 20
    max_av_drift_ms: int = 100
    max_bytes: int = MAX_MP4_BYTES

    def worker_spec(self, mode, threads):
        """Return the checked worker spec of this encode in the given mode."""
        try:
            return check_mux_spec(
                dict(
                    mode=mode,
                    width=self.width,
                    height=self.height,
                    fps=self.fps,
                    frames=self.frames,
                    audio=self.audio,
                    subtitles=self.subtitles,
                    music=self.music,
                    preset=self.preset,
                    crf=self.crf,
                    threads=threads,
                    max_av_drift_ms=self.max_av_drift_ms,
                    max_bytes=self.max_bytes,
                )
            )
        except ValueError:
            raise MediaMuxError("media_spec_invalid") from None


@dataclass(frozen=True)
class MuxResult:
    """Carry the verified output bytes and the worker receipt they match."""

    content: bytes = field(repr=False)
    receipt: dict


def default_work_root(environ=None):
    """Return the media job directory: ASSISTANT_MEDIA_JOB_DIR or ~/.cache/aevra/media-jobs."""
    source = os.environ if environ is None else environ
    value = source.get(JOB_DIR_ENV, "")
    if value:
        return Path(value)
    return Path.home() / ".cache" / "aevra" / "media-jobs"


def private_dir(path):
    """Create (0700) and open a directory owned by this user and closed to others; return its fd."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        descriptor = os.open(
            path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
    except OSError:
        raise MediaMuxError("media_workdir_unavailable") from None
    info = os.fstat(descriptor)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        os.close(descriptor)
        raise MediaMuxError("media_workdir_unavailable")
    return descriptor


def open_input(path, *, exact=None, lower=1, upper=None):
    """Open one host-written input without following links and check it is a bounded regular file."""
    try:
        descriptor = os.open(path, OPEN_FLAGS)
    except OSError:
        raise MediaMuxError("media_input_invalid") from None
    info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(info.st_mode)
        or (exact is not None and info.st_size != exact)
        or info.st_size < lower
        or (upper is not None and info.st_size > upper)
    ):
        os.close(descriptor)
        raise MediaMuxError("media_input_invalid")
    return descriptor


def sandbox_command(
    arguments, binds, outfd, module="src.infrastructure.media_mux_worker"
):
    """Build the bwrap command of one worker module.

    /usr and /app/src are read-only, the inputs are under /in, only /out is writable, no network.
    """
    root = Path(__file__).resolve().parents[2]
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--dir",
        "/app",
        "--ro-bind",
        str(root / "src"),
        "/app/src",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--remount-ro",
        "/tmp",
        "--dir",
        "/in",
    ]
    for option, descriptor, name in binds:
        command += [option, str(descriptor), f"/in/{name}"]
    command += [
        "--bind-fd",
        str(outfd),
        "/out",
        "--chdir",
        "/app",
        "--setenv",
        "PATH",
        "/usr/bin",
        "--setenv",
        "PYTHONPATH",
        "/app",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
        "--remount-ro",
        "/",
        "--",
        "/usr/bin/python3",
        "-S",
        "-B",
        "-m",
        module,
        *arguments,
    ]
    return command


def run_cancellable(args, *, timeout, cancel, **options):
    """Run a bwrap sandbox like run_sandbox, also stopping when ``cancel`` is set.

    Every exit path retires the sandbox PID namespace before it returns or raises.
    """
    deadline = time.monotonic() + timeout
    sandbox = Sandbox(args, **options)
    try:
        while True:
            if cancel.is_set():
                raise MediaMuxError("media_mux_cancelled")
            slice_end = min(deadline, time.monotonic() + POLL_SECONDS)
            try:
                returncode = wait_launcher(sandbox.process, args, timeout, slice_end)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    raise
    except subprocess.TimeoutExpired:
        sandbox.retire("timeout")
        raise
    except BaseException:
        sandbox.retire("interrupted")
        raise
    sandbox.retire("exit")
    return returncode


async def joined(function, *arguments):
    """Run blocking sandbox work in a thread; on cancellation signal it and join it before re-raising."""
    cancel = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(function, *arguments, cancel))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel.set()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        raise


def read_result(outfd, name, receipt, limit):
    """Read the single named output without following links and check it against the receipt."""
    try:
        descriptor = os.open(name, OPEN_FLAGS, dir_fd=outfd)
    except OSError:
        raise MediaMuxError("media_result_invalid") from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise MediaMuxError("media_result_invalid")
        if info.st_size > limit:
            raise MediaMuxError("media_output_too_large")
        content = stream.read(limit + 1)
    if (
        len(content) != receipt.get("bytes")
        or hashlib.sha256(content).hexdigest() != receipt.get("sha256")
        or not 1 <= len(content) <= limit
    ):
        raise MediaMuxError("media_result_invalid")
    return content


def parse_receipt(data, mode):
    """Return the worker receipt of this mode or raise its finite error code."""
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError):
        raise MediaMuxError("media_result_invalid") from None
    if type(value) is not dict:
        raise MediaMuxError("media_result_invalid")
    if set(value) == {"error"}:
        code = value["error"]
        raise MediaMuxError(
            code
            if type(code) is str and code in WORKER_ERRORS
            else "media_result_invalid"
        )
    if mode == "sounds":
        expected = {"mode", "beside", "bytes", "sha256"}
    else:
        expected = {
            "mode",
            "width",
            "height",
            "frames",
            "fps",
            "duration",
            "audio",
            "bytes",
            "sha256",
        }
    if set(value) != expected or value["mode"] != mode:
        raise MediaMuxError("media_result_invalid")
    if type(value["bytes"]) is not int or type(value["sha256"]) is not str:
        raise MediaMuxError("media_result_invalid")
    return value


def review_places(frames, count=REVIEW_FRAMES):
    """Return up to 8 increasing frame numbers spread from the first to the last frame."""
    count = max(1, min(count, MAX_REVIEW_FRAMES, frames))
    last = frames - 1
    return (
        [0]
        if count == 1
        else sorted({round(index * last / (count - 1)) for index in range(count)})
    )


def review_targets(frames, fps, count=REVIEW_FRAMES):
    """Return up to 8 increasing millisecond targets spread from the first to the last frame."""
    if type(frames) is not int or type(fps) is not int or frames < 1 or fps < 1:
        raise MediaMuxError("media_spec_invalid")
    return tuple(
        sorted({index * 1000 // fps for index in review_places(frames, count)})
    )


class MediaMux:
    """Run media jobs in the FFmpeg sandbox under a private on-disk work root."""

    def __init__(
        self,
        work_root=None,
        *,
        threads=4,
        min_free_bytes=DISK_FLOOR_BYTES,
        mux_seconds=MUX_WALL_SECONDS,
        probe_seconds=PROBE_WALL_SECONDS,
        sounds_seconds=SOUNDS_WALL_SECONDS,
        launcher=run_cancellable,
    ):
        """Bind configuration only; nothing is created or started until a job runs."""
        self.work_root = Path(work_root) if work_root else default_work_root()
        self.threads, self.min_free = threads, min_free_bytes
        self.seconds = dict(
            mux=mux_seconds,
            probe=probe_seconds,
            sounds=sounds_seconds,
        )
        self.launcher = launcher

    def check_disk(self, rootfd):
        """Refuse a job when the work root's filesystem is below the free-space floor."""
        info = os.fstatvfs(rootfd)
        if info.f_bavail * info.f_frsize < self.min_free:
            raise MediaMuxError("media_disk_insufficient")

    def run_job(self, spec, binds, limit, cancel):
        """Run one sandboxed job with the given input binds; return (receipt, output bytes or None)."""
        mode = spec["mode"]
        rootfd = private_dir(self.work_root)
        outdir = None
        outfd = None
        started = time.monotonic()
        try:
            self.check_disk(rootfd)
            outdir = Path(tempfile.mkdtemp(prefix="mux-", dir=self.work_root))
            outfd = os.open(
                outdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
            command = sandbox_command(
                [json.dumps(spec, separators=(",", ":"))], binds, outfd
            )
            with tempfile.TemporaryFile(dir=self.work_root) as output:
                try:
                    returncode = self.launcher(
                        command,
                        timeout=self.seconds[mode],
                        cancel=cancel,
                        stdin=subprocess.DEVNULL,
                        stdout=output,
                        stderr=subprocess.DEVNULL,
                        env={},
                        close_fds=True,
                        pass_fds=(*(item[1] for item in binds), outfd),
                        start_new_session=True,
                    )
                except subprocess.TimeoutExpired:
                    raise MediaMuxError("media_mux_timeout") from None
                except OSError:
                    raise MediaMuxError("media_mux_unavailable") from None
                output.seek(0)
                data = output.read(MAX_RECEIPT_BYTES + 1)
            if returncode or len(data) > MAX_RECEIPT_BYTES:
                raise MediaMuxError("media_mux_unavailable")
            receipt = parse_receipt(data, mode)
            content = None
            if mode in OUTPUTS:
                content = read_result(outfd, OUTPUTS[mode], receipt, limit)
            LOGGER.info(
                "media_mux_finished mode=%s bytes=%s elapsed_ms=%d",
                mode,
                receipt["bytes"],
                round((time.monotonic() - started) * 1000),
            )
            return receipt, content
        except MediaMuxError as error:
            LOGGER.warning("media_mux_refused mode=%s code=%s", mode, error.code)
            raise
        finally:
            if outfd is not None:
                os.close(outfd)
            if outdir is not None:
                shutil.rmtree(outdir, ignore_errors=True)
                if outdir.exists():
                    LOGGER.warning("media_mux_cleanup_incomplete mode=%s", mode)
            os.close(rootfd)

    def mux_sync(
        self, frames_path, audio_path, spec, subtitle_path, music_path, cancel
    ):
        """Encode raw rgb24 frames (with WAV audio, ASS subtitles, WAV music) into a validated MP4."""
        worker = spec.worker_spec("mux", self.threads)
        if (spec.audio, spec.subtitles, spec.music) != (
            audio_path is not None,
            subtitle_path is not None,
            music_path is not None,
        ):
            raise MediaMuxError("media_spec_invalid")
        descriptors = []
        try:
            descriptors.append(
                open_input(
                    frames_path,
                    exact=spec.width * spec.height * 3 * spec.frames,
                )
            )
            binds = [("--ro-bind-fd", descriptors[0], "frames.rgb")]
            for path, name in ((audio_path, "audio.wav"), (music_path, "music.wav")):
                if path is not None:
                    descriptors.append(
                        open_input(path, lower=44, upper=MAX_AUDIO_INPUT_BYTES)
                    )
                    binds.append(("--ro-bind-fd", descriptors[-1], name))
            if subtitle_path is not None:
                descriptors.append(open_input(subtitle_path, upper=MAX_SUBTITLE_BYTES))
                binds.append(("--ro-bind-fd", descriptors[-1], "lines.ass"))
            receipt, content = self.run_job(worker, binds, spec.max_bytes, cancel)
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        return MuxResult(content, receipt)

    def probe_sync(self, video_path, spec, cancel):
        """Validate an existing MP4 against the spec without re-encoding it."""
        worker = spec.worker_spec("probe", self.threads)
        descriptor = open_input(video_path, upper=spec.max_bytes)
        try:
            receipt, _ = self.run_job(
                worker, [("--ro-bind-fd", descriptor, "video.mp4")], 0, cancel
            )
        finally:
            os.close(descriptor)
        return receipt

    def sounds_sync(self, content, sounds, beside, cancel):
        """Copy a finished MP4 with the WAV of its sounds mixed in (ADR-241)."""
        try:
            worker = check_sounds_spec(
                dict(
                    mode="sounds",
                    beside=beside,
                    threads=min(self.threads, 2),
                    max_bytes=MAX_MP4_BYTES,
                )
            )
        except ValueError:
            raise MediaMuxError("media_spec_invalid") from None
        for value, limit in ((content, MAX_MP4_BYTES), (sounds, MAX_AUDIO_INPUT_BYTES)):
            if type(value) is not bytes or not 1 <= len(value) <= limit:
                raise MediaMuxError("media_input_invalid")
        os.close(private_dir(self.work_root))
        # Staged on disk under the private work root, never in the small /tmp tmpfs.
        with (
            tempfile.TemporaryFile(dir=self.work_root) as film,
            tempfile.TemporaryFile(dir=self.work_root) as track,
        ):
            for staged, value in ((film, content), (track, sounds)):
                staged.write(value)
                staged.flush()
                staged.seek(0)
            receipt, output = self.run_job(
                worker,
                [
                    ("--ro-bind-data", film.fileno(), "source"),
                    ("--ro-bind-data", track.fileno(), "sounds.wav"),
                ],
                MAX_MP4_BYTES,
                cancel,
            )
        return MuxResult(output, receipt)

    async def add_sounds(self, content, sounds, beside):
        """Mix sounds into a finished MP4 whose picture is copied as it is."""
        return await joined(self.sounds_sync, content, sounds, beside)

    async def mux(
        self, frames_path, audio_path, spec, subtitle_path=None, music_path=None
    ):
        """Encode frames (and audio) into a validated MP4; cancellation retires the sandbox first."""
        return await joined(
            self.mux_sync, frames_path, audio_path, spec, subtitle_path, music_path
        )

    async def probe(self, video_path, spec):
        """Validate an existing MP4 with ffprobe in the sandbox."""
        return await joined(self.probe_sync, video_path, spec)


def review_sampler(work_root=None):
    """Return the VID-1 sampler for media reviews, staging its files under the private job root.

    The review profile stages up to 48 MiB of MP4 plus its frame output; that belongs on disk
    under ASSISTANT_MEDIA_JOB_DIR, never in the small /tmp tmpfs.
    """
    from src.infrastructure.video_sampler import NativeVideoSampler

    root = Path(work_root) if work_root else default_work_root()
    os.close(private_dir(root))
    return NativeVideoSampler(staging_dir=root)


def frame_targets(places, frames, fps):
    """Return the millisecond targets of the named frames, up to 8 of them (ADR-235)."""
    if (
        not 1 <= len(places) <= MAX_REVIEW_FRAMES
        or any(type(place) is not int or not 0 <= place < frames for place in places)
        or type(fps) is not int
        or fps < 1
    ):
        raise MediaMuxError("media_spec_invalid")
    return tuple(sorted({place * 1000 // fps for place in places}))


async def review_frames(
    content, frames, fps, count=REVIEW_FRAMES, sampler=None, places=None
):
    """Sample up to 8 frames of a finished MP4 for the safety review (VID-1 ``review`` profile).

    ``places`` names the frames to look at; without it they are spread over the whole clip.
    """
    if sampler is None:
        sampler = review_sampler()
    if places is None:
        targets = review_targets(frames, fps, count)
    else:
        targets = frame_targets(places, frames, fps)
    task = asyncio.create_task(
        asyncio.to_thread(sampler.sample, content, targets, "review")
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        raise
