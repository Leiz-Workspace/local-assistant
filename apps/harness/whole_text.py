"""Take the whole text of a kept file as numbered units, for a turn that needs all of it.

A unit is a page, a slide, a sheet or a passage of a few lines. The extraction slot is held for
one pass at a time, so a long file never keeps the uploads of others waiting. Audit lines carry
counts, codes and ids only.
"""

import logging
import time

from apps.api.services.files import file_io
from apps.harness import chat_tools, document_tools
from apps.harness.attachments import SOURCE_POLICY, is_scanned
from src.application.services.earlier_files import start_of
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.page_text import READ, TYPED, SavedPages
from src.application.services.whole_notes import Unit
from src.infrastructure.artifact_store import ArtifactStoreError
from src.infrastructure.page_store import KINDS, RECORDINGS, TEXT
from src.infrastructure.pdf_extractor import extract_pdf_range

LOGGER = logging.getLogger(__name__)
# Of one file: about twice what one turn can read in parts.
WHOLE_BYTES = 5 * 1024 * 1024 // 2
# Of a PDF in one pass. The sandbox ends it after ten seconds; dense pages took 1.2.
PASS_BYTES = 256 * 1024
PASSAGE_BYTES = 2000
# A longer slide, sheet or line is cut.
UNIT_BYTES = 8 * 1024
KEPT_TEXTS = 4
# The last texts: {(owner, digest, suffix, limit, state of its pages): (units, complete)}.
TEXTS: dict = {}


class SlotBusy(Exception):
    """Somebody else kept the extraction slot for too long."""

    code = "extraction_busy"


async def in_slot(slot, function, *arguments, **parameters):
    """Run one pass in a thread, with the extraction slot held for as long as it takes."""
    if not await chat_tools.take_slot(slot):
        raise SlotBusy
    try:
        return await file_io(function, *arguments, **parameters)
    finally:
        slot.release()


