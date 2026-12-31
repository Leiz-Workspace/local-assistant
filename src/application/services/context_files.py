"""Fit the user's files into one request: the start of long files, less of earlier ones (ADR-252).

Both measure with the counter the composer uses. A file of this turn is never left out whole
while its start fits; the block of earlier files gives way before anything else does.
"""

import logging
import re

from apps.api.runtime.presets import (
    ANSWER_RESERVE,
    CONTEXT_RESERVE,
    CONTEXT_SIZE,
    RuntimePreset,
    get_preset,
)
from src.application.services.earlier_files import (
    equal_shares,
    is_earlier_files,
    names_only,
    parse,
    shortened,
    shown_parts,
    shrunk,
    start_of,
)

LOGGER = logging.getLogger(__name__)
# How the chat route encodes an attachment (``attachment_evidence``).
FILE_HEAD = b"Attached file: "
FILE_ID_HEAD = re.compile(rb" \(file_id=[0-9a-f-]{36}\)$")
KEPT_ID = re.compile(r" \(file_id=([0-9a-f-]{36})\)$")
KEPT_TEXT_SHORTENED = (
    "\n[attachment text shortened here to fit: the file goes on after this line, and its whole "
    "text is kept under its file_id. An answer about the whole file (every, how many, the last, "
    "the only, none) needs the rest: first search it with file.grep or read on with "
    "file.read_range on this file_id, without asking the user. When these tools are not offered, "
    "say that only the start was read]"
)
TEXT_SHORTENED = (
    "\n[only the start of this file is shown here: the rest had no room in this request. Say "
    "so when it matters, and do not guess what it says]"
)
# Output left free beside texts the host itself cuts to size, on top of the least the level
# needs: a request filled to the last token would leave an answer of 512 tokens.
OUTPUT_ROOM = 2560
# Below this a cut file says nothing: it is named as not read instead.
MIN_FILE_BYTES = 600
FIT_TRIES = 4
# What stays of a cut file once a search of the turn found its lines: enough to know the file.
SEARCHED_BYTES = 4096


def fill_limit(preset, spare=0):
    """The most input tokens a request may reach by adding texts the host can cut.

    At least the room Balanced needs to think stays free, whatever the level of this call: a
    quick agent step comes before the thinking answer over the same texts.
    """
    floors = []
    for level in (preset, RuntimePreset.BALANCED):
        budget = get_preset(level).reasoning_budget
        floors.append(ANSWER_RESERVE + (budget if budget and budget > 0 else 0))
    return CONTEXT_SIZE - CONTEXT_RESERVE - max(floors) - OUTPUT_ROOM - spare


def is_file(raw):
    """Whether one piece of raw evidence is a file attached to this turn."""
    return raw.startswith(FILE_HEAD)


def is_cut(raw):
    """Whether a piece of evidence is a file of this turn that holds only its start."""
    ends = (KEPT_TEXT_SHORTENED.encode("utf-8"), TEXT_SHORTENED.encode("utf-8"))
    return is_file(raw) and raw.endswith(ends)


def kept_id(head):
    """The kept file id a head line of one file names, or None."""
    found = KEPT_ID.search(head)
    return found[1] if found else None


def cut_file_ids(evidence):
    """The ids of the kept files of which this evidence does not hold the whole text."""
    ids = []
    for raw in evidence:
        if is_earlier_files(raw):
            ids += [kept_id(item.label) for item in parse(raw) if not item.whole]
        elif is_cut(raw):
            ids.append(kept_id(raw.split(b"\n", 1)[0].decode("utf-8", "replace")))
    return [identifier for identifier in dict.fromkeys(ids) if identifier]


