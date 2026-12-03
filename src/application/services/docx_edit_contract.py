"""Bind a model-written DOCX replacement plan to the docx_contract run edits and check the result (ADR-202 D10).

The planner sees a bounded listing of a verified DOCX view and answers ``{"edits": [...]}``
where each edit names an offered paragraph, optionally one of its runs, and the new text. The
host validates the answer without repair and expands it into a ``RewritePlan`` bound to the
source SHA-256: a paragraph edit without a run writes the text into the first run and empties
the others, which keeps the first run's formatting. After the sandboxed rewrite, the new view
must match the old one everywhere except the edited runs.
"""

import json
import logging
import re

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
    parts = " ".join(f"R{run['run_index']}={quoted(run['text'])}" for run in runs)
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
        else:
            targets = [(1, value)] + [(index, "") for index in range(2, count + 1)]
        for index, replacement in targets:
            key = (paragraph_id, index)
            if key in runs:
                raise DocxEditError("plan_invalid")
            runs[key] = replacement
    edits = [
        dict(paragraph_id=paragraph_id, run_index=run_index, text=replacement)
        for (paragraph_id, run_index), replacement in sorted(runs.items())
        if offered[paragraph_id]["runs"][run_index - 1]["text"] != replacement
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
            runs.get((paragraph_id, run["run_index"]), run["text"])
            for run in before["runs"]
        )
        changes.append((paragraph_id, before["text"], after))
    LOGGER.info(
        "docx_edit_plan_expanded run_edits=%d paragraphs=%d", len(edits), len(changes)
    )
    return payload, changes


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
            or len(old["runs"]) != len(new["runs"])
        ):
            raise DocxEditError("edit_verify_failed")
        for old_run, new_run in zip(old["runs"], new["runs"]):
            key = (old["paragraph_id"], old_run["run_index"])
            expected = planned.get(key, old_run["text"])
            matched += key in planned
            if new_run["text"] != expected or {
                name: value for name, value in old_run.items() if name != "text"
            } != {name: value for name, value in new_run.items() if name != "text"}:
                raise DocxEditError("edit_verify_failed")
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
