"""Colors as the user says them, on every title meant, and readable on their page (ADR-253).

"Chữ tiêu đề màu xanh đậm" became the brightest blue there is, left out the cover, and could not
be read on the dark last page (measured 2026-12-31).
"""

import colorsys
import io
import re

from src.application.services.file_claim_guard import fold

COLOR = (
    r"\b(?:xanh(?: la(?: cay)?| duong| lam| ngoc| bien| da troi)?|do|vang|cam|tim|nau|hong|xam|"
    r"blue|green|red|yellow|orange|purple|brown|pink|gr[ae]y)"
)
DARK = re.compile(COLOR + r" (?:dam|sam)\b|\bdark (?:blue|green|red|brown|purple)\b")
LIGHT = re.compile(COLOR + r" nhat\b|\b(?:light|pale) (?:blue|green|red|yellow|pink)\b")
TITLES = re.compile(r"\b(?:tieu de|title|heading)s?\b")
ONE_PAGE = re.compile(r"\b(?:trang|slide|page) (?:so |thu )?(?:\d|bia|cuoi|dau)")
DARKEST, LIGHTEST, READABLE = 0.25, 0.86, 2.5


def with_lightness(code, change):
    """The color ``code`` with its lightness given by ``change``."""
    parts = [int(code.lstrip("#")[at : at + 2], 16) / 255 for at in (0, 2, 4)]
    hue, light, rich = colorsys.rgb_to_hls(*parts)
    parts = colorsys.hls_to_rgb(hue, change(light), rich)
    return "#" + "".join(f"{round(part * 255):02X}" for part in parts)


def as_shaded(code, said):
    """The color with the shade the message gives it: "xanh đậm", "vàng nhạt"."""
    plain = fold(said)
    dark, light = DARK.search(plain), LIGHT.search(plain)
    if not re.fullmatch(r"#?[0-9A-Fa-f]{6}", str(code)) or bool(dark) == bool(light):
        return code
    if dark:
        return with_lightness(code, lambda held: min(held, DARKEST))
    return with_lightness(code, lambda held: max(held, LIGHTEST))


CONTENT = re.compile(r"\b(?:noi dung|than bai|body|content)\b")


def is_light(shape):
    """Whether the text of a box is white by itself: it stands on a dark plate."""
    for paragraph in shape.text_frame.paragraphs:
        for run in paragraph.runs:
            color = run.font.color
            if color is None or color.type is None:
                return False
            if color.type == 2:
                return color.theme_color in (2, 14)
            return sum(color.rgb) > 600
    return False


def every_text(ops, slides, said):
    """The plan for the text of all pages when it ends after a few and the user names none.

    "Chữ nội dung màu tím đậm" stopped at the second of seven pages, where the plan had as many
    operations as it may (measured 2026-12-31).
    """
    plain = fold(said)
    keep = ("slide", "shape")
    looks = [{k: v for k, v in op.items() if k not in keep} for op in ops]
    if (
        len(ops) < 3
        or any(look != looks[0] for look in looks)
        or looks[0].get("op") != "style_shape"
        or "text" in looks[0]
        or len({op.get("slide") for op in ops}) < 2
        or TITLES.search(plain)
        or ONE_PAGE.search(plain)
    ):
        return ops
    made = []
    for number, slide in enumerate(slides):
        for shape in slide.shapes:
            if not shape.has_text_frame or not shape.text_frame.text.strip():
                continue
            place = shape.placeholder_format.idx if shape.is_placeholder else None
            if (place == 0 and CONTENT.search(plain)) or is_light(shape):
                continue
            label = f"s{shape.shape_id}" if place is None else f"ph{place}"
            made.append({**looks[0], "slide": number, "shape": label})
    return made or ops


def every_title(ops, slides, said):
    """The plan for the titles of all pages when it left out a few and the user names none."""
    plain = fold(said)
    looks = [{k: v for k, v in op.items() if k != "slide"} for op in ops]
    if (
        len(ops) < 2
        or any(look != looks[0] for look in looks)
        or (looks[0].get("op"), looks[0].get("shape")) != ("style_shape", "ph0")
        or not TITLES.search(plain)
        or ONE_PAGE.search(plain)
    ):
        return ops
    return [
        {**looks[0], "slide": number}
        for number, slide in enumerate(slides)
        if slide.shapes.title is not None and slide.shapes.title.text_frame.text.strip()
    ]


def contrast(first, second):
    """The contrast of two luminances, from 1 to 21."""
    high, low = max(first, second), min(first, second)
    return (high + 0.05) / (low + 0.05)


def readable(op, slides, library):
    """A new text color that can be read on its page: the same hue, light or dark."""
    if op.get("op") != "style_shape" or not op.get("color"):
        return op
    number, label = op.get("slide"), str(op.get("shape"))
    if not isinstance(number, int) or not 0 <= number < len(slides) or label != "ph0":
        return op
    slide = slides[number]
    if slide.shapes.title is None or library._is_filled(slide.shapes.title):
        return op
    page = library._luminance(library._page_hex(slide) or "FFFFFF")
    color = str(op["color"]).lstrip("#").upper()
    if contrast(page, library._luminance(color)) >= READABLE:
        return op
    light = LIGHTEST if page < 0.3 else DARKEST
    return {**op, "color": with_lightness(color, lambda held: light)}


def right_colors(ops, suffix, content, said):
    """The plan with the shades the user said; in a deck also complete and readable."""
    keys = ("color", "fill")
    if not any(op.get(key) for op in ops for key in keys):
        return ops
    ops = [
        {**op, **{key: as_shaded(op[key], said) for key in keys if op.get(key)}}
        if str(op.get("op")).startswith("style_") or op.get("op") == "page_color"
        else op
        for op in ops
    ]
    if suffix != "pptx":
        return ops
    import aevra_office
    import pptx

    slides = list(pptx.Presentation(io.BytesIO(content)).slides)
    ops = every_text(every_title(ops, slides, said), slides, said)
    return [readable(op, slides, aevra_office) for op in ops]
