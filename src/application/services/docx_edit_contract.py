"""Bind a model-written DOCX replacement plan to the docx_contract run edits and check the result (ADR-202 D10).

The planner sees a bounded listing of a verified DOCX view and answers ``{"edits": [...]}``
where each edit names an offered paragraph, optionally one of its runs, and the new text. The
host validates the answer without repair and expands it into a ``RewritePlan`` bound to the
source SHA-256: a paragraph edit without a run writes the text into the first run and empties
the others, which keeps the first run's formatting. After the sandboxed rewrite, the new view
must match the old one everywhere except the edited runs.
"""

import difflib
import json
import logging
import os
import re

from src.application.services.docx_contract import LINK_STYLES
from src.application.services.docx_contract import validate_plan as validate_rewrite
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.office_plan_contract import (
    STRING,
    OfficePlanError,
    file_name,
    keys,
    strict,
    text,
)

LOGGER = logging.getLogger(__name__)
LISTING_BYTES = 20 * 1024
EDIT_TEXT_CHARS = 8000
MAX_EDITS = 100
SUMMARY_CHARS = 240
NAME_SUFFIX = " (đã sửa)"
HEADING = re.compile(r"(?i)heading([1-9])?|title")


class DocxEditError(Exception):
    """Carry one finite edit code without document text."""

    def __init__(self, code):
        """Keep the public code."""
        self.code = code
        super().__init__(code)


def response_schema():
    """Return the response_format schema of an edit plan (structure only; bounds are checked later)."""
    edit = strict(
        {
            "paragraph_id": {"type": "integer"},
            "run_index": {"type": "integer"},
            "text": STRING,
        },
        ("paragraph_id", "text"),
    )
    return strict(
        {
            "edits": {"type": "array", "items": edit, "minItems": 1},
            "tracked_changes": {"type": "boolean"},
        },
        ("edits",),
    )


def locations(view):
    """Map paragraph ids inside tables to their table, row and column."""
    found = {}
    for table in view["tables"]:
        for cell in table["cells"]:
            for identifier in cell["paragraph_ids"]:
                found.setdefault(
                    identifier, (table["table_id"], cell["row"], cell["column"])
                )
    return found


def quoted(value):
    """Render one text as a JSON string so tabs, newlines and quotes stay unambiguous."""
    return json.dumps(value, ensure_ascii=False)


def paragraph_line(paragraph, place):
    """Render one paragraph of the listing: id, style or table cell, lock state and run texts."""
    label = f"P{paragraph['paragraph_id']}"
    if place is not None:
        label += f" bảng {place[0]} dòng {place[1]} cột {place[2]}"
    elif paragraph["style_id"]:
        label += f" {paragraph['style_id']}"
    if not paragraph["editable"]:
        return f"[{label} khóa] {quoted(paragraph['text'])}"
    runs = paragraph["runs"]
    if len(runs) == 1:
        return f"[{label}] {quoted(runs[0]['text'])}"
    parts = " ".join(
        f"R{run['run_index']}{' (liên kết)' if run.get('link') else ''}="
        f"{quoted(run['text'])}"
        for run in runs
    )
    return f"[{label}] {parts}"


def edit_listing(view, first=1, last=None, budget=LISTING_BYTES):
    """List non-empty paragraphs from first to last within the byte budget.

    Returns the listing text, the offered editable paragraphs by id, the ids shown and whether
    the listing stopped early. Locked paragraphs are shown for context but never offered.
    """
    places = locations(view)
    lines, offered, shown, used, truncated = [], {}, [], 0, False
    for paragraph in view["paragraphs"]:
        identifier = paragraph["paragraph_id"]
        if identifier < first or not paragraph["text"].strip():
            continue
        if last is not None and identifier > last:
            break
        line = paragraph_line(paragraph, places.get(identifier))
        cost = len(line.encode("utf-8")) + 1
        if used + cost > budget:
            truncated = True
            break
        lines.append(line)
        shown.append(identifier)
        used += cost
        if paragraph["editable"]:
            offered[identifier] = paragraph
    return "\n".join(lines), offered, shown, truncated


