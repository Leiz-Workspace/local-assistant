"""Give a chat turn the text read from scanned pages and pictures so far, and read what it asks for (ADR-254).

``refresh`` is the only place that replaces the text of attachments and earlier files. It needs the
disk alone, no sandbox and no model. ``AskedPages`` reads a few pages while the turn already holds
CORE and hands them to ``refresh``. Audit lines carry counts, numbers, codes and ids only.
"""

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass, field

from apps.api.core.deployment import vision_allowed
from apps.api.services.files import file_io
from apps.harness import attachments, chat_tools, document_tools, request_intent, routes
from apps.harness.page_content import pdf_content
from apps.harness.picture_description import DescriptionTime
from src.application.services import turn_record
from src.application.services.earlier_files import (
    MIN_START_BYTES,
    equal_shares,
    small_first,
    start_of,
)
from src.application.services.file_claim_guard import fold
from src.application.services.page_text import (
    FIGURE,
    READ,
    UNREAD,
    SavedPages,
    number_ranges,
    page_body,
)
from src.infrastructure.artifact_store import ArtifactStoreError
from src.infrastructure.office_pictures import picture_page
from src.infrastructure.page_ocr import prepare_page
from src.infrastructure.page_store import (
    KINDS,
    MAX_PAGE_NUMBER,
    PAGE_LIMIT,
    PageStoreError,
)

LOGGER = logging.getLogger(__name__)
# For the whole turn, whatever the number of files; a named page takes about 12 s.
TURN_PAGES = 4
TURN_SECONDS = 75
# Pages read at once: the place of the turn and up to two spare ones.
TURN_READERS = 3
# How long a page waits for an extraction slot: the readers of one turn take turns on them.
RENDER_WAIT_SECONDS = 15
MAX_NAMED = 16
NAME_CHARS = 120
WORDS_CHARS = 80
# The sheets the closed question lists for one workbook, and how much of a name.
MAX_SHEETS = 30
SHEET_CHARS = 40
# What a number can count in each kind of file.
UNITS = {
    "pdf": ("page",),
    "docx": ("picture",),
    "pptx": ("picture", "slide"),
    "xlsx": ("picture", "sheet"),
    "audio": ("minute",),
    "video": ("minute",),
}
# What a message can name that stands on few pages: "968/QĐ-UBND", "PN-3688", "63.500.000", and
# in runs of capitals, "Nguyễn Bích Ngọc". On more pages than this it leads nowhere.
RARE_PAGES = 4
# Codes, numbers and names of one message that are looked for.
MAX_THINGS = 40
MONEY_SIGN = re.compile(r"^(\d[\d.,]*)(?:d|vnd)$")
CODE = re.compile(r"\w(?:[\w./-]*\w)?")
JOINT = re.compile(r"\s*([/-])\s*")
# Texts kept by a browser since before pages were read in the background give this reason.
OLD_REASON = re.compile(
    r"^(Trang quét chưa đọc) \(vượt giới hạn \d+ trang quét mỗi tệp\)", re.MULTILINE
)
NEEDS = {
    "named": "it says which pages, slides, sheets or pictures of these files it means, by a number "
    "or a place that counts them (trang 5, trang cuối, trang hai mươi, 3 trang đầu, slide 4, "
    "hình 2)",
    "whole": "it is about these files and says no page: a summary, a search, or a question on what "
    "they say. This is also so when it gives the number of something written in them, such as a "
    "letter, a decision, a form or an article (công văn 303, Điều 5): nobody knows its page yet",
    "none": "it can be answered without these files: general knowledge, how to use a program, a "
    "text to write or translate that stands in the message, small talk",
}
QUESTION = (
    "A user writes to an assistant that holds the files below. Some of their pages or pictures "
    "may be scans that have not been read yet. Choose what the user's message needs. Vietnamese may "
    "be typed without accents.\n"
    + "\n".join(f"{kind}: {meaning}." for kind, meaning in NEEDS.items())
    + "\nwords: first copy the words of the message that count a page, slide, sheet or picture "
    "(trang 17, slide thứ hai, hình cuối); empty when it has none, and then need is not named.\n"
    "pages: with named, every page that is meant, in the order of the message: the number of "
    "its file below, and the numbers of the first and the last page, slide or picture meant in "
    "that file, the same number twice for a single one. The first three are 1 to 3; of 50 pages, "
    "the last two are 49 to 50. Otherwise empty.\n"
    "message_before is the user's message before this one; use it only to understand a short one."
)
# Asked besides when a file has two ways to number its pictures.
UNIT_QUESTION = (
    "\nunit: what first and last count. picture: one picture by its own number (hình 3). "
    "slide: all pictures on that slide (hình ở slide 7). sheet: all pictures on that sheet, by "
    "the number it has in sheets_with_pictures (hình ở trang tính Tháng 2). page: a page of a PDF."
)


def plain(text):
    """A text without accents, case and the blanks around the signs inside a code."""
    text = " ".join(fold(text.replace("–", "-")).split())
    return JOINT.sub(r"\1", text)


