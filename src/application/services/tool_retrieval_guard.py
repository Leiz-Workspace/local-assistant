"""Result hygiene and the passage guard for file.search and knowledge.search (ADR-221 PR 4).

Everything here runs only when ASSISTANT_RAG_TOOL_GUARD=1 (read on every call, off by
default). With the switch off the registry and the passive path keep their previous code, so
no byte of a request or a tool result changes.

With the switch on, a search scope of more than 16 file ids is searched in batches of at most
16 inside one retrieval admission and merged by score (``batched_hits``), the merged hits are
ordered best first and duplicate chunks are removed, every passage goes through
passage-guard-v1 (``guard_passage``) as on the passive path, the first top_k passages the
guard keeps are labelled with their file name and closed by an end line, and an empty search
says so explicitly (``render_tool_hits``). The passive path only gains the batches
(``passive_hits``): its selection and its block stay those of the switch off.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from uuid import UUID

from src.application.services.assistant_prompt import (
    _GAP,
    _LINE_START,
    INVISIBLE,
    QUOTED_LINE,
    quote_host_markers,
)
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.passage_guard import (
    LINE_BREAK,
    fold,
    guard_name,
    guard_passage,
)
from src.application.services.passive_retrieval import (
    GUARDED_HIT_BYTES,
    candidates,
)

TOOL_GUARD_ENV = "ASSISTANT_RAG_TOOL_GUARD"
# search_options refuses more than 16 ids per query; rag_scope holds at most 16 + 32.
MAX_BATCH_IDS = 16
MAX_SCOPE_IDS = 48
# Bounded wait for the retrieval admission of a parallel call in one O3 step; the loop's
# own deadline (asyncio.wait_for) still bounds the whole call.
ADMISSION_WAIT_SECONDS = 20.0
# The rendered result stays under the loop's 8 KiB compaction (COMPACT_EVIDENCE_BYTES 8192
# minus the untrusted frame); host-marker lines are quoted before they are counted, so
# compact_tool_result adds no byte and never cuts a passage out of the middle.
RESULT_BYTES = 7680
MIN_PASSAGE_BYTES = 1024
# The empty-result line knowledge.search already used; file.search gains it when on.
EMPTY_LINE = "Không có đoạn phù hợp."
PASSAGE_END = "[/{prefix}{n}]"
MAX_NAME_CHARS = 120
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u0085  ]+")
_PAGE = re.compile(r"[#&]page=(\d{1,6})(?!\d)")
# A data line that starts like a passage frame line "[F1]", "[/K2]" or "[R3]" (built like
# passive_retrieval._PASSAGE_MARKER); "see [F1]" inside a line is left alone.
_FRAME_MARKER = re.compile(
    _LINE_START
    + r"(?=(?:[^\S\n\r\v\f\x85  ]|["
    + INVISIBLE
    + r"])*\["
    + _GAP
    + "/?"
    + _GAP
    + "[fkr]"
    + _GAP
    + r"\d+"
    + _GAP
    + r"\])",
    re.IGNORECASE,
)
_FOLDED_MARKER = re.compile(r"\[ ?/? ?[fkr] ?\d+ ?\]")
_LINE_BREAK = re.compile(LINE_BREAK)


def tool_guard_enabled(environ=None) -> bool:
    """Read the tool-guard switch; it is off unless set to exactly 1."""
    environ = os.environ if environ is None else environ
    return environ.get(TOOL_GUARD_ENV, "0") == "1"


def scope_batches(file_ids):
    """Split a validated scope into batches of at most MAX_BATCH_IDS; None stays one batch.

    A scope that is empty, longer than MAX_SCOPE_IDS, repeats an id or holds a value that
    is not a UUID is refused like search_options refuses it (retrieval_input_invalid).
    """
    if file_ids is None:
        return (None,)
    if not isinstance(file_ids, (list, tuple)):
        raise StoragePolicyError("retrieval_input_invalid", 422)
    ids = list(file_ids)
    if (
        not 1 <= len(ids) <= MAX_SCOPE_IDS
        or any(not isinstance(value, UUID) for value in ids)
        or len(set(ids)) != len(ids)
    ):
        raise StoragePolicyError("retrieval_input_invalid", 422)
    return tuple(
        ids[start : start + MAX_BATCH_IDS]
        for start in range(0, len(ids), MAX_BATCH_IDS)
    )


def merge_hits(groups, *, by_text=True):
    """The valid hits of every batch, best score first (stable), duplicate chunks removed.

    A hit repeats another when it names the same (file_id, chunk_id) or, with ``by_text``,
    carries the same stripped text; the better-ranked one is kept.
    """
    ranked = candidates([hit for group in groups for hit in group or ()])
    seen_ids, seen_texts, kept = set(), set(), []
    for hit in ranked:
        key = (str(hit.get("file_id")), str(hit.get("chunk_id")))
        text = hit["text"].strip()
        if key in seen_ids or by_text and text in seen_texts:
            continue
        seen_ids.add(key)
        seen_texts.add(text)
        kept.append(hit)
    return kept


def _extra(retrieval, wait, context):
    """The options a retrieval declares it accepts: ``context`` and ``wait``."""
    extra = {}
    if context is True and getattr(retrieval, "passage_context", False) is True:
        extra["context"] = True
    if wait is not None and getattr(retrieval, "admission_wait", False) is True:
        extra["wait"] = wait
    return extra


async def _batch_groups(retrieval, owner, query, top_k, batches, extra):
    """The hits of every batch, as one list per admission.

    A retrieval that declares ``batch_admission`` searches all batches inside one
    admission (ADR-221 §4.5); any other one is asked batch by batch, each holding the
    admission only for its own search. A cancelled call releases it through the
    operation's own exit either way.
    """
    if len(batches) > 1 and getattr(retrieval, "batch_admission", False) is True:
        async with retrieval.operation(
            owner, query, top_k=top_k, file_id_batches=batches, **extra
        ) as (payload, _):
            return [list((payload or {}).get("hits") or ())]
    groups = []
    for batch in batches:
        async with retrieval.operation(
            owner, query, top_k=top_k, file_ids=batch, **extra
        ) as (payload, _):
            groups.append(list((payload or {}).get("hits") or ()))
    return groups


async def batched_hits(
    retrieval, owner, query, *, top_k, file_ids=None, wait=None, context=False
):
    """Search every scope batch and return (merged hits, batch count) for the tool path.

    ``context`` and ``wait`` reach only a retrieval that declares ``passage_context`` and
    ``admission_wait``.
    """
    batches = scope_batches(file_ids)
    groups = await _batch_groups(
        retrieval, owner, query, top_k, batches, _extra(retrieval, wait, context)
    )
    return merge_hits(groups), len(batches)


async def passive_hits(
    retrieval, owner, query, *, top_k, file_ids, wait, extra, status=None
):
    """The raw hits of the passive search; only a scope over 16 ids changes.

    A scope of at most MAX_BATCH_IDS ids makes the one call of the switch off (``extra``
    as given, plus ``wait`` when declared) and returns its hits untouched, so floor_hits
    and the block see the same list. A larger scope is searched in batches and merged by
    score with only repeated (file_id, chunk_id) removed, never repeated text.

    ``status`` (optional dict) receives ``reranked``: True only when the single call's
    payload reports a successful rerank (ADR-224); a batched scope is never reranked.
    """
    options = dict(extra)
    if status is not None:
        status["reranked"] = False
    if getattr(retrieval, "admission_wait", False) is True:
        options["wait"] = wait
    if len(file_ids) <= MAX_BATCH_IDS:
        async with retrieval.operation(
            owner, query, top_k=top_k, file_ids=list(file_ids), **options
        ) as (payload, _):
            if status is not None:
                status["reranked"] = payload.get("reranked") is True
            return payload.get("hits")
    batches = scope_batches(file_ids)
    groups = await _batch_groups(retrieval, owner, query, top_k, batches, options)
    return merge_hits(groups, by_text=False)


def quote_frame_markers(text) -> str:
    """Quote every line of passage text that starts like a "[Fn]", "[/Kn]" or "[Rn]" line."""
    pieces = _LINE_BREAK.split(_FRAME_MARKER.sub(QUOTED_LINE, text))
    for index in range(0, len(pieces), 2):
        if _FOLDED_MARKER.match(fold(pieces[index])):
            pieces[index] = QUOTED_LINE + pieces[index]
    return "".join(pieces)


def display_name(value):
    """(Name, omitted): one line of at most MAX_NAME_CHARS; an instruction-like name is "file"."""
    name = _CONTROL.sub(" ", str(value or "")).strip() or "file"
    name, hidden = guard_name(name[:MAX_NAME_CHARS])
    return name, hidden


def page_of(hit):
    """The page number a hit names (``page`` or a ``page=`` locator part), else None."""
    page = hit.get("page")
    if type(page) is int and page > 0:
        return page
    locator = hit.get("locator")
    if isinstance(locator, str):
        found = _PAGE.search(locator)
        if found and int(found.group(1)) > 0:
            return int(found.group(1))
    return None


def _score(value) -> str:
    return f"{value:.3f}" if math.isfinite(value) else "0.000"


@dataclass(frozen=True)
class ToolGuardStats:
    """Counts of one guarded tool result: numbers only, for the audit line."""

    candidates: int = 0
    kept: int = 0
    guarded_out: int = 0
    budget_out: int = 0
    omitted: int = 0
    repaired: int = 0
    dropped: int = 0
    cut: int = 0


def render_tool_hits(hits, *, prefix, header, top_k, names=None):
    """Render merged hits as guarded, labelled passages; returns (text, ToolGuardStats).

    The hits are already best first and deduplicated; they are guarded in that order and
    the first ``top_k`` the guard keeps are shown, so passages the guard drops (or whose
    text or name is not UTF-8) are refilled from lower-ranked hits and the numbers stay
    consecutive. Passages share RESULT_BYTES, counted after host-marker quoting; one that
    would pass it ends the list. Without any passage the result carries EMPTY_LINE.
    """
    names = names or {}
    hits = list(hits)
    lines = [header]
    used = len(header.encode("utf-8"))
    share = (RESULT_BYTES - used) // max(1, min(top_k, len(hits)))
    # Room left for the head and end lines of a passage (name up to 120 chars).
    limit = max(MIN_PASSAGE_BYTES, min(GUARDED_HIT_BYTES, share - 200))
    count = guarded_out = budget_out = 0
    omitted = repaired = dropped = cut = 0
    for position, hit in enumerate(hits):
        if count >= top_k:
            break
        number = count + 1
        try:
            guarded = guard_passage(hit, limit)
            if guarded is None:
                guarded_out += 1
                continue
            file_id = str(hit.get("file_id"))
            name, hidden = display_name(names.get(file_id))
            page = page_of(hit)
            head = (
                f"[{prefix}{number}] {name} (file={file_id} chunk={hit.get('chunk_id')}"
                + (f" page={page}" if page is not None else "")
                + f" score={_score(float(hit['score']))}):"
            )
            parts = (
                head,
                # compact_tool_result quotes host-marker lines again; quoted ones stay.
                quote_host_markers(quote_frame_markers(guarded.text)),
                PASSAGE_END.format(prefix=prefix, n=number),
            )
            cost = sum(len(part.encode("utf-8")) for part in parts) + 3
        except UnicodeEncodeError:
            guarded_out += 1
            continue
        if used + cost > RESULT_BYTES:
            budget_out = min(top_k - count, len(hits) - position)
            break
        lines.extend(parts)
        used += cost
        count = number
        omitted += guarded.omitted + hidden
        repaired += guarded.repaired
        dropped += guarded.dropped
        cut += guarded.cut
    if not count:
        lines.append(EMPTY_LINE)
    stats = ToolGuardStats(
        len(hits), count, guarded_out, budget_out, omitted, repaired, dropped, cut
    )
    return "\n".join(lines), stats