def edit_items(decoded):
    """Validate the decoded answer's shape: one edits list of closed objects."""
    try:
        keys(decoded, ("edits",))
        edits = decoded["edits"]
        if type(edits) is not list or not edits:
            raise OfficePlanError()
        if len(edits) > MAX_EDITS:
            raise OfficePlanError("plan_too_large")
        items = []
        for edit in edits:
            keys(edit, ("paragraph_id", "text"), ("run_index",))
            paragraph, run = edit["paragraph_id"], edit.get("run_index")
            if type(paragraph) is not int or (run is not None and type(run) is not int):
                raise OfficePlanError()
            value = text(edit["text"], EDIT_TEXT_CHARS)
            if "\r" in value:
                raise OfficePlanError()
            items.append((paragraph, run, value))
    except OfficePlanError as error:
        raise DocxEditError(error.code) from None
    return items


def changed_parts(before, after):
    """[(start, end, new text)] of the places that differ, split at the kept words."""
    old, new = (re.findall(r"\S+|\s+", text) for text in (before, after))
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    parts, i, j, start = [], 0, 0, 0
    for a, b, size in matcher.get_matching_blocks():
        kept = "".join(old[a : a + size])
        if size and not re.search(r"\w", kept):
            # A shared space or dash is no kept word.
            continue
        gone, text = "".join(old[i:a]), "".join(new[j:b])
        same = len(os.path.commonprefix([gone, text]))
        tail = len(os.path.commonprefix([gone[same:][::-1], text[same:][::-1]]))
        if gone != text:
            end = start + len(gone) - tail
            parts.append((start + same, end, text[same : len(text) - tail]))
        start += len(gone) + len(kept)
        i, j = a + size, b + size
    return parts


def linked_targets(runs, value):
    """[(run index, new text)] writing ``value`` over runs that hold a link.

    Only the words that differ change, so the words beside a link never move into it. A link
    that starts or ends the paragraph gets a new plain run beside it (docx_contract.RunEdit).
    """
    before, after = (
        {"run_index": 0, "text": ""},
        {"run_index": len(runs) + 1, "text": ""},
    )
    runs = [
        *([before] if runs[0].get("link") else []),
        *runs,
        *([after] if runs[-1].get("link") else []),
    ]
    texts = [run["text"] for run in runs]
    updated = list(texts)
    for start, end, new in reversed(changed_parts("".join(texts), value)):
        offset, ranks = 0, []
        for index, piece in enumerate(texts):
            low, high = max(start - offset, 0), min(end - offset, len(piece))
            if low < high or offset <= start <= offset + len(piece):
                # Where words were taken out comes first, then a run that is no link.
                link = bool(runs[index].get("link"))
                ranks.append((not low < high, link, not piece, index, low))
            if low < high:
                updated[index] = updated[index][:low] + updated[index][high:]
            offset += len(piece)
        if new:
            *_, index, low = min(ranks)
            updated[index] = updated[index][:low] + new + updated[index][low:]
    return [(run["run_index"], piece) for run, piece in zip(runs, updated)]


def expand_edits(decoded, offered, source_sha256):
    """Turn the model's edits into a validated docx_contract plan bound to the source digest.

    Returns the plan payload and, per changed paragraph, its id with the text before and after.
    Unknown, locked or unoffered paragraphs and missing runs are ``edit_target_invalid``; two
    edits that touch one run are ``plan_invalid``; edits that change nothing are dropped and a
    plan that then changes nothing is ``edit_no_changes``.
    """
    runs = {}
    for paragraph_id, run_index, value in edit_items(decoded):
        paragraph = offered.get(paragraph_id)
        if paragraph is None:
            raise DocxEditError("edit_target_invalid")
        count = len(paragraph["runs"])
        if run_index is not None:
            if not 1 <= run_index <= count:
                raise DocxEditError("edit_target_invalid")
            targets = [(run_index, value)]
        elif any(run.get("link") for run in paragraph["runs"]):
            targets = linked_targets(paragraph["runs"], value)
        else:
            targets = [(1, value)] + [(index, "") for index in range(2, count + 1)]
        for index, replacement in targets:
            key = (paragraph_id, index)
            if key in runs:
                raise DocxEditError("plan_invalid")
            runs[key] = replacement
    held = {
        (paragraph_id, run["run_index"]): run["text"]
        for paragraph_id in {key[0] for key in runs}
        for run in offered[paragraph_id]["runs"]
    }
    edits = [
        dict(paragraph_id=key[0], run_index=key[1], text=replacement)
        for key, replacement in sorted(runs.items())
        if held.get(key, "") != replacement
    ]
    if not edits:
        raise DocxEditError("edit_no_changes")
    if len(edits) > MAX_EDITS:
        raise DocxEditError("plan_too_large")
    payload = dict(source_sha256=source_sha256, edits=edits)
    if decoded.get("tracked_changes", False):
        payload["tracked_changes"] = True
    try:
        validate_rewrite(payload)
    except StoragePolicyError:
        raise DocxEditError("plan_invalid") from None
    changes = []
    for paragraph_id in dict.fromkeys(edit["paragraph_id"] for edit in edits):
        before = offered[paragraph_id]
        after = "".join(
            runs.get((paragraph_id, index), held.get((paragraph_id, index), ""))
            for index in range(len(before["runs"]) + 2)
        )
        changes.append((paragraph_id, before["text"], after))
    LOGGER.info(
        "docx_edit_plan_expanded run_edits=%d paragraphs=%d", len(edits), len(changes)
    )
    return payload, changes


