"""Host-side mask compositing and the visible AI label for edited and FLUX 3 images (ADR-227 WP14).

The model never decides which pixels an inpainting edit keeps. With a mask, the host takes the
model's output only where the mask is white (value >= 128) and the first reference everywhere
else, so outside the mask the result equals the reference pixel for pixel (except under the AI
label, which is always painted last). The label uses the same rectangles as media_review and the
video backends (media_safety.label_rects), so painting it twice changes nothing. The PNG also
carries a text chunk saying it is AI-generated; the visible label is the binding one, because a
later re-encode (the media_review worker) may drop the chunk.

All decoding is bounded: references are PNG, JPEG or WEBP already accepted by the upload
normalizer, masks are PNG, every side is checked against the request before any full decode.
"""

import io

from src.application.ports.media_generation import GenerationError
from src.application.services.media_safety import label_rects

MASK_THRESHOLD = 128
# Every image handled here is at most the request size (1024 x 1024) or an upload reference.
MAX_DECODE_PIXELS = 50_000_000
REFERENCE_FORMATS = ("PNG", "JPEG", "WEBP")
AI_TEXT_KEY = "AI-Generated"
AI_TEXT_VALUE = "true"


def open_image(data, formats):
    """Open bytes as one of the given formats, or raise ValueError."""
    from PIL import Image

    if Image.MAX_IMAGE_PIXELS is None or Image.MAX_IMAGE_PIXELS > MAX_DECODE_PIXELS:
        Image.MAX_IMAGE_PIXELS = MAX_DECODE_PIXELS
    try:
        return Image.open(io.BytesIO(data), formats=list(formats))
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError("image_decode") from error


def image_size(data, formats=REFERENCE_FORMATS):
    """Return (width, height) from the header only, or None when it cannot be read."""
    try:
        with open_image(data, formats) as image:
            return image.size
    except ValueError:
        return None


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
        image.load()
        gray = image.convert("L")
    return gray.point(lambda value: 255 if value >= MASK_THRESHOLD else 0)


def rgb(data, formats):
    """Decode bytes to an RGB image."""
    with open_image(data, formats) as image:
        image.load()
        return image.convert("RGB")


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


def paint_label(image):
    """Paint the AI label rectangles onto the image in place and return it."""
    from PIL import ImageDraw

    draw = ImageDraw.Draw(image)
    for (x0, y0, x1, y1), color in label_rects(*image.size):
        draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=tuple(color))
    return image


def encode(image, label=False):
    """Encode RGB PNG bytes; with label, paint the AI label and add the AI text chunk."""
    from PIL.PngImagePlugin import PngInfo

    info = None
    if label:
        paint_label(image)
        info = PngInfo()
        info.add_text(AI_TEXT_KEY, AI_TEXT_VALUE)
    stream = io.BytesIO()
    image.save(stream, format="PNG", pnginfo=info)
    return stream.getvalue()


def label_png(content):
    """Return the PNG with the visible AI label painted and the AI text chunk added."""
    try:
        image = rgb(content, ("PNG",))
    except (ValueError, OSError):
        raise GenerationError("image_output_invalid") from None
    try:
        return encode(image, label=True)
    except ValueError:
        raise GenerationError("image_output_invalid") from None
