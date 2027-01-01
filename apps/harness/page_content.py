"""Open the page record of a kept file and compose its text from what was read of it so far.

The upload and every later chat turn compose here, so one file reads the same in both.
"""

from apps.harness import office_text
from apps.harness.attachments import (
    ATTACHMENT_BYTES,
    HEADER_RESERVE,
    SEEN_TEXT_LABEL,
    SOURCE_POLICY,
    evidence_bytes,
    header,
    office_reader,
    section,
)
from apps.harness.page_survey import FIGURE, survey
from src.application.services.page_text import (
    MODEL_METHOD,
    READ,
    UNREAD,
    UNREADABLE,
    number_ranges,
    quoted,
    section_place,
    unread_lines,
)
from src.application.services.plan_script import DESCRIPTION_LABEL
from src.infrastructure.office_pictures import list_pictures
from src.infrastructure.pdf_extractor import extract_pdf_prefix

# The lines of an Office file kept beside its pictures: more than any limit of a chat turn.
KEPT_LINE_BYTES = 2 * ATTACHMENT_BYTES
# What the page reader can add to; a figure waits until somebody names its page.
ITEMS = frozenset({"no_text", "typed_over_scan", FIGURE})
HIDDEN_LINES = frozenset({office_text.HIDDEN_SLIDE_LINE, office_text.HIDDEN_SHEET_LINE})


def native_pages(pages):
    """The typed text of extracted PDF pages as the page store keeps it."""
    return [[page["page_number"], None, page["text"].split("\n")] for page in pages]


def scanned_items(source, pages):
    """The pages of one extracted slice that hold more than their letters, as items of a record."""
    found = survey(source, pages, max_file_bytes=SOURCE_POLICY.max_file_bytes)
    return [{"n": number, "why": why} for number, why in found.items() if why in ITEMS]


def native_sections(sections):
    """The first lines of an Office file; every slide and sheet stays, so their count is right."""
    kept, room = [], KEPT_LINE_BYTES
    for number, name, lines in sections:
        part = []
        for line in lines:
            if room <= 0:
                break
            part.append(office_text.cut_utf8(line, room))
            room -= len(part[-1].encode("utf-8")) + 1
        kept.append([number, name, part])
    return kept


def open_file_record(
    store,
    owner,
    row,
    source,
    suffix,
    pages=None,
    page_count=None,
    sections=None,
    note="",
    part=False,
):
    """Return the page record of one kept file, or None when the file is gone.

    A file without a record gets one: a PDF is surveyed as far as ``pages`` go, of an Office file
    the pictures are listed. ``pages`` with ``page_count`` and ``sections`` are what an upload
    already extracted; without them the file is read here. ``note`` and ``part`` are kept for the
    turns that compose the text again: what the header says of the file, and whether ``sections``
    are only its first part. In an Office record "total" also counts the pictures no reader opens,
    which are not among the items.
    Raises PageStoreError when it cannot be saved and StoragePolicyError when the file cannot be
    read. This is sandbox and disk work: off the event loop, with the extraction slot held.
    """
    digest = row["sha256"]
    record = store.pages.record(owner, digest)
    if record is not None:
        return record
    if suffix == "pdf":
        if pages is None:
            pages, page_count = extract_pdf_prefix(
                source,
                max_file_bytes=SOURCE_POLICY.max_file_bytes,
                text_budget=ATTACHMENT_BYTES,
            )
        items, native = scanned_items(source, pages), native_pages(pages)
        total, surveyed = page_count, pages[-1]["page_number"]
    else:
        if sections is None:
            reader, render = office_reader(suffix)
            view = reader(source)
            sections, note = render(view), office_text.part_note(view)
            part = bool(note)
        pictures, unreadable = list_pictures(
            source, suffix, max_file_bytes=SOURCE_POLICY.max_file_bytes
        )
        items = [
            {"n": picture["n"], "why": "picture", "place": picture["place"]}
            | ({"hidden": True} if picture["hidden"] else {})
            for picture in pictures
        ]
        native = native_sections(sections)
        total = surveyed = len(pictures) + unreadable
    store.pages.open_record(
        owner, digest, suffix, total, surveyed, items, native, note=note, part=part
    )
    # A deletion before the record existed had nothing to forget.
    with store.lock:
        store.forget_pages({**row, "owner_id": str(owner)})
    return store.pages.record(owner, digest)


def without_description(text):
    """The words of a read page without the description of its picture, if it has both."""
    if text.startswith(DESCRIPTION_LABEL):
        return text.partition(f"\n\n{SEEN_TEXT_LABEL}\n\n")[2] or text
    return text


