"""Draw the supplied dragon logo with Unicode block characters.

Every cell takes the block character and the two colours closest to the picture under it, so a
cell shows an edge inside itself. Transparent parts stay the terminal's own background.
"""

import io
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter

from apps.branding.identity import resource

# Samples per cell: 4 across, 8 down (a cell is twice as high as wide).
ACROSS, DOWN = 4, 8
# Below this width the portrait shows only the face, in a circle inside this part of the logo.
SMALL, FACE_BOX = 40, (84, 52, 880, 848)
QUADRANTS = {
    0b1000: "▘",
    0b0100: "▝",
    0b0010: "▖",
    0b0001: "▗",
    0b1100: "▀",
    0b0011: "▄",
    0b1010: "▌",
    0b0101: "▐",
    0b1001: "▚",
    0b0110: "▞",
    0b1110: "▛",
    0b1101: "▜",
    0b1011: "▙",
    0b0111: "▟",
    0b1111: "█",
}
# The dragon head on the ear piece of the logo: where it is, and the ring around it cut away.
EMBLEM_BOX = (793, 429, 859, 503)
EMBLEM_RING = ((61, 0, 66, 9), (59, 62, 66, 74))
EMBLEM_TOP, EMBLEM_BOTTOM = (255, 98, 84), (205, 22, 30)


