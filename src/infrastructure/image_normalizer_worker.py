"""Detect, convert or downscale one untrusted raster under hard limits and reply image bytes plus a JSON trailer."""

import io
import json
import logging
import math
import os
import resource
import struct
import warnings

logger = logging.getLogger(__name__)
# Pillow format name -> the suffix a kept image is stored under.
KEPT = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}
# Pillow format name -> the finite source label the host accepts.
LABELS = {
    "PNG": "png",
    "JPEG": "jpg",
    "WEBP": "webp",
    "MPO": "mpo",
    "GIF": "gif",
    "BMP": "bmp",
    "TIFF": "tiff",
    "AVIF": "avif",
    "HEIF": "heif",
}
# Camera formats are re-encoded as JPEG; drawings, screenshots and alpha stay PNG.
PHOTOS = frozenset({"JPEG", "MPO", "HEIF", "AVIF"})
# The only Pillow plugins ever tried on upload bytes (the JPEG plugin also yields MPO).
OPEN_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF", "AVIF")
HEIF_BRANDS = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"}
)
# Leading bytes of image formats Aevra names but does not read (PSD, ICO/CUR, JPEG 2000,
# JPEG XL, QOI, EPS, WMF, DDS, ICNS); anything else unreadable is invalid content.
UNSUPPORTED_MAGIC = (
    b"8BPS",
    b"\x00\x00\x01\x00",
    b"\x00\x00\x02\x00",
    b"\x00\x00\x00\x0cjP  ",
    b"\xff\x4f\xff\x51",
    b"\xff\x0a",
    b"\x00\x00\x00\x0cJXL ",
    b"qoif",
    b"%!PS",
    b"\xc5\xd0\xd3\xc6",
    b"\xd7\xcd\xc6\x9a",
    b"DDS ",
    b"icns",
)
TRANSPOSE = {2: 0, 3: 3, 4: 1, 5: 5, 6: 4, 7: 6, 8: 2}
GRAY_MODES = frozenset({"I", "I;16", "I;16B", "I;16L", "I;16N", "F"})
MAX_ENCODE_ROUNDS = 5


def failure(code):
    """Build a finite refusal without parser text."""
    from src.application.services.file_storage_policy import StoragePolicyError

    status = 413 if code in ("image_too_large", "verification_limits_exceeded") else 415
    return StoragePolicyError(code, status)


def register_heif():
    """Enable HEIC/HEIF decoding with one thread and no auxiliary images, or report it missing."""
    try:
        import pillow_heif
    except ImportError:
        return False
    pillow_heif.options.DECODE_THREADS = 1
    pillow_heif.options.THUMBNAILS = False
    pillow_heif.options.DEPTH_IMAGES = False
    pillow_heif.options.AUX_IMAGES = False
    pillow_heif.options.DISABLE_SECURITY_LIMITS = False
    pillow_heif.register_heif_opener()
    return True


def brand(head):
    """Return the ISO-BMFF major brand, or b"" for other containers."""
    return head[8:12] if head[4:8] == b"ftyp" else b""


def unsupported_magic(head):
    """True for a recognisable image format outside the readable set (SVG included)."""
    text = head[:1024].lstrip().lower()
    return (
        head.startswith(UNSUPPORTED_MAGIC)
        or text.startswith(b"<svg")
        or (text.startswith(b"<?xml") and b"<svg" in text)
    )


def gray(image):
    """Stretch a 16-bit or float grayscale raster to 8-bit, since PNG/JPEG readers expect it."""
    image = image.convert("I") if image.mode != "F" else image
    low, high = image.getextrema()
    scale = 255 / (high - low) if high > low else 1
    return image.point(lambda value: value * scale - low * scale).convert("L")


def encode(image, fmt):
    """Encode without metadata: EXIF, GPS and comments never reach the stored copy."""
    output = io.BytesIO()
    if fmt == "jpg":
        image.convert("RGB" if image.mode != "L" else "L").save(
            output, "JPEG", quality=90
        )
    else:
        image.save(output, "PNG", compress_level=6)
    return output.getvalue()


