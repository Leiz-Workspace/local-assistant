"""The text being typed: cursor movement, pastes, history and its layout in terminal cells."""

import re
import unicodedata

from apps.cli.ui.cells import JOINER, SPACES, char_width, clusters, width

# A paste of more lines or characters than this is shown as one short label.
PASTE_LINES, PASTE_CHARS = 4, 1200
# Private-use characters stand for the pastes in the text; typed ones are never accepted.
FIRST_PASTE, LAST_PASTE = 0xE000, 0xE0FF
HISTORY = 200
LINE_ENDS = re.compile("[\u0085\u2028\u2029]")


def typed(text):
    """Text that may enter the editor: printable characters, line breaks and joined emoji.

    Text copied from a web page, Word or a PDF has other spaces and line ends; they become plain
    ones, since without them words and numbers would run together.
    """
    text = LINE_ENDS.sub("\n", SPACES.sub(" ", text.replace("\t", "    ")))
    text = unicodedata.normalize("NFC", text)
    joiners = {match.start() for match in JOINER.finditer(text)}
    return "".join(
        char
        for place, char in enumerate(text)
        if char == "\n" or char.isprintable() or place in joiners
    )


def written_out(text, pastes):
    """A text with every paste in place of its mark."""
    return "".join(pastes.get(char, char) for char in text)