@lru_cache(maxsize=1)
def glyphs():
    """Each block character with the samples it covers and the ones it leaves."""
    shapes = {}
    for bits, glyph in QUADRANTS.items():
        shapes[glyph] = {
            y * ACROSS + x
            for y in range(DOWN)
            for x in range(ACROSS)
            if bits >> (3 - 2 * (y >= DOWN // 2) - (x >= ACROSS // 2)) & 1
        }
    for rows, glyph in enumerate("▁▂▃▄▅▆▇", 1):
        shapes[glyph] = set(range((DOWN - rows) * ACROSS, DOWN * ACROSS))
    for columns, glyph in ((1, "▎"), (3, "▊")):
        shapes[glyph] = {n for n in range(DOWN * ACROSS) if n % ACROSS < columns}
    every = range(DOWN * ACROSS)
    return [
        (glyph, tuple(on), tuple(n for n in every if n not in on))
        for glyph, on in shapes.items()
    ]


def cells(image, columns, rows):
    """Yield the samples of every cell, row by row."""
    data = image.load()
    for row in range(rows):
        yield [
            [
                data[column * ACROSS + x, row * DOWN + y]
                for y in range(DOWN)
                for x in range(ACROSS)
            ]
            for column in range(columns)
        ]


def mean(samples, chosen):
    """The average colour of some samples."""
    count = len(chosen) or 1
    return tuple(sum(samples[n][c] for n in chosen) / count for c in range(3))


def hexadecimal(colour):
    """An (r, g, b) as the "#rrggbb" of a style."""
    return "#%02x%02x%02x" % tuple(min(255, max(0, round(part))) for part in colour)


def cover(shown):
    """The block character closest to a mask of 0 to 1 samples, a space when it is mostly empty."""
    best, found = sum(value * value for value in shown), " "
    for glyph, on, off in glyphs():
        error = sum((1 - shown[n]) ** 2 for n in on) + sum(shown[n] ** 2 for n in off)
        if error < best - 1e-9:
            best, found = error, glyph
    return found


def picture_cell(samples, opaque):
    """The (character, style) of one cell of the colour picture."""
    if sum(opaque) < len(opaque):
        glyph = cover(opaque)
        if glyph == " ":
            return " ", ""
        on = next(on for name, on, _ in glyphs() if name == glyph)
        visible = [n for n in on if opaque[n]] or on
        return glyph, hexadecimal(mean(samples, visible))
    best = None
    for glyph, on, off in glyphs():
        front, back = mean(samples, on), mean(samples, off)
        # The squared error falls by exactly what the two averages explain.
        gain = len(on) * sum(c * c for c in front) + len(off) * sum(c * c for c in back)
        if best is None or gain > best[0] + 1e-6:
            best = (gain, glyph, front, back if off else None)
    _, glyph, front, back = best
    style = hexadecimal(front)
    return glyph, style if back is None else f"{style} on{hexadecimal(back)}"


def face(image):
    """The face of the logo, cut out as a circle; half the size is enough for so few cells."""
    image = image.crop(FACE_BOX)
    image = image.resize((image.width // 2, image.height // 2), Image.Resampling.BOX)
    circle = Image.new("L", image.size, 0)
    ImageDraw.Draw(circle).ellipse((0, 0, image.width - 1, image.height - 1), fill=255)
    image.putalpha(ImageChops.multiply(image.getchannel("A"), circle))
    return image


@lru_cache(maxsize=4)
def portrait(columns):
    """The logo in colour: lines of styled spans, half as many as ``columns``."""
    image = Image.open(io.BytesIO(resource("logo.png"))).convert("RGBA")
    if columns < SMALL:
        image = face(image)
    rows = columns // 2
    size = (columns * ACROSS, rows * DOWN)
    alpha = image.getchannel("A").resize(size, Image.Resampling.BOX)
    # Dark under the transparent parts, so that no light edge bleeds in.
    colour = Image.new("RGB", image.size, (20, 10, 12))
    colour.paste(image, mask=image.getchannel("A"))
    if columns < SMALL:
        # Fine lines would only be noise in so few cells; the big shapes get clear edges instead.
        colour = colour.filter(ImageFilter.MedianFilter(5))
        colour = colour.resize(size, Image.Resampling.LANCZOS)
        light, *tints = colour.convert("YCbCr").split()
        light = light.filter(ImageFilter.UnsharpMask(3, 80, 0))
        colour = Image.merge("YCbCr", (light, *tints)).convert("RGB")
    else:
        colour = colour.resize(size, Image.Resampling.LANCZOS)
        colour = colour.filter(ImageFilter.UnsharpMask(2, 60, 0))
    colour = ImageEnhance.Color(colour).enhance(1.25)
    colour = ImageEnhance.Contrast(colour).enhance(1.2)
    colour = ImageEnhance.Brightness(colour).enhance(1.15)
    return [
        [
            picture_cell(samples, [value >= 128 for value in shown])
            for samples, shown in zip(*pair)
        ]
        for pair in zip(cells(colour, columns, rows), cells(alpha, columns, rows))
    ]


def emblem_mask():
    """The dragon head alone, white on black, cut to its own edges."""
    image = Image.open(io.BytesIO(resource("logo.png"))).convert("RGB").crop(EMBLEM_BOX)
    red, green, blue = image.split()
    data = zip(red.tobytes(), green.tobytes(), blue.tobytes())
    mask = Image.frombytes(
        "L",
        image.size,
        bytes(min(255, max(0, (r - max(g, b) - 60) * 255 // 90)) for r, g, b in data),
    )
    for box in EMBLEM_RING:
        mask.paste(0, box)
    mask = mask.resize((mask.width * 8, mask.height * 8), Image.Resampling.LANCZOS)
    return mask.crop(mask.point(lambda value: 255 * (value > 128)).getbbox())


@lru_cache(maxsize=4)
def emblem(columns, flat=False):
    """The red dragon head as a compact mark: one colour a cell, so it also works without colours.

    ``flat`` gives every row the brand colour, for terminals without the shades between.
    """
    mask = emblem_mask()
    rows = round(columns * mask.height / mask.width / 2)
    mask = mask.resize((columns * ACROSS, rows * DOWN), Image.Resampling.BOX)
    lines = []
    for number, row in enumerate(cells(mask, columns, rows)):
        part = number / max(rows - 1, 1)
        style = (
            "brand"
            if flat
            else hexadecimal(
                [a + (b - a) * part for a, b in zip(EMBLEM_TOP, EMBLEM_BOTTOM)]
            )
        )
        glyphs_of_row = [cover([value / 255 for value in shown]) for shown in row]
        lines.append(
            [(glyph, "" if glyph == " " else style) for glyph in glyphs_of_row]
        )
    return lines
