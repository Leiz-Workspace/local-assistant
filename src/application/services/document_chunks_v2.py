"""Chunk one extracted text with overlap, structure-aware cuts and section metadata (ADR-221 §4.6).

structured-chunks-v2 reads the text the harness extracts (the /read rendering): PDF pages
start with a "Trang N" line, slides with "--- Slide N ---", worksheets with
"--- Trang tính N: name ---", Word and Markdown headings with "#". It cuts each chunk at
the best boundary near its byte budget (a page, slide, sheet or heading start, then a blank
line, a line, a sentence end, a space) and starts the next chunk OVERLAP_RATIO of the budget
earlier, never across a page, slide, sheet or heading start. Every chunk keeps one exact
span of the text, as in structured-chunks-v1.

Only numbers and offset locators enter the chunk (and so the Qdrant payload): the page,
slide or sheet range and the heading ancestry as "#text&char=<offset>" locators. The text
of that metadata (heading, sheet name) is returned beside the chunks for host-side use.
"""

import bisect
import hashlib
import logging
import math
import re
from itertools import accumulate

from src.application.services.document_chunks import (
    MAX_CHUNKS,
    MAX_REPLY_BYTES,
    MAX_SOURCE_BYTES,
    canonical,
)
from src.application.services.file_storage_policy import StoragePolicyError

logger = logging.getLogger(__name__)
CHUNKER_V2 = "structured-chunks-v2"
# Registered before any measurement (ADR-221 §4.6): the next chunk starts this share of the
# byte budget before the previous one ends.
OVERLAP_RATIO = 0.15
# A chunk ends at the best boundary in the last WINDOW_RATIO of its byte budget, or at the
# last page, slide, sheet or heading start in the last STRONG_WINDOW_RATIO of it (also when
# the rest of the text fits), so a chunk rarely runs on into the next section.
WINDOW_RATIO = 0.30
STRONG_WINDOW_RATIO = 0.60
MAX_META_CHARS = 200
SENTENCE_END = frozenset(".!?…")
WIDE_SENTENCE_END = frozenset("。！？")
# Section markers of the extracted text, per file type; the number must grow.
MARKERS = {
    "pdf": ("page", re.compile(r"^Trang (\d{1,6})$", re.M)),
    "pptx": ("slide", re.compile(r"^--- Slide (\d{1,6}) ---$", re.M)),
    "xlsx": ("sheet", re.compile(r"^--- Trang tính (\d{1,6}): (.*) ---$", re.M)),
}
# A UTF-8 BOM (kept by the text decoder) may precede the first heading.
HEADING = re.compile(r"^\ufeff?(#{1,6}) +(\S[^\n]*)$", re.M)
# A Markdown code fence line: indentation, then (on an opening line only) a list marker,
# then ``` or ~~~ and the rest of the line. "#" lines inside a fence are code comments.
FENCE = re.compile(
    r"^\ufeff?([ \t]*)((?:[-*+]|\d{1,9}[.)])[ \t]+)?(`{3,}|~{3,})([^\n]*)$", re.M
)
HEADING_TYPES = frozenset({"docx", "md"})
# Only Markdown has code fences; a Word paragraph starting with ``` is plain text.
FENCE_TYPES = frozenset({"md"})


def overlap_bytes(max_bytes):
    """The overlap budget of one chunk size (15% of the size, rounded up)."""
    return math.ceil(max_bytes * OVERLAP_RATIO)


def source_limit(max_bytes):
    """The bound on the summed chunk text of one v2 view: the source plus one overlap per chunk."""
    return MAX_SOURCE_BYTES + MAX_CHUNKS * overlap_bytes(max_bytes)


def _markers(text, suffix):
    """Return [(offset, kind, number, name)] of section markers that start a block, in order."""
    found = []
    spec = MARKERS.get(suffix)
    if spec is None:
        return found
    kind, pattern = spec
    candidates = []
    for match in pattern.finditer(text):
        start = match.start()
        # A marker starts the text or follows the blank line that separates blocks.
        if start and text[max(0, start - 2) : start] != "\n\n":
            continue
        # A PDF page block is "Trang N\n" plus the stripped page text, so a printed footer
        # ("Trang 45" before a blank line or at the end) is not a marker. Slides and sheets
        # may start with an empty line (a leading line break in the first paragraph).
        if kind == "page":
            following = text[match.end() : match.end() + 2]
            if len(following) < 2 or following[0] != "\n" or following[1].isspace():
                continue
        name = match[2] if kind == "sheet" else None
        candidates.append((start, kind, int(match[1]), name))
    return _increasing(candidates)