def named_things(text):
    """[(forms, is a code)] of the codes, numbers and names of a message, at most MAX_THINGS.

    The forms are the ways a page may have it. A name may follow a word of address with a
    capital, so its last words count as well. A bare number ("khoảng 500 chữ") is no code.
    """
    text = " ".join(text.replace("–", "-").split())
    found = []
    for code in CODE.findall(JOINT.sub(r"\1", text)):
        code = MONEY_SIGN.sub(r"\1", plain(code))
        digits = sum(map(str.isdigit, code))
        if digits >= 3 or (digits and any(map(str.isalpha, code))):
            found.append(((code,), digits < len(code)))
    run = []
    for word in [*re.findall(r"\w+|[^\w\s]", text), ""]:
        if word[:1].isupper() and word.isalpha():
            run.append(word)
            continue
        if len(run) > 1:
            forms = tuple(plain(" ".join(run[at:])) for at in range(len(run) - 1))
            found.append((forms, False))
        run = []
    return list(dict.fromkeys(found))[:MAX_THINGS]


def holds(text, thing):
    """Whether a plain text has this code, number or name, not as a part of a longer one."""
    if thing not in text:
        return False
    money = r"(?:d|vnd|dong)?" if thing[-1].isdigit() else ""
    return re.search(
        rf"(?<!\w)(?<!\d[.,/-]){re.escape(thing)}{money}(?!\w)(?![.,]\d)", text
    )


def pages_with(texts, things):
    """(pages to show first, the best before the others; pages the host may say it found).

    ``texts`` are the plain texts by number. A thing on many pages only orders those that hold
    a rare one; where some pages hold all of it, the others do not count. The second list is
    empty unless every code is in it: a name or a bare number may be somebody or something
    else's.
    """
    score, chosen, common, codes = {}, set(), set(texts), []
    for forms, code in things:
        for thing in forms:
            places = {number for number, text in texts.items() if holds(text, thing)}
            if places:
                for number in places:
                    score[number] = score.get(number, 0) + 1 / len(places)
                if len(places) <= RARE_PAGES:
                    chosen |= places
                break
        common &= places
        if code:
            codes.append(places)
    chosen = chosen & common or chosen
    order = sorted(chosen, key=lambda number: (-score[number], number))[:RARE_PAGES]
    found = set().union(*codes)
    if not all(codes) or not found & chosen or len(found) > RARE_PAGES:
        return order, []
    return order, sorted(found & common or found)


