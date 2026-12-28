"""The typed page layout of one official form, checked on the host and again in the sandbox.

A layout is what a document template (document_templates.py) composes from its fixed wording
and the field values: runs of text with their size, emphasis, alignment and spacing, two-column
blocks (the head and the signature block of Vietnamese official documents) and grids. The model
never writes a layout, so every deviation here is a bug and is refused, not repaired.
"""

import unicodedata

from src.application.services.office_plan_contract import (
    MAX_BLOCKS,
    MAX_TABLE_COLUMNS,
    MAX_TABLE_ROWS,
    SHORT_CHARS,
    TEXT_CHARS,
    boolean,
    choice,
    keys,
    number,
    refuse,
    text,
    title_of,
)

ALIGN = ("left", "center", "right", "justify")
PAGE_NUMBERS = (
    "none",
    "top_center",
    "top_center_large",
    "top_center_all",
    "top_right",
    "bottom_center",
)
MAX_ENTRIES = 200
MAX_RUNS = 40
MAX_CELL_LINES = 60
A4_WIDTH_MM, A4_HEIGHT_MM = 210, 297

# Times New Roman advance widths in 1/100 em; accents do not change a letter's width.
WIDTHS = {
    False: {
        25: " .,",
        28: "ijlt:;/",
        33: "frI-()",
        39: "sJ",
        44: "acez",
        50: "bdghknopquvxyđ0123456789–",
        56: "FPS",
        61: "ELTZ",
        67: "BCR",
        72: "wADGHKNOQUVXYĐ",
        78: "m",
        89: "M",
        94: "W",
    },
    True: {
        25: " .,",
        28: "il/",
        33: "fjt:;-()",
        39: "sI",
        44: "cerz",
        50: "agovxyJ0123456789–",
        56: "bdhknpquSđ",
        61: "FP",
        67: "BELTZ",
        72: "wACDNRUVXYĐ",
        78: "GHKOQ",
        83: "m",
        94: "M",
        100: "W",
    },
}
LETTER_WIDTH = {
    bold: {letter: width for width, letters in table.items() for letter in letters}
    for bold, table in WIDTHS.items()
}


def text_width_mm(value, size, bold=False):
    """Estimate how wide one line of Times New Roman text is, for the rules under headings."""
    table = LETTER_WIDTH[bool(bold)]
    total = 0
    for letter in unicodedata.normalize("NFD", value):
        if not unicodedata.combining(letter):
            total += table.get(letter, 60)
    return total / 100 * size * 25.4 / 72


def layout_run(run):
    """Validate one run of text."""
    keys(run, ("text",), ("bold", "italic", "underline"))
    return dict(
        text=text(run["text"], TEXT_CHARS),
        bold=boolean(run.get("bold")),
        italic=boolean(run.get("italic")),
        underline=boolean(run.get("underline")),
    )


def layout_line(line):
    """Validate one paragraph: its runs, size, alignment, indents, spacing and rule."""
    keys(
        line,
        ("type", "runs"),
        (
            "size",
            "align",
            "first_line_mm",
            "left_mm",
            "before_pt",
            "after_pt",
            "spacing",
            "exact_pt",
            "keep_next",
            "rule",
            "level",
            "new_page",
        ),
    )
    if line["type"] != "text":
        refuse()
    runs = line["runs"]
    if type(runs) is not list or len(runs) > MAX_RUNS:
        refuse()
    return dict(
        type="text",
        runs=[layout_run(run) for run in runs],
        size=float(number(line.get("size", 14), 6, 36)),
        align=choice(line.get("align"), ALIGN, "left"),
        first_line_mm=float(number(line.get("first_line_mm", 0), -30, 30)),
        left_mm=float(number(line.get("left_mm", 0), 0, 100)),
        before_pt=float(number(line.get("before_pt", 0), 0, 96)),
        after_pt=float(number(line.get("after_pt", 0), 0, 96)),
        spacing=float(number(line.get("spacing", 1), 0.8, 2)),
        # A fixed line height in points; zero keeps the multiple above.
        exact_pt=float(number(line.get("exact_pt", 0), 0, 40)),
        keep_next=boolean(line.get("keep_next")),
        # The rule under a heading, as a share of the width of the text above it.
        rule=float(number(line.get("rule", 0), 0, 1)),
        # A heading Word lists in its contents and navigation pane; zero is plain text.
        level=int(number(line.get("level", 0), 0, 3)),
        new_page=boolean(line.get("new_page")),
    )