def packed(lines, room):
    """Pack numbered lines that hold something into groups of at most ``room`` bytes.

    A line longer than UNIT_BYTES is cut at a blank; any other stands whole, alone if need be.
    """
    group, used = [], 0
    for number, line in lines:
        rest = line if line.strip() else ""
        while rest:
            # Only blanks may leave nothing of a start that was cut at one of them.
            line = start_of(rest, UNIT_BYTES) or rest[: UNIT_BYTES // 4]
            rest = rest[len(line) :].lstrip()
            size = len(line.encode("utf-8")) + 1
            if group and used + size > room:
                yield group
                group, used = [], 0
            group.append((number, line))
            used += size
    if group:
        yield group


def passages(lines):
    """The ``Unit`` of numbered lines, in passages that name the lines as file.read_range does."""
    units = []
    for group in packed(lines, PASSAGE_BYTES):
        first, last = group[0][0], group[-1][0]
        label = f"dòng {first}" if first == last else f"dòng {first}–{last}"
        text = "\n".join(line for _, line in group)
        units.append(Unit(len(units) + 1, label, text))
    return units


def section_units(suffix, sections):
    """The slides or sheets that hold something; a long one in pieces with the same number."""
    units = []
    for number, name, lines in sections:
        label = f"slide {number}"
        if suffix == "xlsx":
            label = f"trang tính {' '.join(str(name).split())}"
        for group in packed(((number, line) for line in lines), UNIT_BYTES):
            units.append(Unit(number, label, "\n".join(line for _, line in group)))
    return units


def within(units, limit):
    """(the units that ``limit`` bytes hold, whether these are all)."""
    room = limit
    for place, unit in enumerate(units):
        room -= len(unit.text.encode("utf-8"))
        if room < 0:
            return units[:place], False
    return units, True


def text_units(stream, limit):
    """(units, complete) of a text file; no more of it is read than ``limit`` holds."""
    lines, room, complete = [], limit, True
    for number, line in chat_tools.text_lines(stream):
        room -= len(line.encode("utf-8")) + 1
        if room < 0:
            complete = False
            break
        # Of such a line only the start was read.
        complete = complete and len(line) < chat_tools.LINE_CHARS
        lines.append((number, line))
    return passages(lines), complete


def office_units(stream, suffix, saved, limit):
    """(units, complete) of an Office file with the text of its read pictures."""
    sections, _, part = chat_tools.office_view(stream, suffix, saved)
    if suffix != "docx":
        units, complete = within(section_units(suffix, sections), limit)
    else:
        lines = [line for line in sections[0][2] if line.strip()]
        units, complete = within(passages(enumerate(lines, 1)), limit)
    return units, complete and not part


def page_units(pages, saved):
    """(units, complete) of extracted PDF pages, with the text read from scans.

    A scan without text and an empty page are no unit. The record says which pages are scans;
    where it says nothing, a page without usable letters leaves the text incomplete.
    """
    units, complete = [], True
    known = 0 if saved is None else saved.record["surveyed"]
    for page in pages:
        number, text = page["page_number"], page["text"]
        if number > known:
            if is_scanned(text):
                complete = False
                continue
        else:
            typed = saved.typed(number, text)
            told = saved.page(number, typed)
            if told.state not in (TYPED, READ):
                continue
            # What stands both typed and in the picture would be noted, and counted, twice.
            text = saved.once(number, typed) if told.state == READ else told.text
        if text.strip():
            units.append(Unit(number, f"trang {number}", text))
    return units, complete


async def pdf_units(slot, stream, saved, deadline, limit):
    """(units, complete, settled) of a PDF, in passes; ``settled`` unless the time was over."""
    units, complete = [], True
    first, room = 1, limit
    while True:
        if time.monotonic() >= deadline:
            return units, False, False
        try:
            pages, count = await in_slot(
                slot,
                extract_pdf_range,
                stream,
                max_file_bytes=SOURCE_POLICY.max_file_bytes,
                first=first,
                text_budget=PASS_BYTES,
            )
        except (SlotBusy, StoragePolicyError) as error:
            LOGGER.warning("whole_text_stopped code=%s first=%d", error.code, first)
            return units, False, False
        found, whole = page_units(pages, saved)
        fitting, all_fit = within(found, room)
        units += fitting
        room -= sum(len(unit.text.encode("utf-8")) for unit in fitting)
        complete = complete and whole and all_fit
        if not all_fit or not pages or pages[-1]["page_number"] >= count:
            return units, complete, True
        first = pages[-1]["page_number"] + 1


async def file_units(
    slot, store, owner, kind, row, deadline, limit=WHOLE_BYTES, seen=None
):
    """(units, complete): the text of one kept file up to ``limit`` bytes, in reading order.

    ``kind`` and ``row`` are where the store holds it: an edited copy goes by its own row.
    ``deadline`` is a time.monotonic() after which no further pass starts. ``complete`` says that
    the units reach the end of the file. Scans and pictures its page record lists as unread are
    not counted there: they are no units, and ``SavedPages`` names them. A file that cannot be
    read now gives what there is, with ``complete`` False. ``seen`` looks up the saved pages in
    place of ``SavedPages.of``.
    """
    suffix = row["name"].rsplit(".", 1)[-1].lower()
    saved = await file_io(seen or SavedPages.of, store, owner, row["sha256"])
    state = None if saved is None else (saved.digest, saved.record["surveyed"])
    # What was heard of a recording may change in ways the digest of its pages does not tell.
    recording = saved is not None and saved.record["kind"] in RECORDINGS
    key = str(owner), row["sha256"], suffix, limit, state
    if key in TEXTS:
        TEXTS[key] = TEXTS.pop(key)
        units, complete = TEXTS[key]
        return list(units), complete
    started = time.monotonic()
    if started >= deadline:
        return [], False
    try:
        stream = await in_slot(
            slot,
            document_tools.open_verified_source,
            store,
            owner,
            kind,
            row,
            suffix,
            reading=True,
            close_result=True,
        )
        with stream:
            settled = True
            if suffix == "pdf":
                units, complete, settled = await pdf_units(
                    slot, stream, saved, deadline, limit
                )
            elif suffix in KINDS:
                units, complete = await in_slot(
                    slot, office_units, stream, suffix, saved, limit
                )
            else:
                units, complete = await file_io(text_units, stream, limit)
    except (ArtifactStoreError, StoragePolicyError, SlotBusy) as error:
        LOGGER.warning(
            "whole_text_failed owner_id=%s file=%s code=%s",
            owner,
            row["sha256"][:12],
            error.code,
        )
        return [], False
    if settled and not recording:
        TEXTS[key] = units, complete
        while len(TEXTS) > KEPT_TEXTS:
            TEXTS.pop(next(iter(TEXTS)))
    LOGGER.info(
        "whole_text_taken owner_id=%s file=%s units=%d complete=%s ms=%d",
        owner,
        row["sha256"][:12],
        len(units),
        "yes" if complete else "no",
        round((time.monotonic() - started) * 1000),
    )
    return list(units), complete


def open_text_record(store, owner, row):
    """Whether notes can be kept beside a file; one of plain text gets a record for them.

    A PDF or an Office file without a record gets none here: the wrong kind would keep its scans
    and pictures from being read. Raises PageStoreError. Disk work: off the event loop.
    """
    if store.pages is None:
        return False
    if store.pages.record(owner, row["sha256"]) is None:
        if row["name"].rsplit(".", 1)[-1].lower() in KINDS:
            return False
        store.pages.open_record(owner, row["sha256"], TEXT, 0, 0, [], [])
        # A deletion before the record existed had nothing to forget.
        with store.lock:
            store.forget_pages({**row, "owner_id": str(owner)})
    return store.pages.record(owner, row["sha256"]) is not None
