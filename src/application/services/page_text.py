"""Join the typed text of a kept file with what was read from its scanned pages and pictures.

Every reader of a kept file goes through ``SavedPages``, so a page looks the same in the chat,
in a file tool and in the index, and one wording says what has not been read.
"""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass

from src.application.services.assistant_prompt import INVISIBLE, QUOTED_LINE
from src.application.services.file_claim_guard import fold

TYPED, READ, UNREAD, UNREADABLE, BLANK = (
    "typed",
    "read",
    "unread",
    "unreadable",
    "blank",
)
# A typed page with a picture on it that nobody has looked at; also the ``why`` of its item.
FIGURE = "figure"
NATIVE_METHOD, MODEL_METHOD = "native_pdf", "local_vlm"
BLANK_TEXT = "(Trang trống.)"
UNREAD_TEXT = "(Trang quét, chưa đọc.)"
FIGURE_TEXT = "(Hình trên trang này chưa được đọc.)"
UNREADABLE_TEXT = "(Trang quét, không đọc được.)"
READ_NOTE = "đọc từ ảnh quét, cần kiểm tra"
MAX_LISTED_RANGES = 12
# How the lines start that the host writes around the text of pages and pictures.
HOST_FRAME = re.compile(
    r"\s*(?:-{3,}\s*\w|\[\s*(?:(?:từ\s+)?trang\s+pdf|hình|thêm|chữ\s+gõ)\b)"
)
HIDDEN_CHARACTERS = re.compile(f"[{INVISIBLE}]")


@dataclass(frozen=True)
class PageUnit:
    """One page as a reader shows it: its text, what the text comes from and its state."""

    number: int
    text: str
    method: str
    state: str


def grouped(numbers):
    """The [first, last] ranges of rising numbers."""
    ranges = []
    for number in numbers:
        if ranges and number == ranges[-1][1] + 1:
            ranges[-1][1] = number
        else:
            ranges.append([number, number])
    return ranges


def number_ranges(numbers):
    """Write rising numbers as ranges, at most a fixed number of them: "1–12, 15"."""
    ranges = grouped(numbers)
    shown = [
        str(first) if first == last else f"{first}–{last}"
        for first, last in ranges[:MAX_LISTED_RANGES]
    ]
    return ", ".join(shown) + (", …" if len(ranges) > MAX_LISTED_RANGES else "")


def pack_numbers(numbers):
    """Write rising numbers in full as plain text that ``unpack_numbers`` reads: "1-38,40"."""
    return ",".join(
        str(first) if first == last else f"{first}-{last}"
        for first, last in grouped(numbers)
    )


def unpack_numbers(text, known):
    """Those of the ``known`` numbers that ``text`` holds; ValueError when it is not one of ours."""
    ranges = [[int(end) for end in part.split("-")] for part in text.split(",")]
    return [n for n in known if any(ends[0] <= n <= ends[-1] for ends in ranges)]


def picture_title(number):
    """The line above the text of a read picture; the host writes it, the file does not hold it."""
    return f"--- Hình {number} ({MODEL_METHOD}) ---"


def quoted(text):
    """Quote every line of a file's text that starts like a line the host writes around it."""
    return "".join(
        QUOTED_LINE + line
        if HOST_FRAME.match(
            unicodedata.normalize("NFC", HIDDEN_CHARACTERS.sub("", line)).casefold()
        )
        else line
        for line in text.splitlines(keepends=True)
    )


def words(text):
    """The words of a text without case, to tell whether another text already holds them."""
    return "".join(
        character if character.isalnum() else " " for character in text.casefold()
    ).split()


def page_body(page):
    """The text of a saved page, with typed letters of the sheet that the reader did not see."""
    text, typed = page["text"].strip(), (page.get("typed") or "").strip()
    if typed and not set(words(typed)) <= set(words(text)):
        return f"{quoted(text)}\n[Chữ gõ trên trang: {quoted(typed)}]"
    return quoted(text)


