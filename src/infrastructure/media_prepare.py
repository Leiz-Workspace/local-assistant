"""Take uploaded recordings, videos and large PDFs apart before Aevra reads them.

Every tool runs in the bubblewrap sandbox of media_mux: no network, a read-only system, the upload
bound by descriptor and one private folder on disk as the only writable place. A cancelled or slow
job ends with its whole sandbox before the call returns. Ghostscript has its own command, because
Ubuntu's AppArmor profile lets it touch nothing but /tmp.
"""

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from src.infrastructure.media_mux import (
    MediaMuxError,
    joined,
    open_input,
    run_cancellable,
    sandbox_command,
)
from src.infrastructure.media_prepare_worker import (
    ERRORS as WORKER_ERRORS,
    MAX_AUDIO_SECONDS as MAX_AUDIO_SECONDS,
    MAX_FRAMES,
    MAX_VIDEO_SECONDS as MAX_VIDEO_SECONDS,
    PREPARE_SECONDS,
    PROBE_SECONDS,
)

LOGGER = logging.getLogger(__name__)
MAX_MEDIA_BYTES = 1024**3
MAX_PDF_BYTES, MAX_SHRUNK_BYTES = 500 * 1024**2, 50 * 1024**2
MEDIA_SUFFIXES = frozenset(
    """
    m4a mp3 wav ogg oga opus webm aac flac amr 3gp wma mp4 m4v mov mkv avi
    mpg mpeg mts m2ts ogv aif aiff caf
    """.split()
)
MEDIA_TOOLS = ("/usr/bin/bwrap", "/usr/bin/ffmpeg", "/usr/bin/ffprobe")
PDF_TOOLS = ("/usr/bin/bwrap", "/usr/bin/gs", "/usr/bin/pdfinfo", "/usr/bin/prlimit")
WORKER = "src.infrastructure.media_prepare_worker"
THREADS = 4
MAX_RECEIPT_BYTES = 64 * 1024
# What ``prepare`` leaves in the folder of a recording, and where it works until it is done.
SOUND_NAME, FRAMES_NAME, WORK_NAME = "audio.pcm", "frames", "preparing"
SHRINK_SECONDS = 180
PDF_INFO_SECONDS = 30
# Pages are read at 150 dpi; the second pass is for a PDF still too large after the first.
SHRINK_DPI = (200, 150)
CODES = WORKER_ERRORS | {"invalid_file_content", "pdf_too_large"}
# These say nothing about the file: the same job may succeed later.
PASSING = frozenset({"media_timeout", "media_sandbox_failed", "media_disk_full"})


class MediaError(Exception):
    """Carry one finite failure code; paths and decoder text never ride along."""

    def __init__(self, code):
        """Keep a known code; anything else is a failed sandbox."""
        self.code = code if code in CODES else "media_sandbox_failed"
        super().__init__(self.code)


def tools_ready(tools):
    """Whether every program of one kind of job is installed."""
    return all(os.path.isfile(path) and os.access(path, os.X_OK) for path in tools)