@dataclass
class KeptFile:
    """One file of the request that has scanned pages or pictures, with its record at hand."""

    # As the model reads it: the edited copy where that stands for the file.
    item: routes.ReadFile
    sha256: str
    saved: SavedPages
    native: list
    # The file of the request, which ``shown`` gives back with a new text.
    sent: object
    # Whether the host worked out the results in a workbook.
    computed: bool = False

    # Whether a turn can read its unread items itself, and how many numbers of a range count.
    readable = True
    most_named = MAX_NAMED

    @property
    def name(self):
        """What the user calls the file."""
        return self.item.name

    @property
    def behind(self):
        """Whether something of it is still to be read."""
        return bool(self.saved.numbers(UNREAD))

    @property
    def kind(self):
        """What the file is: "pdf", "docx", "xlsx" or "pptx"."""
        return self.saved.record["kind"]

    @property
    def silent(self):
        """Whether nothing of the file can be told before one of its scans is read.

        A PDF counts as such until one is: its typed pages may be the letters over a scan. An
        Office file with words of its own can wait for its pictures.
        """
        return not self.saved.numbers(READ) and (
            self.kind == "pdf"
            or not any(line.strip() for _, _, lines in self.native for line in lines)
        )

    def typed(self, number):
        """The typed letters over a scan, for ``page_result``; garbled ones are none."""
        for entry in self.native:
            if self.kind == "pdf" and entry[0] == number:
                return self.saved.typed(number, "\n".join(entry[2]).strip())
        return ""

    def texts(self):
        """The plain text of every page known by now, or of the pictures of an Office file."""
        found = {
            number: plain(page_body(self.saved.saved[number]))
            for number in self.saved.numbers(READ)
        }
        if self.kind == "pdf":
            for number, _, lines in self.native:
                typed = self.saved.typed(number, " ".join(lines))
                if number not in found and typed.strip():
                    found[number] = plain(typed)
        return found

    @property
    def lacks_text(self):
        """Whether the typed text at hand ends before that of the PDF."""
        if self.kind != "pdf":
            return False
        record = self.saved.record
        # A scan has its text in its own page; a page past the limit of the record has none.
        known = {entry[0] for entry in self.native} | {
            number for number, item in self.saved.items.items() if item["why"] != FIGURE
        }
        return record["surveyed"] < record["total"] or len(known) < record["total"]

    def knows(self, numbers):
        """Whether all these pages of a PDF have a text here, or were at least looked at."""
        typed = {entry[0] for entry in self.native if "".join(entry[2]).strip()}
        surveyed = self.saved.record["surveyed"]
        return self.kind != "pdf" or all(n <= surveyed or n in typed for n in numbers)

    def left_out(self, crowded=False):
        """Whether the text may lack room for all that was read, so a named page goes first."""
        return (self.item.cut or crowded) and (
            self.kind == "pdf" or bool(self.saved.numbers(READ))
        )

    def meant(self, number, unit="picture"):
        """The items a user means: a page, a picture, or all pictures of a slide or a sheet."""
        if unit != "picture" and self.kind == "pptx":
            return self.saved.at({"slide": number})
        if unit != "picture" and self.kind == "xlsx":
            names = [entry[1] for entry in self.native if entry[0] == number]
            return self.saved.at({"sheet": names[0]}) if names else []
        return [number] if number in self.saved.items else []

    def count(self, unit=None):
        """How many pages, pictures, slides or sheets the file has."""
        if unit in {"slide", "sheet"}:
            return len(self.native)
        return self.saved.record["total"]

    def told(self):
        """What the closed question says of the file: counts, numbers and names of sheets."""
        unit = "pages" if self.kind == "pdf" else "pictures"
        # Not which of them are unread: told that, CORE names those instead of the ones meant.
        told = {unit: self.saved.record["total"]}
        places = [item.get("place") or {} for item in self.saved.items.values()]
        if self.kind == "pptx":
            slides = {place["slide"] for place in places if "slide" in place}
            told["slides"] = len(self.native)
            told["slides_with_pictures"] = number_ranges(sorted(slides))
        elif self.kind == "xlsx":
            names = {place.get("sheet") for place in places}
            sheets = [entry for entry in self.native if entry[1] in names]
            told["sheets_with_pictures"] = {
                str(entry[0]): entry[1][:SHEET_CHARS] for entry in sheets[:MAX_SHEETS]
            }
        return told

    def asks(self, number):
        """Whether the page worker reads this item when nobody else does."""
        return True

    def point_to(self, number, unit):
        """Note a slide the message names by its number, beside the pictures on it."""

    def put_first(self, reads, numbers):
        """Have the places ``texts`` found stand first, after those the message names by number."""
        asked = reads.asked.get(self.sha256, [])
        reads.asked[self.sha256] = list(dict.fromkeys([*asked, *numbers]))

    def places(self, numbers):
        """Where these numbers of ``texts`` are, for the user; "" when a number says nothing."""
        unit = "trang" if self.kind == "pdf" else "hình"
        return f"{unit} {number_ranges(sorted(numbers))}"

    def rest_words(self):
        """What of the file is still unread, behind the place where something was found."""
        if not self.readable:
            return self.left_words()
        unit = "trang" if self.kind == "pdf" else "hình"
        return f"còn {len(self.saved.numbers(UNREAD))} {unit} chưa đọc"

    def left_words(self):
        """How far the file is read: "mới đọc 60/100 trang quét"."""
        figures = sum(item["why"] == FIGURE for item in self.saved.items.values())
        count, unread = (
            len(self.saved.items) - figures,
            len(self.saved.numbers(UNREAD)),
        )
        unit = "trang quét" if self.kind == "pdf" else "hình"
        return f"mới đọc {count - unread}/{count} {unit}"

    def missing_words(self, named, left):
        """What of it the answer could not use, or "".

        ``named`` says whether the message named places by number, ``left`` are those not read.
        """
        if named:
            return f"chưa kịp đọc {self.places(left)}" if left else ""
        return self.left_words() if self.behind else ""

    def shown(self, limit, asked=()):
        """The item with the text known now, within ``limit`` bytes as the chat route counts them."""
        # The line the host computed for a workbook stands above the text.
        sums = getattr(self.sent, "_sums", "")
        limit -= len(sums.encode("utf-8")) + 1 if sums else 0
        if self.kind == "pdf":
            content, info = pdf_content(
                self.item.name, self.saved, self.native, asked=asked, limit=limit
            )
        else:
            content, info = attachments.office_answer(
                self.item.name,
                self.kind,
                self.saved,
                self.native,
                self.computed,
                asked=asked,
                limit=limit,
            )
        if self.item.copy:
            sent = self.sent.model_copy()
            sent._copy = (content, info["truncated"])
            return sent
        return self.sent.model_copy(
            update={"content": content, "cut": info["truncated"]}
        )


@dataclass
class TurnReads:
    """What the turn read and what its message named, by the digest of the kept file."""

    # {number: page}, also of pages that could not be saved.
    pages: dict = field(default_factory=dict)
    # The numbers of the pages, or of the pictures, that go first in the text.
    asked: dict = field(default_factory=dict)
    # {(field of the request, place): file} of long files that have more to show than their start.
    long: dict = field(default_factory=dict)

    def first(self, file):
        """What goes first in the text of ``file``; pictures read in this turn belong to it.

        A picture stands after typed text that may fill the room by itself.
        """
        asked = self.asked.get(file.sha256, ())
        if file.kind == "pdf":
            return asked
        # Several are read at once: the order they ended in must not shape the text.
        read = sorted(self.pages.get(file.sha256, ()))
        return list(dict.fromkeys([*asked, *read]))


def store_kind(item):
    """Where the store holds a ``ReadFile``: an edited copy is a file the app made."""
    return "artifacts" if item.copy else "files"


def seen_pages(saved, sha256, reads=None):
    """``saved`` as the turn may use it: in a kept turn without what others read meanwhile.

    A turn that goes on sees the pages it saw at first, and those of ``reads``, which it read
    itself. Else its next questions would be others than the recorded ones.
    """
    if saved is None or turn_record.current() is None:
        return saved
    known = turn_record.once(f"pages:{sha256}", lambda: sorted(saved.saved))
    mine = {} if reads is None else reads.pages.get(sha256, {})
    return SavedPages(saved.record, {**mine, **saved.only(known).saved})