def marks_of(text):
    """The words of a text for ``one_copy``: codes, dates and amounts stay in one piece."""
    text = re.sub(r"\s*([/-])\s*", r"\1", fold(HIDDEN_CHARACTERS.sub("", text)))
    found = (word.strip(".,:;!?()[]{}|\"'“”‘’*#_\\") for word in text.split())
    return {word for word in found if word}


def one_copy(text, other):
    """``text`` with the lines of ``other`` that add something, for a reader that counts.

    Both are of one page, typed and read from its picture, so most lines stand in both. A line
    adds something when it has a number of its own, or more than every fifth word: fewer are
    misread letters.
    """
    known, more = marks_of(text), []
    for line in other.splitlines():
        found = marks_of(line)
        new = found - known
        if 5 * len(new) > len(found) or any(re.search(r"\d", word) for word in new):
            more.append(line)
    return "\n".join([text.strip(), *more])


class SavedPages:
    """What the page store holds of one kept file."""

    def __init__(self, record, saved):
        """Take the record of the file and its saved pages by number."""
        self.record, self.saved = record, saved
        self.items = {item["n"]: item for item in record["items"]}

    @classmethod
    def of(cls, store, owner, sha256):
        """The saved pages of a kept file, or None when nothing is known of it.

        ``store`` is the artifact store; one without a page store, or whose page store fails,
        leaves every reader with the typed text.
        """
        pages = getattr(store, "pages", None)
        if pages is None:
            return None
        try:
            record = pages.record(owner, sha256)
            if record is None:
                return None
            return cls(record, pages.texts(owner, sha256))
        except Exception:
            return None

    @property
    def recording(self):
        """Whether this is a recording: the head of its transcript tells what is missing."""
        return "seconds" in self.record

    def numbers(self, state):
        """The items of a PDF or an Office file in one state, in reading order."""
        return [number for number in self.items if self.state(number) == state]

    def state(self, number):
        """The state of one item, or None for a page that is none."""
        if number not in self.items:
            return None
        page = self.saved.get(number)
        if page is None or page["state"] == UNREADABLE:
            # The typed text of a page with a figure is there whatever becomes of the picture.
            if self.items[number]["why"] == FIGURE:
                return FIGURE
        return UNREAD if page is None else page["state"]

    def blank(self):
        """The pages of a PDF known to hold nothing, neither letters nor a picture."""
        return self.record.get("blank", [])

    def typed(self, number, text):
        """The typed text of a page, or "" for letters nobody can make out, such as "(cid:12)"."""
        return "" if self.items.get(number, {}).get("why") == "no_text" else text

    def page(self, number, typed):
        """The ``PageUnit`` of a PDF page whose typed text is ``typed``."""
        state = self.state(number)
        if state is None:
            if typed.strip() or number > self.record["surveyed"]:
                return PageUnit(number, typed, NATIVE_METHOD, TYPED)
            return PageUnit(number, BLANK_TEXT, NATIVE_METHOD, BLANK)
        if state == READ:
            return PageUnit(number, page_body(self.saved[number]), MODEL_METHOD, READ)
        if state == FIGURE:
            text = f"{typed.strip()}\n{FIGURE_TEXT}"
            return PageUnit(number, text, NATIVE_METHOD, TYPED)
        told = UNREAD_TEXT if state == UNREAD else UNREADABLE_TEXT
        text = f"{quoted(typed.strip())}\n{told}" if typed.strip() else told
        return PageUnit(number, text, NATIVE_METHOD, state)

    def once(self, number, typed):
        """The text of a read page without the lines that are both typed and in its picture.

        Of a page with a figure the typed text is the exact one, not that over a scan.
        """
        texts = self.saved[number]["text"], typed
        if self.items[number]["why"] == FIGURE:
            texts = typed, self.saved[number]["text"]
        return quoted(one_copy(*texts))

    def at(self, place):
        """The numbers of all pictures at one place of an Office file.

        ``place`` is {"slide": 5}, {"sheet": "Tháng 1"} or None for a Word document.
        """
        return [
            number
            for number, item in self.items.items()
            if (item.get("place") or None) == place
        ]

    def picture(self, number):
        """The lines of one read picture of an Office file, below the title the host gives it."""
        return [picture_title(number), *page_body(self.saved[number]).splitlines()]

    @property
    def waiting(self):
        """The unread items among those that are read without being asked for."""
        from src.infrastructure.page_store import PAGE_LIMIT

        first = [n for n, item in self.items.items() if item["why"] != FIGURE][
            :PAGE_LIMIT
        ]
        return [number for number in first if self.state(number) == UNREAD]

    @property
    def complete(self):
        """Whether the whole file was examined and every page read by itself is settled."""
        return self.record["surveyed"] >= self.record["total"] and not self.waiting

    def only(self, numbers):
        """The same file with no other saved pages than these."""
        kept = {
            number: self.saved[number] for number in numbers if number in self.saved
        }
        return SavedPages(self.record, kept)

    @property
    def digest(self):
        """A SHA-256 over the number, the place and the shown text of every read page."""
        rows = [
            [number, self.items[number].get("place"), page_body(self.saved[number])]
            + ["hidden"] * bool(self.items[number].get("hidden"))
            for number in self.numbers(READ)
        ]
        raw = json.dumps(rows, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def section_place(suffix, number, name):
    """Where the pictures of one section of an Office file are: what ``at`` takes."""
    return {"pptx": {"slide": number}, "xlsx": {"sheet": name}}.get(suffix)


def read_lines(pages, shown=None):
    """The line that says which text was read from a picture; ``shown`` as in unread_lines."""
    if pages.recording:
        return []
    numbers = [n for n in pages.numbers(READ) if shown is None or n in shown]
    if not numbers:
        return []
    unit = "Trang PDF" if pages.record["kind"] == "pdf" else "Hình"
    place = (
        " Chữ trong hình xếp ở cuối tài liệu; không rõ hình nằm ở đoạn nào."
        if pages.record["kind"] == "docx"
        else ""
    )
    return [f"[{unit} {number_ranges(numbers)} ({READ_NOTE}).{place}]"]


def unread_lines(pages, shown=None, *, searched=False):
    """The lines that say which scanned pages or pictures are not in the text.

    ``shown`` limits them to the page numbers a reader was asked for; ``searched`` words them
    for a search. "Trang" is the place in the PDF, not the number printed on the paper.
    """
    if pages.recording:
        return []
    office = pages.record["kind"] != "pdf"
    unit = "hình" if office else "trang PDF"
    lines = []
    for state, told in (
        (UNREAD, "chưa đọc" + (" và chưa tìm" if searched else "")),
        (UNREADABLE, "không đọc được"),
    ):
        numbers = [
            number
            for number in pages.numbers(state)
            if shown is None or number in shown
        ]
        if numbers:
            lines.append(
                f"[{unit.capitalize() if office else 'Trang PDF'} {number_ranges(numbers)} "
                f"(tổng {len(numbers)} {unit}) là ảnh {told}: chữ trong đó không có ở đây.]"
            )
    figures = [n for n in pages.numbers(FIGURE) if shown is None or n in shown]
    if figures:
        lines.append(
            f"[{len(figures)} trang có hình chưa được đọc (trang PDF {number_ranges(figures)}): "
            "chữ gõ của trang có ở đây, nội dung trong hình thì không. Muốn đọc hình, hãy hỏi "
            "kèm số trang.]"
        )
    unlisted = pages.record["total"] - len(pages.items) if office else 0
    if unlisted > 0:
        lines.append(
            f"[Thêm {unlisted} hình có định dạng không đọc được: chữ trong đó không có ở đây.]"
        )
    if (
        not office
        and shown is None
        and pages.record["surveyed"] < pages.record["total"]
    ):
        first = pages.record["surveyed"] + 1
        lines.append(f"[Từ trang PDF {first} chưa kiểm tra có trang quét hay không.]")
    return lines
