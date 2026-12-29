"""The icons of the slide library as outlines (ADR-247); see scripts/build_deck_icons.py."""

import functools
import json
from pathlib import Path

FILE = Path(__file__).resolve().parents[3] / "configs/deck_icons.json"
# The field every outline is drawn in, in thousandths.
FIELD = 24000
POINTS = {"M": 2, "L": 2, "C": 6, "Q": 4, "Z": 0}


class IconError(ValueError):
    """An outline that does not follow the format."""


@functools.lru_cache(maxsize=2)
def icons(path=FILE):
    """Every icon by name: what it stands for and its outline, checked as it is read."""
    found = json.loads(Path(path).read_text(encoding="utf-8"))["icons"]
    for name, icon in found.items():
        steps = icon["path"]
        sound = bool(icon["use"]) and bool(steps) and steps[0][0] == "M"
        for letter, *values in steps:
            sound = sound and POINTS.get(letter) == len(values)
            sound = sound and all(
                type(value) is int and 0 <= value <= FIELD for value in values
            )
        if not sound:
            raise IconError(name)
    return found


def outline(name):
    """The body of a DrawingML path for one icon."""
    tags = {"M": "moveTo", "L": "lnTo", "C": "cubicBezTo", "Q": "quadBezTo"}
    parts = []
    for letter, *values in icons()[name]["path"]:
        if letter == "Z":
            parts.append("<a:close/>")
            continue
        points = "".join(
            f'<a:pt x="{x}" y="{y}"/>' for x, y in zip(values[::2], values[1::2])
        )
        parts.append(f"<a:{tags[letter]}>{points}</a:{tags[letter]}>")
    return "".join(parts)