def link_note(view, payload):
    """The sentence about changed link words: the address behind them stays the same."""
    changed = gone = 0
    for edit in payload["edits"]:
        runs = view["paragraphs"][edit["paragraph_id"] - 1]["runs"]
        if 1 <= edit["run_index"] <= len(runs) and runs[edit["run_index"] - 1].get(
            "link"
        ):
            changed += bool(edit["text"].strip())
            gone += not edit["text"].strip()
    parts = []
    if changed:
        parts.append(f"{changed} liên kết đổi chữ nhưng vẫn mở địa chỉ cũ")
    if gone:
        parts.append(f"{gone} liên kết không còn chữ để bấm")
    return f"Lưu ý cần báo người dùng: {', '.join(parts)}." if parts else ""


def expected_runs(runs, planned):
    """The runs of one paragraph after ``planned`` ({run index: text}), numbered anew.

    Index 0 and one past the last are new plain runs beside a link at the paragraph's end.
    """
    found = []
    for index in range(len(runs) + 2):
        if 1 <= index <= len(runs):
            run = runs[index - 1]
            found.append({**run, "text": planned.get(index, run["text"])})
        elif index in planned and runs:
            run = dict(runs[0] if index == 0 else runs[-1])
            if not run.pop("link", False):
                raise DocxEditError("edit_verify_failed")
            if run["style_id"] in LINK_STYLES:
                run["style_id"] = None
            found.append({**run, "text": planned[index]})
    return [{**run, "run_index": number} for number, run in enumerate(found, 1)]


def check_rewrite(before, after, payload):
    """Require the rewritten view to equal the source view except the planned run texts.

    Paragraph count and order, styles, editability, run count and direct formatting, tables
    and declared styles must all be unchanged; each planned run must hold exactly its new text.
    """
    planned = {
        (edit["paragraph_id"], edit["run_index"]): edit["text"]
        for edit in payload["edits"]
    }
    if (
        before["tables"] != after["tables"]
        or before["styles"] != after["styles"]
        or len(before["paragraphs"]) != len(after["paragraphs"])
    ):
        raise DocxEditError("edit_verify_failed")
    matched = 0
    for old, new in zip(before["paragraphs"], after["paragraphs"]):
        if (
            old["paragraph_id"] != new["paragraph_id"]
            or old["style_id"] != new["style_id"]
            or (
                old["editable"] != new["editable"]
                and not payload.get("tracked_changes", False)
            )
        ):
            raise DocxEditError("edit_verify_failed")
        mine = {
            index: planned[key, index]
            for key, index in planned
            if key == old["paragraph_id"]
        }
        if new["runs"] != expected_runs(old["runs"], mine):
            raise DocxEditError("edit_verify_failed")
        matched += sum(index <= len(old["runs"]) + 1 for index in mine)
    if matched != len(planned):
        raise DocxEditError("edit_verify_failed")
    LOGGER.info("docx_edit_rewrite_checked run_edits=%d", len(planned))


def edited_name(name):
    """Derive the new artifact's display name from the source name."""
    stem = name.rsplit(".", 1)[0]
    return file_name(stem[:60] + NAME_SUFFIX, "docx")


def short(value, limit=SUMMARY_CHARS):
    """Shorten one paragraph text for the receipt, as a JSON string."""
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return quoted(value)