def _increasing(candidates):
    """A longest run of candidates whose numbers grow.

    The renderer numbers its blocks in order, so a body line that looks like a marker (a
    table-of-contents entry "Trang 40", a running header) falls outside that run instead of
    hiding every real marker after it.
    """
    tails, links, previous = [], [], [None] * len(candidates)
    for index, item in enumerate(candidates):
        place = bisect.bisect_left(tails, item[2])
        if place < len(tails) and tails[place] == item[2]:
            # The same number again (a running header "Trang p" inside page p): the
            # earlier candidate, the block start, keeps it.
            continue
        previous[index] = links[place - 1] if place else None
        if place == len(tails):
            tails.append(item[2])
            links.append(index)
        else:
            tails[place] = item[2]
            links[place] = index
    run, index = [], links[-1] if links else None
    while index is not None:
        run.append(candidates[index])
        index = previous[index]
    return run[::-1]


def _fences(text):
    """Fenced code ranges [open, close) of a Markdown text.

    An opening fence may follow a list marker; its closing line has no list marker. A fence
    opened in a list item also ends where the item ends (the first later non-blank line
    indented less than the fence), and an unclosed fence runs to the end of the text.
    """
    fenced, opened = [], None
    lines = text.split("\n")
    offset = 0
    for line in lines:
        start, offset = offset, offset + len(line) + 1
        if opened is not None and opened[3] is not None and line.strip():
            indent = len(line) - len(line.lstrip(" \t\ufeff"))
            if indent < opened[3]:
                # The list item ended: its fence ends here too.
                fenced.append((opened[0], start))
                opened = None
        match = FENCE.match(line)
        if match is None:
            continue
        indent, marker, fence, rest = match.groups()
        if opened is None:
            if fence[0] == "`" and "`" in rest:
                # Inline code such as "```x``` ...", not a fence.
                continue
            content = len(indent) + len(marker) if marker else None
            opened = (start, fence[0], len(fence), content)
        elif (
            not marker
            and fence[0] == opened[1]
            and len(fence) >= opened[2]
            and not rest.strip()
        ):
            fenced.append((opened[0], min(offset, len(text))))
            opened = None
    if opened is not None:
        fenced.append((opened[0], len(text)))
    return fenced


def _headings(text, suffix):
    """Return [(offset, level, title)] of heading lines in order."""
    if suffix not in HEADING_TYPES:
        return []
    fenced = _fences(text) if suffix in FENCE_TYPES else []
    starts = [item[0] for item in fenced]
    found = []
    for match in HEADING.finditer(text):
        place = bisect.bisect_right(starts, match.start()) - 1
        if place >= 0 and match.start() < fenced[place][1]:
            continue
        found.append((match.start(), len(match[1]), match[2].strip()))
    return found


class _Cutter:
    """Choose chunk boundaries over one text using UTF-8 byte prefix sums."""

    def __init__(self, text, strong):
        self.text = text
        self.strong = frozenset(strong)
        self.ordered = sorted(strong)
        self.prefix = [0, *accumulate(len(char.encode()) for char in text)]

    def bytes(self, start, end):
        return self.prefix[end] - self.prefix[start]

    def furthest(self, start, budget):
        """The largest end with bytes(start, end) <= budget."""
        return bisect.bisect_right(self.prefix, self.prefix[start] + budget) - 1

    def earliest(self, end, budget):
        """The smallest start with bytes(start, end) <= budget."""
        return bisect.bisect_left(self.prefix, self.prefix[end] - budget)

    def priority(self, offset):
        text = self.text
        if offset in self.strong:
            return 5
        before = text[offset - 1]
        if before == "\n":
            return 4 if offset >= 2 and text[offset - 2] == "\n" else 3
        if before in WIDE_SENTENCE_END:
            return 2
        if before in " \t" and offset >= 2 and text[offset - 2] in SENTENCE_END:
            return 2
        return 1 if before.isspace() else 0

    def end(self, start, max_bytes):
        """Cut at the last strong boundary in the last STRONG_WINDOW_RATIO of the budget, else
        at the best boundary in the last WINDOW_RATIO of it (latest on a tie)."""
        hard = min(self.furthest(start, max_bytes), len(self.text))
        lowest = self.furthest(
            start, max_bytes - math.floor(max_bytes * STRONG_WINDOW_RATIO)
        )
        place = bisect.bisect_right(self.ordered, hard) - 1
        if place >= 0 and self.ordered[place] > max(lowest, start):
            return self.ordered[place]
        if hard >= len(self.text):
            return len(self.text)
        floor = self.furthest(start, max_bytes - math.floor(max_bytes * WINDOW_RATIO))
        best, chosen = 0, hard
        for offset in range(hard, max(floor, start + 1) - 1, -1):
            rank = self.priority(offset)
            if rank > best:
                best, chosen = rank, offset
                if rank == 5:
                    break
        return chosen

    def next_start(self, start, end, overlap):
        """Start the next chunk up to ``overlap`` bytes before ``end``, never across a strong boundary."""
        if end in self.strong:
            return end
        floor = max(self.earliest(end, overlap), start + 1)
        best, chosen = 0, None
        for offset in range(end - 1, floor - 1, -1):
            rank = self.priority(offset)
            if rank == 5:
                # The latest section start: the next chunk begins with that section.
                return offset
            # Earliest on a tie: the most overlap within the budget.
            if rank >= best and rank > 0:
                best, chosen = rank, offset
        return floor if chosen is None else chosen