def pdf_blocks(saved_pages, typed, asked, budget):
    """(blocks, cut): (number, state, text) of the pages that fit, those asked for first.

    ``cut`` is None, or the number of the first page that did not fit whole.
    """
    numbers = sorted({*typed, *saved_pages.items})
    first = [number for number in dict.fromkeys(asked) if number in numbers]
    blocks, used = [], 0
    for number in dict.fromkeys([*first, *numbers]):
        item = saved_pages.items.get(number, {})
        # Without a scan's reading its garbled letters say nothing.
        native = "" if item.get("why") == "no_text" else typed.get(number, "")
        page = saved_pages.page(number, native)
        if page.state in (UNREAD, UNREADABLE) and not native.strip():
            # The header names it.
            continue
        block = section(number, page.method, page.text)
        size = len(block.encode("utf-8")) + 2
        if used + size > budget and page.state == READ:
            # The description is an extra: it never pushes out text the file really holds.
            block = section(number, page.method, without_description(page.text))
            size = len(block.encode("utf-8")) + 2
        if used + size > budget:
            start = office_text.cut_utf8(block, budget - 2)
            if not blocks and start.partition("\n")[2].strip():
                blocks.append((number, page.state, start))
            return blocks, number
        blocks.append((number, page.state, block))
        used += size
    return blocks, None


def pdf_content(name, saved_pages, native, *, asked=(), limit, note=""):
    """(content, info) of a PDF within ``limit`` bytes of evidence, from its record alone.

    The pages in ``asked`` come first, then the others from the start of the file; what does not
    fit is named. ``native`` is the typed text as [number, name, lines]. A file without scans
    gives the text an upload has always given. ``note`` goes into the header, or else the one of
    the record.
    """
    note = note or saved_pages.record.get("note", "")
    total = saved_pages.record["total"]
    typed = {number: "\n".join(lines) for number, _, lines in native or ()}
    unread, unreadable = saved_pages.numbers(UNREAD), saved_pages.numbers(UNREADABLE)
    missing = {*unread, *unreadable}
    blocks, cut = pdf_blocks(
        saved_pages, typed, asked, limit - evidence_bytes(name, note) - HEADER_RESERVE
    )
    while True:
        shown = {number for number, _, _ in blocks}
        included = sorted(shown - missing)
        left = [
            number
            for number in range(1, total + 1)
            if number not in shown and number not in missing
        ]
        truncated = bool(left) or cut is not None
        plain = not saved_pages.items and included and limit == ATTACHMENT_BYTES
        document = dict(
            kind="pdf",
            page_count=total,
            included_pages=included,
            vlm_pages=sorted(number for number, state, _ in blocks if state == READ),
            omitted_pages=[],
            truncated=bool(truncated and plain),
            note=note,
        )
        lines = [header(document)]
        if not plain:
            lines += unread_lines(saved_pages)
            if truncated:
                told = f"Đã cắt bớt vì vượt giới hạn {limit // 1024} KB của một tệp đính kèm."
                if cut in shown:
                    told += f" Trang PDF {cut} chỉ có phần đầu."
                left = [n for n in left if n <= saved_pages.record["surveyed"]]
                if left:
                    # "Đọc hết chưa?" was answered with these as pages nobody read.
                    told += (
                        " Đã đọc nhưng không đủ chỗ ở đây: trang PDF "
                        f"{number_ranges(left)}."
                    )
                lines.append(told + " Đọc tiếp bằng file.read_range.")
        content = "\n\n".join(["\n".join(lines), *(text for _, _, text in blocks)])
        if evidence_bytes(name, content) <= limit:
            break
        if not blocks:
            content = office_text.cut_utf8(content, limit - evidence_bytes(name, ""))
            break
        cut = blocks.pop()[0]
    return content, dict(
        included_pages=included,
        vlm_pages=document["vlm_pages"],
        omitted_pages=unread,
        unreadable_pages=unreadable,
        truncated=truncated,
    )


def hidden_pictures(suffix, sections, saved_pages):
    """The numbers of the pictures a reader of the file does not see (ADR-222 §12.6)."""
    found = {n for n, item in saved_pages.items.items() if item.get("hidden")}
    for number, name, lines in sections:
        if lines and lines[0] in HIDDEN_LINES:
            found.update(saved_pages.at(section_place(suffix, number, name)))
    return found


def add_picture(suffix, part, hidden, lines):
    """Append the lines of one picture, marked when hidden; return the index of its title."""
    if hidden:
        label = (
            office_text.HIDDEN_CELLS_LABEL
            if suffix == "xlsx"
            else office_text.HIDDEN_LABEL
        )
        office_text.hidden_block(label, ["\n".join(part)], lines)
    else:
        lines += part
    return len(lines) - len(part)


def placed_pictures(suffix, sections, saved_pages, first=()):
    """(sections, needed): the read pictures after the lines of their place, but for ``first``.

    No line, row or slide number of the file moves. ``needed`` maps a picture to its section and
    to how many lines of that section have to be there to show the start of its text.
    """
    hidden = hidden_pictures(suffix, sections, saved_pages)
    result, needed = [], {}
    for number, name, lines in sections:
        # A typed line in the form of a picture title is not one.
        lines = [
            quoted(line) if f"({MODEL_METHOD}) ---" in line else line for line in lines
        ]
        for picture in saved_pages.at(section_place(suffix, number, name)):
            if picture in first or saved_pages.state(picture) != READ:
                continue
            part = saved_pages.picture(picture)
            title = add_picture(suffix, part, picture in hidden, lines)
            needed[picture] = number, title + min(len(part), 2)
        result.append((number, name, lines))
    return result, needed


