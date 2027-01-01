"""Measure, cut and wrap text in terminal cells.

A line is a list of (text, style) spans; a style is a string of theme tokens ("accent bold").
"""

import re
import unicodedata
from functools import lru_cache

from apps.cli.text import terminal_text

# Spaces that only differ in width or in where a line may break; a terminal shows a plain one.
SPACES = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
# The joiner inside an emoji. Terminals draw the parts side by side, so it is not written.
JOINER = re.compile(
    "(?<=[\u2600-\u27bf\ufe0f\U0001f000-\U0001faff])\u200d"
    "(?=[\u2190-\u2bff\U0001f000-\U0001faff]|$)"
)


def visible(text):
    """Foreign text as the terminal will show it, so that its width can be measured."""
    return terminal_text(JOINER.sub("", SPACES.sub(" ", str(text))))


@lru_cache(maxsize=4096)
def char_width(char):
    """Cells of one character: 0 for marks that combine, 2 for wide ones, else 1."""
    if char.isascii():
        return 1
    if unicodedata.category(char) in {"Mn", "Me", "Cf"}:
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def width(text):
    """Cells a plain text takes on one line."""
    return len(text) if text.isascii() else sum(map(char_width, text))


def clusters(text):
    """Split into characters with the marks that belong to each."""
    found = []
    for char in text:
        if found and char_width(char) == 0:
            found[-1] += char
        else:
            found.append(char)
    return found


def line_width(line):
    """Cells a styled line takes."""
    return sum(width(text) for text, _ in line)


def cut(text, cells):
    """The start of a text that fits, with "…" when something is left out."""
    if width(text) <= cells:
        return text
    kept, used = "", 0
    for part in clusters(text):
        if used + width(part) > cells - 1:
            break
        kept, used = kept + part, used + width(part)
    return kept + "…" if cells > 0 else ""


def cut_line(line, cells):
    """A styled line that fits; the span that crosses the edge ends with "…"."""
    if line_width(line) <= cells:
        return line
    kept, left = [], cells
    for text, style in line:
        if width(text) < left:
            kept.append((text, style))
            left -= width(text)
            continue
        kept.append((cut(text + " " * left, left), style))
        break
    return kept


def pad(line, cells, style=""):
    """Fill a styled line with spaces up to the given width."""
    return [*line, (" " * max(0, cells - line_width(line)), style)]


def words(spans):
    """Yield (spans, cells, is_space) pieces; a word keeps its parts of different styles together."""
    piece, cells = [], 0
    for text, style in spans:
        run = ""
        for part in clusters(text):
            if part == " ":
                if run:
                    piece.append((run, style))
                    run = ""
                if piece:
                    yield piece, cells, False
                piece, cells = [], 0
                yield [(" ", style)], 1, True
            else:
                run += part
                cells += width(part)
        if run:
            piece.append((run, style))
    if piece:
        yield piece, cells, False


def split_word(piece, cells, room):
    """Cut one over-long word into parts; the first takes what is left of its line."""
    line, used = [], 0
    for text, style in piece:
        for part in clusters(text):
            size = width(part)
            if used + size > room and line:
                yield line
                line, used, room = [], 0, cells
            line.append((part, style))
            used += size
    if line:
        yield line


def merge(line):
    """Join neighbours of the same style."""
    joined = []
    for text, style in line:
        if joined and joined[-1][1] == style:
            joined[-1] = (joined[-1][0] + text, style)
        elif text:
            joined.append((text, style))
    return joined


def wrap(spans, cells):
    """Wrap styled text at spaces into lines of at most ``cells``; "\\n" starts a new line."""
    cells = max(cells, 2)
    lines = []
    for row in split_rows(spans):
        line, used, gap = [], 0, []
        wrapped = len(lines)
        for piece, size, space in words(row):
            if space:
                # Spaces at a break vanish; those that indent a line of the text stay.
                if line or len(lines) == wrapped:
                    gap += piece
                continue
            if not line:
                gap = gap[: cells // 2]
            if line and used + len(gap) + size > cells:
                lines.append(line)
                line, used, gap = [], 0, []
            line, used, gap = line + gap, used + len(gap), []
            if used + size <= cells:
                line, used = line + piece, used + size
                continue
            *full, rest = split_word(piece, cells, max(cells - used, 1))
            for part in full:
                lines.append(line + part)
                line = []
            line, used = line + rest, line_width(line + rest)
        lines.append(line)
    return [merge(line) for line in lines]


def split_rows(spans):
    """Split styled text at its line breaks."""
    rows = [[]]
    for text, style in spans:
        first, *rest = text.split("\n")
        rows[-1].append((first, style))
        rows += [[(part, style)] for part in rest]
    return rows
