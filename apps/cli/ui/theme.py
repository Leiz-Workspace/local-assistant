"""Colours of the terminal interface, for dark, light and unknown backgrounds and every colour depth."""

import re
from functools import lru_cache

from apps.cli.text import terminal_text

RESET = "\x1b[0m"
ATTRIBUTES = {"bold": "1", "dim": "2", "italic": "3", "underline": "4", "strike": "9"}
# Token -> (dark background, light background, unknown background, 16-colour code). The accent is
# the red of the web page; the middle column set reads on black and on white alike.
PALETTE = {
    "brand": ("#e5383b", "#c21818", "#dd3535", "31"),
    "accent": ("#ff5f5f", "#c21818", "#e03c3c", "31"),
    "ok": ("#7ad39b", "#1f7a46", "#2e9e5b", "32"),
    "warn": ("#e5a54b", "#8a5a00", "#b8791a", "33"),
    "danger": ("#ff8a80", "#b3261e", "#d9534f", "31"),
    "link": ("#8ab4ff", "#2f63c8", "#4a7fe0", "34"),
    "code": ("#ffb3a7", "#a3302a", "#d06a5c", "35"),
    "keyword": ("#ff8fa3", "#b3205a", "#d0508a", "35"),
    "string": ("#9ad6a5", "#1f7a46", "#2e9e5b", "32"),
    "number": ("#f2b26b", "#8a5a00", "#b8791a", "33"),
    "name": ("#8ab4ff", "#2f63c8", "#4a7fe0", "34"),
    "messages": ("#8ab4ff", "#2f63c8", "#4a7fe0", "34"),
    "system": ("#c4a7ff", "#7a4cc2", "#9a70dd", "35"),
    "instructions": ("#f39ac6", "#b8366f", "#d0508a", "35"),
    "memory": ("#7ad39b", "#1f7a46", "#2e9e5b", "32"),
    "skills": ("#e5c07b", "#8a6400", "#b08a20", "33"),
    "tools": ("#56c8d8", "#0d7480", "#1f94a4", "36"),
    "summary": ("#ffa86b", "#b4500f", "#cc6a25", "33"),
    "evidence": ("#b5d86b", "#557012", "#7a9a28", "32"),
}
# Greys are mixed from the real background when the terminal tells it: share of the foreground.
GREYS = {"muted": 0.62, "faint": 0.34, "border": 0.30}
GREY_FALLBACK = {
    "muted": ("#a8a0a6", "#6b5f63", "#858085", "90"),
    "faint": ("#6d666b", "#a79da1", "#858085", "90"),
    "border": ("#6d666b", "#a79da1", "#858085", "90"),
}
SURFACE = 0.08
RGB_REPLY = re.compile(rb"\x1b\]11;rgba?:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)")


def parse_hex(value):
    """Return the (r, g, b) of "#rrggbb"."""
    return tuple(int(value[i : i + 2], 16) for i in (1, 3, 5))


def background_reply(raw):
    """The background colour a terminal reported (OSC 11), or None."""
    match = RGB_REPLY.search(raw)
    if match is None:
        return None
    return tuple(
        int(part, 16) * 255 // (16 ** len(part) - 1) for part in match.groups()
    )


def is_dark(colour):
    """Whether light text belongs on this background."""
    r, g, b = colour
    return 0.299 * r + 0.587 * g + 0.114 * b < 128


def colour_depth(environ):
    """Colours a terminal shows: 24 (true colour), 8 (256), 4 (16) or 0 (none), from its environment."""
    if environ.get("NO_COLOR") or environ.get("TERM") in {None, "", "dumb"}:
        return 0
    term = environ["TERM"]
    if environ.get("COLORTERM") in {"truecolor", "24bit"} or term.endswith("-direct"):
        return 24
    return 8 if "256" in term or term in {"xterm-kitty", "alacritty", "foot"} else 4


def nearest_256(colour):
    """The 256-colour index closest to an (r, g, b)."""
    steps = (0, 95, 135, 175, 215, 255)
    red, green, blue = colour
    if abs(green - blue) <= 32:
        # Rounded apart, green and blue would turn a red or a grey into magenta.
        green = blue = (green + blue) // 2
        colour = (red, green, blue)
    levels = [min(range(6), key=lambda i: abs(steps[i] - part)) for part in colour]
    cube = tuple(steps[i] for i in levels)
    grey = min(23, max(0, (sum(colour) // 3 - 3) // 10))
    shade = 8 + 10 * grey

    def distance(other):
        """Squared distance to the wanted colour."""
        return sum((a - b) ** 2 for a, b in zip(colour, other))

    if distance((shade,) * 3) < distance(cube):
        return 232 + grey
    return 16 + 36 * levels[0] + 6 * levels[1] + levels[2]


class Theme:
    """Turn style tokens into escape codes; the only place of the interface that writes colours."""

    def __init__(self, depth=24, background=None, dark=None):
        """Use the reported background, else a guess of dark or light, else colours for both."""
        self.depth, self.background = depth, background
        self.dark = is_dark(background) if background is not None else dark
        self.column = 2 if self.dark is None else 0 if self.dark else 1
        self.sgr = lru_cache(maxsize=512)(self._sgr)

    @property
    def has_surface(self):
        """Whether tinted blocks can be drawn: only a known background can be tinted."""
        return self.background is not None and self.depth >= 8

    def mix(self, share):
        """The background with some of the foreground in it."""
        front = 255 if self.dark else 0
        return tuple(round(b + (front - b) * share) for b in self.background)

    def number(self, colour, layer):
        """The code of an (r, g, b) as foreground (38) or background (48)."""
        if self.depth == 24:
            return f"{layer};2;{colour[0]};{colour[1]};{colour[2]}"
        return f"{layer};5;{nearest_256(colour)}"

    def colour(self, token):
        """The code of one colour token, or None for no colour."""
        if self.depth == 0:
            return None
        if token == "surface":
            return self.number(self.mix(SURFACE), 48) if self.has_surface else None
        if token.startswith("#"):
            return self.number(parse_hex(token), 38) if self.depth >= 8 else None
        if token.startswith("on#"):
            return self.number(parse_hex(token[2:]), 48) if self.depth >= 8 else None
        if token in GREYS and self.background is not None and self.depth >= 8:
            return self.number(self.mix(GREYS[token]), 38)
        row = GREY_FALLBACK.get(token) or PALETTE[token]
        if self.depth == 4:
            return row[3]
        return self.number(parse_hex(row[self.column]), 38)

    def _sgr(self, style):
        """The escape code of a whole style, "" when it changes nothing."""
        codes = [ATTRIBUTES.get(token) or self.colour(token) for token in style.split()]
        codes = [code for code in codes if code]
        return f"\x1b[{';'.join(codes)}m" if codes else ""

    def paint(self, line):
        """One styled line as terminal text. Every character is escaped here once more, so no text
        that reached a span can carry a control sequence."""
        out = []
        for text, style in line:
            text = terminal_text(text).replace("\n", " ").replace("\t", " ")
            code = self.sgr(style)
            out.append(f"{code}{text}{RESET}" if code and text else text)
        return "".join(out)