def shortened_file(raw, named, size):
    """The start of one attachment in at most ``size`` bytes, closed by an honest marker.

    ``named`` is the same attachment as an agent step names it: with a file id the marker
    says how to read on, without one only that the rest is missing.
    """
    source = named if named is not None and is_file(named) else raw
    head, _, text = source.partition(b"\n\n")
    marker = KEPT_TEXT_SHORTENED if FILE_ID_HEAD.search(head) else TEXT_SHORTENED
    text = text.decode("utf-8", "replace")
    text = text.removesuffix(KEPT_TEXT_SHORTENED).removesuffix(TEXT_SHORTENED)
    head += b"\n\n"
    marker = marker.encode("utf-8")
    room = size - len(head) - len(marker)
    return head + start_of(text, room).encode("utf-8") + marker


def after_search(evidence, names, ids, report):
    """The evidence with a short start of each cut file in ``ids``, whose lines a search found.

    Beside 21,000 tokens of its start the few lines found at the end of a log went unread.
    ``report`` tells which files the last request held only in part; whole ones stay whole.
    """
    cut = {row["index"] for row in report.get("shortened", ())}
    evidence = list(evidence)
    for index, raw in enumerate(evidence):
        if is_earlier_files(raw):
            shown = report.get("earlier_shown") or shown_parts(raw)
            places = [
                place
                for place, (item, part) in enumerate(zip(parse(raw), shown))
                if part != "all" and kept_id(item.label) in ids
            ]
            evidence[index] = shortened(raw, places, SEARCHED_BYTES)
        elif is_file(raw) and (index in cut or is_cut(raw)):
            named = names[index] if len(names) == len(evidence) else raw
            head = named.split(b"\n", 1)[0].decode("utf-8", "replace")
            if kept_id(head) in ids and len(raw) > SEARCHED_BYTES:
                evidence[index] = shortened_file(raw, named, SEARCHED_BYTES)
    return evidence


async def shorten_files(items, names, count, limit):
    """Cut this turn's files so that they fit together; None when not even starts fit.

    ``items`` maps an index to raw evidence and ``count`` counts the request holding such a
    mapping. Returns (the mapping to send, {index: bytes} of the files cut). Results after the
    files keep their place while the files get at least half of the room.
    """
    files = {index: len(raw) for index, raw in items.items() if is_file(raw)}
    if not files:
        return None
    kept = {index: raw for index, raw in items.items() if index not in files}
    after = [index for index in kept if index > min(files)]
    rest = await count(kept)
    if after:
        first = {index: raw for index, raw in kept.items() if index not in after}
        least = (limit - await count(first)) // 2
        while after and limit - rest < least:
            del kept[after.pop()]
            rest = await count(kept)
    if rest >= limit:
        return None
    whole = await count({**kept, **{index: items[index] for index in files}})
    density = max(whole - rest, 1) / sum(files.values())
    room = int((limit - rest) / density * 0.98)
    for _ in range(FIT_TRIES):
        shares = equal_shares(files, room)
        cut = {index: size for index, size in shares.items() if size < files[index]}
        if cut and min(cut.values()) < MIN_FILE_BYTES:
            return None
        sent = dict(kept)
        for index in files:
            sent[index] = (
                shortened_file(items[index], names.get(index), cut[index])
                if index in cut
                else items[index]
            )
        tokens = await count(sent)
        if tokens <= limit:
            LOGGER.info(
                "context_files_shortened files=%d cut=%d tokens=%d",
                len(files),
                len(cut),
                tokens,
            )
            return dict(sorted(sent.items())), cut
        room = int(room * (limit - rest) / (tokens - rest) * 0.97)
    return None


async def fit_earlier_files(raw, count, limit):
    """The largest form of the earlier-files block a request has room for.

    ``count`` counts the request holding a given form. The names alone are returned when
    nothing more fits: whether they do is the caller's question.
    """
    if (whole := await count(raw)) <= limit:
        return raw
    names = names_only(raw)
    least = await count(names)
    density = max(whole - least, 1) / max(len(raw) - len(names), 1)
    room = (limit - least) / density * 0.98
    for _ in range(FIT_TRIES):
        form = shrunk(raw, len(names) + int(room)) if room > 0 else names
        if form == names:
            break
        tokens = await count(form)
        if tokens <= limit:
            return form
        room *= (limit - least) / (tokens - least) * 0.97
    return names
