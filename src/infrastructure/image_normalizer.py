"""Relabel, convert or downscale one uploaded raster in the credential-free sandbox (ADR-019 amendment 2026-12-17).

The worker detects the real format from the bytes. PNG, JPEG and WEBP within the stored bounds
are kept byte for byte, only their suffix follows the content. Other rasters (GIF, BMP, TIFF,
AVIF, HEIC/HEIF, multi-picture JPEG, animated PNG/WEBP) and oversized images come back as one
bounded PNG or JPEG copy of the first frame. Decoding stays bounded by pixel caps and the
worker's address-space limit.
"""

import importlib.util
import json
import logging
import struct
import subprocess

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.infrastructure.file_verifier import (
    MAX_IMAGE_PIXELS,
    MAX_WORKER_SOURCE_BYTES,
    sandbox_command,
)
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
NORMALIZER_WALL_SECONDS = 30
NORMALIZER_CPU_SECONDS = 20
NORMALIZER_MEMORY_BYTES = 1024**3
# Largest raster the worker decodes at full size; a JPEG may declare more when its DCT draft
# scaling decodes it at or under this size.
MAX_DECODE_PIXELS = 50_000_000
# Largest raster any image may declare; Pillow's own decompression-bomb check uses it too.
MAX_DECLARED_PIXELS = 256_000_000
# Longest side of a converted copy (JPEG cannot exceed 65535; the VLM page is 2000 at most).
MAX_IMAGE_SIDE = 16384
# A kept or converted image must fit the shared stored-file bound.
MAX_STORED_IMAGE_BYTES = DEFAULT_POLICY.max_file_bytes
MAX_SOURCE_BYTES = MAX_WORKER_SOURCE_BYTES
MAX_HEADER_BYTES = 4096
KEPT_FORMATS = frozenset({"png", "jpg", "webp"})
CONVERTED_FORMATS = frozenset({"png", "jpg"})
SOURCE_LABELS = frozenset(
    {"png", "jpg", "webp", "mpo", "gif", "bmp", "tiff", "avif", "heif"}
)
ERRORS = {
    "invalid_file_content": 415,
    "image_too_large": 413,
    "image_format_unsupported": 415,
    "verification_limits_exceeded": 413,
}
HEADER_KEYS = frozenset(
    {
        "frames",
        "action",
        "format",
        "source",
        "width",
        "height",
        "source_width",
        "source_height",
        "downscaled",
        "bytes",
    }
)


def heif_available():
    """True when the sandbox venv (the same interpreter prefix) can decode HEIC/HEIF."""
    return importlib.util.find_spec("pillow_heif") is not None


def unavailable():
    """Fail closed on any malformed worker reply."""
    return StoragePolicyError("verification_unavailable", 503)


def positive(value, limit):
    """Accept a plain positive integer up to limit."""
    return type(value) is int and 0 < value <= limit


def read_reply(output):
    """Split the worker output into its trailing JSON header and the image bytes before it."""
    output.seek(0, 2)
    total = output.tell()
    if total < 8:
        raise unavailable()
    output.seek(total - 8)
    (length,) = struct.unpack(">Q", output.read(8))
    if not 2 <= length <= MAX_HEADER_BYTES or length + 8 > total:
        raise unavailable()
    output.seek(total - 8 - length)
    try:
        header = json.loads(output.read(length))
    except (ValueError, UnicodeError, RecursionError):
        raise unavailable() from None
    if not isinstance(header, dict):
        raise unavailable()
    return header, total - 8 - length


def check_header(header, size):
    """Validate one worker verdict against the bounds the worker was asked to keep."""
    if set(header) == {"error"}:
        code = header["error"]
        if isinstance(code, str) and code in ERRORS:
            raise StoragePolicyError(code, ERRORS[code])
        raise unavailable()
    if set(header) != HEADER_KEYS:
        raise unavailable()
    action, fmt = header["action"], header["format"]
    if (
        action not in ("keep", "convert")
        or header["source"] not in SOURCE_LABELS
        or type(header["downscaled"]) is not bool
        or not positive(header["frames"], 1_000_000)
        or type(header["bytes"]) is not int
        or header["bytes"] != size
        or not positive(header["source_width"], MAX_DECLARED_PIXELS)
        or not positive(header["source_height"], MAX_DECLARED_PIXELS)
        or header["source_width"] * header["source_height"] > MAX_DECLARED_PIXELS
        or not positive(header["width"], MAX_DECLARED_PIXELS)
        or not positive(header["height"], MAX_DECLARED_PIXELS)
    ):
        raise unavailable()
    if action == "keep":
        if (
            fmt not in KEPT_FORMATS
            or header["frames"] != 1
            or size != 0
            or header["downscaled"]
            or header["width"] * header["height"] > MAX_IMAGE_PIXELS
        ):
            raise unavailable()
    elif (
        fmt not in CONVERTED_FORMATS
        or not 0 < size <= MAX_STORED_IMAGE_BYTES
        or header["width"] * header["height"] > MAX_IMAGE_PIXELS
        or max(header["width"], header["height"]) > MAX_IMAGE_SIDE
    ):
        raise unavailable()
    return header


def normalize_image(source, output):
    """Run the image worker on source; a converted copy is left alone in output, rewound.

    Returns the validated header: action "keep" (source stays the image, its real suffix is
    header["format"]) or "convert" (output now holds exactly header["bytes"] bytes).
    """
    rewind_native_input(source)
    output.seek(0)
    output.truncate()
    output.flush()
    command = sandbox_command(
        ["/venv/bin/python", "-m", "src.infrastructure.image_normalizer_worker"]
    )
    try:
        result = run_sandbox(
            command,
            stdin=source,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=NORMALIZER_WALL_SECONDS,
            env={},
            close_fds=True,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("verification_timeout", 413) from None
    except OSError:
        raise unavailable() from None
    finally:
        rewind_native_input(source)
    if result.returncode:
        raise unavailable()
    header, size = read_reply(output)
    check_header(header, size)
    output.seek(0)
    output.truncate(size)
    output.flush()
    output.seek(0)
    logger.info(
        "image_normalized action=%s source=%s format=%s downscaled=%s pixels=%d bytes=%d",
        header["action"],
        header["source"],
        header["format"],
        header["downscaled"],
        header["width"] * header["height"],
        size,
    )
    return header