def kept_files(store, jobs, owner, items, reads=None, waiting=None):
    """{place: KeptFile} of the ``items`` whose text comes from the page store.

    Only the owner's kept uploads are looked at, or the edited copy that stands for one. A file
    nobody examined yet is handed to the page worker, and its place added to the set ``waiting``.
    This reads the disk.
    """
    from apps.harness.turn_recordings import kept_recording

    found = {}
    for place, sent in enumerate(items):
        item = routes.as_read(sent)
        copy = attachments.COPY_TEXTS.get((str(owner), item.file_id))
        if item.file_id is None or (
            item.copy and (copy is None or copy.sections is None)
        ):
            continue
        try:
            row = store.get(owner, item.file_id, store_kind(item))
        except ArtifactStoreError:
            continue
        if (recording := kept_recording(store, owner, row, item, sent)) is not None:
            found[place] = recording
            continue
        if row["name"].rsplit(".", 1)[-1].lower() not in KINDS:
            continue
        sha256 = row["sha256"]
        saved = SavedPages.of(store, owner, sha256)
        if saved is None and item.copy:
            continue
        if saved is None:
            queued = jobs is not None and jobs.want(owner, item.file_id)
            if queued and waiting is not None:
                waiting.add(place)
            continue
        try:
            native = copy.sections if item.copy else store.pages.native(owner, sha256)
        except PageStoreError:
            continue
        if native is None and saved.record["kind"] == "pdf":
            # The typed text is damaged. The read pages are shown and the typed ones named, unless
            # that is less than the text of the client, which still holds the typed words.
            typed = saved.record["total"] - len(saved.items)
            read = len(saved.numbers(READ))
            native = [] if read and read >= typed else None
        if not saved.items or native is None:
            continue
        saved = seen_pages(saved, sha256)
        if reads is not None:
            saved.saved = {**reads.pages.get(sha256, {}), **saved.saved}
        computed = item.copy and copy.computed
        found[place] = KeptFile(item, sha256, saved, native, sent, computed)
    return found


def being_read(item):
    """A file the worker has yet to examine, without the reason an old text gives for its scans."""
    head, gap, rest = item.content.partition("\n\n")
    head = OLD_REASON.sub(r"\1 (đang được đọc dần ở nền)", head, count=1)
    return item.model_copy(update={"content": head + gap + rest})


def size_of(item):
    """The bytes of one file, as the model reads it, as the limits of a request count them."""
    if getattr(item, "_copy", None) is not None:
        item = item.model_copy(update={"content": item._copy[0]})
    return len(routes.attachment_evidence(item))


def start_shown(item, limit):
    """One file by the start of its text, within ``limit`` bytes; by its name alone with 0."""
    text = routes.as_read(item).text
    cut = item.model_copy(update={"content": "", "cut": True})
    if getattr(item, "_copy", None) is None:
        cut.content = start_of(text, limit - size_of(cut))
    else:
        # The model reads the edited copy, not the original.
        cut._copy = ("", True)
        cut._copy = (start_of(text, limit - size_of(cut)), True)
    return cut


def with_attachments(items, files, reads):
    """The attachments with the text known now.

    Files the page store knows nothing of keep their text and the others share what is left,
    unless that is too little to show one: then all share alike.
    """

    def shown(place, limit):
        """One file within ``limit`` bytes."""
        file = files.get(place)
        if file is None:
            return start_shown(items[place], limit)
        return file.shown(limit, reads.first(file))

    rows = [
        shown(place, routes.ATTACHMENT_BYTES) if place in files else item
        for place, item in enumerate(items)
    ]
    sizes = {place: size_of(item) for place, item in enumerate(rows)}
    total = routes.ATTACHMENTS_TOTAL_BYTES
    others = sum(size for place, size in sizes.items() if place not in files)
    shares = equal_shares({place: sizes[place] for place in files}, total - others)
    if any(share < min(sizes[at], MIN_START_BYTES) for at, share in shares.items()):
        shares = equal_shares(sizes, total)
    for place, share in shares.items():
        if share < sizes[place]:
            rows[place] = shown(place, share)
    return rows


