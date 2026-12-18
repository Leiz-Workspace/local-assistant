"""Parse document-OCR model markup (Markdown with HTML tables) into plain text and span-aware tables.

Pure functions only: no I/O, no model calls. The benchmark scorer (ADR-225) and the
OCR-2 engine skeleton share this parser so a table is read the same way in both.
Every input is untrusted model output, so every collection is bounded and a table
past a bound is truncated, never expanded.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

MAX_TABLES = 20
MAX_ROWS = 100
MAX_COLUMNS = 20
MAX_SPAN = 20
MAX_CELL_CHARS = 4096

_TABLE_BLOCK = re.compile(r"<table\b.*?</table\s*>", re.IGNORECASE | re.DOTALL)
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_ANY_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]*\b[^>]*>")
_FENCE = re.compile(r"(?m)^\s*```[A-Za-z0-9_-]*\s*$")
_HEADING = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_EMPHASIS = re.compile(r"(\*\*|__)(.+?)\1")
_SEPARATOR_ROW = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


@dataclass(frozen=True)
class Cell:
    """One table cell with its HTML spans, clamped to [1, MAX_SPAN]."""

    text: str
    rowspan: int = 1
    colspan: int = 1
    header: bool = False


@dataclass
class Table:
    """Rows of span-aware cells in source order."""

    rows: list[list[Cell]] = field(default_factory=list)


def _span(value):
    """Read a rowspan/colspan attribute; anything not a small positive integer is 1."""
    if value is None or not re.fullmatch(r"\s*[0-9]{1,3}\s*", value):
        return 1
    return max(1, min(MAX_SPAN, int(value)))


class _TableParser(HTMLParser):
    """Collect the cells of every top-level <table>; nested tables become cell text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables: list[Table] = []
        self.depth = 0
        self.row: list[Cell] | None = None
        self.cell: dict | None = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "table":
            self.depth += 1
            if self.depth == 1 and len(self.tables) < MAX_TABLES:
                self.tables.append(Table())
            return
        if self.depth != 1 or not self.tables:
            if tag == "br" and self.cell is not None:
                self.cell["parts"].append(" ")
            return
        if tag == "tr":
            self._close_row()
            self.row = []
        elif tag in ("td", "th"):
            self._close_cell()
            if self.row is None:
                self.row = []
            values = dict(attrs)
            self.cell = {
                "parts": [],
                "rowspan": _span(values.get("rowspan")),
                "colspan": _span(values.get("colspan")),
                "header": tag == "th",
            }
        elif tag == "br" and self.cell is not None:
            self.cell["parts"].append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "table":
            if self.depth == 1:
                self._close_row()
            self.depth = max(0, self.depth - 1)
            return
        if self.depth != 1:
            return
        if tag in ("td", "th"):
            self._close_cell()
        elif tag == "tr":
            self._close_row()

    def handle_data(self, data):
        if self.cell is not None:
            self.cell["parts"].append(data)

    def _close_cell(self):
        if self.cell is None:
            return
        text = re.sub(r"\s+", " ", "".join(self.cell["parts"])).strip()
        if self.row is not None and len(self.row) < MAX_COLUMNS:
            self.row.append(
                Cell(
                    text=text[:MAX_CELL_CHARS],
                    rowspan=self.cell["rowspan"],
                    colspan=self.cell["colspan"],
                    header=self.cell["header"],
                )
            )
        self.cell = None

    def _close_row(self):
        self._close_cell()
        if self.row is not None and self.tables:
            table = self.tables[-1]
            if self.row and len(table.rows) < MAX_ROWS:
                table.rows.append(self.row)
        self.row = None


def parse_html_tables(text: str) -> list[Table]:
    """Return every top-level HTML table in text (bounded); a truncated table keeps its read rows."""
    parser = _TableParser()
    try:
        parser.feed(text)
        parser.close()
    except (AssertionError, ValueError):
        pass
    parser._close_row()
    return [table for table in parser.tables if table.rows]


def parse_pipe_tables(text: str) -> list[Table]:
    """Return Markdown pipe tables: consecutive lines holding '|', separator rows dropped."""
    tables, current = [], []
    for line in text.splitlines() + [""]:
        if "|" in line and line.strip():
            if not _SEPARATOR_ROW.match(line):
                cells = [part.strip() for part in line.strip().strip("|").split("|")]
                current.append(
                    [Cell(text=cell[:MAX_CELL_CHARS]) for cell in cells[:MAX_COLUMNS]]
                )
            continue
        if current:
            tables.append(Table(rows=current[:MAX_ROWS]))
            current = []
        if len(tables) >= MAX_TABLES:
            break
    return tables


def expand_grid(table: Table) -> list[list[str]]:
    """Place spanned cells on a dense grid; a spanned position repeats nothing and holds ''.

    The top-left position of a spanned cell holds its text, so a row-major read of the
    grid keeps every cell text exactly once.
    """
    grid: dict[tuple[int, int], str] = {}
    width = 0
    for r, row in enumerate(table.rows[:MAX_ROWS]):
        c = 0
        for cell in row:
            while (r, c) in grid:
                c += 1
            for dr in range(cell.rowspan):
                for dc in range(cell.colspan):
                    if r + dr < MAX_ROWS and c + dc < MAX_COLUMNS:
                        grid[(r + dr, c + dc)] = cell.text if (dr, dc) == (0, 0) else ""
            c += cell.colspan
            width = max(width, min(c, MAX_COLUMNS))
    height = min(MAX_ROWS, max((r for r, _ in grid), default=-1) + 1)
    return [[grid.get((r, c), "") for c in range(width)] for r in range(height)]


def table_text(table: Table) -> str:
    """Return a table as text: one line per row, cells joined by single spaces."""
    lines = []
    for row in table.rows:
        cells = [cell.text for cell in row if cell.text]
        if cells:
            lines.append(" ".join(cells))
    return "\n".join(lines)


def markdown_to_text(markup: str) -> str:
    """Flatten model Markdown/HTML to reading-order text; tables become one line per row."""
    pieces, last = [], 0
    for match in _TABLE_BLOCK.finditer(markup):
        pieces.append(markup[last : match.start()])
        tables = parse_html_tables(match.group(0))
        pieces.append("\n" + "\n".join(table_text(t) for t in tables) + "\n")
        last = match.end()
    pieces.append(markup[last:])
    text = "".join(pieces)
    text = _IMG_TAG.sub(" ", text)
    text = _ANY_TAG.sub(" ", text)
    text = _FENCE.sub("", text)
    text = _HEADING.sub("", text)
    text = _EMPHASIS.sub(r"\2", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def count_images(markup: str) -> int:
    """Count <img> placeholders the model emitted for figures."""
    return len(_IMG_TAG.findall(markup))