def header(action, fmt, label, size, source_size, downscaled, length, frames=1):
    """Shape the one verdict the host validates."""
    return dict(
        frames=frames,
        action=action,
        format=fmt,
        source=label,
        width=size[0],
        height=size[1],
        source_width=source_size[0],
        source_height=source_size[1],
        downscaled=downscaled,
        bytes=length,
    )


def transform(image, size):
    """Keep a bounded PNG/JPEG/WEBP, otherwise decode the first frame under caps and re-encode it."""
    from PIL import Image

    from src.infrastructure.file_verifier import MAX_IMAGE_PIXELS
    from src.infrastructure.image_normalizer import (
        MAX_DECODE_PIXELS,
        MAX_DECLARED_PIXELS,
        MAX_IMAGE_SIDE,
        MAX_STORED_IMAGE_BYTES,
    )

    fmt = image.format
    if fmt not in LABELS:
        raise failure("image_format_unsupported")
    label = LABELS[fmt]
    width, height = image.size
    if width <= 0 or height <= 0:
        raise failure("invalid_file_content")
    pixels = width * height
    if pixels > MAX_DECLARED_PIXELS:
        raise failure("image_too_large")
    frames = getattr(image, "n_frames", 1)
    if (
        fmt in KEPT
        and frames == 1
        and pixels <= MAX_IMAGE_PIXELS
        and size <= MAX_STORED_IMAGE_BYTES
    ):
        return header(
            "keep", KEPT[fmt], label, (width, height), (width, height), False, 0
        ), b""
    # pillow-heif and Pillow's TIFF loader apply the orientation themselves.
    orientation = image.getexif().get(0x0112, 1) if fmt not in ("HEIF", "TIFF") else 1
    if frames > 1:
        image.seek(0)
    scale = min(
        1.0, math.sqrt(MAX_IMAGE_PIXELS / pixels), MAX_IMAGE_SIDE / max(width, height)
    )
    target = (max(1, int(width * scale)), max(1, int(height * scale)))
    if fmt in ("JPEG", "MPO"):
        # DCT scaling decodes a large JPEG at 1/2, 1/4 or 1/8 size without the full raster:
        # the smallest reduction that fits the decode cap, larger while the target still fits.
        reduction = 1
        while (
            reduction < 8
            and (width // reduction) * (height // reduction) > MAX_DECODE_PIXELS
        ):
            reduction *= 2
        while (
            reduction < 8
            and width // (reduction * 2) >= target[0]
            and height // (reduction * 2) >= target[1]
        ):
            reduction *= 2
        image.draft(
            image.mode, (max(1, width // reduction), max(1, height // reduction))
        )
    if image.size[0] * image.size[1] > MAX_DECODE_PIXELS:
        raise failure("image_too_large")
    image.load()
    alpha = image.mode in ("RGBA", "LA", "PA", "RGBa", "La") or (
        "transparency" in image.info
    )
    if image.mode in GRAY_MODES:
        frame = gray(image)
    elif image.mode in ("L", "RGB") and not alpha:
        frame = image
    else:
        frame = image.convert("RGBA" if alpha else "RGB")
    if frame.size[0] > target[0] or frame.size[1] > target[1]:
        if frame is image:
            frame = image.resize(target, Image.Resampling.LANCZOS, reducing_gap=3.0)
        else:
            frame.thumbnail(target, Image.Resampling.LANCZOS, reducing_gap=3.0)
    if orientation in TRANSPOSE:
        frame = frame.transpose(TRANSPOSE[orientation])
    out_format = "jpg" if fmt in PHOTOS and frame.mode != "RGBA" else "png"
    for _ in range(MAX_ENCODE_ROUNDS):
        data = encode(frame, out_format)
        if len(data) <= MAX_STORED_IMAGE_BYTES:
            break
        if out_format == "png" and frame.mode != "RGBA":
            out_format = "jpg"
            continue
        # Encoded size grows roughly with the pixel count, so shrink both sides by the root.
        factor = min(0.9, math.sqrt(MAX_STORED_IMAGE_BYTES / len(data)) * 0.95)
        smaller = (
            max(1, int(frame.size[0] * factor)),
            max(1, int(frame.size[1] * factor)),
        )
        frame = frame.resize(smaller, Image.Resampling.LANCZOS, reducing_gap=3.0)
    else:
        raise failure("image_too_large")
    downscaled = frame.size[0] * frame.size[1] < pixels
    return header(
        "convert",
        out_format,
        label,
        frame.size,
        (width, height),
        downscaled,
        len(data),
        min(frames, 1_000_000),
    ), data


def convert(source):
    """Open the upload with the permitted plugins only and refuse bombs before decoding."""
    from PIL import Image, UnidentifiedImageError

    from src.infrastructure.image_normalizer import (
        MAX_DECLARED_PIXELS,
        MAX_SOURCE_BYTES,
    )

    size = os.fstat(source.fileno()).st_size
    if size == 0:
        raise failure("invalid_file_content")
    if size > MAX_SOURCE_BYTES:
        raise failure("image_too_large")
    head = source.read(1024)
    source.seek(0)
    heif = register_heif()
    if brand(head) in HEIF_BRANDS and not heif:
        raise failure("image_format_unsupported")
    try:
        from PIL import AvifImagePlugin

        AvifImagePlugin.DEFAULT_MAX_THREADS = 1
    except ImportError:
        pass
    Image.MAX_IMAGE_PIXELS = MAX_DECLARED_PIXELS
    formats = OPEN_FORMATS + (("HEIF",) if heif else ())
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            image = Image.open(source, formats=formats)
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise failure("image_too_large") from None
        except UnidentifiedImageError:
            if unsupported_magic(head):
                raise failure("image_format_unsupported") from None
            raise failure("invalid_file_content") from None
        with image:
            try:
                return transform(image, size)
            except (Image.DecompressionBombError, Image.DecompressionBombWarning):
                raise failure("image_too_large") from None


def main():
    """Set kernel limits before importing Pillow, then reply image bytes and a length-suffixed trailer."""
    from src.infrastructure.image_normalizer import (
        MAX_STORED_IMAGE_BYTES,
        NORMALIZER_CPU_SECONDS,
        NORMALIZER_MEMORY_BYTES,
    )

    output_cap = MAX_STORED_IMAGE_BYTES + 8192
    resource.setrlimit(
        resource.RLIMIT_AS, (NORMALIZER_MEMORY_BYTES, NORMALIZER_MEMORY_BYTES)
    )
    resource.setrlimit(
        resource.RLIMIT_CPU, (NORMALIZER_CPU_SECONDS, NORMALIZER_CPU_SECONDS + 1)
    )
    resource.setrlimit(resource.RLIMIT_FSIZE, (output_cap, output_cap))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    os.umask(0o077)
    data = b""
    try:
        from src.application.services.file_storage_policy import StoragePolicyError
        from src.infrastructure.image_normalizer import ERRORS

        try:
            with os.fdopen(os.dup(0), "rb") as source:
                result, data = convert(source)
        except StoragePolicyError as error:
            result = {
                "error": error.code if error.code in ERRORS else "invalid_file_content"
            }
    except MemoryError:
        result, data = {"error": "image_too_large"}, b""
    except Exception:
        result, data = {"error": "invalid_file_content"}, b""
    if "error" in result:
        data = b""
    trailer = json.dumps(result, separators=(",", ":")).encode("ascii")
    with os.fdopen(os.dup(1), "r+b") as output:
        output.seek(0)
        output.truncate()
        output.write(data)
        output.write(trailer)
        output.write(struct.pack(">Q", len(trailer)))
    logger.info("image_normalizer_finished accepted=%s", "error" not in result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
