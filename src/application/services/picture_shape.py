"""Turn the shape a user asks for into the size of a new picture (ADR-226 §18).

The image model draws the size it is given, so "ảnh dọc" came back square. Which shape a message
means is read by the chat model (apps/harness/request_intent.py): "đi dọc bờ biển" is a place and
"anh doc sach" someone reading.
"""

import re

from src.application.services.file_claim_guard import fold

STEP = 64
# Words a request for another shape cannot do without; other messages cost no question.
_WORDS = re.compile(
    r"\b(?:doc|dung|ngang|kho|vertical|portrait|landscape|horizontal|wide|tall|banner|panorama|"
    r"wallpaper|thumbnail|(?:hinh|anh) (?:nen|bia)|cover)\b|\d\s?[:x/]\s?\d"
)
_SHARES = {"tall": (3, 4), "wide": (4, 3), "long_tall": (9, 16), "long_wide": (16, 9)}


def mentions_shape(text):
    """Whether a message holds a word that can name the shape of a picture."""
    return _WORDS.search(fold(str(text or ""))) is not None


def shaped_size(size, shape):
    """``size`` in the given shape, never larger than it; only a square is changed."""
    if shape not in _SHARES or size is None or size[0] != size[1]:
        return size
    width, height = _SHARES[shape]
    long = max(width, height)
    return tuple(round(size[0] * side / long / STEP) * STEP for side in (width, height))
