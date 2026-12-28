"""Designs of the slide decks: load them, check them and give one another color (ADR-236).

A design (configs/deck_designs/*.json) is data: ten theme colors, the boxes of the title and the
text, and plain shapes drawn behind them. The worker only draws what passed ``check_design``, so
a design can later come from another store without new code.

Positions are percentages of the slide: ``[left, top, width, height]``.
"""

import colorsys
import functools
import json
import logging
import re
from pathlib import Path

LOGGER = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[3] / "configs/deck_designs"
# The look of every deck before this library; it has no data (deck_style.style_deck).
CLASSIC = "co-dien"
EDITIONS = ("ca_nhan", "hanh_chinh")
COLORS = ("dk1", "lt1", "dk2", "lt2", *(f"accent{number}" for number in range(1, 7)))
SHAPES = (
    "rect",
    "roundRect",
    "ellipse",
    "triangle",
    "rtTriangle",
    "parallelogram",
    "diamond",
    "hexagon",
    "donut",
    "blockArc",
    "wave",
    "star4",
    "star5",
    "teardrop",
    "round2SameRect",
    "flowChartDelay",
    "chevron",
    "cloud",
    "heart",
)
MARKS = ("bar", "side", "number", "none")
MOST_SHAPES = 60
# Hue in degrees and strength of the colors a user can ask for.
GOLD, TEAL = 40, 190
TINTS = {
    "xanh_duong": (212, 1.0),
    "xanh_ngoc": (178, 0.9),
    "xanh_la": (142, 0.8),
    "vang": (43, 1.1),
    "cam": (24, 1.1),
    "do": (358, 1.0),
    "hong": (334, 0.9),
    "tim": (268, 0.8),
    "nau": (26, 0.5),
    "xam": (215, 0.15),
}


class DesignError(ValueError):
    """A design that does not follow the format."""


def require(condition, message):
    """Raise when a design breaks a rule of the format."""
    if not condition:
        raise DesignError(message)


def check_box(box, where):
    """Four percentages; decoration may run past the edge, by at most one slide."""
    require(isinstance(box, list) and len(box) == 4, f"{where}: box")
    for value in box:
        require(type(value) in (int, float) and -100 <= value <= 200, f"{where}: box")
    require(box[2] > 0 and box[3] > 0, f"{where}: empty box")


def check_text_box(box, where):
    """A box that holds text stays on the slide."""
    check_box(box, where)
    inside = min(box) >= 0 and box[0] + box[2] <= 100 and box[1] + box[3] <= 100
    require(inside, f"{where}: text outside the slide")


def check_color(value, where, empty=False):
    require(value in COLORS or (empty and value is None), f"{where}: color {value!r}")


def check_shape(shape, where):
    """One decoration: a known outline, a box, theme colors and bounded extras."""
    known = {"shape", "at", "fill", "line", "width", "alpha", "turn", "flip", "adjust"}
    require(isinstance(shape, dict) and set(shape) <= known, f"{where}: keys")
    require(shape.get("shape") in SHAPES, f"{where}: shape")
    check_box(shape.get("at"), where)
    check_color(shape.get("fill"), where, empty=True)
    check_color(shape.get("line"), where, empty=True)
    require(shape.get("fill") or shape.get("line"), f"{where}: invisible")
    for key, low, high in (("width", 0.25, 20), ("alpha", 1, 100), ("turn", -360, 360)):
        value = shape.get(key, low)
        require(type(value) in (int, float) and low <= value <= high, f"{where}: {key}")
    require(shape.get("flip", "h") in ("h", "v"), f"{where}: flip")
    adjust = shape.get("adjust", [])
    sound = isinstance(adjust, list) and len(adjust) <= 4
    require(sound and all(type(value) is int for value in adjust), f"{where}: adjust")


def check_page(page, where, second):
    """A cover, a page or a split page: background, two text boxes, colors and shapes."""
    known = {"background", "title", second, "title_color", "text_color", "align"}
    require(isinstance(page, dict), f"{where}: missing")
    require(set(page) <= known | {"shapes"}, f"{where}: keys")
    check_color(page.get("background"), where)
    check_color(page.get("title_color"), where)
    check_color(page.get("text_color"), where)
    require(page.get("align", "l") in ("l", "ctr"), f"{where}: align")
    check_text_box(page.get("title"), where)
    check_text_box(page.get(second), where)
    shapes = page.get("shapes", [])
    require(isinstance(shapes, list) and len(shapes) <= MOST_SHAPES, f"{where}: shapes")
    for number, shape in enumerate(shapes):
        check_shape(shape, f"{where} shape {number}")


