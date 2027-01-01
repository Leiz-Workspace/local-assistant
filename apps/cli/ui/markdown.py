"""Render the Markdown of an answer as styled terminal lines, block by block.

A longer text never changes the blocks before its last one, so a stream can print finished
blocks for good and draw only the last one again.
"""

import re
from dataclasses import dataclass

from apps.cli.ui.cells import line_width, merge, pad, visible, width, wrap
from apps.cli.ui.formula import plain_math
from apps.cli.ui.highlight import highlight

FENCE = re.compile(r"^(\s*)(`{3,}|~{3,})\s*([\w+#.-]*)")
# A closing run of "#" needs a space before it: "C#" keeps its sign.
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)(?:(?<=\s)#+)?\s*$")
RULE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
ITEM = re.compile(r"^(\s*)([-*+•]|\d{1,4}[.)])\s+(.*)$")
TASK = re.compile(r"^\[([ xX])\]\s+")
QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
DELIMITER = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
# A formula on lines of its own begins with one of these and ends with the other sign.
FORMULA = re.compile(r"^\s*(\$\$|\\\[)(.*)$")
FORMULA_END = {"$$": "$$", "\\[": "\\]"}
INLINE = re.compile(
    r"(?P<code>(?P<ticks>`+)(?P<coded>.+?)(?P=ticks)(?!`))"
    r"|(?P<image>!\[(?P<alt>[^\]]*)\]\((?P<src>[^)\s]+)[^)]*\))"
    r"|(?P<link>\[(?P<label>(?:[^\[\]]|\[[^\[\]]*\])+)\]\((?P<href>[^)\s]+)[^)]*\))"
    r"|(?P<url><?https?://[^\s<>]+[^\s<>.,;:!?)\]}'\"]>?)"
    r"|(?P<strong>\*\*(?=\S)(?P<bold>.+?)(?<=\S)\*\*(?!\*)"
    r"|(?<!\w)__(?=\S)(?P<heavy>.+?)(?<=\S)__(?!\w))"
    r"|(?P<strike>~~(?=\S)(?P<struck>.+?)(?<=\S)~~)"
    r"|(?P<em>(?<![\w*])(?P<one>[*_])(?=[^\s*_])(?P<slanted>(?:(?!(?P=one)).)*?\S)(?P=one)(?![\w*]))"
    r"|(?P<escaped>\\(?P<char>[\\`*_{}\[\]()#+\-.!|~>$]))"
    r"|(?P<break><br\s*/?>)"
)
MAX_TAB = 4
PROSE_CELLS = 110


@dataclass
class Block:
    """One piece of an answer that is printed as a whole; ``gap`` asks for an empty line before it."""

    kind: str
    gap: bool = True
    text: str = ""
    level: int = 0
    marker: str = ""
    rows: tuple = ()
    aligns: tuple = ()


def clean(text):
    """Model text with plain line ends and tabs, and every control character made visible."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return visible(text).expandtabs(MAX_TAB)


def table_cells(line):
    """The cells of one table row; an escaped or quoted bar stays in its cell."""
    line = line.strip()
    line = line[1:] if line.startswith("|") else line
    line = line[:-1] if line.endswith("|") and not line.endswith("\\|") else line
    parts, current, code = [], "", False
    for index, char in enumerate(line):
        if char == "`":
            code = not code
        if char == "|" and not code and line[index - 1 : index] != "\\":
            parts.append(current)
            current = ""
        else:
            current += char
    return [part.replace("\\|", "|").strip() for part in [*parts, current]]


def alignment(cell):
    """The side a delimiter cell asks for."""
    if cell.startswith(":") and cell.endswith(":"):
        return "center"
    return "right" if cell.endswith(":") else "left"


def starts_block(line):
    """Whether a line ends the paragraph before it."""
    return bool(
        FENCE.match(line)
        or HEADING.match(line)
        or RULE.match(line)
        or ITEM.match(line)
        or QUOTE.match(line)
    )


def opens_formula(line):
    """The end sign of a formula that begins on this line and goes on below, or None."""
    match = FORMULA.match(line)
    end = FORMULA_END[match[1]] if match else None
    return end if match and end not in match[2] else None


class Parser:
    """Split cleaned Markdown into blocks."""

    def __init__(self, lines):
        """Read the lines of a text; the last block may be unfinished."""
        self.lines = lines
        self.at, self.blank, self.blocks = 0, True, []
        self.indents = []

    def add(self, kind, *, tight=False, **values):
        """Append a block; only neighbours of a list stay together without an empty line."""
        gap = bool(self.blocks) and not tight
        self.blocks.append(Block(kind, gap, **values))
        self.blank = False

    def parse(self):
        """Return every block of the text."""
        while self.at < len(self.lines):
            line = self.lines[self.at]
            if not line.strip():
                self.blank, self.at = True, self.at + 1
            elif fence := FENCE.match(line):
                self.code(fence)
            elif heading := HEADING.match(line):
                self.add("heading", text=heading[2].strip(), level=len(heading[1]))
                self.at += 1
            elif RULE.match(line):
                self.add("rule")
                self.at += 1
            elif item := ITEM.match(line):
                self.item(item)
            elif QUOTE.match(line):
                self.quote()
            elif self.is_table():
                self.table()
            elif opens_formula(line):
                self.formula()
            else:
                self.paragraph()
        return self.blocks

    def code(self, fence):
        """A fenced block: a head, one block for each line, a tail."""
        indent, mark, language = len(fence[1]), fence[2], fence[3]
        self.add("code-head", text=language)
        self.at += 1
        while self.at < len(self.lines):
            line = self.lines[self.at]
            self.at += 1
            stripped = line.strip()
            if stripped.startswith(mark) and not stripped.strip(mark[0]):
                self.add("code-tail", tight=True)
                return
            # The empty end of an open fence is not a line of code yet.
            if self.at == len(self.lines) and not stripped:
                break
            lead = len(line) - len(line.lstrip(" "))
            self.add(
                "code-line", tight=True, text=line[min(indent, lead) :], marker=language
            )

    def item(self, match):
        """One list item with its continuation lines; nested items follow as items of their own."""
        near = bool(self.blocks) and self.blocks[-1].kind == "item"
        depth = self.depth(len(match[1]), near)
        marker, text = match[2], [match[3]]
        tight = near and (not self.blank or self.blocks[-1].level != depth or depth > 0)
        self.at += 1
        while self.at < len(self.lines):
            line = self.lines[self.at]
            if not line.strip() or starts_block(line):
                break
            text.append(line.strip())
            self.at += 1
        self.add("item", tight=tight, text="\n".join(text), level=depth, marker=marker)

    def depth(self, indent, near):
        """How deep an item is nested: by the items above it, since models indent by 2, 3 or 4."""
        if not near:
            self.indents = [0] if indent >= 2 else []
        while self.indents and self.indents[-1] + 1 >= indent:
            self.indents.pop()
        self.indents.append(indent)
        return min(len(self.indents) - 1, 6)

    def quote(self):
        """The neighbouring lines of one quotation."""
        text = []
        while self.at < len(self.lines) and (match := QUOTE.match(self.lines[self.at])):
            text.append(match[1])
            self.at += 1
        self.add("quote", text="\n".join(text))

    def is_table(self):
        """Whether a header row with its delimiter row starts here."""
        if self.at + 1 >= len(self.lines) or "|" not in self.lines[self.at]:
            return False
        below = self.lines[self.at + 1]
        return bool(DELIMITER.match(below)) and len(table_cells(below)) == len(
            table_cells(self.lines[self.at])
        )

    def table(self):
        """A table with every row as long as its header."""
        head = table_cells(self.lines[self.at])
        aligns = tuple(map(alignment, table_cells(self.lines[self.at + 1])))
        rows = [head]
        self.at += 2
        while self.at < len(self.lines) and "|" in self.lines[self.at]:
            row = table_cells(self.lines[self.at])[: len(head)]
            rows.append(row + [""] * (len(head) - len(row)))
            self.at += 1
        self.add("table", rows=tuple(map(tuple, rows)), aligns=aligns)

    def formula(self):
        """A formula on several lines, which may look like list items, as one paragraph."""
        end, last = opens_formula(self.lines[self.at]), self.at + 1
        while last < len(self.lines) and self.lines[last].strip():
            if end in self.lines[last]:
                break
            last += 1
        else:
            if last < len(self.lines) - 1:
                # An empty line before the end sign: no formula after all.
                self.paragraph()
                return
        text = " ".join(line.strip() for line in self.lines[self.at : last + 1])
        self.at = last + 1
        self.add("paragraph", text=text.strip())

    def paragraph(self):
        """Lines up to an empty one or the start of another block."""
        text = [self.lines[self.at].strip()]
        self.at += 1
        while self.at < len(self.lines):
            line = self.lines[self.at]
            if (
                not line.strip()
                or starts_block(line)
                or opens_formula(line)
                or self.is_table()
            ):
                break
            text.append(line.strip())
            self.at += 1
        self.add("paragraph", text="\n".join(text))


def parse(text):
    """Return the blocks of a Markdown text."""
    return Parser(clean(text).split("\n")).parse()


def parse_growing(text):
    """Return the blocks of a text that still grows and how many of them are final.

    The line being written may become anything: "---" a rule or the second row of a table. So the
    final blocks are those before the last one of the finished lines alone.
    """
    lines = clean(text).split("\n")
    blocks = Parser(lines).parse()
    finished = Parser([*lines[:-1], ""]).parse() if lines[-1] else blocks
    return blocks, max(len(finished) - 1, 0)


def styled(text, style=""):
    """The spans of inline Markdown, each with ``style`` added."""
    return merge(spans(plain_math(text), style))


def joined(*styles):
    """Several styles as one."""
    return " ".join(style for style in styles if style)


def spans(text, style):
    """Split inline Markdown into styled parts, nested ones included."""
    found, last = [], 0
    for match in INLINE.finditer(text):
        found.append((text[last : match.start()], style))
        last = match.end()
        kind = match.lastgroup
        if match["code"]:
            found.append(
                (match["coded"].strip() or match["coded"], joined("code", style))
            )
        elif match["image"]:
            found.append(
                (f"[ảnh: {match['alt'] or match['src']}]", joined("muted", style))
            )
        elif match["link"]:
            found += link(match["label"], match["href"], style)
        elif match["url"]:
            found.append((match["url"].strip("<>"), joined("link underline", style)))
        elif match["strong"]:
            found += spans(match["bold"] or match["heavy"], joined("bold", style))
        elif match["strike"]:
            found += spans(match["struck"], joined("strike", style))
        elif match["em"]:
            found += spans(match["slanted"], joined("italic", style))
        elif match["escaped"]:
            found.append((match["char"], style))
        elif kind is not None:
            found.append(("\n", style))
    found.append((text[last:], style))
    return [part for part in found if part[0]]


def link(label, href, style):
    """A link as its label and, when that says something else, its address."""
    shown = spans(label, joined("link underline", style))
    if label.strip() in {
        href,
        href.removeprefix("https://"),
        href.removeprefix("mailto:"),
    }:
        return shown
    return [*shown, (f" ({href})", joined("muted", style))]


def render(block, cells):
    """The lines of one block at a width, without the empty line before it."""
    return RENDER[block.kind](block, cells)


def render_heading(block, cells):
    """A heading: the first two levels in the accent colour, the others bold."""
    style = "accent bold" if block.level <= 2 else "bold"
    return wrap(styled(block.text, style), min(cells, PROSE_CELLS))


def render_paragraph(block, cells):
    """Wrapped text."""
    return wrap(styled(block.text), min(cells, PROSE_CELLS))


def render_item(block, cells):
    """A list item whose later lines stand under its text."""
    text, style, marker = block.text, "", block.marker
    if task := TASK.match(text):
        text, done = text[task.end() :], task[1] != " "
        marker, style = ("✓", "ok") if done else ("○", "muted")
    elif marker in "-*+•":
        marker, style = ("•", "◦", "▪")[min(block.level, 2)], "accent"
    else:
        style = "accent"
    lead = " " * (2 * block.level)
    room = min(cells, PROSE_CELLS) - len(lead) - width(marker) - 1
    first, *rest = wrap(styled(text), room)
    under = lead + " " * (width(marker) + 1)
    return [
        [(lead, ""), (marker, style), (" ", ""), *first],
        *([(under, ""), *line] for line in rest),
    ]


def render_quote(block, cells):
    """A quotation behind a bar."""
    lines = wrap(styled(block.text, "muted italic"), min(cells, PROSE_CELLS) - 2)
    return [[("▎ ", "accent"), *line] for line in lines]


def render_rule(block, cells):
    """A horizontal line."""
    return [[("─" * min(cells, PROSE_CELLS), "faint")]]


def code_line(spans_of_line, cells):
    """One row of a code block: tinted where the background is known, a bar on its left."""
    return pad([("▎ ", "faint surface"), *spans_of_line], cells, "surface")


def render_code_head(block, cells):
    """The top of a code block with its language."""
    return [code_line([(block.text or "code", "muted surface")], cells)]


def render_code_line(block, cells):
    """One line of code; a long one goes on in the next row, without losing characters."""
    parts = highlight(block.text, block.marker, "surface")
    rows, row, used = [], [], 0
    for text, style in parts:
        for char in text:
            size = width(char)
            if used + size > cells - 2 and row:
                rows.append(row)
                row, used = [], 0
            row.append((char, style))
            used += size
    return [code_line(merge(line), cells) for line in [*rows, row]]


def render_code_tail(block, cells):
    """Nothing: the lines themselves show where the code ends."""
    return []


def column_widths(rows, room):
    """Cells of each column: as wide as its content, the widest ones cut down to fit the room."""
    natural = [max(line_width(cell) for cell in column) for column in zip(*rows)]
    natural = [max(size, 1) for size in natural]
    if sum(natural) <= room:
        return natural
    sizes, left, open_columns = [0] * len(natural), room, set(range(len(natural)))
    while open_columns:
        share = left // len(open_columns)
        small = [n for n in open_columns if natural[n] <= share]
        if not small:
            for place, number in enumerate(sorted(open_columns)):
                sizes[number] = share + (place < left % len(open_columns))
            break
        for number in small:
            sizes[number] = natural[number]
            left -= natural[number]
            open_columns.remove(number)
    return sizes


def aligned(line, cells, side):
    """A cell's line with its spaces on the asked side."""
    free = cells - line_width(line)
    before = free if side == "right" else free // 2 if side == "center" else 0
    return [(" " * before, ""), *line, (" " * (free - before), "")]


def render_table(block, cells):
    """A table with box lines; one that is too narrow for its columns becomes a list of records."""
    count = len(block.aligns)
    room = cells - 3 * count - 1
    head = [styled(cell.replace("<br>", " "), "bold") for cell in block.rows[0]]
    body = [[styled(cell) for cell in row] for row in block.rows[1:]]
    if room < 6 * count:
        return render_records(head, body, cells)
    # A break inside a cell counts as the widest of its lines once wrapped.
    sizes = column_widths([head, *body], room)
    wrapped = [
        [wrap(cell, sizes[n]) for n, cell in enumerate(row)] for row in [head, *body]
    ]
    tall = any(len(cell) > 1 for row in wrapped[1:] for cell in row)

    def edge(left, middle, right):
        """One horizontal line of the box."""
        return [
            (left + middle.join("─" * (size + 2) for size in sizes) + right, "border")
        ]

    lines = [edge("╭", "┬", "╮")]
    for number, row in enumerate(wrapped):
        if number == 1 or (number > 1 and tall):
            lines.append(edge("├", "┼", "┤"))
        for part in range(max(map(len, row))):
            line = [("│", "border")]
            for column, cell in enumerate(row):
                content = cell[part] if part < len(cell) else []
                side = block.aligns[column]
                line += [
                    (" ", ""),
                    *aligned(content, sizes[column], side),
                    (" ", ""),
                    ("│", "border"),
                ]
            lines.append(merge(line))
    return [*lines, edge("╰", "┴", "╯")]


def render_records(head, body, cells):
    """A wide table on a narrow screen: each row as "column: value" lines."""
    lines = []
    for number, row in enumerate(body):
        if number:
            lines.append([("─" * min(cells, 20), "faint")])
        for name, cell in zip(head, row):
            lines += wrap([*name, (": ", "bold"), *cell], cells)
    return lines or [head[0]]


RENDER = {
    "heading": render_heading,
    "paragraph": render_paragraph,
    "item": render_item,
    "quote": render_quote,
    "rule": render_rule,
    "code-head": render_code_head,
    "code-line": render_code_line,
    "code-tail": render_code_tail,
    "table": render_table,
}
