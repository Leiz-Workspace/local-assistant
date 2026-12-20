"""Shared thresholds and colour rules of the Office hidden-content detector (ADR-222 §12.6 S6).

One detector serves the DOCX, XLSX and PPTX readers. scripts/code_sandbox_lib/aevra_office.py
keeps a copy of the same thresholds for ``ao.inspect``; tests/test_hidden_content.py pins the
two copies equal.
"""

import re

# Finite kinds a reader reports; anything else is never emitted.
KINDS = ("vanish", "low_contrast", "tiny", "zero_size")
# Text and background closer than this WCAG contrast ratio cannot be read.
CONTRAST_MIN = 1.5
# A text fill at least this transparent (percent) is not seen.
ALPHA_HIDDEN_PERCENT = 90
# Characters squeezed to at most this horizontal scale (percent, w:w) cannot be read.
SCALE_MAX_PERCENT = 20
# Text at most this many half-points (4 pt) is hidden; 6 pt is not.
SIZE_MAX_HALF_POINTS = 8
DEFAULT_BACKGROUND = "FFFFFF"
HEX = re.compile(r"[0-9A-Fa-f]{6}")
# WordprocessingML highlight colour names (ST_HighlightColor).
HIGHLIGHTS = {
    "black": "000000",
    "blue": "0000FF",
    "cyan": "00FFFF",
    "green": "00FF00",
    "magenta": "FF00FF",
    "red": "FF0000",
    "yellow": "FFFF00",
    "white": "FFFFFF",
    "darkBlue": "000080",
    "darkCyan": "008080",
    "darkGreen": "008000",
    "darkMagenta": "800080",
    "darkRed": "800000",
    "darkYellow": "808000",
    "darkGray": "808080",
    "lightGray": "C0C0C0",
}


def hex_color(value):
    """An RRGGBB colour (an ARGB value keeps its last six digits), or None for auto/other."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) == 8 and HEX.fullmatch(value[2:]):
        value = value[2:]
    return value.upper() if HEX.fullmatch(value) else None


def luminance(color):
    """WCAG relative luminance of an RRGGBB colour."""
    channels = []
    for start in (0, 2, 4):
        value = int(color[start : start + 2], 16) / 255
        channels.append(
            value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4
        )
    red, green, blue = channels
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(first, second):
    """WCAG contrast ratio of two RRGGBB colours (1.0 to 21.0)."""
    high, low = sorted((luminance(first), luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def low_contrast(text_color, background):
    """True when a known text colour is unreadable on the effective background."""
    color = hex_color(text_color)
    if color is None:
        return False
    return contrast(color, hex_color(background) or DEFAULT_BACKGROUND) < CONTRAST_MIN


def summary(kinds):
    """The audit form of the kinds found: sorted, comma-joined, "-" when none."""
    return ",".join(sorted(set(kinds))) or "-"