def check_design(design):
    """Return the design when it follows the format, else raise DesignError."""
    known = {"id", "name", "look", "for", "editions", "colors", "dark", "tint_paper"}
    known |= {"cover", "page", "split", "card"}
    require(isinstance(design, dict) and set(design) <= known, "design: keys")
    where = str(design.get("id"))
    require(re.fullmatch(r"[a-z0-9-]{2,40}", where), "design: id")
    for key in ("name", "look", "for"):
        value = design.get(key)
        require(isinstance(value, str) and 0 < len(value) <= 300, f"{where}: {key}")
    editions = design.get("editions")
    sound = isinstance(editions, list) and editions and set(editions) <= set(EDITIONS)
    require(sound, f"{where}: editions")
    colors = design.get("colors")
    require(isinstance(colors, dict) and set(colors) == set(COLORS), f"{where}: colors")
    for value in colors.values():
        require(
            isinstance(value, str) and re.fullmatch(r"[0-9A-F]{6}", value),
            f"{where}: color",
        )
    check_page(design.get("cover"), f"{where} cover", "subtitle")
    check_page(design.get("page"), f"{where} page", "body")
    check_page(design.get("split"), f"{where} split", "body")
    card = design.get("card")
    require(isinstance(card, dict), f"{where}: card")
    require(set(card) == {"shape", "fill", "line", "mark"}, f"{where}: card keys")
    require(card["shape"] in ("rect", "roundRect", "round2SameRect"), f"{where}: card")
    require(card["mark"] in MARKS, f"{where}: card mark")
    check_color(card["fill"], where)
    check_color(card["line"], where, empty=True)
    return design


@functools.lru_cache(maxsize=4)
def library(root=ROOT):
    """Every design of the folder by id, in the order of the files."""
    designs = {}
    for path in sorted(Path(root).glob("*.json")):
        for design in json.loads(path.read_text(encoding="utf-8"))["designs"]:
            check_design(design)
            require(design["id"] not in designs, f"{design['id']}: twice")
            require(design["id"] != CLASSIC, f"{CLASSIC} has no data")
            designs[design["id"]] = design
    LOGGER.info("deck_designs_loaded count=%d", len(designs))
    return designs


def of_edition(designs, edition=None):
    """The designs that an edition of the app may use; without an edition, all of them."""
    return {
        key: design
        for key, design in designs.items()
        if edition is None or edition in design["editions"]
    }


# ---------------------------------------------------------------------------------------------
# Colors.


def channels(color):
    """The three channels of "RRGGBB" between 0 and 1."""
    return [int(color[place : place + 2], 16) / 255 for place in (0, 2, 4)]


def luminance(color):
    """Relative luminance of a color (WCAG 2.2)."""
    parts = [
        value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        for value in channels(color)
    ]
    return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]


def contrast(first, second):
    """Contrast ratio of two colors, from 1 to 21."""
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def ink(colors, fill):
    """The name of the text color that is easier to read on a fill."""
    return max(("dk1", "lt1"), key=lambda name: contrast(colors[name], colors[fill]))


def shade(hue, saturation, lightness):
    """A color from hue in degrees, saturation and lightness between 0 and 1."""
    parts = colorsys.hls_to_rgb(hue % 360 / 360, lightness, min(max(saturation, 0), 1))
    return "".join(f"{round(value * 255):02X}" for value in parts)


def readable(hue, saturation, lightness, paper, ratio):
    """The shade, moved away from the paper until its contrast is enough."""
    step = -0.02 if luminance(paper) > 0.4 else 0.02
    color = shade(hue, saturation, lightness)
    while contrast(color, paper) < ratio and 0.05 < lightness < 0.95:
        lightness += step
        color = shade(hue, saturation, lightness)
    return color


def tinted(design, tint):
    """The design in a color the user asked for; its shapes and boxes stay."""
    if tint not in TINTS:
        return design
    hue, strength = TINTS[tint]
    colors, dark = dict(design["colors"]), design.get("dark", False)
    if dark:
        colors["lt1"] = shade(hue, 0.45 * strength, 0.1)
        colors["lt2"] = shade(hue, 0.38 * strength, 0.19)
    else:
        if design.get("tint_paper"):
            colors["lt1"] = shade(hue, 0.5 * strength, 0.97)
        colors["lt2"] = shade(hue, 0.55 * strength, 0.93)
    paper = colors["lt1"]
    colors["dk2"] = readable(hue, 0.6 * strength, 0.85 if dark else 0.2, paper, 7)
    main = (0.72 if dark else 0.64) * strength
    colors["accent1"] = readable(hue, main, 0.62 if dark else 0.42, paper, 4.5)
    # Gold goes with every color but the ones beside it, which get teal.
    second = GOLD if abs((hue - GOLD + 180) % 360 - 180) > 35 else TEAL
    colors["accent2"] = shade(second, 0.7, 0.58)
    colors["accent3"] = shade(hue + 28, 0.5 * strength, 0.55)
    colors["accent4"] = shade(hue - 28, 0.5 * strength, 0.6)
    colors["accent5"] = shade(hue, 0.45 * strength, 0.68)
    colors["accent6"] = shade(second, 0.5, 0.42)
    return {**design, "colors": colors}