def run_sandboxed(command, descriptors, folder, seconds, cancel):
    """Run one sandbox command and return (exit status, what it printed)."""
    with tempfile.TemporaryFile(dir=folder) as output:
        try:
            status = run_cancellable(
                command,
                timeout=seconds,
                cancel=cancel,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env={},
                close_fds=True,
                pass_fds=descriptors,
                start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            raise MediaError("media_timeout") from None
        except OSError:
            raise MediaError("media_sandbox_failed") from None
        output.seek(0)
        return status, output.read(MAX_RECEIPT_BYTES + 1)


def open_source(path):
    """Open the uploaded file without following links."""
    try:
        return open_input(path)
    except MediaMuxError:
        raise MediaError("media_unreadable") from None


def run_worker(spec, path, folder, seconds, cancel):
    """Run one job of the worker on ``path``, writing into ``folder``; return its receipt."""
    started = time.monotonic()
    source = open_source(path)
    try:
        output = os.open(
            folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        )
        try:
            command = sandbox_command(
                [json.dumps(dict(spec, threads=THREADS), separators=(",", ":"))],
                [("--ro-bind-fd", source, "source")],
                output,
                WORKER,
            )
            # The worker ends by itself first; this is for one that hangs.
            status, data = run_sandboxed(
                command, (source, output), Path(folder).parent, seconds + 30, cancel
            )
        finally:
            os.close(output)
    finally:
        os.close(source)
    try:
        receipt = json.loads(data)
    except (ValueError, UnicodeError):
        receipt = None
    if status or type(receipt) is not dict:
        receipt = {"error": "media_sandbox_failed"}
    code = receipt.get("error")
    LOGGER.info(
        "media_prepare_finished mode=%s code=%s elapsed_ms=%d",
        spec["mode"],
        code or "ok",
        round((time.monotonic() - started) * 1000),
    )
    if code is not None:
        raise MediaError(code)
    return receipt


def probe_sync(path, cancel):
    """See ``probe``."""
    path = Path(path)
    try:
        with tempfile.TemporaryDirectory(prefix="probe-", dir=path.parent) as folder:
            return run_worker(
                dict(mode="probe"), path, Path(folder), PROBE_SECONDS, cancel
            )
    except OSError:
        raise MediaError("media_disk_full") from None


def regular_file(path):
    """The size of a file the sandbox wrote; a link or anything else is refused."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise MediaError("media_sandbox_failed")
    return info.st_size


def clear(out):
    """Remove what an earlier ``prepare`` left in the folder of a recording."""
    for name in (WORK_NAME, FRAMES_NAME):
        if os.path.lexists(out / name):
            shutil.rmtree(out / name)
    (out / SOUND_NAME).unlink(missing_ok=True)


def prepare_sync(path, out, kind, cancel):
    """See ``prepare``."""
    out = Path(out)
    try:
        clear(out)
        work = out / WORK_NAME
        work.mkdir(mode=0o700)
        try:
            spec = dict(mode="prepare", pictures=kind == "video")
            receipt = run_worker(spec, path, work, PREPARE_SECONDS, cancel)
            frames, sound = receipt["frames"], receipt["sound"] is True
            broken_at = receipt["broken_at"]
            if (
                type(frames) is not list
                or len(frames) > MAX_FRAMES
                or any(type(at) is not int or at < 0 for at in frames)
                or type(broken_at) not in (float, int, type(None))
            ):
                raise MediaError("media_sandbox_failed")
            if frames:
                (out / FRAMES_NAME).mkdir(mode=0o700)
            for at in frames:
                name = f"{FRAMES_NAME}/{at}.jpg"
                regular_file(work / name)
                os.rename(work / name, out / name)
            if sound:
                regular_file(work / SOUND_NAME)
                os.rename(work / SOUND_NAME, out / SOUND_NAME)
        except BaseException:
            clear(out)
            raise
        shutil.rmtree(work)
    except OSError:
        raise MediaError("media_disk_full") from None
    return dict(frames=sorted(frames), sound=sound, broken_at=broken_at)


def pdf_command(folder, source, tool):
    """The sandbox of one PDF tool: ``folder`` is its /tmp, the upload is /tmp/in.pdf."""
    return [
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
        # Ubuntu keeps the font map and resources of Ghostscript there.
        "--ro-bind-try",
        "/var/lib/ghostscript",
        "/var/lib/ghostscript",
        "--ro-bind-try",
        "/etc/ghostscript",
        "/etc/ghostscript",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--bind-fd",
        str(folder),
        "/tmp",
        "--ro-bind-fd",
        str(source),
        "/tmp/in.pdf",
        "--chdir",
        "/tmp",
        "--setenv",
        "PATH",
        "/usr/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "TMPDIR",
        "/tmp",
        "--remount-ro",
        "/",
        "--",
        "/usr/bin/prlimit",
        f"--as={2 * 1024**3}",
        f"--fsize={2 * MAX_PDF_BYTES}",
        "--nofile=128",
        "--core=0",
        "--",
        *tool,
    ]


def ghostscript(dpi):
    """The Ghostscript command that writes /tmp/out.pdf with smaller pictures and the same text."""
    command = [
        "/usr/bin/gs",
        "-q",
        "-dNOPAUSE",
        "-dBATCH",
        "-dSAFER",
        "-sDEVICE=pdfwrite",
        "-dAutoRotatePages=/None",
    ]
    for pictures, limit in (("Color", dpi), ("Gray", dpi), ("Mono", 300)):
        command += [
            f"-dDownsample{pictures}Images=true",
            f"-d{pictures}ImageDownsampleThreshold=1.0",
            f"-d{pictures}ImageResolution={limit}",
        ]
    return [*command, "-sOutputFile=/tmp/out.pdf", "/tmp/in.pdf"]


def pdf_pages(path, folder, outside, cancel):
    """How many pages a PDF has; a damaged or locked one is refused as an upload always was."""
    source = open_source(path)
    try:
        status, data = run_sandboxed(
            pdf_command(folder, source, ["/usr/bin/pdfinfo", "/tmp/in.pdf"]),
            (folder, source),
            outside,
            PDF_INFO_SECONDS,
            cancel,
        )
    finally:
        os.close(source)
    found = re.search(rb"^Pages:\s+([0-9]{1,7})$", data, re.MULTILINE)
    if status or found is None or int(found[1]) < 1:
        raise MediaError("invalid_file_content")
    return int(found[1])


def shrink_sync(source, target, most, cancel):
    """See ``shrink_pdf``."""
    target = Path(target)
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="shrink-", dir=target.parent) as work:
            folder = os.open(
                work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
            upload = open_source(source)
            before = os.fstat(upload).st_size
            try:
                pages = pdf_pages(source, folder, target.parent, cancel)
                result = Path(work, "out.pdf")
                for dpi in SHRINK_DPI:
                    result.unlink(missing_ok=True)
                    status, _ = run_sandboxed(
                        pdf_command(folder, upload, ghostscript(dpi)),
                        (folder, upload),
                        target.parent,
                        SHRINK_SECONDS,
                        cancel,
                    )
                    if status or not os.path.lexists(result):
                        raise MediaError("invalid_file_content")
                    size = regular_file(result)
                    if size <= most:
                        break
                else:
                    raise MediaError("pdf_too_large")
                # Never go on with lost pages.
                if pdf_pages(result, folder, target.parent, cancel) < pages:
                    raise MediaError("invalid_file_content")
                os.replace(result, target)
            finally:
                os.close(upload)
                os.close(folder)
    except OSError:
        raise MediaError("media_disk_full") from None
    LOGGER.info(
        "pdf_shrunk pages=%d dpi=%d from_bytes=%d to_bytes=%d elapsed_ms=%d",
        pages,
        dpi,
        before,
        size,
        round((time.monotonic() - started) * 1000),
    )
    return size


async def probe(path):
    """``{"kind", "seconds", "sound", "picture"}`` of an uploaded recording or video."""
    return await joined(probe_sync, path)


async def prepare(path, out, kind):
    """Take ``audio.pcm`` and ``frames/<milliseconds>.jpg`` out of ``path`` into the folder ``out``.

    Returns ``{"frames": [milliseconds, ...], "sound": whether audio.pcm is there, "broken_at":
    the second at which the sound of a file that was cut off ends, or None}``. What an earlier run
    left is removed first, and a failed run leaves nothing behind.
    """
    return await joined(prepare_sync, path, out, kind)


async def shrink_pdf(source, target_path, most=MAX_SHRUNK_BYTES):
    """Write ``source`` with smaller pictures to ``target_path``, at most ``most`` bytes.

    Both may be the same path. Returns the new size. A result with fewer pages than the source is refused.
    """
    return await joined(shrink_sync, source, target_path, most)