def with_pictures(suffix, sections, saved_pages):
    """The sections of an Office file with the read pictures after the lines of their place."""
    return placed_pictures(suffix, sections, saved_pages)[0]


def first_pictures(suffix, sections, saved_pages, asked, room):
    """(numbers, blocks, cut): the read pictures asked for, as many as ``room`` bytes hold.

    ``cut`` is None, or the number of the last one when only its start is there.
    """
    hidden = hidden_pictures(suffix, sections, saved_pages)
    numbers, blocks = [], []
    for number in dict.fromkeys(asked):
        if saved_pages.state(number) != READ:
            continue
        title, *lines = saved_pages.picture(number)
        # The description is an extra: it never pushes out text the file really holds.
        words = without_description("\n".join(lines)).splitlines()
        for part in ([title, *lines], [title, *words]):
            block = []
            add_picture(suffix, part, number in hidden, block)
            block = "\n".join(block)
            size = len(block.encode("utf-8")) + 2
            if size <= room:
                break
        else:
            block = office_text.cut_utf8(block, room - 2)
            if block.partition(title)[2].strip(office_text.FENCE + "\n"):
                return [*numbers, number], [*blocks, block], number
            break
        numbers.append(number)
        blocks.append(block)
        room -= size
    return numbers, blocks, None


def first_note(saved_pages, first, cut):
    """The header line that says which pictures stand before the content, and where they are."""
    told = []
    for number in first:
        place = saved_pages.items[number].get("place") or {}
        where = [f"slide {place['slide']}"] if "slide" in place else []
        if "sheet" in place:
            where.append("trang tính " + " ".join(place["sheet"].split()))
        if number == cut:
            where.append("chỉ có phần đầu")
        told.append(f"{number} ({', '.join(where)})" if where else str(number))
    return f"\nChữ của hình được hỏi đến đặt trước phần nội dung: {', '.join(told)}."


def office_content(name, suffix, saved_pages, native, *, asked=(), limit, note=""):
    """(content, info) of an Office file with its read pictures, within ``limit`` bytes.

    ``native`` holds its sections as [number, name, lines]. The read pictures in ``asked`` come
    before the content, the others at their place. In ``info`` the included pages are slides or
    sheets; the other numbers are those of the pictures. ``note`` goes into the header, or else
    the one of the record; of a file that was read in part the text is never the whole.
    """
    native, note = native or [], note or saved_pages.record.get("note", "")
    read = saved_pages.numbers(READ)
    unread, unreadable = saved_pages.numbers(UNREAD), saved_pages.numbers(UNREADABLE)
    total = saved_pages.record["total"]
    budget = limit - evidence_bytes(name, note) - HEADER_RESERVE
    while True:
        first, blocks, cut = first_pictures(suffix, native, saved_pages, asked, budget)
        sections, needed = placed_pictures(suffix, native, saved_pages, first)
        room = budget - sum(len(block.encode("utf-8")) + 2 for block in blocks)
        body, included, truncated, partial, whole = office_text.fit_sections_lines(
            suffix, sections, room
        )
        truncated = truncated or cut is not None
        # By where the host put a picture: the file may hold a line that looks like its title.
        placed = {
            number
            for number, (section_number, lines) in needed.items()
            if whole.get(section_number, 0) >= lines
        }
        shown = [number for number in read if number in first or number in placed]
        content = office_text.office_header(
            suffix,
            len(sections),
            included,
            truncated,
            limit // 1024,
            False,
            partial,
            total,
            read=len(read),
            unreadable=total - len(read) - len(unread),
            note=note,
        )
        if first:
            content += first_note(saved_pages, first, cut)
        if shown and suffix == "docx":
            content += "\n" + (
                "Chữ trong hình nằm ở cuối phần nội dung; vị trí"
                if placed and not first
                else "Chữ trong các hình khác nằm ở cuối phần nội dung; vị trí"
                if placed
                else "Vị trí"
            )
            content += " của từng hình trong tài liệu Word không được xác định."
        left = [number for number in read if number not in shown]
        if left:
            content += (
                f"\nHình đã đọc nhưng không đủ chỗ ở đây: {number_ranges(left)}. "
                "Đọc tiếp bằng file.read_range."
            )
        content = "\n\n".join([content, *blocks])
        if body.strip():
            # Slides and sheets have a title of their own.
            title = "--- Nội dung tài liệu ---\n" if first and suffix == "docx" else ""
            content += "\n\n" + title + body
        over = evidence_bytes(name, content) - limit
        if over <= 0:
            break
        if not body.strip() and not first:
            content = office_text.cut_utf8(content, limit - evidence_bytes(name, ""))
            break
        budget -= over
    return content, dict(
        included_pages=included,
        vlm_pages=shown,
        omitted_pages=unread,
        unreadable_pages=unreadable,
        truncated=truncated or saved_pages.record.get("part", False),
    )