def column_widths(value, columns):
    """Validate the widths of a two-column block or a grid, in millimetres."""
    if type(value) is not list or len(value) != columns:
        refuse()
    clean = [float(number(width, 5, 200)) for width in value]
    if sum(clean) > A4_WIDTH_MM:
        refuse()
    return clean


def layout_block(block):
    """Validate one block of the page."""
    if type(block) is not dict or "type" not in block:
        refuse()
    kind = block["type"]
    if kind == "text":
        return layout_line(block)
    if kind == "columns":
        keys(block, ("type", "widths", "rows"))
        rows = block["rows"]
        if type(rows) is not list or not 1 <= len(rows) <= 3:
            refuse()
        for row in rows:
            if type(row) is not list or len(row) != len(rows[0]):
                refuse()
            if not 2 <= len(row) <= 4:
                refuse()
            for cell in row:
                if type(cell) is not list or not 1 <= len(cell) <= MAX_CELL_LINES:
                    refuse()
        return dict(
            type=kind,
            widths=column_widths(block["widths"], len(rows[0])),
            rows=[
                [[layout_line(line) for line in cell] for cell in row] for row in rows
            ],
        )
    if kind == "grid":
        keys(block, ("type", "widths", "rows"), ("header", "size"))
        rows = block["rows"]
        if type(rows) is not list or not 1 <= len(rows) <= MAX_TABLE_ROWS:
            refuse()
        if type(rows[0]) is not list or not 1 <= len(rows[0]) <= MAX_TABLE_COLUMNS:
            refuse()
        if any(type(row) is not list or len(row) != len(rows[0]) for row in rows):
            refuse()
        return dict(
            type=kind,
            widths=column_widths(block["widths"], len(rows[0])),
            rows=[[text(cell, SHORT_CHARS) for cell in row] for row in rows],
            header=boolean(block.get("header")),
            size=float(number(block.get("size", 12), 6, 24)),
        )
    if kind == "contents":
        # One entry for each heading of the document, in their order (ADR-238).
        keys(block, ("type", "entries"), ("size",))
        entries = block["entries"]
        if type(entries) is not list or not 1 <= len(entries) <= MAX_ENTRIES:
            refuse()
        for entry in entries:
            keys(entry, ("text", "level", "page"))
        return dict(
            type=kind,
            entries=[
                dict(
                    text=text(entry["text"], SHORT_CHARS, empty=False),
                    level=int(number(entry["level"], 1, 3)),
                    # Zero until the pages are known.
                    page=int(number(entry["page"], 0, 9999)),
                )
                for entry in entries
            ],
            size=float(number(block.get("size", 13), 6, 24)),
        )
    if kind == "page_break":
        keys(block, ("type",))
        return dict(type=kind)
    refuse()


def validate_layout(value):
    """Validate a whole layout; refuse any deviation."""
    keys(value, ("title", "margins_mm", "page_numbers", "blocks"))
    margins = value["margins_mm"]
    if type(margins) is not list or len(margins) != 4:
        refuse()
    blocks = value["blocks"]
    if type(blocks) is not list or not 1 <= len(blocks) <= MAX_BLOCKS * 4:
        refuse()
    return dict(
        title=title_of(value["title"]),
        # top, bottom, left, right
        margins_mm=[float(number(margin, 5, 60)) for margin in margins],
        page_numbers=choice(value["page_numbers"], PAGE_NUMBERS, "none"),
        blocks=[layout_block(block) for block in blocks],
    )