class Editor:
    """A small multi-line editor; the cursor stands between two characters."""

    def __init__(self):
        """Start empty."""
        self.text, self.cursor = "", 0
        self.pastes = {}
        # Earlier messages and the draft as (text, pastes): what was typed comes back as typed.
        self.history, self.place, self.draft = [], None, ("", {})
        self.killed = ""

    @property
    def value(self):
        """The whole text with every paste written out."""
        return written_out(self.text, self.pastes)

    def set(self, text):
        """Replace the text and go to its end."""
        self.text, self.cursor = typed(text), 0
        self.cursor = len(self.text)

    def clear(self):
        """Empty the editor and leave the history."""
        self.text, self.cursor, self.place, self.draft = "", 0, None, ("", {})
        self.pastes = {}

    def insert(self, text):
        """Type text at the cursor; a mark that combines joins the letter before it."""
        before = self.text[: self.cursor] + typed(text)
        before = unicodedata.normalize("NFC", before)
        self.text, self.cursor = before + self.text[self.cursor :], len(before)

    def paste(self, text):
        """Insert a paste, a long one as a label that is written out when sent."""
        text = typed(text)
        if text.count("\n") < PASTE_LINES and len(text) <= PASTE_CHARS:
            self.insert(text)
            return
        mark = chr(FIRST_PASTE + len(self.pastes))
        if ord(mark) > LAST_PASTE:
            self.insert(text)
            return
        self.pastes[mark] = text
        self.text = self.text[: self.cursor] + mark + self.text[self.cursor :]
        self.cursor += 1

    def label(self, mark):
        """What a pasted block shows."""
        text = self.pastes[mark]
        lines = text.count("\n") + 1
        size = f"{lines} dòng" if lines > 1 else f"{len(text)} ký tự"
        return f"[dán {size}]"

    def submit(self):
        """Return the text, remember it and empty the editor."""
        value = self.value
        last = written_out(*self.history[-1]) if self.history else None
        if value.strip() and value != last:
            self.history = [*self.history, (self.text, self.pastes)][-HISTORY:]
        self.clear()
        return value

    def remember(self, step):
        """Go to an earlier (-1) or later (+1) message; the draft waits at the end."""
        place = len(self.history) if self.place is None else self.place
        target = place + step
        if not 0 <= target <= len(self.history):
            return
        if self.place is None:
            self.draft = (self.text, self.pastes)
        self.place = target if target < len(self.history) else None
        text, pastes = self.draft if self.place is None else self.history[target]
        self.text, self.cursor, self.pastes = text, len(text), dict(pastes)

    # Movement -----------------------------------------------------------------------------

    def previous(self, place):
        """The position before the character that ends here, its marks included."""
        place -= 1
        while (
            place > 0 and char_width(self.text[place]) == 0 and self.text[place] != "\n"
        ):
            place -= 1
        return max(place, 0)

    def following(self, place):
        """The position after the character that starts here."""
        place += 1
        while (
            place < len(self.text)
            and char_width(self.text[place]) == 0
            and self.text[place] != "\n"
        ):
            place += 1
        return min(place, len(self.text))

    def word_start(self, place):
        """The start of the word before a position."""
        while place > 0 and self.text[place - 1].isspace():
            place -= 1
        while place > 0 and not self.text[place - 1].isspace():
            place -= 1
        return place

    def word_end(self, place):
        """The end of the word after a position."""
        while place < len(self.text) and self.text[place].isspace():
            place += 1
        while place < len(self.text) and not self.text[place].isspace():
            place += 1
        return place

    def line_start(self):
        """The start of the cursor's line."""
        return self.text.rfind("\n", 0, self.cursor) + 1

    def line_end(self):
        """The end of the cursor's line."""
        end = self.text.find("\n", self.cursor)
        return len(self.text) if end < 0 else end

    def erase(self, start, end):
        """Remove a part of the text and remember it for Ctrl+Y."""
        if start == end:
            return
        self.killed = written_out(self.text[start:end], self.pastes)
        self.text, self.cursor = self.text[:start] + self.text[end:], start

    def press(self, name):
        """Apply one editing key; return whether it was one."""
        at, size = self.cursor, len(self.text)
        if name == "left":
            self.cursor = self.previous(at) if at else 0
        elif name == "right":
            self.cursor = self.following(at) if at < size else size
        elif name == "word-left":
            self.cursor = self.word_start(at)
        elif name == "word-right":
            self.cursor = self.word_end(at)
        elif name == "home":
            self.cursor = self.line_start()
        elif name == "end":
            self.cursor = self.line_end()
        elif name == "backspace" and at:
            start = self.previous(at)
            self.text, self.cursor = self.text[:start] + self.text[at:], start
        elif name == "delete" and at < size:
            self.text = self.text[:at] + self.text[self.following(at) :]
        elif name == "ctrl-w":
            self.erase(self.word_start(at), at)
        elif name == "word-delete":
            self.erase(at, self.word_end(at))
        elif name == "ctrl-u":
            self.erase(self.line_start(), at)
        elif name == "ctrl-k":
            end = self.line_end()
            self.erase(at, end if end > at else min(at + 1, size))
        elif name == "ctrl-y":
            self.paste(self.killed)
        elif name == "newline":
            self.insert("\n")
        else:
            return name in {"backspace", "delete"}
        return True

    # Layout -------------------------------------------------------------------------------

    def rows(self, cells):
        """Wrap the text: a list of (start, end) positions, one pair for each row on screen."""
        found, start = [], 0
        for line in self.text.split("\n"):
            found += self.wrap_line(start, line, max(cells, 2))
            start += len(line) + 1
        return found

    def wrap_line(self, start, line, cells):
        """Break one line at spaces where it can."""
        found, first, used, space, place = [], start, 0, None, start
        for part in clusters(line):
            size = self.part_width(part)
            if used + size > cells and place > first:
                end = space if space is not None and space > first else place
                found.append((first, end))
                first, space = end, None
                used = self.span_width(first, place)
            used, place = used + size, place + len(part)
            if part == " ":
                space = place
        return [*found, (first, place)]

    def part_width(self, part):
        """Cells of one character as shown; a paste takes the width of its label."""
        return width(self.label(part)) if part in self.pastes else width(part)

    def span_width(self, start, end):
        """Cells between two positions of one row."""
        return sum(self.part_width(part) for part in clusters(self.text[start:end]))

    def where(self, cells):
        """The row and the cell of the cursor; at the edge it goes to the next row."""
        rows = self.rows(cells)
        for number, (start, end) in enumerate(rows):
            last = number == len(rows) - 1 or rows[number + 1][0] > end
            if start <= self.cursor < end or (self.cursor == end and last):
                return number, self.span_width(start, self.cursor)
        return len(rows) - 1, 0

    def vertical(self, step, cells):
        """Move one row up or down; False at the edge, where the history begins."""
        rows = self.rows(cells)
        row, column = self.where(cells)
        if not 0 <= row + step < len(rows):
            return False
        start, end = rows[row + step]
        place, used = start, 0
        for part in clusters(self.text[start:end]):
            size = self.part_width(part)
            if used + size > column:
                break
            place, used = place + len(part), used + size
        # The end of a wrapped row is the start of the next one, so stay before it.
        if (
            place == end
            and row + step + 1 < len(rows)
            and rows[row + step + 1][0] == end
        ):
            place = self.previous(place)
        self.cursor = place
        return True