def with_earlier(items, files, reads):
    """The earlier files with the text known now, within the one limit they have together.

    As the browser shares it: every name, then the small files, then the long ones, newest first.
    The browser gave a scan the room of a note, so the other files make room for its text. The
    files whose pages the turn named or read come first, with half of the room at least.
    """
    asked = {
        place: reads.first(file)
        for place, file in files.items()
        if file.sha256 in reads.asked or file.sha256 in reads.pages
    }
    rows = [
        files[place].shown(routes.EARLIER_FILES_BYTES, asked.get(place, ()))
        if place in files
        else item
        for place, item in enumerate(items)
    ]
    names = [start_shown(item, 0) for item in rows]
    sizes = {at: size_of(row) - size_of(names[at]) for at, row in enumerate(rows)}
    left = routes.EARLIER_FILES_BYTES - sum(map(size_of, names))
    rest = {place: size for place, size in sizes.items() if place not in asked}
    room = max(left // 2, left - sum(rest.values()))
    shares = equal_shares({place: sizes[place] for place in asked}, room)
    order = [*shares, *small_first(rest, left - sum(shares.values()))]
    for place in order:
        share = min(left, shares.get(place, left))
        if sizes[place] > share:
            limit = share + size_of(names[place])
            if share < MIN_START_BYTES:
                rows[place] = names[place]
            elif place in files:
                rows[place] = files[place].shown(limit, asked.get(place, ()))
            else:
                rows[place] = start_shown(rows[place], limit)
        left -= size_of(rows[place]) - size_of(names[place])
    return rows


def refreshed(store, jobs, owner, body, reads):
    """The fields of ``body`` whose text changed. This reads the disk."""
    changed = {}
    for name, items, compose in (
        ("attachments", body.attachments, with_attachments),
        # Empty on a turn that does not read them.
        ("earlier_files", routes.earlier_files(body), with_earlier),
    ):
        waiting = set()
        files = kept_files(store, jobs, owner, items, reads, waiting)
        files |= {at: file for (part, at), file in reads.long.items() if part == name}
        rows = [
            being_read(item) if place in waiting else item
            for place, item in enumerate(items)
        ]
        rows = compose(rows, files, reads) if files else rows
        if any(
            routes.as_read(new) != routes.as_read(old) for new, old in zip(rows, items)
        ):
            changed[name] = rows
    return changed


async def refresh(request, owner, body, reads=None):
    """Return ``body`` with the present text of the kept scans among its files.

    ``body`` is never changed in place, and comes back itself when there is nothing to replace: a
    file without a record, of another owner, or no longer kept keeps the text the client sent.
    """
    state = getattr(getattr(request, "app", None), "state", None)
    store = getattr(state, "artifact_store", None)
    if getattr(store, "pages", None) is None:
        return body
    jobs = getattr(state, "page_jobs", None)
    try:
        changed = await file_io(
            refreshed, store, jobs, owner, body, reads or TurnReads()
        )
    except Exception as error:
        # Damaged page data must not cost the turn: the client's text is still there.
        LOGGER.warning("turn_pages_refresh_failed error=%s", type(error).__name__)
        return body
    if not changed:
        return body
    LOGGER.info(
        "turn_pages_refreshed owner_id=%s attachments=%s earlier=%s",
        owner,
        "attachments" in changed,
        "earlier_files" in changed,
    )
    return body.model_copy(update=changed)


def page_frame(numbers=(), picture=False):
    """Encode the ``event: status`` frame that names the pages or pictures read, or clears it.

    "page" is for an open tab from before several were read at once.
    """
    if not numbers:
        return chat_tools.sse({"state": "read_page"}, event="status")
    frame = {"state": "reading_page", "page": numbers[0]}
    if len(numbers) > 1:
        frame["pages"] = list(numbers)
    if picture:
        frame["unit"] = "picture"
    return chat_tools.sse(frame, event="status")


def render(store, owner, file, number):
    """Render one page or picture of the verified original, which may be gone by now."""
    kind = store_kind(file.item)
    row = store.get(owner, file.item.file_id, kind)
    limit = attachments.SOURCE_POLICY.max_file_bytes
    with document_tools.open_verified_source(
        store, owner, kind, row, file.kind, reading=True
    ) as source:
        if file.kind == "pdf":
            return prepare_page(source, "pdf", number, "vlm", limit)
        return picture_page(source, file.kind, number, max_file_bytes=limit)


def unread_note(body, files, need, left, found=None, asked=()):
    """What the host writes under an answer about pages that nobody has read yet, or "".

    The notes in the text of a file say it too, but the model may answer about the one page it
    sees as if that were the whole file. ``left`` are the named pages this turn did not read. A
    message with files of its own is about those, not about the ones of earlier messages.
    ``found`` are the pages, by digest, where the host found what the message names: the answer
    rests on these, so the line says that instead. ``asked`` are the digests of the files whose
    pages the message names by number.
    """
    own = len(body.attachments)
    told, places, seen, coming, limited = [], [], set(), False, []
    for place, file in files.items():
        if file.sha256 in seen:
            continue
        seen.add(file.sha256)
        name = routes.quoted_name(file.name)
        if numbers := (found or {}).get(file.sha256):
            where = file.places(numbers)
            places.append(f"{where} của {name}" if where else name)
            if file.behind:
                places[-1] += f" (tệp {file.rest_words()})"
            continue
        numbers = [number for sha256, number in left if sha256 == file.sha256]
        named = need == "named" and bool(numbers or file.sha256 in asked)
        if not named and (need != "whole" or (own and place >= own)):
            continue
        if not (words := file.missing_words(named, numbers)):
            continue
        told.append(f"{words} của {name}")
        # The worker leaves what is behind its limit until somebody names it.
        if (
            named
            or not file.readable
            or any(
                file.saved.state(number) == UNREAD
                for number in list(file.saved.items)[:PAGE_LIMIT]
            )
        ):
            coming = True
        else:
            limited.append(name)
    lines = []
    if places:
        lines.append(f"> Aevra tìm thấy mã hoặc số bạn nêu ở {'; '.join(places)}.")
    if told:
        line = f"> Khi trả lời, Aevra {'; '.join(told)}. Phần chưa đọc không có trong câu trả lời"
        if coming:
            line += "; hãy hỏi lại khi tệp đã đọc xong"
        line += "."
        if limited:
            line += (
                f" Aevra chỉ tự đọc {PAGE_LIMIT} trang quét đầu của {', '.join(limited)}; "
                "bạn nêu số trang để đọc tiếp."
            )
        lines.append(line)
    return "\n>\n".join(lines)


class AskedPages:
    """Read the scanned pages a turn needs before its answer; the caller holds CORE.

    ``frames`` does the work and yields the status frames of a stream; ``body`` is then the
    request to answer, the same object when nothing was read or named.
    """

    def __init__(self, request, owner, service, body, patient=False):
        """Bind the turn; nothing is read or asked yet.

        ``patient``: the user sees the progress, so a long file may be read for minutes.
        """
        self.state, self.request = request.app.state, request
        self.owner, self.service, self.body = owner, service, body
        self.jobs = getattr(self.state, "page_jobs", None)
        self.store = getattr(self.state, "artifact_store", None)
        self.reads, self.describing = TurnReads(), DescriptionTime()
        self.deadline = 0.0
        # The host's line under the answer, when pages it is about are still unread.
        self.note = ""
        # What the host counted in long files read in parts, and what of them it did not read.
        self.whole_note, self.patient = "", patient
        # The names of the files with unread pages, whatever the note says of them.
        self.about = set()
        # What the message needs of its files, as CORE said; None without an answer. The question
        # on cut files after the draft need not ask it again.
        self.need = None
        # The pages that hold all the message names, by digest, and the ids of those files.
        self.found, self.searched = {}, frozenset()

    async def frames(self):
        """Decide which pages to read, read them within the bounds and refresh the request.

        A page that was not finished, for whatever reason, goes first in the page worker. A long
        file is looked through for what the message names, or read whole in parts (ADR-256).
        """
        from apps.harness.whole_files import LongFile, WholeFiles, long_files

        if getattr(self.store, "pages", None) is None or routes.is_courtesy(self.body):
            return
        vision = vision_allowed(self.service.profile)
        loop = asyncio.get_running_loop()
        started = loop.time()
        self.deadline = started + TURN_SECONDS
        items = (*self.body.attachments, *routes.earlier_files(self.body))
        whole = WholeFiles(self, items)
        try:
            files = await file_io(kept_files, self.store, self.jobs, self.owner, items)
            # Files that fit one by one are cut later when they do not fit together.
            crowded = sum(map(size_of, self.body.attachments)) > routes.ATTACHMENT_BYTES
            own = len(self.body.attachments)
            files |= await file_io(
                long_files, self.store, self.owner, items, files, own if crowded else 0
            )
            if not any(
                file.left_out(crowded)
                or (file.behind and (vision or not file.readable))
                or (vision and file.readable and file.saved.numbers(FIGURE))
                for file in files.values()
            ):
                return
            need, named = await self.wanted(items, files)
            if need == "whole":
                await whole.choose(files, crowded)
            things, own_words = self.things(need)
            if whole.reading is None:
                async with contextlib.aclosing(
                    whole.opened(
                        file
                        for file in files.values()
                        if need != "none"
                        and (things or file.sha256 in self.reads.asked)
                    )
                ) as frames:
                    async for frame in frames:
                        yield frame
            drafted = (
                await file_io(self.drafted, files, things)
                if vision and need != "none"
                else []
            )
            first = list(dict.fromkeys([*named, *drafted]))
            chosen = self.first_pages(files, need, first) if vision else []
            await asyncio.to_thread(
                self.look_up, files, crowded, need, things, own_words
            )
        except Exception as error:
            # As in ``refresh``: the turn answers from the text it has.
            LOGGER.warning("turn_pages_failed error=%s", type(error).__name__)
            return
        left = list(dict.fromkeys([*named, *chosen]))
        by_digest = {file.sha256: file for file in files.values()}
        try:
            async with contextlib.aclosing(
                self.read_chosen(chosen, by_digest, left)
            ) as frames:
                async for frame in frames:
                    yield frame
        finally:
            # Also when the user stops the turn.
            self.hand_over(
                [(key, number) for key, number in left if by_digest[key].asks(number)]
            )
        LOGGER.info(
            "turn_pages_read owner_id=%s files=%d need=%s named=%d read=%d left=%d ms=%d",
            self.owner,
            len(files),
            need,
            len(named),
            len(chosen) - sum(page in left for page in chosen),
            len(left),
            (loop.time() - started) * 1000,
        )
        for file in files.values():
            file.saved.saved.update(self.reads.pages.get(file.sha256, {}))
        read = {page[0] for page in chosen if page in drafted and page not in left}
        if read:
            # The draft only led there; what CORE read says whether it is the page.
            files_read = {at: x for at, x in files.items() if x.sha256 in read}
            await asyncio.to_thread(
                self.look_up, files_read, True, need, things, own_words
            )
        if whole.reading is not None:
            async with contextlib.aclosing(whole.frames()) as frames:
                async for frame in frames:
                    yield frame
            self.whole_note = whole.note
        for place, file in files.items():
            if isinstance(file, LongFile) and file.has_first(self.reads):
                self.reads.long[whole.field_of(place)] = file
        # An answer from the pages it is about does not rest on "the first part" of the file.
        behind = {sha256 for sha256, _ in left}
        self.searched = frozenset(
            str(file.item.file_id)
            for file in files.values()
            if file.sha256 in self.found
            or (
                need == "named"
                and file.sha256 in self.reads.asked
                and file.sha256 not in behind
                and file.knows(self.reads.asked[file.sha256])
            )
        ) | {str(file.item.file_id) for file in whole.read if file.item.file_id}
        self.about = {file.item.name for file in files.values() if file.behind}
        self.note = unread_note(
            self.body,
            files,
            need,
            left,
            self.found if need == "whole" else {},
            self.reads.asked,
        )
        if self.reads.pages or self.reads.asked or self.reads.long:
            self.body = await refresh(self.request, self.owner, self.body, self.reads)

    async def wanted(self, items, files):
        """(need, unread pages the message names as (digest, number)), by one closed question."""
        from apps.harness.turn_recordings import RECORDING_QUESTION, RECORDING_UNIT

        messages = [message.model_dump() for message in self.body.messages]
        data = {
            "message_before": request_intent.both_ends(
                routes.previous_user_text(messages)
            ),
            "user_message": request_intent.both_ends(routes.latest_user_text(messages)),
            "files": {
                str(place + 1): {
                    "name": item.name[:NAME_CHARS],
                    **(files[place].told() if place in files else {}),
                }
                for place, item in enumerate(items)
            },
        }
        kinds = [UNITS.get(file.kind, ("page",)) for file in files.values()]
        recordings = ("minute",) in kinds
        question, properties = (
            QUESTION,
            {"file": {"type": "integer", "enum": [place + 1 for place in files]}},
        )
        if any(len(units) > 1 for units in kinds):
            question += UNIT_QUESTION + (RECORDING_UNIT if recordings else "")
            units = list(dict.fromkeys(unit for units in kinds for unit in units))
            properties["unit"] = {"type": "string", "enum": units}
        question += RECORDING_QUESTION if recordings else ""
        number = {"type": "integer", "minimum": 1, "maximum": MAX_PAGE_NUMBER}
        properties.update(first=number, last=number)
        page = {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }
        schema = {
            "type": "object",
            "properties": {
                "words": {"type": "string", "maxLength": WORDS_CHARS},
                "need": {"type": "string", "enum": list(NEEDS)},
                "pages": {"type": "array", "items": page, "maxItems": MAX_NAMED},
            },
            "required": ["words", "need", "pages"],
            "additionalProperties": False,
        }
        answer = await request_intent.ask(
            self.service.inference, "turn_pages", question, schema, data
        )
        need = self.need = (answer or {}).get("need")
        if need == "named" and not str(answer["words"]).strip():
            # Pages that the message does not name are a guess.
            need = "whole"
        if need != "named":
            return (need if need == "whole" else "none"), []
        named, covered = [], False
        rows = answer["pages"] if type(answer["pages"]) is list else []
        for row in [row for row in rows if type(row) is dict][:MAX_NAMED]:
            place, first, last = (row.get(key) for key in ("file", "first", "last"))
            if any(type(value) is not int for value in (place, first, last)):
                continue
            file = files.get(place - 1)
            if file is None:
                continue
            if first == 1 and last >= file.count(row.get("unit")) > TURN_PAGES:
                # Every page of a long file: no page is meant more than another.
                covered = True
                continue
            order = self.reads.asked.setdefault(file.sha256, [])
            for number in range(
                first, min(max(first, last), first + file.most_named - 1) + 1
            ):
                meant = file.meant(number, row.get("unit", "picture"))
                file.point_to(number, row.get("unit"))
                # A typed page of a PDF is no item, but it can go first as well.
                for item in [number] if file.kind == "pdf" else meant:
                    if item not in order:
                        order.append(item)
                named += [
                    (file.sha256, item)
                    for item in meant
                    if file.saved.state(item) in (UNREAD, FIGURE)
                ]
        if covered and not self.reads.asked:
            need = "whole"
        return need, list(dict.fromkeys(named))

    def things(self, need):
        """(what the message names that can be looked for, whether this message itself does)."""
        messages = [message.model_dump() for message in self.body.messages]
        own = named_things(routes.latest_user_text(messages))
        if own or need == "named":
            return own, bool(own)
        # "Thế hạn nộp là ngày nào?" goes on with the letter asked about before.
        return named_things(routes.previous_user_text(messages) or ""), False

    def look_up(self, files, crowded, need, things, own):
        """Put the pages first that hold a code, a number or a name of the message.

        CORE looked for "465/QĐ-UBND", which stands on page 1, when it was asked about
        968/QĐ-UBND, and said that the file has no such letter (2026-12-31). Pages the message
        names by number stay before these.
        """
        count = 0
        for file in files.values() if things else ():
            if not file.left_out(crowded):
                continue
            numbers, sure = pages_with(file.texts(), things)
            if numbers:
                file.put_first(self.reads, numbers)
                count += len(numbers)
                if sure and own and need != "named":
                    self.found[file.sha256] = sure
        if things:
            LOGGER.info(
                "turn_pages_looked_up owner_id=%s named=%d pages=%d",
                self.owner,
                len(things),
                count,
            )

    def drafted(self, files, things):
        """The unread pages, as (digest, number), whose draft holds what the message names.

        The draft has wrong letters: it chooses pages for CORE to read and is given to nobody.
        What is read already counts with it. This reads the disk.
        """
        chosen = []
        for file in files.values() if things else ():
            if file.kind != "pdf" or not file.readable or not file.behind:
                continue
            drafts = self.store.pages.drafts(self.owner, file.sha256)
            unread = {
                number: plain(drafts[number])
                for number in file.saved.numbers(UNREAD)
                if number in drafts
            }
            if unread:
                numbers, _ = pages_with({**unread, **file.texts()}, things)
                chosen += [(file.sha256, n) for n in numbers if n in unread]
        return list(dict.fromkeys(chosen))

    def first_pages(self, files, need, named):
        """The pages to read now: the named ones, then the first ones of files with none read.

        These go round the files, one page of each at a time. A message that is not about its
        files does not wait for those of earlier messages. One scan attached twice counts once.
        """
        readable = {file.sha256 for file in files.values() if file.readable}
        named = [page for page in named if page[0] in readable]
        own = len(self.body.attachments)
        waiting = {
            file.sha256: file.saved.numbers(UNREAD)[:TURN_PAGES]
            for place, file in files.items()
            if file.silent
            and file.sha256 not in {sha256 for sha256, _ in named}
            and (place < own or need != "none")
        }
        rounds = [
            (sha256, numbers[turn])
            for turn in range(TURN_PAGES)
            for sha256, numbers in waiting.items()
            if turn < len(numbers)
        ]
        return [*named, *rounds][:TURN_PAGES]

    async def read_chosen(self, chosen, files, left):
        """Read these pages, several at once while places of CORE are free; yield the frames.

        What was read leaves ``left``. Every extra place is given back, also when the user stops
        the turn, and as soon as no page is left for it.
        """
        admission, clock = self.service.admission, asyncio.get_running_loop()
        waiting, running, go_on = list(chosen), {}, True
        extra = 0
        if len(chosen) > 1:
            extra = admission.extras(self.owner, min(TURN_READERS, len(chosen)) - 1)
        try:
            while True:
                if clock.time() >= self.deadline or not go_on:
                    waiting.clear()
                while waiting and len(running) <= extra:
                    page = waiting.pop(0)
                    task = asyncio.create_task(self.read(files[page[0]], page[1]))
                    running[task] = page
                while extra > max(0, len(running) - 1):
                    extra -= 1
                    admission.release(self.owner)
                if not running:
                    return
                # One frame speaks of pages or of pictures, whatever else is read beside them.
                kinds = [files[sha256].kind == "pdf" for sha256, _ in running.values()]
                numbers = {
                    number
                    for (_, number), kind in zip(running.values(), kinds)
                    if kind == kinds[0]
                }
                yield page_frame(sorted(numbers), picture=not kinds[0])
                done, _ = await asyncio.wait(
                    running, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    sha256, number = running.pop(task)
                    page, goes = task.result()
                    go_on = go_on and goes
                    if page is not None:
                        self.reads.pages.setdefault(sha256, {})[number] = page
                        left.remove((sha256, number))
                if not running:
                    yield page_frame()
        finally:
            for task in running:
                task.cancel()
            try:
                if running:
                    await attachments.join(*running)
            finally:
                for _ in range(extra):
                    admission.release(self.owner)

    async def read(self, file, number):
        """(the page or None, whether to go on with the next one); the page is saved at once.

        An extraction slot is held for the rendering alone, never while CORE reads.
        """
        try:
            async with asyncio.timeout_at(self.deadline):
                slot = attachments.upload_slot(self.request.app)
                if not await chat_tools.take_slot(slot, RENDER_WAIT_SECONDS):
                    LOGGER.info("turn_page_unread page=%d code=read_busy", number)
                    return None, False
                try:
                    raster = await file_io(render, self.store, self.owner, file, number)
                finally:
                    slot.release()
                vision = await attachments.read_page(
                    self.service, raster, self.describing
                )
            page = attachments.page_result(vision, file.typed(number))
        except TimeoutError:
            LOGGER.info("turn_page_unread page=%d code=time_used", number)
            return None, False
        except Exception as error:
            # A fault of the page or the file carries another status; the rest is CORE and stays.
            status = getattr(error, "status_code", getattr(error, "status", 503))
            LOGGER.warning(
                "turn_page_unread owner_id=%s file=%s page=%d code=%s",
                self.owner,
                file.sha256[:12],
                number,
                getattr(error, "code", type(error).__name__),
            )
            return None, status != 503
        page["n"] = number
        if vision.get("description", "") is None:
            # Shown now but not saved: the page worker reads this picture again and describes it.
            self.hand_over([(file.sha256, number)])
            return page, True
        try:
            await file_io(self.store.pages.save_page, self.owner, file.sha256, page)
        except PageStoreError as error:
            LOGGER.warning(
                "turn_page_not_saved owner_id=%s file=%s page=%d code=%s",
                self.owner,
                file.sha256[:12],
                number,
                error.code,
            )
        return page, True

    def hand_over(self, pages):
        """Have the page worker read these (digest, number) before others."""
        if self.jobs is None:
            return
        for sha256 in dict.fromkeys(sha256 for sha256, _ in pages):
            self.jobs.ask(
                self.owner, sha256, [number for key, number in pages if key == sha256]
            )