def build_chunks_v2(source, text, suffix, max_bytes=2048):
    """Return (payload, meta) for one extracted text; payload has the build_chunks shape.

    ``meta`` holds, per chunk, the host-side metadata text (page/slide/sheet, sheet name,
    nearest heading) that never enters the chunk itself.
    """
    if type(max_bytes) is not int or not 256 <= max_bytes <= 8192:
        raise StoragePolicyError("chunk_size_invalid", 422)
    if len(text.encode()) > MAX_SOURCE_BYTES:
        raise StoragePolicyError("chunk_limits_exceeded", 413)
    locator = f"file:{source.file_id}#text"
    identity = dict(
        source.identity(),
        sha256=source.sha256,
        processor=source.processor,
        chunker=CHUNKER_V2,
        max_bytes=max_bytes,
    )
    markers = _markers(text, suffix)
    headings = _headings(text, suffix)
    marker_offsets = [item[0] for item in markers]
    heading_offsets = [item[0] for item in headings]
    # The heading ancestry in force from each heading on.
    ancestry, stack = [], []
    for offset, level, title in headings:
        stack = [item for item in stack if item[1] < level] + [(offset, level, title)]
        ancestry.append(list(stack))
    cutter = _Cutter(text, set(marker_offsets) | set(heading_offsets))
    overlap = overlap_bytes(max_bytes)
    chunks, meta, empty = [], [], []
    reply_bytes = 0
    start = 0
    while start < len(text):
        end = cutter.end(start, max_bytes)
        piece = text[start:end]
        if piece.strip():
            if len(chunks) >= MAX_CHUNKS:
                raise StoragePolicyError("chunk_limits_exceeded", 413)
            structure, info = {}, {}
            first = bisect.bisect_right(marker_offsets, start) - 1
            last = bisect.bisect_left(marker_offsets, end) - 1
            if last >= 0:
                head = markers[max(first, 0)] if first >= 0 else markers[0]
                tail = markers[last]
                kind = tail[1]
                # Text before the first marker (a document preamble) counts from it.
                lowest = head[2] if first >= 0 else markers[0][2]
                structure["section"] = dict(kind=kind, first=lowest, last=tail[2])
                info[kind] = lowest if lowest == tail[2] else f"{lowest}-{tail[2]}"
                if kind == "sheet":
                    info["sheet_name"] = head[3][:MAX_META_CHARS]
            # The heading of the section that holds most of the chunk: a heading inside the
            # chunk lies in its first STRONG_WINDOW_RATIO share (end() cuts at a later one),
            # so the chunk often runs from the end of one section into the next.
            inside = heading_offsets[
                bisect.bisect_right(heading_offsets, start) : bisect.bisect_left(
                    heading_offsets, end
                )
            ]
            bounds = [start, *inside, end]
            widest = max(
                range(len(bounds) - 1),
                key=lambda item: (bounds[item + 1] - bounds[item], item),
            )
            place = bisect.bisect_right(heading_offsets, bounds[widest]) - 1
            section_path = []
            if place >= 0:
                section_path = [
                    dict(level=level, locator=f"{locator}&char={offset}")
                    for offset, level, _ in ancestry[place]
                ]
                info["heading"] = ancestry[place][-1][2][:MAX_META_CHARS]
            chunk = dict(
                kind="text",
                locator=locator,
                text=piece,
                spans=[dict(locator=locator, field="text", start=start, end=end)],
                structure=structure,
                section_path=section_path,
                quality={},
            )
            chunk["id"] = (
                "chk_"
                + hashlib.sha256(
                    canonical(dict(identity=identity, chunk=chunk)).encode()
                ).hexdigest()
            )
            reply_bytes += len(canonical(chunk).encode()) + 1
            if reply_bytes > MAX_REPLY_BYTES:
                raise StoragePolicyError("chunk_limits_exceeded", 413)
            chunks.append(chunk)
            meta.append(info)
        if end >= len(text):
            break
        start = cutter.next_start(start, end, overlap)
    if not chunks:
        empty.append(
            dict(
                locator=locator,
                status="empty_extracted_field",
                section_path=[],
                quality={},
            )
        )
    scope = hashlib.sha256(canonical(source.identity()).encode()).hexdigest()
    payload = dict(
        file_id=str(source.file_id),
        sha256=source.sha256,
        processor=source.processor,
        chunker=CHUNKER_V2,
        max_bytes=max_bytes,
        span_unit="unicode_code_points",
        content_trust="untrusted",
        access=dict(
            visibility="private", principal_id=str(source.owner_id), scope=scope
        ),
        chunks=chunks,
        empty_sources=empty,
    )
    if len(canonical(payload).encode()) > MAX_REPLY_BYTES:
        raise StoragePolicyError("chunk_limits_exceeded", 413)
    logger.info(
        "document_chunks_v2_built file_id=%s chunks=%d", source.file_id, len(chunks)
    )
    return payload, meta
