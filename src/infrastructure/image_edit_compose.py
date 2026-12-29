"""Host-side mask compositing for edited images.

The model never decides which pixels an inpainting edit keeps. With a mask, the host takes the
model's output only where the mask is white (value >= 128) and the first reference everywhere
else, so outside the mask the result equals the reference pixel for pixel (ADR-227 WP14).

All decoding is bounded: references are PNG, JPEG or WEBP already accepted by the upload
normalizer, masks are PNG, every side is checked against the request before any full decode.
"""

import io
import math

from src.application.ports.media_generation import GenerationError

MASK_THRESHOLD = 128
# Largest canvas one reference is conditioned on: its sides rounded up to the 16 px token grid
# must fit 1024 x 1024 (4096 tokens). diffusers keeps a single FLUX 3 reference whole up to a
# 4 MP canvas, which EDIT-001 never measures, so the host downscales larger references first
# (ADR-227 §9.2.1). Corpus references (at most 1024 x 1024, multiples of 64) are unchanged.
REFERENCE_MAX_PIXELS = 1024 * 1024
TOKEN_GRID = 16
# Every image handled here is at most the request size (1024 x 1024) or an upload reference.
MAX_DECODE_PIXELS = 50_000_000
REFERENCE_FORMATS = ("PNG", "JPEG", "WEBP")
ORIENTATION_TAG = 0x0112
# EXIF orientation -> the PIL transpose that stands the stored pixels upright.
UPRIGHT = {
    2: "FLIP_LEFT_RIGHT",
    3: "ROTATE_180",
    4: "FLIP_TOP_BOTTOM",
    5: "TRANSPOSE",
    6: "ROTATE_270",
    7: "TRANSVERSE",
    8: "ROTATE_90",
}


def open_image(data, formats):
    """Open bytes as one of the given formats, or raise ValueError."""
    from PIL import Image

    if Image.MAX_IMAGE_PIXELS is None or Image.MAX_IMAGE_PIXELS > MAX_DECODE_PIXELS:
        Image.MAX_IMAGE_PIXELS = MAX_DECODE_PIXELS
    try:
        return Image.open(io.BytesIO(data), formats=list(formats))
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError("image_decode") from error


def orientation(image):
    """Return the EXIF orientation 1..8 of an opened picture; 1 (upright) when absent or invalid."""
    try:
        value = image.getexif().get(ORIENTATION_TAG, 1)
    except Exception:
        # Damaged EXIF never decides whether a picture can be edited.
        return 1
    return value if type(value) is int and 1 <= value <= 8 else 1


def image_size(data, formats=REFERENCE_FORMATS):
    """Return the upright (width, height) from the header only, or None when it cannot be read."""
    try:
        with open_image(data, formats) as image:
            width, height = image.size
            return (height, width) if orientation(image) >= 5 else (width, height)
    except ValueError:
        return None


def has_alpha(image):
    """Whether an opened picture carries transparency."""
    return image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info


def ready_as_stored(data):
    """Whether the worker can read the stored pixels as they are: upright and without transparency."""
    with open_image(data, REFERENCE_FORMATS) as image:
        return orientation(image) == 1 and not has_alpha(image)


def canvas_pixels(width, height, grid=TOKEN_GRID):
    """Return the pixels of the token-grid canvas of a width x height picture."""
    return (-(-width // grid) * grid) * (-(-height // grid) * grid)


def reference_target(width, height, max_pixels=REFERENCE_MAX_PIXELS):
    """Return the downscaled (width, height) of a reference, or None when its canvas fits.

    The aspect ratio is kept; the scale backs off by 0.5 % until the rounded canvas fits.
    """
    if canvas_pixels(width, height) <= max_pixels:
        return None
    scale = math.sqrt(max_pixels / (width * height))
    while True:
        target = (max(1, int(width * scale)), max(1, int(height * scale)))
        if canvas_pixels(*target) <= max_pixels:
            return target
        scale *= 0.995


def bound_reference(data, max_pixels=REFERENCE_MAX_PIXELS):
    """Return the reference bytes unchanged when they fit, else an RGB PNG downscaled to fit.

    A phone photo stored sideways (EXIF orientation) is always rewritten upright, and a transparent
    picture is laid on white: the worker reads the pixels as stored and drops alpha. Bytes whose header cannot be read are returned as they are: the worker refuses them.
    """
    from PIL import Image

    size = image_size(data)
    if size is None:
        return data
    target = reference_target(*size, max_pixels=max_pixels)
    try:
        if target is None and ready_as_stored(data):
            return data
        image = rgb(data, REFERENCE_FORMATS)
        if target is not None:
            image = image.resize(target, Image.Resampling.LANCZOS)
        return encode(image)
    except (ValueError, OSError):
        raise GenerationError("image_request_invalid") from None


def bound_references(references, max_pixels=REFERENCE_MAX_PIXELS):
    """Apply bound_reference to every reference, in order."""
    return tuple(bound_reference(data, max_pixels) for data in references)


def check_mask(reference, mask, width, height):
    """Refuse a mask edit unless reference and mask match the request size and the mask edits something.

    Raises GenerationError("edit_mask_invalid"); runs before the worker is launched.
    """
    if image_size(reference) != (width, height) or image_size(mask, ("PNG",)) != (
        width,
        height,
    ):
        raise GenerationError("edit_mask_invalid")
    try:
        binary = binary_mask(mask)
    except ValueError:
        raise GenerationError("edit_mask_invalid") from None
    if binary.getextrema()[1] == 0:
        # An all-black mask keeps every pixel: nothing would be edited.
        raise GenerationError("edit_mask_invalid")


def binary_mask(mask):
    """Decode a PNG mask to a 0/255 "L" image: white (>= 128) may change, black is kept."""
    with open_image(mask, ("PNG",)) as image:
        turn = UPRIGHT.get(orientation(image))
        image.load()
        gray = upright(image.convert("L"), turn)
    return gray.point(lambda value: 255 if value >= MASK_THRESHOLD else 0)


def rgb(data, formats):
    """Decode bytes to an upright RGB image; transparent parts become white."""
    from PIL import Image

    with open_image(data, formats) as image:
        turn = UPRIGHT.get(orientation(image))
        image.load()
        if has_alpha(image):
            layer = image.convert("RGBA")
            picture = Image.new("RGB", layer.size, "white")
            picture.paste(layer, mask=layer.getchannel("A"))
        else:
            picture = image.convert("RGB")
    return upright(picture, turn)


def upright(picture, turn):
    """Apply one UPRIGHT transpose by name; None leaves the picture as it is."""
    from PIL import Image

    return picture if turn is None else picture.transpose(Image.Transpose[turn])


def compose_masked(output, reference, mask, width, height):
    """Return PNG bytes: the output inside the mask, the reference outside it."""
    from PIL import Image

    try:
        generated = rgb(output, ("PNG",))
        original = rgb(reference, REFERENCE_FORMATS)
        binary = binary_mask(mask)
    except (ValueError, OSError):
        raise GenerationError("edit_mask_invalid") from None
    if not generated.size == original.size == binary.size == (width, height):
        raise GenerationError("edit_mask_invalid")
    return encode(Image.composite(generated, original, binary))


def encode(image):
    """Encode RGB PNG bytes."""
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()
