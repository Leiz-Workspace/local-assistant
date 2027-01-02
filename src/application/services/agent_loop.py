"""Bounded host-owned loop of native tool calls for chat turns."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import itertools
import json
import re
import logging
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from src.application.ports.inference import InferenceFailure
from src.application.services import capabilities
from src.application.services.answer_frames import quotes_frames, without_frames
from src.application.services.code_intent import chart_request
from src.application.services.context_files import after_search
from src.application.services.song_answers import (
    SONG_NUDGE,
    SONG_TOOL,
    tells_new_song,
)
from src.application.services.source_check import owner_words
from src.application.services.written_sums import not_worked_out, wrong_sums
from src.application.services.memory_policy import UNTAINTED_AGENT_TOOLS
from src.application.services.assistant_prompt import (
    QUOTED_LINE,
    quote_host_markers,
    tool_message,
)
from src.application.services.fetch_provenance import (
    FETCH_FOCUS,
    URL_TOKEN,
    fetch_target,
    fetch_url_trusted,
    nearest_target,
    message_text,
    newest,
    owner_targets,
    owner_text,
    page_excerpt,
    page_focus,
    search_targets,
    trims,
)

logger = logging.getLogger(__name__)

# The O3 loop's own ceiling (ADR-212 §4): 12 by default, more only by explicit config.
MAX_STEPS_O3 = 20
DEFAULT_STEPS_O3 = 12
# At most this many calls in one O3 step; the A/W/X rule then keeps only one (§5.1).
MAX_CALLS_PER_STEP = 3
# The host reads whole files on, part by part, up to about this many tokens (read_tokens), half
# the context: a table of numbers filled it, and the turn ended in context_overflow (ADR-251).
HOST_READ_TOKENS = 16000
MAX_HOST_READS = 8
# About the most that notes of the rest of a file take (tool_registry.BRIEF_BYTES), and how
# many parts of a file one read may note down: fewer parts leave more points of each.
NOTES_TOKENS = 3000
NOTED_PARTS = (2, 6)
# Reading on stops when less time is left: one more step of notes and the answer need it.
READ_ON_SECONDS = 120
# The call id of the host's own memory.remember before the first O3 step (ADR-212
# Amendment 2). It has the "<step>.<n>" form the seal (TOOL_CALL_ID) and the web client
# (agent.js CALL_ID) accept, and n = 9 is above any position a step can use
# (MAX_CALLS_PER_STEP), so it never collides with a model call's id.
HOST_CALL_ID = "0.9"
SEARCH_TOOL = "web.search"
OBSERVATION_BYTES = 16384
COMPACT_EVIDENCE_BYTES = 8192
SEARCH_BYTES = 12288
# A failed creation step must not read as a created file in the model's next step.
FAILED_CREATION = (
    "Tool failed; nothing was created. Tell the user the file or image was not created. "
    "Công cụ lỗi, chưa tạo được tệp hay ảnh nào."
)
# A failed MCP or connector action (ADR-213 §3) created no file or image: it says so neutrally.
FAILED_ACTION = (
    "Tool failed; the action was not carried out. Tell the user it did not happen. "
    "Công cụ lỗi, thao tác chưa được thực hiện."
)


class AgentError(Exception):
    """Finite, safe loop failure."""

    def __init__(self, code: str, status: int = 422):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True)
class ActionCall:
    tool: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ToolObservation:
    call_id: str
    tool: str
    state: str
    code: str | None = None
    text: str = ""
    truncated: bool = False
    # Host-owned fields of a step stopped for approval (ADR-203 §16), e.g. the pending
    # request the host created. The model never authors them and never reads them.
    approval: dict[str, Any] | None = field(default=None, compare=False, hash=False)
    # The published memory event of a memory.remember step (ADR-207 §6.3); the stream sends
    # it after the step's result. Host-side only: never in public() or the observation text.
    memory: dict[str, Any] | None = field(default=None, compare=False, hash=False)
    # The bounded code.run record for the owner's client (ADR-209 §7.6): code, stdout,
    # stderr and file outcomes. Never in a prompt, history, logs or stubs.
    display: dict[str, Any] | None = field(default=None, compare=False, hash=False)

    def public(self) -> dict[str, Any]:
        """Return the client record of this result (ADR-203 §8): no observation text."""
        record = {
            "call_id": self.call_id,
            "tool": self.tool,
            "state": self.state,
            "code": self.code,
            "bytes": len(self.text.encode("utf-8")),
            "truncated": self.truncated,
        }
        if self.approval is not None:
            record["approval"] = dict(self.approval)
        if self.tool == "code.run" and isinstance(self.display, dict):
            record["code_run"] = dict(self.display)
        return record


@dataclass
class AgentResult:
    answer: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    observations: list[ToolObservation] = field(default_factory=list)
    # Stored artifact rows of completed creation steps, in step order.
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    # How the loop ended: "answer" (the model chose no further tool) or "incomplete" (an
    # agent call did not finish; ADR-203 §15).
    decision: str = "answer"
    # True when the loop wrote the final text itself (ADR-212 section 6); the route then
    # skips the second answer call. False for every fallback path.
    final_text: bool = False
    # Which exit ended the loop (ADR-222 §12.3): "final_text", "repeat", "budget",
    # "incomplete", "markup" or "run_cap".
    exit: str = "answer"
    # True when no further step fitted the model's window; the exit is then "budget".
    window_full: bool = False
    # True when ``answer`` is a plain answer that only its output limit cut, on a turn
    # without any step or order: the exit is then "incomplete".
    cut_text: bool = False
    # The error that ended the loop with the exit "incomplete".
    cause: Exception | None = field(default=None, compare=False, repr=False)
    # What the host adds under an answer the caller writes itself after this loop: a function
    # of that answer's text, or None when the loop's own answer holds it already.
    closing: Callable[[str], str] | None = field(
        default=None, compare=False, repr=False
    )


OPEN_ARGS: dict[str, Any] = {"type": "object"}

# The narrowed catalog of a step whose every tool was spent still sends the native shape
# with zero entries (ADR-212 §5.1); the seal accepts an empty tools list on this site.
_NO_TOOLS: list[dict[str, Any]] = []


# The levels whose final answer is thought about once more (ADR-250). Auto keeps the first
# answer: only these two were measured.
THINKING_PRESETS = frozenset({"balanced", "deep"})
# Kept from the loop's deadline for the host's own checks after the answer.
THINKING_RESERVE_SECONDS = 30
# How often the client hears that the model still thinks: a tunnel closes a stream that is
# silent for about 100 s, and Deep can think longer than that.
THINKING_PULSE_SECONDS = 20
# A cut thought whose answer is so many times shorter than the first one is no better: of the
# 128 measured, such answers were a bare name or order without the reasons.
CUT_THOUGHT_SHORTER = 10
# Kept from the loop's deadline, once a step ran, for an answer from it; a short run keeps a
# fifth of its time. The loop's own last answer takes this share of what is left, and the
# caller writes one in the rest when that fails.
ANSWER_SECONDS_KEPT = 60
LAST_ANSWER_SHARE = 2 / 3
# Level Unlimited: an answer may be as long as the time left allows at this speed, below what
# CORE writes (about 76). Without this it was cut at the limit of level Fast and written twice.
TOKENS_PER_SECOND = 50


# The native tools array entry of one host-owned catalog item (ADR-212 §3.1). The
# description rides in the exempt tools field; the seal bounds its bytes.
def _tool_spec(item: Mapping) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": item["name"],
            "description": item.get("description") or "",
            "parameters": copy.deepcopy(dict(item.get("args") or OPEN_ARGS)),
        },
    }


RESULT_FRAME = "[UNTRUSTED TOOL RESULT]\n", "\n[/UNTRUSTED TOOL RESULT]"


def shorter_result(text: str, limit: int) -> str:
    """A framed tool result cut to ``limit`` bytes; the host's notes after it stay whole."""
    opening, close = RESULT_FRAME
    body, framed, notes = text.rpartition(close)
    if not framed or not body.startswith(opening):
        return text
    return compact_tool_result(body[len(opening) :], limit)[0] + notes


def compact_tool_result(
    text: str, limit: int = COMPACT_EVIDENCE_BYTES, *, page=None
) -> tuple[str, bool]:
    """Keep bounded evidence, citations and a continuation marker inside an untrusted frame.

    ``page`` marks a fetched web page and carries its ``page_focus``: no narrower read of a
    page exists, so it keeps the head and the part the request points at (``page_excerpt``)
    instead of head, tail and a continuation marker.
    """
    if type(limit) is not int or limit < 256:
        raise ValueError("invalid_compaction_limit")
    # Tool output lines that start like a host marker (this frame's closer, "[Host: ...]")
    # are quoted before framing; a cut can start a new line, so cut pieces are quoted again.
    value = quote_host_markers(
        str(text).encode("utf-8", "replace").decode("utf-8", "replace")
    )
    raw = value.encode("utf-8")
    if page is not None:
        frame, close = "[UNTRUSTED TOOL RESULT]\n", "\n[/UNTRUSTED TOOL RESULT]"
        budget = limit - len((frame + close).encode())
        body, cut = page_excerpt(value, budget, *page)
        body = quote_host_markers(body)
        if len(body.encode()) > budget:
            # Only the excerpt's matching part can begin a new line, so one quote's room.
            body, cut = page_excerpt(value, budget - len(QUOTED_LINE), *page)
            body = quote_host_markers(body)
        return frame + body + close, cut
    citations = re.findall(
        r"(?:https?://[^\s<>\"']+|\b(?:line|lines|p(?:age)?)[ \t]*\d+(?:[-–]\d+)?)",
        value,
        re.IGNORECASE,
    )
    # The citation list is bounded too (an eighth of the limit, whole items only), so a
    # result full of URLs or line numbers cannot push out every byte of its content.
    room, kept = limit // 8, []
    for item in dict.fromkeys(citations):
        if sum(len(entry.encode()) + 2 for entry in kept) + len(item.encode()) > room:
            kept.append("…")
            break
        kept.append(item)
    citation_text = "\nCitations: " + "; ".join(kept) if kept else ""
    frame = "[UNTRUSTED TOOL RESULT]\n"
    close = "\n[/UNTRUSTED TOOL RESULT]"
    marker = "\n[tool result compacted; continue with a narrower read]"
    if len(raw) + len((frame + close).encode()) <= limit:
        return frame + value + close, False
    # The tail starts on its own line, never glued to the citation list.
    fixed = (frame + marker + citation_text + "\n" + close).encode()
    available = max(0, limit - len(fixed))
    head_bytes = available // 2
    tail_bytes = available - head_bytes
    head = raw[:head_bytes].decode("utf-8", "ignore")
    tail = raw[-tail_bytes:].decode("utf-8", "ignore") if tail_bytes else ""
    tail = quote_host_markers(tail)
    result = frame + head + marker + citation_text + "\n" + tail + close
    if len(result.encode()) > limit:
        result = (
            result.encode()[: max(0, limit - len(close.encode()))].decode(
                "utf-8", "ignore"
            )
            + close
        )
    return result, True


def bound_observation(text: str, limit: int = OBSERVATION_BYTES) -> tuple[str, bool]:
    raw = str(text).encode("utf-8", "replace")
    if len(raw) <= limit:
        return raw.decode("utf-8", "replace"), False
    marker = "\n[observation truncated; use a narrower read]"
    room = max(0, limit - len(marker.encode()))
    return raw[:room].decode("utf-8", "ignore") + marker, True


# Host-owned follow-up graph: after a built-in tool completes, the next step may only call
# one of its natural follow-ups, or answer. This narrows the catalog for a small model that
# otherwise explores unrelated tools; it never adds a tool the catalog did not offer.
# Tools without an entry (MCP) keep the whole remaining catalog.
# calc after a completed read is added by CALC_AFTER below, not here. After a failed read the
# catalog is the retry plus these follow-ups plus the requested creation tools (CREATE_AFTER).
FOLLOW_UPS: dict[str, frozenset[str]] = capabilities.follow_ups()


# Read steps after which the model may also create a file: from what it read when the step
# completed (ADR-203 §13), or with the missing data marked when it failed (§19 item 8).
# The creation tools themselves are found by their catalog effect "A".
CREATE_AFTER: frozenset[str] = capabilities.after("create")

# Completed read steps after which code.run stays allowed when the turn offers it (ADR-209
# §7.6): the program can process what was read.
CODE_AFTER: frozenset[str] = capabilities.after("code")


# Completed read steps whose result holds content to compute over (ADR-203 §16, 2026-12-04):
# a fetched page, a read range, grep matches and knowledge hits. The next step may also call
# calc (if the catalog offers it and it was not spent); file.outline returns structure only,
# and a calc step is still followed by the answer (or a creation tool, CREATE_AFTER). This
# widens later-step catalogs measured by TPE-2 on 2026-12-04, so TPE-2 must be re-run.
CALC_AFTER: frozenset[str] = capabilities.after("calc")


# States of a step that ran. A "rejected" step (a repeat, an untrusted URL) never ran.
EXECUTED: frozenset[str] = frozenset({"completed", "failed"})

# The built-in creation tools (tool_registry.CREATE_TOOLS; a test keeps them equal) and the
# file kind each makes, as the host names it in UNMADE_NOTE.
CREATION_KINDS: dict[str, str] = capabilities.creation_kinds()
# The creation tools that write a document, unlike a picture or a song.
DOCUMENT_KINDS: frozenset[str] = frozenset(
    capabilities.names(group="document", order=capabilities.CREATE_ORDER)
)

# At most this many web.fetch steps run in one turn. A completed fetch is followed by another
# only while a page the owner's latest message names is still unread (round 13 audit: a
# request naming two URLs could read only the first).
MAX_FETCHES = 3

# Added to the latest executed result the reply reads when a file kind the user's message
# asked for (a creation tool in the turn's catalog) was never created (round 13 audit).
UNMADE_NOTE = (
    "[Host note: the user's message also asked for {kinds}, but no step created it on this "
    "turn. Say plainly that it was not created; never say it exists. Người dùng còn yêu cầu "
    "{kinds} nhưng lượt này chưa tạo; hãy nói rõ là chưa tạo, không nói là đã có.]"
)


# Added the same way when a page the user typed was read on this turn but another typed page
# was not (the user said not to open it, the fetch budget ran out, or the model answered):
# the reply must never quote a page nobody read (live 2026-12-05, review of 546c661).
UNREAD_NOTE = (
    "[Host note: the user's message also gives {urls}, which was not read on this turn. "
    "Never say what that page says; if it matters, say plainly that it was not read. "
    "Trang {urls} trong tin nhắn của người dùng chưa được đọc ở lượt này: không nói trang "
    "đó viết gì; nếu liên quan, hãy nói rõ là chưa đọc.]"
)


def empty_search(item):
    """True for a web.search step that completed with no relevant hit (no source data).

    Live 2026-12-05: the search engine answered a book question with unrelated pages; once
    the search port drops such hits, an empty search must count as missing data, or the file
    is filled from the model's memory as if a source had been read.
    """
    return (
        isinstance(item, Mapping)
        and item.get("tool") == "web.search"
        and item.get("state") == "completed"
        and item.get("empty") is True
    )


def code_failed(item):
    """True for a code.run step whose program ran but did not finish cleanly.

    Like an empty search it is not spent: the model sees the traceback and may run a
    corrected program once more (ADR-209 §7.6).
    """
    return (
        isinstance(item, Mapping)
        and item.get("tool") == "code.run"
        and item.get("state") == "completed"
        and item.get("code_failed") is True
    )


# The first line of a web.search or knowledge.search observation repeats the model's own
# query; a name the model only searched for is not a source of that name (review 2026-12-05).
QUERY_LINE = re.compile(
    r"^(?:Kết quả tìm kiếm web host chạy qua /search|Đoạn trích host tìm qua /kb)[^\n]*$",
    re.MULTILINE,
)


# Steps whose result is no source text: the creation tools and the host's own utilities.
NOT_SOURCES: frozenset[str] = frozenset(CREATION_KINDS) | {
    "calc",
    "time.now",
    "memory.remember",
}


def owner_given(messages, options):
    """The owner's words: user and system turns, AEVRA.md, memory and the selected skill.

    Review 2026-12-05, ADR-207. A third-party skill (workspace or synced folder) is never the
    owner's words (ADR-210 §6.6); a legacy manifest has no tier and stays owner text.
    """
    selected = options.get("skill")
    tier = getattr(getattr(selected, "entry", None), "tier", "owner")
    skill = getattr(selected, "instructions", None) if tier == "owner" else None
    return owner_words(
        messages, options.get("instructions"), options.get("memory"), skill
    )


def turn_sources(action_history, owner=""):
    """Return the source text of the turn's executed read steps, or None if none ran.

    A read is any executed step that is not a creation or a host utility: web, knowledge
    and file reads, and MCP tools (review 2026-12-05). The text is each completed
    read's observation without its query line, then the owner's own words and memory
    (``owner``). A failed read or a search with no relevant hit still counts as a read that
    ran but adds no text: the host source check then marks every person name that the
    owner did not give.
    """
    reads = [
        item
        for item in action_history
        if isinstance(item, Mapping)
        and isinstance(item.get("tool"), str)
        and item["tool"] not in NOT_SOURCES
        and item.get("state") in EXECUTED
    ]
    if not reads:
        return None
    texts = tuple(
        QUERY_LINE.sub("", item["observation"])
        for item in reads
        if item.get("state") == "completed"
        and not item.get("empty")
        and isinstance(item.get("observation"), str)
    )
    return texts + ((owner,) if owner else ())


def page_key(target):
    """Key one exact fetch address so the owner-text forms of one page share it.

    owner_targets trusts a typed URL with its trailing punctuation cut and a bare host with
    "www.", so those forms name the same page; only this "unread page" count uses the key,
    never the provenance check, which stays exact.
    """
    value = target
    while value:
        escaped = trailing_escape(value)
        last, size = escaped if escaped is not None else (value[-1], 1)
        if not unicodedata.category(last).startswith("P"):
            break
        value = value[:-size]
    return re.sub(r"^(https://)www\.", r"\1", value, flags=re.IGNORECASE)


def trailing_escape(value):
    """The character a fetch address's trailing percent-escapes spell, with their length.

    A typed "”" after a URL reaches the fetch target as "%E2%80%9D"; its key must drop it
    like the raw mark (review of 20a4dc9). Only a non-ASCII character counts: an escaped
    ASCII mark ("Yahoo%21") was written that way on purpose and names its own page (review
    of 82b7732). None when the address does not end in such a character.
    """
    for count in range(2, 5):
        tail = value[-3 * count :]
        if len(tail) < 3 * count or not re.fullmatch(r"(?:%[0-9A-Fa-f]{2})+", tail):
            return None
        try:
            text = bytes.fromhex(tail.replace("%", "")).decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(text) == 1:
            return text, 3 * count
        return None
    return None


CLOSERS = {")": "(", "]": "[", "}": "{"}
# Sentence punctuation and Markdown emphasis that may follow a typed URL ("**<URL>**").
SENTENCE_END = frozenset(".,;:!?…'\"”’»›*)]}>")


def trailing_char(form):
    """The last character of a fetch address and how many characters spell it.

    Fetch targets are percent-encoded, so a typed "”" or "…" ends the address as
    "%E2%80%9D" or "%E2%80%A6" (review of 20a4dc9); it is decoded here.
    """
    last = trailing_escape(form)
    return last if last is not None else (form[-1], 1)


def typed_form(forms):
    """The one address a typed URL most likely names among its trailing-punctuation forms.

    Start from the longest form and drop trailing sentence punctuation the way link
    detection does: a closing bracket stays when it closes a bracket opened inside the URL
    ("…/Mercury_(planet)"), "." "," ")" without its pair and the like are cut. A slash,
    hyphen, underscore, "#", "%" or "*" is part of the address and always stays (review of
    7711b29: "…/3/" was offered as "…/3").
    """
    forms = set(forms)
    # Sorted first, so equal lengths ("www." against "!!!!") pick the same form every run.
    form = max(sorted(forms), key=len)
    while form:
        last, size = trailing_char(form)
        if last not in SENTENCE_END:
            break
        if last in CLOSERS and form.count(CLOSERS[last]) >= form.count(last):
            break
        if form[:-size] not in forms:
            break
        form = form[:-size]
    return form


def latest_user_text(messages):
    """Return the text of the owner's latest message, or "" when there is none."""
    if not isinstance(messages, (list, tuple)):
        return ""
    for item in reversed(messages):
        if isinstance(item, Mapping) and item.get("role") == "user":
            return message_text(item)
    return ""


def latest_owner_urls(messages):
    """Return the exact fetch addresses of the http(s) URLs the owner's latest message types.

    Earlier turns stay trusted for web.fetch, but only the latest request decides which
    pages this turn still has to read. Bare hosts are left out: owner_targets also turns a
    file name or dotted word ("giavang.xlsx", "report.md", "Node.js") into a host, and
    counting those as unread pages would hold back the measured creation rules (round 13
    review). They stay trusted for web.fetch; only this "unread page" set ignores them.
    """
    targets = set()
    for token in newest(
        match[0] for match in URL_TOKEN.finditer(latest_user_text(messages))
    ):
        for form in trims(token):
            target = fetch_target(form)
            if target is not None:
                targets.add(target)
    return targets


# Wording that offers file kinds as alternatives or a fallback ("Excel hoặc CSV", "a CSV, or
# an Excel file if you prefer", "nếu không được thì tạo CSV"). creation_intent then returns
# both kinds, but the user wants one file (round 13 review), so no second file is offered.
# A connective counts only between two file kinds: a bare "hay" (= good: "sách hay"),
# "rather" or "if it" elsewhere in a two-file request is not an alternative, and a false
# match would drop the second file and its UNMADE_NOTE (sweep 2026-12-05).
ALTERNATIVE_KIND = (
    r"(?<!\w)(?:word|docx|excel|xlsx|bảng tính|spreadsheet|workbook|markdown|md|csv|"
    r"hình ảnh|ảnh|image|picture)(?!\w)"
)
# Unambiguous connectives (see strong_alternative).
STRONG_OR = (
    r"hoặc|nếu không được thì|nếu không|không được thì|không thì|thay vì|thay cho|or|"
    r"either|otherwise|instead of|instead|alternatively|fallback|fall back|whichever|"
    r"if not|if you can't|if you cannot"
)
# Connectives that are also ordinary words ("hay" = good, "rather detailed"): only filler
# words may stand between them and the kinds ("Excel hay là CSV", "Excel rather than CSV").
WEAK_OR = r"hay|tùy|tuỳ|rather|prefer|preferably|if it|if this|if that"
# Said after both kinds: "Excel, CSV cũng được", "Excel or CSV, whichever".
AFTER_OR = (
    r"cũng được|tùy bạn|tuỳ bạn|whichever|either way|if you prefer|is fine|also fine"
)
# Each repeat is one character or one whole word, so a run of spaces matches one way only.
ALTERNATIVE_FILLER = (
    r"(?:[\s,;()]|(?<!\w)(?:file|tệp|một|1|cái|bản|dạng|định dạng|format|a|an|the|one|"
    r"ra|sang|thành|là|than|tạo|làm|xuất|create|make|export)(?!\w))*"
)
ALTERNATIVE_FILES = re.compile(
    rf"{ALTERNATIVE_KIND}{ALTERNATIVE_FILLER}(?<!\w)(?:{WEAK_OR})(?!\w)"
    rf"{ALTERNATIVE_FILLER}{ALTERNATIVE_KIND}|"
    rf"{ALTERNATIVE_KIND}{ALTERNATIVE_FILLER}{ALTERNATIVE_KIND}{ALTERNATIVE_FILLER}"
    rf"(?<!\w)(?:{AFTER_OR})(?!\w)|"
    r"(?<!\w)(?:word|docx|excel|xlsx|csv|markdown|md|ảnh|image)\s*/\s*"
    r"(?:word|docx|excel|xlsx|csv|markdown|md|ảnh|image)(?!\w)",
    re.IGNORECASE,
)
ALTERNATIVE_KIND_WORD = re.compile(ALTERNATIVE_KIND, re.IGNORECASE)
STRONG_CONNECTIVE = re.compile(rf"(?<!\w)(?:{STRONG_OR})(?!\w)", re.IGNORECASE)
# Words that join two separate requests ("file Word 5 hoặc 6 trang và file Excel").
ALTERNATIVE_JOINER = re.compile(
    r"(?<!\w)(?:và|and|với|cùng|kèm|plus)(?!\w)|&", re.IGNORECASE
)
# The words a strong connective may have before the kind it offers ("or, if that's hard,
# a CSV file"), never across the end of a sentence.
ALTERNATIVE_AFTER_WORDS = 6
ALTERNATIVE_SENTENCE_END = re.compile(r"[.;:!?]")
WHITESPACE_RUN = re.compile(r"\s+")


def strong_alternative(text):
    """True when a strong connective stands between two file kinds.

    The kind before it may be any distance back, across punctuation ("dạng Excel. Nếu không
    được thì CSV"), and the kind after it at most six words on, in the same sentence. No
    joining word ("và", "and") may stand on either side, and a connective between two
    numbers ("5 hoặc 6 cuốn") is a range, not an alternative. One linear pass, no regex
    backtracking over long gaps.
    """
    events = sorted(
        [
            (match.start(), match.end(), "kind")
            for match in ALTERNATIVE_KIND_WORD.finditer(text)
        ]
        + [
            (match.start(), match.end(), "or")
            for match in STRONG_CONNECTIVE.finditer(text)
        ]
        + [
            (match.start(), match.end(), "and")
            for match in ALTERNATIVE_JOINER.finditer(text)
        ]
    )
    kind_open = False
    pending = None
    for start, end, sort in events:
        if sort == "kind":
            if pending is not None:
                gap = text[pending:start]
                if (
                    ALTERNATIVE_SENTENCE_END.search(gap) is None
                    and len(gap.split()) <= ALTERNATIVE_AFTER_WORDS
                ):
                    return True
            kind_open, pending = True, None
        elif sort == "and":
            kind_open, pending = False, None
        elif kind_open and not (
            text[max(0, start - 16) : start].rstrip()[-1:].isdigit()
            and text[end : end + 16].lstrip()[:1].isdigit()
        ):
            pending = end
    return False


def alternative_files(messages):
    """True when the owner's latest message offers file kinds as alternatives or a fallback."""
    text = unicodedata.normalize("NFC", latest_user_text(messages)).casefold()
    # One space per run keeps both checks short on long blank stretches.
    text = WHITESPACE_RUN.sub(" ", URL_TOKEN.sub(" ", text))
    return strong_alternative(text) or bool(ALTERNATIVE_FILES.search(text))


def unread_owner_urls(owner_urls, action_history):
    """Return the page keys of owner URLs that no executed web.fetch step has tried yet.

    A rejected fetch never ran: provenance is exact, so a refused variant of a typed URL
    ("https://b.vn/p/") must not count the typed page as tried.
    """
    tried = set()
    for item in action_history:
        if (
            not isinstance(item, Mapping)
            or item.get("tool") != "web.fetch"
            or item.get("state") not in EXECUTED
        ):
            continue
        args = item.get("args")
        target = fetch_target(args.get("url")) if isinstance(args, Mapping) else None
        if target is not None:
            tried.add(page_key(target))
    return {page_key(url) for url in owner_urls if isinstance(url, str)} - tried


def unread_typed(owner_urls, action_history, limit=3):
    """The typed form of each owner page no executed fetch has tried, sorted, at most limit."""
    keys = unread_owner_urls(owner_urls, action_history)
    pages: dict[str, list[str]] = {}
    for url in owner_urls:
        if isinstance(url, str) and page_key(url) in keys:
            pages.setdefault(page_key(url), []).append(url)
    return sorted(typed_form(forms) for forms in pages.values())[:limit]


# A model-chosen web.fetch URL must be the exact address of one the owner typed or web.search
# returned (ADR-203 §9, fetch_provenance); anything else is refused without a request.
FETCH_URL_UNTRUSTED = (
    "This URL was not typed by the user or returned by web.search, so it was not opened. "
    "Answer with the evidence you already have, or open a URL listed in the search results."
)


def created_artifacts(result) -> list[dict[str, Any]]:
    """Return the stored artifact rows a completed tool reported, ignoring anything malformed."""
    rows = getattr(result, "artifacts", None)
    if not isinstance(rows, (list, tuple)):
        return []
    return [row for row in rows if isinstance(row, Mapping) and row.get("id")]


# Raw tool-call markup the server did not parse into native calls (ADR-222 §12.5): the
# XML or JSON body after <tool_call> (a JSON array too), a <tool_call> line that ends the
# text, or a <function=NAME> tag followed by a <parameter= line. Tool names may hold '-'
# (mcp_runtime.BINDING_NAME); tags match in any case.
_NAME = r"[\w.-]+"
CALL_MARKUP = re.compile(
    r"<tool_call>\s*(?:<function=|\{|\[\s*\{)|^[ \t]*<tool_call>\s*\Z",
    re.IGNORECASE | re.MULTILINE,
)
FUNCTION_MARKUP = re.compile(
    rf"<function={_NAME}>[ \t]*\r?\n[ \t]*<parameter=", re.IGNORECASE
)
# One scanner over the text, earliest match first: a fence or an inline code span (both
# kept whole), a call block, a structured function block, or an orphan markup line.
_MARKUP_SCAN = re.compile(
    r"(?P<fence>^[ \t]*(?P<mark>`{3,}|~{3,}))"
    r"|(?P<code>`+)"
    r"|(?P<call><tool_call>(?=\s*(?:(?P<xml><function=)|\{|\[\s*\{)))"
    rf"|(?P<function>[ \t]*<function={_NAME}>[ \t]*(?=\r?\n[ \t]*<parameter=))"
    rf"|(?P<orphan>^[ \t]*(?:</tool_call>|</function>|<function={_NAME}>)[ \t]*"
    r"(?:\r?\n|\Z)|^[ \t]*<tool_call>\s*\Z)",
    re.IGNORECASE | re.MULTILINE,
)
_FUNCTION_END = re.compile(r"</function>(?:\s*</tool_call>)?", re.IGNORECASE)
_CALL_END = re.compile(r"</tool_call>", re.IGNORECASE)
_BLANK_RUN = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)+")


def has_call_markup(text: str) -> bool:
    """True when ``text`` carries raw tool-call markup (CALL_MARKUP or the line rule)."""
    return bool(CALL_MARKUP.search(text) or FUNCTION_MARKUP.search(text))


def _fence_end(text: str, start: int, mark: str) -> int:
    """End of the fenced block opened by the line at ``start`` (the text end if open).

    As in CommonMark, the closing line is a run of the same character at least as long
    as the opening one, with nothing but blanks after it.
    """
    line_end = text.find("\n", start)
    if line_end < 0:
        return len(text)
    char = re.escape(mark[0])
    closing = re.compile(rf"^[ \t]*{char}{{{len(mark)},}}[ \t]*(?:\n|\Z)", re.MULTILINE)
    found = closing.search(text, line_end + 1)
    return found.end() if found else len(text)


def _code_span_end(text: str, start: int, ticks: str) -> int | None:
    """End of the inline code span opened at ``start``, or None when it does not close.

    The span closes at the next run of exactly the same number of backticks on the same
    line; a span never crosses a line, so a stray backtick cannot hide a real call.
    """
    line_end = text.find("\n", start)
    line_end = len(text) if line_end < 0 else line_end
    closing = re.compile(rf"(?<!`){ticks}(?!`)")
    found = closing.search(text, start + len(ticks), line_end)
    return found.end() if found else None


def strip_markup_count(text: str) -> tuple[str, int]:
    """Remove raw tool-call markup outside fenced blocks; return the text and the count.

    Fenced blocks and inline code spans are kept. A <tool_call> block in XML form runs
    to its </function> (and an optional </tool_call>), else to its </tool_call>; a JSON
    one runs to its </tool_call>; either runs to the end when unterminated. A structured
    <function=NAME> block runs to its </function>; orphan </tool_call>, <function=NAME>
    and </function> lines go, and so does a <tool_call> line that ends the text. A plain
    mention of <tool_call> stays.
    """
    pieces: list[tuple[str, bool]] = []
    position = removed = 0
    while True:
        found = _MARKUP_SCAN.search(text, position)
        if found is None:
            pieces.append((text[position:], False))
            break
        pieces.append((text[position : found.start()], False))
        kind = found.lastgroup
        if kind == "fence":
            end = _fence_end(text, found.start(), found.group("mark"))
            pieces.append((text[found.start() : end], True))
            position = end
            continue
        if kind == "code":
            end = _code_span_end(text, found.start(), found.group("code"))
            if end is None:
                # Unmatched backticks are literal text.
                end = found.end()
            pieces.append((text[found.start() : end], False))
            position = end
            continue
        removed += 1
        if kind == "call":
            close = None
            if found.group("xml"):
                close = _FUNCTION_END.search(text, found.end())
            if close is None:
                close = _CALL_END.search(text, found.end())
            position = len(text) if close is None else close.end()
        elif kind == "function":
            close = _FUNCTION_END.search(text, found.end())
            position = len(text) if close is None else close.end()
        else:
            position = found.end()
    if not removed:
        return text, 0
    out, plain = [], []
    for piece, fenced in pieces:
        if fenced:
            out.append(_BLANK_RUN.sub("\n\n", "".join(plain)))
            plain = []
            out.append(piece)
        else:
            plain.append(piece)
    out.append(_BLANK_RUN.sub("\n\n", "".join(plain)))
    return "".join(out).strip(), removed


def strip_call_markup(text: str) -> str:
    """Return ``text`` without raw tool-call markup outside fenced blocks (ADR-222 §12.5)."""
    return strip_markup_count(text)[0]


def own_words(text, conversation, options, observations):
    """(``text`` without tool results the model wrote itself, whether nothing else was said)."""
    if quotes_frames(conversation, options.get("evidence"), observations):
        return text, False
    kept, invented = without_frames(text)
    if kept != text:
        logger.info("agent_invented_result nothing_else=%d", invented)
    return kept, invented


def effective_effect(spec) -> str:
    """The host effect of a tool (ADR-207 §7.3): ``host_effect`` when set, else its catalog effect.

    memory.remember is listed with the measured effect W but runs with the host effect M:
    it saves at once (journaled, undoable) or, in a tainted turn, only proposes.
    """
    return getattr(spec, "host_effect", None) or spec.effect


# A connector read whose id Google does not know (live TPE-2 round 2, 2026-12-17: the model
# read two invented file ids after an empty search). Only this code changes the text.
FAILED_NOT_FOUND = (
    "Tool failed: Google has no item with that id, or no access to it. Use only an id "
    "from a search result or a link the user gave; never guess one. If nothing was "
    "found, tell the user."
)


# Google no longer takes the stored sign-in, or there is none: every Google tool fails until the
# owner signs in again. The model tried four of them, then searched the web for the owner's
# calendar and listed news as its events (live 2027-01-02).
SIGN_IN_CODES = frozenset({"google_reauth_required", "connector_not_connected"})
FAILED_SIGN_IN = (
    "Tool failed: Google needs the user to sign in again. Nothing of their Google account "
    "was read or changed, and no other tool can do it. Tell the user that first: open "
    "Plugins and press “Kết nối lại”. Do not fill the gap with anything else."
)
SIGN_IN_ANSWER = (
    "\n\n**Lưu ý:** Google cần bạn đăng nhập lại nên lượt này chưa đọc hay thay đổi được gì "
    "trên Google. Bạn mở **Plugins**, bấm **Kết nối lại**, rồi nhắn lại."
)


def signed_out(action_history) -> bool:
    """Whether a step of the turn failed because Google needs a new sign-in."""
    return any(
        item.get("state") == "failed" and item.get("code") in SIGN_IN_CODES
        for item in action_history
    )


# "Xem lịch hôm nay của tôi và thời tiết Hà Nội": the other half may need the web.
_TWO_THINGS = re.compile(
    r"\b(?:và|rồi|với|kèm|cùng|cộng|lẫn|ngoài ra|đồng thời|va|roi|voi|kem|cung|and|then|also|"
    r"plus)\b|[;\n]|[.?!,]\s+\w",
    re.IGNORECASE,
)


def without_google(catalog, action_history, asked=""):
    """``catalog`` without Google's tools once the sign-in is refused.

    The web goes too when the message asks for one thing: it was searched for the user's own
    mail and calendar (live 2027-01-02).
    """
    if not signed_out(action_history):
        return catalog
    gone = frozenset() if _TWO_THINGS.search(asked or "") else WEB_READS
    return tuple(
        item
        for item in catalog
        if not item["name"].startswith("google.") and item["name"] not in gone
    )


def with_sign_in(text, action_history):
    """``text`` with a line that says how to sign in, unless it says so itself."""
    if not signed_out(action_history) or "kết nối lại" in text.casefold():
        return text
    return text.rstrip() + SIGN_IN_ANSWER


def failed_text(spec, code=None) -> str:
    """The observation of a failed step: the measured texts, FAILED_ACTION for connector A.

    A connector read that failed with ``google_not_found`` says why (FAILED_NOT_FOUND);
    so does one that needs a new Google sign-in (FAILED_SIGN_IN), and every other failure keeps
    its measured text.
    """
    if code in SIGN_IN_CODES:
        return FAILED_SIGN_IN
    if spec.effect != "A":
        if (
            code == "google_not_found"
            and spec.effect == "R"
            and getattr(spec, "slot", None) == "connector"
            and str(getattr(spec, "name", "")).startswith("google.")
        ):
            return FAILED_NOT_FOUND
        return "Tool failed."
    if getattr(spec, "slot", None) == "connector":
        return FAILED_ACTION
    return FAILED_CREATION


def failure_code(error: BaseException) -> str:
    """Return the finite code of a failed tool step.

    Registry validators refuse malformed model arguments with a plain
    ``ValueError("invalid_tool_args")``; that keeps its own code instead of the generic
    ``tool_failed``. Any other exception without a code stays ``tool_failed``.
    """
    code = getattr(error, "code", None)
    if code is not None:
        return code
    if type(error) is ValueError and str(error) == "invalid_tool_args":
        return "invalid_tool_args"
    return "tool_failed"


def next_catalog(
    catalog, action_history, calc_after_reads=False, owner_urls=(), more_files=False
):
    """Return the tools the next step may call after the host-recorded actions.

    Completed tools are never offered again. After a failed read call the same tool stays
    available for one retry with different arguments (an identical repeat is still
    rejected); a failed effect-A call is never offered again, since it may have acted.
    Built-in tools then narrow to their follow-ups. A completed read step in CALC_AFTER
    also keeps calc, so the model can compute over what it read, and a completed or failed
    step in CREATE_AFTER keeps the catalog's built-in effect-A tools (those with a graph
    entry) so the model can create the requested file from what it read, or without it. With
    ``more_files`` (the user's message asks for several separate files, never alternatives),
    a creation step keeps the other built-in creation tools not yet tried: the catalog holds
    them only because the user's message asked for that kind too. A completed web.fetch is
    followed by web.fetch again while a page in ``owner_urls`` (the exact addresses the
    owner's latest message names) is unread, up to MAX_FETCHES fetches. A rejected step never
    ran and unlocks nothing: the next step offers what the step before it offered, minus the
    tools it spent. Tools without a graph entry (MCP) keep the whole remaining
    catalog whether they completed or failed.
    """
    effects = {item["name"]: item.get("effect") for item in catalog}
    # A search that found nothing brought no data either, so like a failed read it keeps
    # one retry with a different query (review 2026-12-05).
    # A program whose figures nobody could check may be followed by one that opens the files.
    unchecked = [item for item in action_history if item.get("unchecked")][:1]
    completed = {
        item["tool"]
        for item in action_history
        if item.get("state") == "completed"
        and not empty_search(item)
        and not code_failed(item)
        and item not in unchecked
    }
    failures: dict[str, int] = {}
    # A program cut at the output limit never ran. Counted, it left the next one, which failed,
    # without a second try, and the answer made its figures up (2026-12-31).
    cut = {item.get("tool"): id(item) for item in action_history if not_read(item)}
    for item in action_history:
        if item.get("state") == "rejected" and effects.get(item.get("tool")) == "A":
            # It never ran, so it cannot have acted: the model may make the call again.
            continue
        if cut.get(item.get("tool")) == id(item):
            continue
        if item.get("state") != "completed" or empty_search(item) or code_failed(item):
            failures[item.get("tool")] = failures.get(item.get("tool"), 0) + 1
    fetches = sum(
        1
        for item in action_history
        if item.get("tool") == "web.fetch" and item.get("state") in EXECUTED
    )
    more_pages = (
        bool(owner_urls)
        and fetches < MAX_FETCHES
        and bool(unread_owner_urls(owner_urls, action_history))
    )
    # A read tool is retried at most once after a failure; an effect-A tool never is.
    spent = (completed - ({"web.fetch"} if more_pages else set())) | {
        tool
        for tool, count in failures.items()
        if count > 1 or effects.get(tool) == "A"
    }
    remaining = tuple(item for item in catalog if item["name"] not in spent)
    if not action_history:
        return remaining
    last = action_history[-1]
    if last.get("state") == "rejected":
        executed = [
            position
            for position, item in enumerate(action_history)
            if item.get("state") in EXECUTED
        ]
        if not executed:
            # Nothing ran yet, so the rejected step was chosen from the first step's catalog:
            # a refused first fetch keeps web.search and the requested creation tools.
            return remaining
        # The catalog the rejected step was chosen from, minus what it spent (a second
        # failure of a read tool), so a refused URL or repeat cannot take away the
        # creation tools a completed or failed read had kept (round 13 audit).
        before = {
            item["name"]
            for item in next_catalog(
                catalog,
                action_history[: executed[-1] + 1],
                calc_after_reads,
                owner_urls,
                more_files,
            )
        }
        return tuple(item for item in remaining if item["name"] in before)
    tool = last.get("tool")
    if tool not in FOLLOW_UPS:
        return remaining
    allowed = set(FOLLOW_UPS[tool])
    if (
        last.get("state") != "completed"
        or empty_search(last)
        or code_failed(last)
        or last.get("unchecked")
    ):
        allowed.add(tool)
    elif calc_after_reads and tool in CALC_AFTER:
        allowed.add("calc")
    if last.get("state") == "completed" and tool in CODE_AFTER:
        # Present only on turns that offer code.run and have not spent it.
        allowed.add("code.run")
    if tool == "web.fetch" and last.get("state") == "completed" and more_pages:
        allowed.add("web.fetch")
    # An optional creation tool is only for the first step: after a read or a file the rules
    # "create it now" would speak of a file nobody asked for. The files the message did ask
    # for are still due after it.
    optional = {item["name"] for item in catalog if item.get("optional")}
    creation = {
        name
        for name, effect in effects.items()
        if effect == "A" and name in FOLLOW_UPS and name not in optional
    }
    if last.get("state") in EXECUTED and (
        tool in CREATE_AFTER or tool in optional or (more_files and tool in creation)
    ):
        # Built-in creation tools only: an MCP entry never gains a place here. A
        # failed read keeps them too (ADR-203 §19 item 8): they are in the catalog only when
        # the user's own message asks for that file, so a provider outage must not take the
        # requested file away.
        allowed |= creation
    return tuple(item for item in remaining if item["name"] in allowed)


# ADR-222: executed runs after which a repeatable tool (code.run in the files layout) is no
# longer kept offered.
MAX_REPEATED_RUNS = 8


def repeated_runs(action_history, name):
    """The executed steps of one tool in the turn's history."""
    return sum(
        1
        for item in action_history
        if item.get("tool") == name and item.get("state") in EXECUTED
    )


def run_cap_reached(catalog, action_history, repeatable):
    """True when a repeatable tool spent MAX_REPEATED_RUNS and nothing is left to offer.

    ADR-222 §12.5 ``run_cap``: the loop then ends without a zero-tool ``agent_call``.
    Without repeatable tools this is never True.
    """
    return (
        bool(repeatable)
        and not catalog
        and any(
            repeated_runs(action_history, name) >= MAX_REPEATED_RUNS
            for name in repeatable
        )
    )


def keep_repeatable(catalog, narrowed, action_history, repeatable=frozenset()):
    """Return ``narrowed`` plus the repeatable tools of ``catalog`` that may run again.

    A repeatable tool (``ToolRegistry.repeatable_tools``) stays offered after it completed,
    so inspect, edit and check can be separate runs, while fewer than MAX_REPEATED_RUNS
    executed and fewer than two infrastructure failures happened. A step in state
    ``failed`` is such a failure (the tool itself could not run); a program that ran and
    raised is a ``completed`` step with ``code_failed`` and counts only as a run. Each call
    still passes the pair repeat guard, so an identical program never runs twice. Without
    repeatable tools nothing changes.
    """
    if not repeatable:
        return narrowed
    names = {item["name"] for item in narrowed}
    for name in repeatable:
        runs = repeated_runs(action_history, name)
        infra_failed = sum(
            1
            for item in action_history
            if item.get("tool") == name and item.get("state") == "failed"
        )
        if runs < MAX_REPEATED_RUNS and infra_failed < 2:
            names.add(name)
    return tuple(item for item in catalog if item["name"] in names)


# ADR-222 §10 (r1 FL-06): an identical repeat of a repeatable tool is not run again; the
# model reads this host observation (with the earlier run's status and last error line) and
# may fix the program or answer. The second fully rejected step in a row then ends the loop
# on the answer path instead of failing the turn with agent_repeat.
REPEAT_NOTE = (
    "This exact program already ran in this turn and was not run again (earlier result: "
    "{status}{error}). Change the program to fix it, or answer now with what you have; if "
    "no file was kept, say so. Chương trình giống hệt đã chạy nên không chạy lại."
)
# ADR-230 §16: the user asked for a file edit and the model answered without calling the
# edit tool. The host says so once; the model then calls it, or answers without claiming an
# edit. A file or tool text never triggers this: only the user's own message does.
EDIT_TOOL = "file.edit_plan"
EDIT_NUDGE = (
    "[Host] Chưa có tệp nào được sửa: bạn chưa gọi file.edit_plan. Nếu người dùng yêu cầu "
    "sửa tệp, hãy gọi file.edit_plan ngay bây giờ với đúng yêu cầu đó; tool đọc được toàn "
    "bộ tệp và tự tìm đúng chỗ, kể cả khi người dùng gõ không dấu. Tool xóa, nhân đôi, "
    "chuyển chỗ được cả slide; thêm, xóa, sao chép được đoạn và mục Word; thêm được dòng "
    "và cột Excel. Chỉ trả lời bằng chữ "
    "khi thật sự không có gì để sửa, và không nói là đã sửa hay đã lưu."
)
UNTRUE_DRAFT = "(Bản nháp đã bỏ.)"
# ADR-203 §29: the same single reminder when the user asked for a new document and the model
# wrote its content in the chat. An image or a song is left out: nobody wants one made by a
# reminder.
CREATE_NUDGE = (
    "[Host] Chưa có tệp nào được tạo: bạn chưa gọi {tools}. Người dùng yêu cầu một tệp mới; "
    "hãy gọi tool đó ngay bây giờ với đúng yêu cầu của họ, chỗ thiếu thông tin riêng thì để "
    "trống cho họ điền. Chỉ trả lời bằng chữ khi thật sự không cần tệp hoặc phải hỏi lại, và "
    "không nói là đã tạo tệp."
)
CREATE_MORE_NUDGE = (
    "[Host] Người dùng yêu cầu nhiều tệp và vẫn còn thiếu: bạn chưa gọi {tools}. Hãy gọi tool "
    "đó ngay bây giờ, nội dung khớp với tệp đã tạo. Không nói là đã tạo tệp còn thiếu."
)


# ADR-230 §19: the same single reminder when the user asked for a chart of an attached data
# file and the model answered with a table, or said it cannot draw.
CHART_TOOL = "code.run"
CHART_NUDGE = (
    "[Host] Chưa có biểu đồ nào: bạn chưa gọi code.run. code.run vẽ được biểu đồ bằng "
    "matplotlib từ tệp người dùng gửi. Hãy gọi code.run ngay bây giờ và lưu ảnh PNG vào "
    "/work/out. Chỉ trả lời bằng chữ khi tệp thật sự không có số liệu để vẽ."
)
# The same reminder when the answer to a question about a table holds figures that neither a
# program nor the host worked out: reading the rows by eye, the model gave four of 14 people the
# days of leave of somebody else (live 2027-01-02).
COMPUTE_NUDGE = (
    "[Host] Câu trả lời vừa rồi dò các dòng của bảng bằng mắt, dễ đọc nhầm dòng. Hãy gọi "
    "code.run ngay bây giờ: mở tệp bằng đúng tên, lọc, ghép các trang tính theo mã, đếm và tính "
    "bằng pandas, in ra mọi kết quả mà người dùng hỏi. Sau đó trả lời từ kết quả in ra."
)
MOST_BY_EYE = 4
TABLE_ENDS = (".csv", ".tsv", ".xlsx", ".xlsm", ".xls", ".ods")
# After a program that failed, on a turn with data files: the answer then held
# figures from memory (live 2026-12-31, a total of ten files).
CODE_RETRY = (
    "[Host] Chương trình vừa chạy chưa cho kết quả dùng được, nên chưa có số liệu hay biểu đồ "
    "nào. Hãy sửa đúng chỗ đã báo ở kết quả đó và gọi code.run thêm một lần: mở tệp bằng đúng "
    "tên, tính từ dữ liệu đọc được, chỉ dùng numpy, pandas và matplotlib. Không đưa ra con số "
    "tự nhớ và không nói là đã có biểu đồ khi chưa có ảnh."
)
# ADR-067: the same single reminder when the user typed a link and the model answered without
# opening it. Live 2026-12-27: for a link to a PDF it said it cannot read links, then gave
# figures and page numbers from memory.
LINK_NUDGE = (
    "[Host] Bạn chưa mở {urls}. web.fetch đọc được cả trang web lẫn tệp PDF. Nếu câu trả lời "
    "cần nội dung ở đó, hãy gọi web.fetch với đúng địa chỉ ấy ngay bây giờ. Nếu người dùng "
    "không cần hoặc bảo không mở, hãy viết lại câu trả lời, và không nói là đã đọc hay không "
    "đọc được liên kết."
)
# ADR-252 §2.6: the answer rests on the start of a kept file whose rest may change it.
GREP_TOOL = "file.grep"
# Beside the lines of a search the draft on the other files was gone: asked for one line on each
# of ten files, the user got a line on the one searched (2026-12-31).
WHOLE_ANSWER_NOTE = (
    "[Host] Dưới đây là bản nháp bạn vừa viết, người dùng chưa thấy. Lúc đó bạn mới đọc phần "
    "đầu của {names}; kết quả tìm ở trên lấy từ cả tệp. Hãy viết câu trả lời đầy đủ cho cả tin "
    "nhắn của người dùng: sửa phần về {names} nếu kết quả tìm cho thấy khác, và giữ phần về mọi "
    "tệp khác trong bản nháp. Không nhắc tới bản nháp hay lời nhắn này.\n\nBản nháp:\n{draft}"
)
# How often one turn may search its files: other words after a search that did not help.
MAX_GREPS = 3
REPEAT_STATUS_CHARS = 120
REPEAT_ERROR_CHARS = 200
# After a program that failed the same one sent again says what to change: "Repeated action
# rejected" told the model nothing, and it wrote a run that never was (2026-12-31).
REPEAT_FAILED_NOTE = (
    "[Host] NOT RUN: this is exactly the program that already failed, and it would fail the "
    "same way. Its error:\n{error}\nChange the program where this error arises, then call "
    "{tool} with the changed program. If you cannot, tell the user that the program failed and "
    "that there is no result. Chương trình này vừa lỗi; hãy sửa đúng chỗ báo lỗi rồi mới chạy lại."
)
REPEAT_TRACE_LINES = 6


SONG_PROMPT_UNITS = 1000


def cut_units(asked, limit):
    """The user's message, cut to a tool's limit, which counts UTF-16 units."""
    units = asked.encode("utf-16-le", "surrogatepass")[: limit * 2]
    return units.decode("utf-16-le", "ignore")


def song_prompt(asked):
    """The user's message as the prompt of a song."""
    return cut_units(asked, SONG_PROMPT_UNITS)


def song_offered(catalog):
    """Whether the song tool is only offered, because a recent answer holds a song."""
    return any(item["name"] == SONG_TOOL and item.get("optional") for item in catalog)


UNAVAILABLE_NOTE = (
    "[Host] This tool cannot be called at this step. Tools you can call now: {tools}. Call "
    "one of them, or answer with what you have."
)
NOT_RUN_NOTE = (
    "[Host] NOT RUN YET: only the earlier call of this step ran. Nothing was created by this "
    "call. Make this call again now if it is still needed."
)
# What a creation tool takes as its request.
JOINED_REQUEST_CHARS = 4000
JOINED_NOTE = (
    "[Host] NOT RUN: the user asked for one file, so the content of this call went into the "
    "earlier call of the same tool. Do not make this call again."
)
UNREADABLE_NOTE = (
    "[Host] NOT RUN: the arguments of this call were not one valid JSON object. Nothing was "
    "done. Make the call again with valid arguments if it is still needed."
)
CUT_CALL_NOTE = (
    "[Host] NOT RUN: your reply reached its output limit, so the arguments of this call are "
    "incomplete. Nothing was done. Make this call again, alone and with shorter arguments."
)
# After the note above, for a program: it had copied the 300 rows of a file (2026-12-31).
CUT_PROGRAM_NOTE = (
    " The user's files are in the working directory: open them by name in the program and never "
    "write their rows into it."
)
CUT_STEP_NOTE = (
    "[Host] NOT RUN: your reply reached its output limit and was cut, so nothing that makes, "
    "changes or sends something ran. Make this call again, alone and without other text."
)
CUT_AFTER_NOTE = (
    "[Host] Your reply reached its output limit and was cut after this step's calls. Anything "
    "you meant to call after them did not run; call it now if it is still needed."
)
MORE_CALLS_NOTE = (
    "[Host] NOT RUN: {count} more calls of this step, because at most {most} run in one step. "
    "Make them again now if they are still needed."
)
CLOSED_NOTE = (
    "[Host] No longer offered in this turn after what was read: {tools}. Do not call it again; "
    "if the user asked for it, say that it was not done."
)


def misread(calls):
    """Whether a step was cut by its output limit or holds arguments the host cannot read."""
    return any(
        call.get("cut") or not isinstance(call.get("arguments"), dict) for call in calls
    )


def not_read(item):
    """Whether a step's call was refused as cut or unreadable: its tool is still unused."""
    return item.get("state") == "rejected" and item.get("code") in {
        "invalid_tool_args",
        "incomplete_completion",
    }


def reopened(catalog, narrowed, owed, action_history, private=False):
    """(``narrowed`` with the ``owed`` tools of ``catalog``, the owed names that stay closed).

    ``owed`` names the tools of the last step whose calls did not run although the model was
    told to make them again: the narrowing that follows the calls beside them would take them
    away. Closed stay a tool the turn no longer holds, a creation that failed (it may have
    acted), a combining tool that ran as often as it may and, after the owner's own data was
    read, a new web query (``together``).
    """
    if not owed:
        return narrowed, []
    ran = Counter(
        item.get("tool") for item in action_history if item.get("state") in EXECUTED
    )
    closed = {tool for tool, most in TOGETHER.items() if ran[tool] >= most}
    closed |= {
        item.get("tool")
        for item in action_history
        if item.get("state") == "failed"
        and any(
            entry["name"] == item.get("tool") and entry.get("effect") == "A"
            for entry in catalog
        )
    }
    if private or read_private(action_history):
        closed |= WEB_READS
    names = {item["name"] for item in narrowed} | (set(owed) - closed)
    offered = tuple(item for item in catalog if item["name"] in names)
    return offered, sorted(set(owed) - {item["name"] for item in offered})


def answer_room(options, seconds):
    """The output limit of a step at level Unlimited, as an option; empty at another level."""
    if options.get("preset") != "unlimited" or seconds <= 0:
        return {}
    return {"answer_tokens": int(seconds * TOKENS_PER_SECOND)}


@contextlib.asynccontextmanager
async def pulsing(on_event, state):
    """Tell the client ``state`` again and again: a tunnel closes a stream that says nothing."""

    async def pulse():
        while on_event is not None:
            await asyncio.sleep(THINKING_PULSE_SECONDS)
            await on_event("status", {"state": state})

    telling = asyncio.create_task(pulse())
    try:
        yield
    finally:
        telling.cancel()


def reminded_rows(messages, conversation):
    """How many rows the turn has when a host reminder follows the user's message, else None.

    The reminder is a user row too: without this the request would start the turn at it and
    drop the tool results before it as history.
    """
    own = [index for index, item in enumerate(messages) if item["role"] == "user"]
    if not own or all(item["role"] != "user" for item in conversation[own[-1] + 1 :]):
        return None
    return len(conversation) - own[-1]


def any_completed(action_history):
    """Whether a step of the turn completed, so the caller can answer from it."""
    return any(item.get("state") == "completed" for item in action_history)


def split_calls(specs):
    """(calls to run now, calls to make again) of a step with a call that is not a read.

    A reading step before a file is finished first, so the file is written from what it read.
    New files (built-in creation tools) run one after another; any other write runs alone.
    """
    reads = list(
        itertools.takewhile(
            lambda item: effective_effect(item[1]) not in {"A", "W", "X"}, specs
        )
    )
    if reads:
        return reads, specs[len(reads) :]
    if specs[0][1].name not in CREATION_KINDS:
        return specs[:1], specs[1:]
    files = [item for item in specs if item[1].name in CREATION_KINDS]
    return files, [item for item in specs if item not in files]


def documents_due(requested, offered, previous, several=False):
    """The document tools the user's message asked for and the turn has not used.

    After an edit or a program the turn may already hold the file, and so it may after one
    creation, unless the message asks for ``several`` files.
    """
    made = set(previous) & set(CREATION_KINDS)
    if made and not several:
        return []
    if set(previous) - made - (CREATE_AFTER - {EDIT_TOOL, CHART_TOOL}):
        return []
    return [
        name
        for name in requested
        if name in offered and name not in made and name in DOCUMENT_KINDS
    ]


def earlier_run(action_history, tool, args):
    """The latest executed step of ``tool`` with exactly ``args``, or None."""
    for item in reversed(action_history):
        if (
            item.get("tool") == tool
            and item.get("state") in EXECUTED
            and item.get("args") == args
        ):
            return item
    return None


def repeat_note(action_history, tool, args):
    """The host observation of a rejected identical repeat of a program or a repeatable tool."""
    earlier = earlier_run(action_history, tool, args) or {}
    text = str(earlier.get("observation") or "")
    lines = [
        line
        for line in text.splitlines()
        if line not in {"[UNTRUSTED TOOL RESULT]", "[/UNTRUSTED TOOL RESULT]"}
    ]
    status = next(
        (line for line in lines if line.startswith(f"{tool}:")),
        str(earlier.get("state", "-")),
    )[:REPEAT_STATUS_CHARS]
    error = ""
    if "stderr (last lines):" in lines:
        tail = lines[lines.index("stderr (last lines):") + 1 :]
        tail = [line for line in tail if line.strip()]
        if tail and tail[-1].startswith("end of program output"):
            tail = tail[:-1]
        if tail and code_failed(earlier):
            # The end of the trace names the line, the note of the host its cause.
            trace = [line[:REPEAT_ERROR_CHARS] for line in tail[-REPEAT_TRACE_LINES:]]
            trace += [line for line in lines if line.startswith("Header row:")]
            return REPEAT_FAILED_NOTE.format(error="\n".join(trace), tool=tool)
        if tail:
            error = "; last error line: " + json.dumps(
                tail[-1].strip()[:REPEAT_ERROR_CHARS], ensure_ascii=False
            )
    return REPEAT_NOTE.format(status=status, error=error)


def next_catalog_o3(
    catalog,
    action_history,
    calc_after_reads=False,
    owner_urls=(),
    more_files=False,
    private=False,
):
    """The O3 catalog narrowing (ADR-212 §5.2, siết after TPE-2-O3 2026-12-15).

    A completed read stays offered only while it is a real follow-up of the last step: the
    measured graph (``next_catalog``) decides, so a completed ``web.search`` no longer
    comes back for a second query and a completed ``file.read_range`` no longer comes back
    at all (the second live run failed 87 cases by repeating a finished read). Within one
    turn the pair guard still admits several calls of one tool, each with its own args.
    A failed read keeps one retry; a failed effect-A call is never offered again,
    since it may have acted.
    """
    effects = {item["name"]: item.get("effect") for item in catalog}
    # Only an exact failed effect-A call or a double-failed read leaves the catalog.
    spent: set[str] = set()
    failures: dict[str, int] = {}
    for item in action_history:
        if item.get("state") == "failed":
            failures[item.get("tool")] = failures.get(item.get("tool"), 0) + 1
    for tool, count in failures.items():
        if count > 1 or effects.get(tool) == "A":
            spent.add(tool)
    remaining = tuple(item for item in catalog if item["name"] not in spent)
    if not action_history:
        return remaining
    last = action_history[-1]
    if last.get("state") == "rejected":
        executed = [
            position
            for position, item in enumerate(action_history)
            if item.get("state") in EXECUTED
        ]
        if not executed:
            return remaining
        return tuple(
            item
            for item in next_catalog_o3(
                catalog,
                action_history[: executed[-1] + 1],
                calc_after_reads,
                owner_urls,
                more_files,
                private,
            )
            if item["name"] in {entry["name"] for entry in remaining}
        )
    # The graph after this step, over the same history: a completed read narrows to its
    # follow-ups (or leaves), a failed one keeps its single retry, creation keeps its rule.
    allowed = {
        item["name"]
        for item in next_catalog(
            catalog, action_history, calc_after_reads, owner_urls, more_files
        )
    }
    allowed |= together(action_history, private)
    greps = [item for item in action_history if item.get("tool") == GREP_TOOL]
    if last.get("tool") == GREP_TOOL and no_help(last) and len(greps) < MAX_GREPS:
        allowed.add(GREP_TOOL)
    if last.get("tool") == "file.read_range" and any(
        item.get("after") is not None or (item.get("args") or {}).get("at")
        for item in action_history
    ):
        # There is more of the files than was read: the model may look for it.
        allowed |= {"file.search", "file.grep"}
    return tuple(item for item in remaining if item["name"] in allowed)


# Tools that combine freely in one O3 turn, and how often each may run (ADR-233). After a search
# the graph above offered only web.fetch, so a price was multiplied in the model's head and a
# poor query was never tried again.
TOGETHER = {"web.search": 3, "web.fetch": 3, "calc": 3, "time.now": 1}
# A step that read the owner's own data: after it the web gets no new query, so that text on a
# web page cannot make the model send that data out.
PRIVATE_READS = ("file.", "knowledge.", "memory.", "google.", "workspace.", "mcp")
WEB_READS = frozenset({"web.search", "web.fetch"})


def read_private(action_history):
    """Whether a step of the turn read the owner's own data."""
    return any(
        str(item.get("tool")).startswith(PRIVATE_READS)
        for item in action_history
        if item.get("state") in EXECUTED
    )


def together(action_history, private=False):
    """The combining tools still offered after the last completed step of an O3 turn.

    ``private`` says the turn holds attached files, which count like a private read.
    """
    last = action_history[-1]
    if last.get("tool") not in TOGETHER or last.get("state") != "completed":
        return set()
    counts = Counter(
        item.get("tool") for item in action_history if item.get("state") in EXECUTED
    )
    private = private or read_private(action_history)
    return {
        tool
        for tool, most in TOGETHER.items()
        if counts[tool] < most and not (private and tool in WEB_READS)
    }


def no_help(step):
    """Whether a search of a file found nothing, or more lines than it could show."""
    return step.get("found") == 0 or bool(step.get("found") and step.get("cut"))


def file_searches(action_history):
    """The words the turn's searches looked for by file id; True for one that stands nowhere."""
    searches = {}
    for item in action_history:
        if item.get("tool") == GREP_TOOL and item.get("state") == "completed":
            identifier = str(item["args"].get("file_id")).lower()
            words = searches.setdefault(identifier, {})
            nowhere = item.get("found") == 0 and not item.get("cut")
            for word in str(item["args"].get("pattern")).casefold().split("|"):
                words[word.strip()] = nowhere or words.get(word.strip(), False)
    return searches


def unmade(action_history, requested, alternatives=False):
    """The requested file kinds no step tried; one made kind satisfies ``alternatives``."""
    tried = {
        item.get("tool") for item in action_history if item.get("state") in EXECUTED
    }
    missing = [name for name in requested if name not in tried]
    return [] if alternatives and len(missing) < len(requested) else missing


# Closes an answer the model already wrote when it made one requested file and not the other:
# such an answer reported both (ADR-233). Nothing is added when no file was made at all, since
# the model then usually asks something back.
UNMADE_LABELS = {
    "doc.create_docx": "tệp Word",
    "sheet.create_xlsx": "tệp Excel",
    "deck.create_pptx": "tệp slide",
    "doc.create_pdf": "tệp PDF",
    "file.create_md": "tệp Markdown",
    "file.create_csv": "tệp CSV",
    "image.generate": "ảnh",
    "music.generate": "bài nhạc",
}
UNMADE_ANSWER = (
    "\n\n**Lưu ý:** lượt này chưa tạo được {kinds}. Bạn nhắn lại để tôi tạo tiếp."
)


NO_FILE_SAID = re.compile(
    r"(?:chưa|không|không thể|chưa thể) tạo được|(?:chưa|không) thể tạo|tạo (?:tệp|file) (?:không thành công|thất bại|bị lỗi)",
    re.IGNORECASE,
)


def with_unmade(text, action_history, requested, alternatives=False):
    """``text`` with a closing line that names the requested files that do not exist."""
    missing = unmade(action_history, requested, alternatives)
    made = any(
        item.get("tool") in CREATION_KINDS and item.get("state") == "completed"
        for item in action_history
    )
    states = {}
    for item in action_history:
        states.setdefault(item.get("tool"), set()).add(item.get("state"))
    failed = [
        name
        for name in requested
        if "failed" in states.get(name, ()) and "completed" not in states[name]
    ]
    silent = failed and text.strip() and not NO_FILE_SAID.search(text)
    if silent and not (made and alternatives):
        # 2026-12-27: the workbook failed and the answer listed its rates without a word of it.
        missing = list(dict.fromkeys([*(missing if made else ()), *failed]))
    elif not missing or not made:
        return text
    kinds = ", ".join(UNMADE_LABELS.get(name, CREATION_KINDS[name]) for name in missing)
    return text.rstrip() + UNMADE_ANSWER.format(kinds=kinds)


# Closes an answer after a program that opened no file and holds figures of none (ADR-252 §2.7).
UNCHECKED_ANSWER = (
    "\n\n**Lưu ý:** chương trình của lượt này không mở tệp nào của bạn, và các số sau không có "
    "sẵn trong tệp: {figures}. Hãy đối chiếu lại trước khi dùng."
)
# Closes an answer whose program failed: it gave totals nobody had worked out (2026-12-31).
OWN_FIGURES_ANSWER = (
    "\n\n**Lưu ý:** chương trình tính của lượt này bị lỗi, nên các số sau do mô hình tự nhẩm và "
    "có thể sai: {figures}. Đừng dùng khi chưa tính lại từ tệp."
)
OWN_FIGURES = 6

# ADR-252 §2.9: a sum the answer writes out is worked out again. In its head the model made
# 3.750.000 of 5 × 50.000 × 1,5 and built the answer on it.
SUMS_NUDGE = (
    "[Host] Aevra tính lại và thấy phép tính sai trong câu trả lời vừa rồi: {sums}. Hãy viết "
    "lại toàn bộ câu trả lời cho người dùng với số đúng, sửa cả những số và kết luận được tính "
    "tiếp từ đó. Không nhắc tới lời nhắc này."
)
SUMS_ANSWER = "\n\n> Aevra tính lại: {sums}."
MOST_SUMS_TOLD = 6


def sums_put_right(text, sources):
    """The wrong sums of an answer with their right results, or "".

    A wrong sum that a source holds may be what the user asks about: it is left alone.
    """
    wrong = wrong_sums(text)
    if wrong:
        # The draft that is written again stands in the conversation too.
        read = [
            part
            for part in sources
            if not (isinstance(part, dict) and part.get("role") == "assistant")
        ]
        quoted = {item[:2] for source in texts_in(read) for item in wrong_sums(source)}
        wrong = [item for item in wrong if item[:2] not in quoted]
    return "; ".join(
        f"{written} = {right}, không phải {result}"
        for written, result, right in wrong[:MOST_SUMS_TOLD]
    )


# A turn that has to stop before the model chose to: what the model reads before it writes the
# answer, and what the user reads under it.
STOPPED_NOTE = (
    "[Host] This turn has to stop here ({why}): no further tool can run. Write the answer to "
    "the user's request now. Only what a tool result above says was looked up, made, changed "
    "or sent; when the user asked for more than that, say what was not done. Do not mention "
    "this note."
)
FAILED_NOTE = (
    "[Host] Every step of this turn failed and no further tool can run. Answer the user's "
    "request now from the files and texts already in this conversation and from what you know, "
    "and say what the failed steps could not give. Name no other source, and do not mention "
    "this note."
)
# Why it stops, for the model and for the user; after refused repeats the user is told nothing.
STOPPED_WHY = {
    "steps": ("all its steps are used", "đã dùng hết số bước cho phép"),
    "time": ("its time is used", "đã hết thời gian cho phép"),
    "repeat": ("the same calls came again", ""),
}
STOPPED_ANSWER = (
    "\n\n**Lưu ý:** lượt này dừng sớm vì {why}: câu trả lời chỉ dựa vào các bước đã chạy, việc "
    "nào chưa làm thì bạn nhắn lại."
)
# True with and without files: the text of an attached one was in the prompt all along, and pages
# may have been read before the first step.
FAILED_ANSWER = (
    "\n\n**Lưu ý:** các công cụ gọi trong lượt này đều lỗi, nên chưa tra cứu hay làm thêm được "
    "gì; câu trả lời chỉ dựa trên nội dung, tệp đã có trong hội thoại và hiểu biết sẵn có."
)
# Closes an answer on a long list or text of a connected app: the page says "Đã xong" there.
PART_ANSWER = (
    "\n\n**Lưu ý:** kết quả lấy từ ứng dụng đã kết nối dài quá mức đọc được trong một lần, nên "
    "câu trả lời trên có thể thiếu. Bạn hỏi hẹp hơn (theo ngày, người gửi hoặc tên tệp) để tôi "
    "đọc đủ."
)


SANDBOX_FOLDER = re.compile(r"/work/(?:out|in)/(?=[\w“\"'])")
FIGURE = re.compile(r"\d(?:[\d.,]*\d)?")
# Closes an answer after a turn whose every web search failed: such an answer called what the
# model remembered "current public information" (ADR-233).
UNSEARCHED_ANSWER = (
    "\n\n**Lưu ý:** lượt này tìm trên web không thành công, nên nội dung trên không dựa trên "
    "nguồn mới và có thể đã cũ."
)


NO_HITS_NOTE = (
    "[Host] The web search found nothing. Say so in the answer, and give no price, range or "
    "figure of other places: there is no source for one."
)
VIETNAMESE_MARKS = frozenset("ăâđêôơưạảấầậếềệọộớợụứự")
NOTHING_FOUND_ANSWER = {
    "vi": "\n\n**Lưu ý:** tìm trên web không ra kết quả nào, nên mọi so sánh với bên ngoài ở "
    "trên không có nguồn.",
    "en": "\n\n**Note:** the web search found nothing, so any comparison with other places above "
    "has no source.",
}
UNREAD_ANSWER = (
    "\n\n**Lưu ý:** lượt này không đủ chỗ cho toàn bộ phần chữ của {names}, nên câu trả lời trên "
    "có thể thiếu nội dung ở đó. {hint}"
)
UNREAD_KEPT_HINT = "Bạn hỏi rõ điều cần tìm trong tệp này để tôi tìm trong cả tệp."
UNREAD_HINT = "Bạn gửi riêng phần cần hỏi để tôi đọc."
UNREAD_MANY_HINT = "Bạn hỏi riêng về từng tệp để tôi đọc."
FILE_ID_LABEL = re.compile(r" \(file_id=([0-9a-fA-F-]{36})\)$")


def with_unread(text, report, evidence, searched=(), unused=()):
    """``text`` with a closing line that names what its step had no room to read.

    ``evidence`` names the kept files with their ids; one in ``searched`` was read by a tool.
    ``unused`` are the places of those the message is not about.
    """
    unread = set()
    if isinstance(report, dict):
        for key in ("unread_evidence", "cut_evidence"):
            unread.update(report.get(key) or ())
    names, kept = [], False
    for index in sorted(unread.difference(unused)):
        head = evidence[index].split(b"\n", 1)[0].decode("utf-8", "replace").strip()
        found = FILE_ID_LABEL.search(head)
        if found and found[1] in searched:
            continue
        kept = found is not None
        name = FILE_ID_LABEL.sub("", head.partition(": ")[2] or head)
        names.append(f"“{name[:120]}”")
    if not names or not text.strip():
        return text
    hint = UNREAD_KEPT_HINT if kept else UNREAD_HINT
    if len(names) > 1:
        hint = UNREAD_MANY_HINT
    return text.rstrip() + UNREAD_ANSWER.format(names=", ".join(names), hint=hint)


NOT_FOUND_ANSWER = (
    "\n\n**Lưu ý:** tôi đã tìm {words} trong toàn bộ phần chữ của “{name}” và không thấy "
    "dòng nào."
)


def with_not_found(text, missed):
    """``text`` with what was looked for in a file and not found, (name, file id, pattern) each."""
    for name, _, pattern in missed:
        words = ", ".join(f"“{word}”" for word in pattern.split("|"))
        text = text.rstrip() + NOT_FOUND_ANSWER.format(words=words, name=name[:120])
    return text


def with_nothing_found(text, action_history):
    """``text`` with a closing line when a turn on the user's files found nothing on the web.

    Told that the search was empty, the model still wrote a range of market prices (ADR-251).
    """
    searches = [item for item in action_history if item.get("tool") == "web.search"]
    if not text.strip() or not searches:
        return text
    if not all(item.get("no_hits") for item in searches):
        return text
    vietnamese = any(char in VIETNAMESE_MARKS for char in text.casefold())
    return text.rstrip() + NOTHING_FOUND_ANSWER["vi" if vietnamese else "en"]


def with_unsearched(text, action_history):
    """``text`` with a closing line when the web was asked and never answered."""
    states = [
        item.get("state")
        for item in action_history
        if item.get("tool") in ("web.search", "web.fetch")
    ]
    if not text.strip() or "failed" not in states or "completed" in states:
        return text
    return text.rstrip() + UNSEARCHED_ANSWER


def with_stopped(text, action_history, stopped):
    """``text`` with a closing line when the turn had to stop, or stopped with failed steps only.

    ``stopped`` is a key of STOPPED_WHY, or None when the model itself chose to answer.
    """
    if stopped is None or not text.strip():
        return text
    states = {item.get("state") for item in action_history}
    if "failed" in states and "completed" not in states:
        return text if UNSEARCHED_ANSWER in text else text.rstrip() + FAILED_ANSWER
    why = STOPPED_WHY[stopped][1]
    return text.rstrip() + STOPPED_ANSWER.format(why=why) if why else text


def with_part(text, action_history):
    """``text`` with a closing line when only a part of what a connected app gave was read."""
    if not text.strip() or not any(item.get("part") for item in action_history):
        return text
    return text.rstrip() + PART_ANSWER


def with_unchecked(text, action_history):
    """``text`` with the figures of the last program that no file of the turn holds."""
    ran = [
        item
        for item in action_history
        if item.get("tool") == CHART_TOOL
        and item.get("state") == "completed"
        and not code_failed(item)
    ]
    figures = ran[-1].get("unchecked") if ran else None
    if not figures or not text.strip():
        return text
    return text.rstrip() + UNCHECKED_ANSWER.format(figures=figures)


def texts_in(value):
    """Every text in a nested value, bytes included."""
    if isinstance(value, (bytes, bytearray)):
        yield bytes(value).decode("utf-8", "replace")
    elif isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from texts_in(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from texts_in(item)


def with_own_figures(text, action_history, sources):
    """``text`` with the figures the model worked out itself after its program failed.

    Only when no program of the turn ran to its end. Figures of the files, the conversation and
    the tool results are known; numbers below four digits are counts and dates.
    """
    ran = [item for item in action_history if item.get("tool") == CHART_TOOL]
    if not any(map(code_failed, ran)) or any(
        item.get("state") == "completed" and not code_failed(item) for item in ran
    ):
        return text

    def digits(figure):
        return re.sub(r"\D", "", figure)

    known = {
        digits(figure)
        for source in texts_in(sources)
        for figure in FIGURE.findall(source)
    }
    own = [
        figure
        for figure in dict.fromkeys(FIGURE.findall(text))
        if len(digits(figure)) > 3 and digits(figure) not in known
    ]
    if not own:
        return text
    logger.info("agent_own_figures count=%d", len(own))
    more = f" và {len(own) - OWN_FIGURES} số khác" if own[OWN_FIGURES:] else ""
    figures = ", ".join(own[:OWN_FIGURES]) + more
    return text.rstrip() + OWN_FIGURES_ANSWER.format(figures=figures)


def note_unmade(observations, action_history, requested, alternatives=False):
    """Name requested file kinds no step created in the latest executed result, in place.

    The reply reads the executed results only (routes.agent_answer_options), so the note goes
    after the latest one; a loop that executed nothing answers as a non-agent turn. When the
    message offers the kinds as ``alternatives``, one created kind satisfies it and no note
    is added; otherwise the note names the kinds as alternatives.
    """
    missing = unmade(action_history, requested, alternatives)
    if not missing:
        return
    for position in range(len(observations) - 1, -1, -1):
        observation = observations[position]
        if observation.state in EXECUTED:
            note = UNMADE_NOTE.format(
                kinds=(" or " if alternatives else ", ").join(
                    CREATION_KINDS[name] for name in missing
                )
            )
            observations[position] = dataclasses.replace(
                observation, text=observation.text + "\n\n" + note
            )
            # Audit: tool names only.
            logger.info("agent_creation_unmade tools=%s", ",".join(missing))
            return


def note_unread(observations, action_history, owner_urls):
    """Name typed pages left unread after another typed page was read, in place."""
    history = [item for item in action_history if isinstance(item, Mapping)]
    owner = {page_key(url) for url in owner_urls if isinstance(url, str)}
    read = False
    for item in history:
        args = item.get("args")
        target = fetch_target(args.get("url")) if isinstance(args, Mapping) else None
        if (
            item.get("tool") == "web.fetch"
            and item.get("state") == "completed"
            and target is not None
            and page_key(target) in owner
        ):
            read = True
    unread = unread_typed(owner_urls, history)
    if not read or not unread:
        return
    for position in range(len(observations) - 1, -1, -1):
        observation = observations[position]
        if observation.state in EXECUTED:
            note = UNREAD_NOTE.format(urls=", ".join(unread))
            observations[position] = dataclasses.replace(
                observation, text=observation.text + "\n\n" + note
            )
            # Audit: counts only, never URLs.
            logger.info("agent_pages_unread count=%d", len(unread))
            return


def read_tokens(text):
    """A high guess of the tokens of a text: a digit or a mark is one, else three bytes are."""
    marks = sum(not (char.isalpha() or char.isspace()) for char in text)
    return marks + (len(text.encode("utf-8")) - marks) // 3


def room_to_read(action_history):
    """Whether the next part, no longer than the last one, fits what the host may read."""
    sizes = [read_tokens(item.get("observation") or "") for item in action_history]
    part = next_part(action_history)
    most = (
        NOTES_TOKENS
        if part is not None and part["arguments"].get("brief")
        else sizes[-1]
    )
    return (
        part is not None
        and len(sizes) < MAX_HOST_READS
        and sum(sizes) + min(part["rest"], most) <= HOST_READ_TOKENS
    )


def next_part(action_history):
    """The file.read_range call that continues the first cut read, with a guess of the tokens
    left of its file (``rest``), or None.

    What does not fit the turn is read as notes of each part (``brief``), so that a summary of a
    long file covers its end too.
    """
    asked = {
        (args.get("file_id"), args.get("at") or 0)
        for args in (item.get("args") or {} for item in action_history)
    }
    sizes = [read_tokens(item.get("observation") or "") for item in action_history]
    cut = []
    for item, size in zip(action_history, sizes):
        if item.get("after") is None:
            continue
        if (item["args"]["file_id"], item["after"]) not in asked:
            seen = len((item.get("observation") or "").encode("utf-8")) or 1
            cut.append((item, item.get("left", 0) * size // seen))
    if not cut:
        return None
    item, rest = cut[0]
    args = {"file_id": item["args"]["file_id"], "at": item["after"]}
    # The rest of the other files needs room too.
    if (
        item["args"].get("brief")
        or sum(sizes) + sum(left for _, left in cut) > HOST_READ_TOKENS
    ):
        # What is left to read is spread over the reads that are left.
        room = (HOST_READ_TOKENS - sum(sizes)) // NOTES_TOKENS
        reads = max(1, min(room, MAX_HOST_READS - len(sizes)))
        bytes_left = sum(item.get("left", 0) for item, _ in cut)
        parts = -(-bytes_left // COMPACT_EVIDENCE_BYTES) + len(cut)
        fewest, most = NOTED_PARTS
        args["brief"] = max(fewest, min(most, -(-parts // reads)))
    return {"name": item["tool"], "arguments": args, "rest": rest}


def that_fit(calls, action_history):
    """The calls of a planned step that still fit what the host may read, each as long as the
    longest file read so far; before any file was read, all of them."""
    sizes = [
        (item.get("tool"), read_tokens(item.get("observation") or ""))
        for item in action_history
    ]
    longest = max(
        (size for tool, size in sizes if tool == "file.read_range"), default=0
    )
    if not longest:
        return calls
    room = HOST_READ_TOKENS - sum(size for _, size in sizes)
    return calls[: max(0, room // longest)]


def read_own_files(action_history):
    """Whether a step read the owner's files: what they say may then not choose any tool."""
    return any(
        item.get("state") == "completed" and str(item.get("tool")).startswith("file.")
        for item in action_history
    )


def searches_only(catalog):
    """Whether the web can be searched and nothing is to be made, a changed song included."""
    names = {item["name"] for item in catalog}
    return SEARCH_TOOL in names and not names & CREATION_KINDS.keys()


# How a run ends without an answer although nothing refused it.
UNFINISHED = frozenset(
    {"agent_timeout", "agent_invalid_action", "agent_budget_exhausted"}
)


class AgentLoop:
    """Execute at most one validated host action per step."""

    def __init__(
        self,
        inference,
        registry,
        *,
        max_steps=DEFAULT_STEPS_O3,
        timeout=300,
        incomplete=(),
        approval=None,
        song_check=None,
        look_up=None,
        cut_check=None,
        one_file=None,
        file_promised=None,
        read_first=None,
    ):
        """An exception listed in ``incomplete`` (the agent step did not finish) ends the loop.

        ``AgentResult.decision`` is then ``"incomplete"`` and the steps already executed are
        kept, so the caller answers from them; any other exception is raised.

        ``approval`` is an optional host callback ``approval(tool, args)`` awaited exactly once
        when a step stops for approval. It returns host-owned fields for that step's result
        (for example the pending request it created) or None; an ``AgentError`` it raises
        ends the step and the run with that finite code instead of ``approval_required``,
        and any other failure ends them with ``approval_unavailable``.

        ``song_check`` is an optional host callback ``song_check(text)`` awaited at most once a
        run, when the model answers a message after a song in words only (ADR-234 §4).

        ``look_up`` is an optional host callback ``look_up(text)`` awaited at most once a run,
        before the first step: the words to search the web for, or None (ADR-246 §9).

        ``cut_check`` is an optional host object asked at most once a run on a draft without
        calls (ADR-252 §2.6): ``to_search(draft, report, searched)`` gives the (name, file id,
        pattern) to look for in the kept files of which only the start was read and whose rest
        the answer needs, ``keeps_draft(draft, answer)`` tells whether the answer after that
        search is no better than the draft, and ``unused()`` gives the places of the evidence
        the message is not about.

        ``one_file`` is an optional host callback ``one_file(text, tool)`` awaited when one step
        calls a document tool more than once: whether the user asked for one such file.

        ``file_promised`` is an optional host callback ``file_promised(text, answer)`` awaited
        at most once a run, when the model was reminded to make a file and answered in words
        again: whether the user asked for the file and this answer only promises it.
        ``read_first`` is an optional host callback ``read_first(text)`` awaited at most once a
        run, before the first step: (steps of calls that read the user's selected files, whether
        to read those files on to their end), or no steps (ADR-251).
        """
        if approval is not None and not callable(approval):
            raise ValueError("invalid_approval_callback")
        if max_steps < 1 or max_steps > MAX_STEPS_O3:
            raise ValueError("invalid_step_limit")
        incomplete = tuple(incomplete)
        if not all(
            isinstance(item, type) and issubclass(item, Exception)
            for item in incomplete
        ):
            raise ValueError("invalid_incomplete_errors")
        self.inference, self.registry = inference, registry
        self.max_steps, self.timeout = max_steps, timeout
        self.incomplete, self.approval = incomplete, approval
        self.song_check, self.look_up = song_check, look_up
        self.cut_check, self.one_file = cut_check, one_file
        self.file_promised = file_promised
        # The answer a host search set aside, as the result the user gets if none comes after.
        self.set_aside = None
        self.read_first = read_first

    async def wants_song(self, asked, deadline):
        """Ask the host callback within the run's time; no answer in time keeps the model's text."""
        if self.song_check is None:
            return False
        try:
            async with asyncio.timeout_at(deadline):
                return await self.song_check(asked)
        except TimeoutError:
            logger.info("agent_song_check_late engine=o3")
            return False

    async def only_promised(self, asked, answer, deadline):
        """Whether the host makes the file itself; without a yes in time the answer stands."""
        if self.file_promised is None:
            return False
        try:
            async with asyncio.timeout_at(deadline):
                return await self.file_promised(asked, answer) is True
        except TimeoutError:
            logger.info("agent_file_check_late engine=o3")
            return False

    async def ask_host(self, callback, asked, deadline):
        """Ask one host callback within the run's time; without an answer the model decides."""
        try:
            async with asyncio.timeout_at(deadline):
                return await callback(asked)
        except TimeoutError:
            logger.info("agent_look_up_late engine=o3")
            return None

    @staticmethod
    def named_evidence(options):
        """The turn's evidence, with the file ids of kept files where they are known."""
        evidence, names = options.get("evidence") or (), options.get("attachments")
        return names if names and len(names) == len(evidence) else evidence

    async def files_to_search(self, draft, report, action_history, deadline):
        """(what the host looks for before this draft may be the answer, what is not there).

        Both are (name, file id, pattern); the second holds words a search of the model found
        nowhere. Nothing after a step that made or changed something, or without the tool.
        """
        ran = {item["tool"] for item in action_history if not not_read(item)}
        if (
            self.cut_check is None
            or all(item["name"] != GREP_TOOL for item in self.registry.catalog())
            or any(
                (spec := self.registry.get(name)) is None
                or effective_effect(spec) != "R"
                for name in ran
            )
        ):
            return [], []
        searched = getattr(self.registry, "searched_files", ())
        try:
            async with asyncio.timeout_at(deadline):
                found = await self.cut_check.to_search(draft, report, searched)
        except TimeoutError:
            logger.info("agent_cut_check_late engine=o3")
            return [], []
        searches, wanted, absent = file_searches(action_history), [], []
        for name, identifier, pattern in found:
            tried = searches.get(identifier, {})
            words = pattern.split("|")
            new = [word for word in words if word.casefold() not in tried]
            if new:
                wanted.append((name, identifier, "|".join(new)))
            elif all(tried[word.casefold()] for word in words):
                absent.append((name, identifier, pattern))
        return wanted, absent

    def note_absent(self, found):
        """Count the files of ``found`` as searched: the answer tells what is not in them."""
        if found:
            searched = frozenset(getattr(self.registry, "searched_files", ()))
            self.registry.searched_files = searched | {item[1] for item in found}
        return found

    async def draft_stays(self, draft, answer, deadline):
        """Whether the draft answers better than what was written after the host's search."""
        try:
            async with asyncio.timeout_at(deadline):
                return await self.cut_check.keeps_draft(draft, answer)
        except TimeoutError:
            return False

    async def without_doubles(self, now, asked, deadline):
        """(calls to run, calls joined into them): one file is made once.

        Measured 2026-12-31: one Word file on two sources was made as two nearly equal files
        in one step. A question without an answer keeps the model's own calls.
        """
        groups = {}
        for item in now:
            if item[1].name in DOCUMENT_KINDS and type(item[2].get("request")) is str:
                groups.setdefault(item[1].name, []).append(item)
        joined = []
        for tool, items in groups.items():
            if self.one_file is None or len(items) < 2:
                continue
            try:
                async with asyncio.timeout_at(deadline):
                    one = await self.one_file(asked, tool)
            except TimeoutError:
                one = None
            if one is not True:
                continue
            first = items[0]
            request = "\n".join(
                dict.fromkeys(item[2]["request"].strip() for item in items)
            )
            if len(request) > JOINED_REQUEST_CHARS:
                continue
            whole = (first[0], first[1], {**first[2], "request": request})
            now = [
                whole if item is first else item
                for item in now
                if item is first or item not in items
            ]
            joined += items[1:]
            logger.info("agent_file_calls_joined tool=%s calls=%d", tool, len(items))
        return now, joined

    async def host_calls(self, asked, deadline):
        """The host's steps before the model's first one, whether to read on, and the tools."""
        catalog = self.registry.catalog()
        offered = {item["name"] for item in catalog}
        if self.read_first is not None:
            found, read_on = await self.ask_host(self.read_first, asked, deadline) or (
                (),
                False,
            )
            wanted = [[call for call in s if call["name"] in offered] for s in found]
            wanted = [calls for calls in wanted if calls]
            if wanted:
                logger.info("agent_host_read engine=o3 calls=%d", sum(map(len, wanted)))
                return wanted, read_on, offered
        if self.look_up is not None and searches_only(catalog):
            words = await self.ask_host(self.look_up, asked, deadline)
            if words:
                # A question about the law or about studies is looked up before the model
                # writes: it answered from memory, with repealed decrees (ADR-246 §9).
                logger.info("agent_host_search engine=o3")
                search = {"name": SEARCH_TOOL, "arguments": {"query": words}}
                return [[search]], False, offered
        return [], False, offered

    async def request_approval(self, tool, args):
        """Ask the host callback once for a stopped step; return (code, status, host fields)."""
        if self.approval is None:
            return "approval_required", 409, None
        try:
            host = await self.approval(tool, args)
        except AgentError as error:
            return error.code, error.status, None
        except asyncio.CancelledError:
            raise
        except Exception:
            # Fail closed: nothing pending was reported, so nothing can be approved.
            logger.warning("agent_approval_request_failed tool=%s", tool)
            return "approval_unavailable", 503, None
        if host is None:
            return "approval_required", 409, None
        if not isinstance(host, dict):
            logger.warning("agent_approval_request_invalid tool=%s", tool)
            return "approval_unavailable", 503, None
        return "approval_required", 409, dict(host)

    async def stop_for_approval(self, index, spec, args, observations, steps, on_event):
        """Report a proposed call and end the run until the owner approves it."""
        code, status, host = await self.request_approval(spec.name, args)
        observation = ToolObservation(
            str(index),
            spec.name,
            "rejected",
            code,
            "Approval is required before this action.",
            approval=host,
        )
        observations.append(observation)
        if on_event:
            await on_event(
                "tool_call",
                {
                    "index": index,
                    "tool": spec.name,
                    "effect": effective_effect(spec),
                    "approval": "needed",
                },
            )
            await on_event("tool_result", observation)
        # A proposal is a terminal user-visible decision, not a silent loop
        # that burns all six steps repeating the same unapproved call. The error
        # carries the executed steps plus this stopped one, so a caller can report
        # what is pending (ADR-203 §16).
        stopped = {
            "index": index,
            "tool": spec.name,
            "state": "rejected",
            "code": code,
        }
        if host is not None:
            stopped["approval"] = dict(host)
        error = AgentError(code, status)
        error.steps = [*steps, stopped]
        raise error

    def repeatable(self):
        """The registry's repeatable tools (code.run in the files layout), else empty."""
        names = getattr(self.registry, "repeatable_tools", frozenset())
        return names if isinstance(names, (set, frozenset)) else frozenset()

    def memory_fallback(self, offered, previous, index):
        """The host's memory.remember proposal when the model answered without one.

        CORE answers "Đã lưu ..." to a request to remember without calling memory.remember
        (live check 2026-12-04, 4 of 4), which claims a write that never happened. When the
        user's own message asks to remember (ToolRegistry.memory_fact) and memory.remember
        was offered on this turn and not yet tried, the loop calls it with the user's fact
        instead. It runs like the model's own call: saved at once with Undo, or a proposal in a
        tainted turn (ADR-207 §7.3).
        """
        fact = getattr(self.registry, "memory_fact", None)
        if not isinstance(fact, str) or not fact or "memory.remember" in previous:
            return None
        # Offered on this turn's first step (a later step may narrow it away after a read).
        if "memory.remember" not in offered and not any(
            item.get("name") == "memory.remember" for item in self.registry.catalog()
        ):
            return None
        offered.add("memory.remember")
        logger.info("agent_memory_host_proposal step=%d", index)
        return ActionCall("memory.remember", {"text": fact, "approved": False})

    def heard(self, name, args):
        """The arguments of a call as the answer step reads them.

        A document planned from the user's own line has that line in its call too. With the
        model's misreading there, an answer told the user that they meant something else
        (ADR-203 §34).
        """
        correct = getattr(self.registry, "heard_arguments", None)
        return correct(name, args) if callable(correct) else args

    def from_app(self, name):
        """Whether the registry says that a tool reads a connected app or an MCP server."""
        connected = getattr(self.registry, "connected", None)
        return callable(connected) and connected(name) is True

    def note_read(self, tool, state):
        """Tell the registry a completed step read outside content (taint gate, ADR-207 §3.3)."""
        if state != "completed" or tool in UNTAINTED_AGENT_TOOLS:
            return
        note = getattr(self.registry, "note_external_read", None)
        if callable(note):
            note(tool)

    def wished_edit(self, offered, previous):
        """The file to edit at once when the host knows the user wants it changed, else None."""
        if (
            EDIT_TOOL not in offered
            or EDIT_TOOL in previous
            or getattr(self.registry, "edit_wished", False) is not True
            or getattr(self.registry, "edit_expected", False) is not True
        ):
            return None
        return self.registry.edit_source()

    async def edit_is_meant(self):
        """What the registry says about the edit words of the message: True, False or None."""
        ask = getattr(self.registry, "edit_is_meant", None)
        return True if ask is None else await ask()

    def skipped_edit(self, text, offered, previous):
        """The file to edit when a reminded model still does not call the tool, else None.

        Only when its answer claims the edit, or asks which file although one file can be
        meant. Any other answer stands, such as a real question or "nothing to change".
        """
        from src.application.services.created_files import asks_which_file
        from src.application.services.file_turn_answer import claims_edit_done

        if (
            EDIT_TOOL not in offered
            or EDIT_TOOL in previous
            or getattr(self.registry, "edit_expected", False) is not True
            or not (claims_edit_done(text) or asks_which_file(text))
        ):
            return None
        return self.registry.edit_source()

    async def _o3_presave_memory(
        self,
        deadline,
        observations,
        steps,
        artifacts,
        action_history,
        seen,
        on_event,
        cancel,
        options,
        trusted_urls,
        conversation,
        forced=None,
    ):
        """Run the host's memory.remember before the first O3 agent call; True when it ran.

        Owner decision 2026-12-17 (ADR-212 Amendment 2): when the user's own message is only
        a request to remember (ToolRegistry.memory_fact) and memory.remember is offered, the
        host saves the fact first, so the model writes its answer after the save and the
        answer matches the memory card. The step runs like the model's own call:
        saved at once with Undo, or a proposal in a tainted turn. The model then reads it as a completed call of
        its own turn (an assistant call row and a role `tool` result with HOST_CALL_ID).
        A turn whose first step is forced keeps its forced step; the answer exits then run
        the fallback instead (_o3_memory_exit).
        """
        if forced is not None:
            return False
        fallback = self.memory_fallback(set(), set(), 0)
        if fallback is None:
            return False
        if cancel is not None and cancel.is_set():
            raise AgentError("agent_cancelled", 499)
        spec = self.registry.get(fallback.tool)
        if spec is None:
            raise AgentError("agent_unknown_tool")
        logger.info("agent_memory_host_presave engine=o3")
        if effective_effect(spec) in {"W", "X"}:
            await self.stop_for_approval(
                HOST_CALL_ID, spec, fallback.args, observations, steps, on_event
            )
        seen[
            (
                spec.name,
                json.dumps(
                    fallback.args,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ),
            )
        ] = 1
        conversation.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": HOST_CALL_ID,
                        "type": "function",
                        "function": {
                            "name": spec.name,
                            "arguments": json.dumps(fallback.args, ensure_ascii=False),
                        },
                    }
                ],
            }
        )
        await self._run_o3_one(
            0,
            0,
            spec,
            fallback.args,
            deadline,
            observations,
            steps,
            artifacts,
            action_history,
            on_event,
            options,
            trusted_urls,
            conversation,
            call_id=HOST_CALL_ID,
        )
        return True

    async def _o3_memory_exit(
        self,
        index,
        deadline,
        observations,
        steps,
        action_history,
        on_event,
        host_history=(),
    ):
        """The memory_fallback on an answer exit, when no save was tried this turn.

        The pre-save normally runs first, and then memory.remember is in the history and
        this does nothing; so does a turn where the model called memory.remember itself.
        It only acts when memory.remember became offered after the first catalog, and it
        never saves twice.
        """
        fallback = self.memory_fallback(
            set(),
            {item["tool"] for item in (*host_history, *action_history)},
            index,
        )
        if fallback is None:
            return
        spec = self.registry.get(fallback.tool)
        if spec is None:
            raise AgentError("agent_unknown_tool")
        if effective_effect(spec) in {"W", "X"}:
            await self.stop_for_approval(
                index, spec, fallback.args, observations, steps, on_event
            )
        await self.run_host_step(
            index,
            spec,
            fallback.args,
            deadline,
            observations,
            steps,
            action_history,
            on_event,
        )

    async def _o3_thought(
        self,
        text,
        conversation,
        report,
        deadline,
        action_history,
        on_event,
        options,
        observations,
        told=False,
    ):
        """The final answer after thinking (ADR-250), or ``text`` as it is.

        Only for Balanced and Deep, and only when every step that ran just read: an answer
        about a made file, a saved memory or a sent message tells what was done and is not
        written twice, nor is one to a request to edit the user's file or one ``told`` by the
        caller to be such. ``text`` is a complete answer, so whatever goes wrong here keeps it.

        A thought cut by its budget is used too: of 62 cut ones of Balanced 11 put a wrong first
        answer right and 4 did the opposite (ADR-250's answers, counted 2026-12-31). The client
        is told, and an answer far shorter than the first is not taken.
        """
        think = getattr(self.inference, "think_answer", None)
        if think is None or options.get("preset") not in THINKING_PRESETS:
            return text
        if (
            told
            or getattr(self.registry, "edit_expected", False) is True
            or any(
                (spec := self.registry.get(item["tool"])) is None
                or effective_effect(spec) != "R"
                for item in action_history
                if item.get("state") != "rejected"
            )
        ):
            # The level was chosen by the user: the page says that it did nothing here.
            if on_event is not None:
                await on_event("status", {"state": "thought", "used": False})
            return text
        clock = asyncio.get_running_loop()
        seconds = deadline - clock.time() - THINKING_RESERVE_SECONDS
        if seconds <= 0:
            logger.info("agent_thinking_answer outcome=no_time")
            if on_event is not None:
                await on_event("status", {"state": "thought", "used": False})
            return text

        if on_event is not None:
            await on_event("status", {"state": "thinking"})
        started = clock.time()
        thought, outcome, cut = "", "empty", False
        try:
            async with pulsing(on_event, "thinking"):
                thought, cut = await asyncio.wait_for(
                    think(conversation, report=report, **options), seconds
                )
            thought, invented = own_words(thought, conversation, options, observations)
            if invented or has_call_markup(thought):
                thought, outcome = "", "markup"
            elif cut and len(thought.strip()) * CUT_THOUGHT_SHORTER < len(text):
                thought, outcome = "", "cut_short"
        except Exception as error:
            outcome = type(error).__name__
        if thought.strip():
            outcome = "used"
        logger.info(
            "agent_thinking_answer outcome=%s cut=%d preset=%s seconds=%.1f chars=%d",
            outcome,
            cut,
            options["preset"],
            clock.time() - started,
            len(thought),
        )
        if on_event is not None:
            used = outcome == "used"
            frame = {"state": "thought", "used": used}
            await on_event("status", {**frame, "cut": True} if used and cut else frame)
        return thought if thought.strip() else text

    async def last_answer(
        self,
        why,
        messages,
        conversation,
        deadline,
        action_history,
        observations,
        options,
        on_event,
    ):
        """(text, report, conversation) of the answer of a turn that has to stop, or None.

        One more step without tools: it reads every result of the turn and a note on ``why`` it
        ends. Whatever goes wrong here leaves the answer to the caller.
        """
        clock = asyncio.get_running_loop()
        seconds = (deadline - clock.time()) * LAST_ANSWER_SHARE
        if seconds <= 0:
            return None
        note = FAILED_NOTE
        if any_completed(action_history):
            note = STOPPED_NOTE.format(why=why)
        conversation = [*conversation, {"role": "user", "content": note}]
        started = clock.time()
        text, report, outcome = "", None, "empty"
        try:
            async with pulsing(on_event, "writing"):
                text, calls, report = await asyncio.wait_for(
                    self.inference.agent_call(
                        conversation,
                        tools=_NO_TOOLS,
                        thinking=False,
                        observations=observations,
                        action_history=action_history,
                        turn_rows=reminded_rows(messages, conversation),
                        **answer_room(options, seconds),
                        **options,
                    ),
                    seconds,
                )
            text, invented = own_words(text, conversation, options, observations)
            if calls or invented or has_call_markup(text):
                text, outcome = "", "markup"
        except Exception as error:
            outcome = type(error).__name__
        logger.info(
            "agent_last_answer engine=o3 outcome=%s seconds=%.1f chars=%d",
            "written" if text.strip() else outcome,
            clock.time() - started,
            len(text),
        )
        return (text, report, conversation) if text.strip() else None

    def step_seconds(self, deadline, action_history):
        """The time the next model step may take, keeping some for an answer once a step ran."""
        remaining = deadline - asyncio.get_running_loop().time()
        if action_history:
            remaining -= min(ANSWER_SECONDS_KEPT, self.timeout / 5)
        return remaining

    async def run(self, messages, **parameters):
        """Run the loop; a draft the host set aside for a search is never lost with it."""
        self.set_aside = None
        try:
            result = await self._run_steps(messages, **parameters)
        except Exception as error:
            if self.set_aside is None or (
                isinstance(error, AgentError) and error.code not in UNFINISHED
            ):
                raise
            result = None
        if self.set_aside is None or (
            result is not None and (result.final_text or result.artifacts)
        ):
            return result
        kept, self.registry.searched_files = self.set_aside
        logger.info("agent_draft_kept engine=o3 reason=unfinished")
        return kept

    async def _run_steps(
        self, messages, *, forced=None, on_event=None, cancel=None, **options
    ):
        """The ADR-212 §5 loop: native tool calls, parallel read execution, a written answer.

        Each step is one `agent_call` at the harness_agent site: the model returns native
        tool calls, plain text (the final answer) or both. The host validates each call in
        the order the model named them, runs the reads in parallel and every A/W/X call
        alone, and feeds each result back as a role `tool` message. A reply with
        text and no call ends the run with that text; Balanced and Deep first write it once
        more with thinking (ADR-250).
        """
        observations: list[ToolObservation] = []
        steps: list[dict[str, Any]] = []
        artifacts: list[dict[str, Any]] = []
        action_history: list[dict[str, Any]] = []
        # The host's own pre-save step: kept out of action_history, so the catalog
        # narrowing, the repeat guard and the budget exit read the model's steps only.
        host_history: list[dict[str, Any]] = []
        seen: dict[tuple[str, str], int] = {}
        trusted_urls = owner_targets(owner_text(messages))
        owner_urls = latest_owner_urls(messages)
        requested: list[str] = []
        alternatives = alternative_files(messages)
        deadline = asyncio.get_running_loop().time() + self.timeout
        # The conversation grows by one assistant (call) turn and one role `tool` result
        # per executed call; the model reads its own history this way (ADR-212 §5.1).
        conversation = list(messages)
        # An explicit request to remember is saved by the host before the first agent call
        # (ADR-212 Amendment 2), so the model answers after the save. A turn without
        # ToolRegistry.memory_fact skips this and keeps every request byte.
        presaved = await self._o3_presave_memory(
            deadline,
            observations,
            steps,
            artifacts,
            host_history,
            seen,
            on_event,
            cancel,
            options,
            trusted_urls,
            conversation,
            forced=forced,
        )
        # That module reads this one.
        from src.application.services.file_turn_answer import claims_edit_done

        nudged, host_searched, draft, missed, report = False, False, None, [], None
        # What the turn may still be told once after the reminder to compute.
        after_sums, computed = set(), False
        create_told = sums_told = False
        left_out_told = window_full = False
        refused_steps = 0
        # Why the turn stopped before the model chose to, a key of STOPPED_WHY.
        stopped = None
        # Tools of the last step whose calls did not run and are to be made again.
        owed: set[str] = set()
        asked = latest_user_text(conversation)
        # The draft a create or link reminder answered, and that reminder: the user never saw
        # them. They leave once one of ``served`` has run after it.
        unseen, unseen_from, served = [], 0, frozenset()
        chart_due = bool(getattr(self.registry, "code_inputs", ())) and chart_request(
            latest_user_text(conversation)
        )

        def with_notes(text, report, searched):
            """An answer with what the host has to add: files not made, sources not read."""
            # The folders of the sandbox say nothing to the user, who gets the file itself.
            text = SANDBOX_FOLDER.sub("", text)
            text = with_unmade(text, action_history, requested, alternatives)
            text = with_sign_in(text, action_history)
            text = with_unsearched(text, action_history)
            text = with_nothing_found(text, action_history)
            text = with_unchecked(text, action_history)
            text = with_own_figures(text, action_history, (conversation, options))
            if sums := sums_put_right(text, (*conversation, options)):
                text = text.rstrip() + SUMS_ANSWER.format(sums=sums)
            unused = () if self.cut_check is None else self.cut_check.unused()
            names = self.named_evidence(options)
            text = with_unread(text, report, names, searched, unused)
            text = with_part(text, action_history)
            return with_stopped(with_not_found(text, missed), action_history, stopped)

        def closing(text):
            """The host's lines alone, for an answer the caller writes after this loop."""
            whole = with_notes(text, None, ())
            return whole[len(SANDBOX_FOLDER.sub("", text).rstrip()) :].strip()

        async def stop(reason):
            """End a turn that has to stop: with its last answer, or without one."""
            await self._o3_memory_exit(
                limit,
                deadline,
                observations,
                steps,
                action_history,
                on_event,
                host_history,
            )
            note_unmade(observations, action_history, requested, alternatives)
            note_unread(observations, action_history, owner_urls)
            # The caller answers when a draft was kept for this case, when the host has its own
            # words about a file that a program made (ADR-222 §12.3), and as on a turn without
            # tools when no call ever ran.
            left = (
                window_full
                or self.set_aside
                or (artifacts and getattr(self.registry, "code_inputs", ()))
                or (
                    stopped == "repeat"
                    and all(item["state"] == "rejected" for item in action_history)
                )
            )
            if not left and (
                last := await self.last_answer(
                    STOPPED_WHY[stopped][0],
                    messages,
                    conversation,
                    deadline,
                    action_history,
                    observations,
                    options,
                    on_event,
                )
            ):
                text, told, asked_last = last
                text = await self._o3_thought(
                    text,
                    asked_last,
                    told,
                    deadline,
                    action_history,
                    on_event,
                    # The note on why the turn stops is a user row after the user's own message.
                    {**options, "turn_rows": reminded_rows(messages, asked_last)},
                    observations,
                    told=bool(presaved or (nudged and not host_searched)),
                )
                searched = getattr(self.registry, "searched_files", ())
                return AgentResult(
                    with_notes(text, told, searched),
                    steps,
                    observations,
                    artifacts,
                    final_text=True,
                    exit=reason,
                )
            return AgentResult(
                "",
                steps,
                observations,
                artifacts,
                exit=reason,
                window_full=window_full,
                closing=closing,
            )

        first, waiting, read_on, offered = 0, [], False, set()
        if not (presaved or forced or owner_urls) and (
            cancel is None or not cancel.is_set()
        ):
            waiting, read_on, offered = await self.host_calls(asked, deadline)
        reading_on = False
        while waiting:
            # The first steps, under the same checks as the model's own calls.
            if not reading_on:
                # A part that is read on was found to fit already (room_to_read).
                waiting[0] = that_fit(waiting[0], action_history)
            if not waiting[0]:
                waiting.pop(0)
                continue
            ran = await self._run_o3_calls(
                waiting.pop(0),
                first,
                deadline,
                observations,
                steps,
                artifacts,
                action_history,
                seen,
                offered,
                set(),
                forced,
                on_event,
                trusted_urls,
                options,
                conversation,
                asked=asked,
            )
            first += int(ran)
            # A long file is read on: its first part alone gave a summary of the first pages.
            part = (
                next_part(action_history) if ran and read_on and not waiting else None
            )
            left = deadline - asyncio.get_running_loop().time()
            if (
                part
                and room_to_read(action_history)
                and left > READ_ON_SECONDS
                and (cancel is None or not cancel.is_set())
            ):
                waiting.append([{"name": part["name"], "arguments": part["arguments"]}])
                reading_on = True
        # Reading on takes none of the model's own steps.
        limit = self.max_steps + max(0, first - 1)
        for index in range(first, limit):
            if cancel is not None and cancel.is_set():
                raise AgentError("agent_cancelled", 499)
            remaining = self.step_seconds(deadline, action_history)
            if remaining <= 0:
                if action_history:
                    stopped = "time"
                    break
                raise AgentError("agent_timeout", 504)
            catalog = self.registry.catalog()
            previous = {item["tool"] for item in action_history if not not_read(item)}
            if index == first:
                requested = [
                    item["name"]
                    for item in catalog
                    if item.get("effect") == "A"
                    and item["name"] in CREATION_KINDS
                    and not item.get("optional")
                ]
            if index > first or read_own_files(action_history):
                private = bool(getattr(self.registry, "evidence", None))
                repeatable = getattr(self.registry, "repeatable_tools", frozenset())
                narrowed = keep_repeatable(
                    catalog,
                    next_catalog_o3(
                        catalog,
                        action_history,
                        calc_after_reads=getattr(self.registry, "calc_requested", False)
                        is True,
                        owner_urls=owner_urls,
                        more_files=len(requested) > 1 and not alternatives,
                        private=private,
                    ),
                    action_history,
                    repeatable,
                )
                # keep_repeatable alone decides about its tools: they have a cap of runs.
                catalog, closed = reopened(
                    catalog, narrowed, owed - set(repeatable), action_history, private
                )
                if closed and conversation[-1]["role"] == "tool":
                    note = CLOSED_NOTE.format(tools=", ".join(closed))
                    conversation[-1] = {
                        **conversation[-1],
                        "content": conversation[-1]["content"] + "\n" + note,
                    }
                owed = set()
            catalog = without_google(catalog, action_history, asked)
            if presaved:
                # The host already ran memory.remember for this turn: the model is never
                # offered a second save, whatever the host step's outcome.
                catalog = tuple(
                    item for item in catalog if item["name"] != "memory.remember"
                )
            if run_cap_reached(catalog, action_history, self.repeatable()):
                # ADR-222 §12.5: the files-layout run cap is spent and nothing else is
                # offered; the route answers (or the host writes) from the results.
                logger.info(
                    "agent_run_cap engine=o3 step=%d steps=%d",
                    index,
                    len(action_history),
                )
                await self._o3_memory_exit(
                    index,
                    deadline,
                    observations,
                    steps,
                    action_history,
                    on_event,
                    host_history,
                )
                note_unmade(observations, action_history, requested, alternatives)
                note_unread(observations, action_history, owner_urls)
                return AgentResult(
                    "",
                    steps,
                    observations,
                    artifacts,
                    exit="run_cap",
                    closing=closing,
                )
            offered = {item["name"] for item in catalog}
            logger.info(
                "agent_action_catalog engine=o3 step=%d tools=%s",
                index,
                ",".join(item["name"] for item in catalog) or "-",
            )
            if unseen and any(
                item["tool"] in served and item["state"] != "rejected"
                for item in action_history[unseen_from:]
            ):
                # The step ran, so the draft has served. Left in, an answer told the user to
                # copy the text from "câu trả lời trước" (live 2026-12-26).
                conversation[:] = [
                    turn
                    for turn in conversation
                    if not any(turn is hidden for hidden in unseen)
                ]
                unseen = []
            found = {
                str(item["args"].get("file_id")).lower()
                for item in action_history
                if item.get("found")
            }
            if found and isinstance(report, dict) and options.get("evidence"):
                names = options.get("attachments") or ()
                evidence = after_search(options["evidence"], names, found, report)
                options = {**options, "evidence": evidence}
            rows = reminded_rows(messages, conversation)
            try:
                async with pulsing(on_event, "writing"):
                    raw = await asyncio.wait_for(
                        self.inference.agent_call(
                            conversation,
                            tools=[_tool_spec(item) for item in catalog] or _NO_TOOLS,
                            thinking=False,
                            observations=observations,
                            action_history=action_history,
                            **({} if rows is None else {"turn_rows": rows}),
                            **answer_room(
                                options, remaining - THINKING_RESERVE_SECONDS
                            ),
                            **options,
                        ),
                        remaining,
                    )
            except TimeoutError:
                if action_history:
                    stopped = "time"
                    break
                # The model did not come back even once.
                raise AgentError("agent_timeout", 504) from None
            except InferenceFailure as error:
                if error.code != "context_overflow":
                    raise
                # The message, or the results, and the tool list fill the window: no further
                # step. The caller answers without tools, from the results there are.
                logger.info("agent_context_full engine=o3 step=%d", index)
                window_full = True
                break
            except self.incomplete as error:
                # The stop step's thinking ran out or the call did not finish: the loop
                # ends and the caller answers on the normal path with the results
                # gathered so far (ADR-212 §5.5).
                status = getattr(error, "status", None)
                logger.warning(
                    "agent_call_incomplete engine=o3 step=%d status=%s",
                    index,
                    status if isinstance(status, str) and len(status) <= 32 else "-",
                )
                note_unmade(observations, action_history, requested, alternatives)
                note_unread(observations, action_history, owner_urls)
                partial, _ = own_words(
                    getattr(error, "partial", None) or "",
                    conversation,
                    options,
                    observations,
                )
                return AgentResult(
                    partial,
                    steps,
                    observations,
                    artifacts,
                    "incomplete",
                    exit="incomplete",
                    cut_text=getattr(error, "capped", False) is True
                    and bool(partial.strip())
                    and not (observations or action_history or requested or nudged)
                    and strip_markup_count(partial)[1] == 0,
                    cause=error,
                    closing=closing,
                )
            text, calls, report = raw
            had_calls = bool(calls)
            # A result the model invented is no answer (ADR-203 §54).
            text, invented = own_words(text, conversation, options, observations)
            if invented and not calls:
                text = ""
            if (
                on_event is not None
                and not left_out_told
                and isinstance(report, dict)
                and report.get("fallback_dropped_pairs", 0) > 0
            ):
                # Mostly the turn's own tool results took the room of the oldest messages.
                left_out_told = True
                await on_event(
                    "notice", {"kind": "host_notice", "code": "history_left_out"}
                )
            if (
                not calls
                and song_offered(catalog)
                and not action_history
                and not nudged
                and index < limit - 1
                and await self.wants_song(asked, deadline)
            ):
                # ADR-234 §4: a change of the song just made, answered in words only. The tool
                # plans from the user's own message and only adds a file, so the host runs it
                # and drops the model's text; a reminder made the model argue (measured).
                logger.info("agent_song_host_call engine=o3 step=%d", index)
                text, calls = (
                    "",
                    [{"name": SONG_TOOL, "arguments": {"prompt": song_prompt(asked)}}],
                )
                had_calls = True
            wished = second = None
            if not calls and index < limit - 1:
                wished = self.wished_edit(offered, previous)
            several = len(requested) > 1 and not alternatives
            # A program the host asked for made no file: the one of the message is still due.
            used = set(previous) - (
                {CHART_TOOL} if computed and not artifacts else set()
            )
            if nudged and after_sums and action_history and not calls:
                # The program it was told to run failed, and it read the rows by eye again:
                # two people with the most days off, where there is one (live 2027-01-02).
                if code_failed(action_history[-1]):
                    second = "code_retry" if CHART_TOOL in offered else None
                elif not has_call_markup(text) and documents_due(
                    requested, offered, used, several
                ):
                    second = "create"
                second = second if second in after_sums else None
                after_sums -= {second}
            if wished is not None:
                # The host already asked what the message wants: a change in this file
                # (ADR-253). The tool asks back itself when it can not tell what to change.
                logger.info("agent_edit_host_call engine=o3 step=%d wished=1", index)
                text, calls = (
                    "",
                    [{"name": EDIT_TOOL, "arguments": {"source": wished}}],
                )
                had_calls = True
            elif not calls and index < limit - 1 and (not nudged or second):
                reminder = None
                expected = getattr(self.registry, "edit_expected", False) is True
                if second == "code_retry":
                    reminder = (second, CODE_RETRY)
                elif second == "create":
                    due = documents_due(requested, offered, used, several)
                    reminder = (second, CREATE_NUDGE.format(tools=" hoặc ".join(due)))
                elif (
                    EDIT_TOOL in offered
                    and EDIT_TOOL not in previous
                    # "Có, làm đi" has no edit word, yet the answer says it is done.
                    and (expected or claims_edit_done(text))
                    # Without an answer the edit words of the message still count; a letter
                    # that says "đã cập nhật" does not.
                    and (
                        (meant := await self.edit_is_meant()) is True
                        or (expected and meant is None)
                    )
                ):
                    reminder = ("edit", EDIT_NUDGE)
                elif chart_due and CHART_TOOL in offered and CHART_TOOL not in previous:
                    reminder = ("chart", CHART_NUDGE)
                elif (
                    # The two errors of a log are no rows of a table.
                    any(
                        item.name.lower().endswith(TABLE_ENDS)
                        for item in getattr(self.registry, "code_inputs", ())
                    )
                    and CHART_TOOL in offered
                    and CHART_TOOL not in previous
                    and len(
                        not_worked_out(
                            text,
                            (
                                asked,
                                *getattr(self.registry, "table_lines", ()),
                                # Worked out in an earlier turn: "viết kết quả trên thành email".
                                *(
                                    item["content"]
                                    for item in getattr(
                                        self.registry, "conversation", ()
                                    )
                                    if item["role"] == "assistant"
                                ),
                            ),
                        )
                    )
                    > MOST_BY_EYE
                    # A loan worked out beside an old table is no count of its rows.
                    and await self.registry.files_needed()
                ):
                    reminder = ("compute", COMPUTE_NUDGE)
                    after_sums, computed = {"code_retry", "create"}, True
                elif (
                    getattr(self.registry, "code_inputs", ())
                    and CHART_TOOL in offered
                    and action_history
                    and code_failed(action_history[-1])
                ):
                    reminder = ("code_retry", CODE_RETRY)
                elif not has_call_markup(text) and (
                    due := documents_due(requested, offered, previous, several)
                ):
                    made = any(
                        item["tool"] in CREATION_KINDS for item in action_history
                    )
                    reminder = (
                        "create",
                        (CREATE_MORE_NUDGE if made else CREATE_NUDGE).format(
                            tools=" và ".join(due) if made else " hoặc ".join(due)
                        ),
                    )
                elif (
                    "web.fetch" in offered
                    and not previous
                    and not has_call_markup(text)
                    and (unread := unread_typed(owner_urls, action_history))
                ):
                    reminder = ("link", LINK_NUDGE.format(urls=", ".join(unread)))
                elif (
                    song_offered(catalog)
                    and not action_history
                    and not has_call_markup(text)
                    and tells_new_song(text)
                ):
                    reminder = ("song", SONG_NUDGE)
                if reminder is not None:
                    nudged, create_told = True, reminder[0] == "create"
                    logger.info(
                        "agent_%s_nudge engine=o3 step=%d chars=%d",
                        reminder[0],
                        index,
                        len(text),
                    )
                    said = [{"role": "user", "content": reminder[1]}]
                    if text.strip():
                        if reminder[0] == "edit" and claims_edit_done(text):
                            # Kept, its made-up wording came back in the answer.
                            text = UNTRUE_DRAFT
                        said.insert(0, {"role": "assistant", "content": text})
                    conversation.extend(said)
                    if reminder[0] in (
                        "create",
                        "link",
                        "song",
                        "code_retry",
                        "compute",
                    ):
                        unseen, unseen_from = said, len(action_history)
                        served = {
                            "code_retry": frozenset({CHART_TOOL}),
                            "compute": frozenset({CHART_TOOL}),
                            "link": frozenset({"web.fetch"}),
                        }.get(reminder[0], frozenset(CREATION_KINDS))
                    continue
                wanted = []
                if text.strip() and not has_call_markup(text):
                    wanted, absent = await self.files_to_search(
                        text, report, action_history, deadline
                    )
                    missed += self.note_absent(absent)
                if wanted:
                    # The answer needs more of a file than its start. A reminder made the model
                    # claim a search it never ran, or answer about the file instead of the
                    # question (2026-12-31), so the host searches and the model reads the lines.
                    logger.info(
                        "agent_file_host_search engine=o3 step=%d files=%d",
                        index,
                        len(wanted),
                    )
                    nudged = True
                    ran_from = len(action_history)
                    before = getattr(self.registry, "searched_files", ())
                    stands = with_notes(text, report, before)
                    await self._run_o3_calls(
                        [
                            {
                                "name": GREP_TOOL,
                                "arguments": {"file_id": identifier, "pattern": words},
                            }
                            for _, identifier, words in wanted
                        ],
                        index,
                        deadline,
                        observations,
                        steps,
                        artifacts,
                        action_history,
                        seen,
                        {GREP_TOOL},
                        previous,
                        forced,
                        on_event,
                        trusted_urls,
                        options,
                        conversation,
                        asked=asked,
                    )
                    ran = {
                        item["args"]["file_id"]: item
                        for item in action_history[ran_from:]
                        if item["state"] == "completed"
                    }
                    nowhere = [
                        key
                        for key, item in ran.items()
                        if item.get("found") == 0 and not item.get("cut")
                    ]
                    missed += self.note_absent([x for x in wanted if x[1] in nowhere])
                    if any(item.get("found") != 0 for item in ran.values()):
                        draft, host_searched = text, True
                        kept = AgentResult(
                            stands,
                            steps,
                            observations,
                            artifacts,
                            final_text=True,
                            exit="final_text",
                        )
                        self.set_aside = (kept, before)
                        if self.cut_check.beside(text):
                            names = ", ".join(f"“{item[0][:120]}”" for item in wanted)
                            note = WHOLE_ANSWER_NOTE.format(names=names, draft=text)
                            conversation.append({"role": "user", "content": note})
                        continue
                    # Nothing found: the draft is the answer as it is, with what was looked for.
                    # Thought over again, it became one about the empty search (2026-12-31).
            elif not calls and nudged and index < limit - 1:
                source = self.skipped_edit(text, offered, previous)
                if source is not None and await self.edit_is_meant() is True:
                    # Reminded once, the model still did not call the tool. The tool plans
                    # from the user's own message and asks back itself when that is unclear,
                    # so the host runs it and drops the model's text (ADR-230 §25).
                    logger.info("agent_edit_host_call engine=o3 step=%d", index)
                    text, calls = (
                        "",
                        [{"name": EDIT_TOOL, "arguments": {"source": source}}],
                    )
                    had_calls = True
                elif create_told:
                    # "Tôi sẽ tạo tệp Word…", twice and without a call: as for a song, the
                    # tool plans from the user's own message (ADR-203 §54). An answer that
                    # helps, asks or says why there is no file is not thrown away.
                    due = documents_due(requested, offered, used, several)
                    if due and await self.only_promised(asked, text, deadline):
                        due = due if several else due[:1]
                        logger.info(
                            "agent_create_host_call engine=o3 step=%d calls=%d",
                            index,
                            len(due),
                        )
                        request = cut_units(asked, JOINED_REQUEST_CHARS)
                        text, calls = (
                            "",
                            [
                                {"name": name, "arguments": {"request": request}}
                                for name in due
                            ],
                        )
                        had_calls = True
            if (
                not calls
                and not sums_told
                and index < limit - 1
                and (sums := sums_put_right(text, (*conversation, options)))
            ):
                sums_told = True
                logger.info("agent_sums_nudge engine=o3 step=%d", index)
                conversation += [
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": SUMS_NUDGE.format(sums=sums)},
                ]
                continue
            if misread(calls):
                # The words beside such a call announce it ("Tôi sẽ chạy chương trình…"): they
                # are no answer, and the model first reads why the call did not run.
                text = ""
            if text.strip() and calls:
                # Text beside calls was written before any of their results: a preamble,
                # not an answer (ADR-212 Amendment 1). Run the calls and go on, so only a
                # reply without calls ends the run. On the last step the budget exit
                # answers from the results when one completed. The text still stands as
                # the answer when no call ran (no new evidence), when the last step has
                # no completed result to answer from, or past the deadline.
                ran = await self._run_o3_calls(
                    calls,
                    index,
                    deadline,
                    observations,
                    steps,
                    artifacts,
                    action_history,
                    seen,
                    offered,
                    previous,
                    forced,
                    on_event,
                    trusted_urls,
                    options,
                    conversation,
                    owed,
                    asked,
                )
                last = index == limit - 1
                late = deadline - asyncio.get_running_loop().time() <= 0
                answerable = not last or any(
                    item.get("state") == "completed" for item in action_history
                )
                if ran and answerable and not late:
                    logger.info(
                        "agent_call_preamble engine=o3 step=%d chars=%d",
                        index,
                        len(text),
                    )
                    refused_steps = 0
                    continue
                due = documents_due(requested, offered, previous)
                if due and not (ran or last or late or refused_steps):
                    # "Tôi sẽ tìm kiếm…" beside a refused repeat was shown as the answer and
                    # the deck was never made (2026-12-27): the model reads why once first.
                    refused_steps = 1
                    logger.info("agent_preamble_refused engine=o3 step=%d", index)
                    continue
            if text.strip() or (invented and not calls):
                # A stop step: the answer is written, and its calls already ran above.
                if has_call_markup(text):
                    # Raw call markup the server did not parse (ADR-222 §12.5) is never
                    # shown: it is stripped, and a reply with nothing left takes the
                    # route's answer path like the budget exit.
                    text, stripped = strip_markup_count(text)
                    if stripped:
                        logger.info(
                            "agent_call_markup engine=o3 step=%d stripped=%d",
                            index,
                            stripped,
                        )
                markup_only = not text.strip()
                if not markup_only:
                    logger.info(
                        "agent_call_answer engine=o3 step=%d with_calls=%d",
                        index,
                        1 if had_calls else 0,
                    )
                await self._o3_memory_exit(
                    index,
                    deadline,
                    observations,
                    steps,
                    action_history,
                    on_event,
                    host_history,
                )
                note_unmade(observations, action_history, requested, alternatives)
                note_unread(observations, action_history, owner_urls)
                if markup_only:
                    return AgentResult(
                        "",
                        steps,
                        observations,
                        artifacts,
                        exit="markup",
                        closing=closing,
                    )
                text = await self._o3_thought(
                    text,
                    conversation,
                    report,
                    deadline,
                    action_history,
                    on_event,
                    options,
                    observations,
                    # After the host's own search the turn is still one that only read files.
                    told=bool(had_calls or presaved or (nudged and not host_searched)),
                )
                if draft is not None and await self.draft_stays(draft, text, deadline):
                    # It rests on the start of the file alone, and is told as before the search.
                    logger.info("agent_draft_kept engine=o3 reason=better")
                    kept, self.registry.searched_files = self.set_aside
                    return kept
                searched = getattr(self.registry, "searched_files", ())
                return AgentResult(
                    with_notes(text, report, searched),
                    steps,
                    observations,
                    artifacts,
                    final_text=True,
                    exit="final_text",
                )
            if not calls:
                # Neither a call nor an answer: one invalid step ends the run finite.
                raise AgentError("agent_invalid_action")
            ran = await self._run_o3_calls(
                calls,
                index,
                deadline,
                observations,
                steps,
                artifacts,
                action_history,
                seen,
                offered,
                previous,
                forced,
                on_event,
                trusted_urls,
                options,
                conversation,
                owed,
                asked,
            )
            refused_steps = 0 if ran else refused_steps + 1
            if not ran:
                # Every call in this step was rejected; the loop continues so the model
                # reads the rejections and answers or calls differently. Two fully
                # rejected steps in a row end the run (the repeat guard's own bound).
                due = documents_due(requested, offered, previous)
                if refused_steps >= 2 and due and not nudged:
                    # The file the user asked for is still to be made (ADR-233): a deck was
                    # lost because the model asked for two wrong page addresses in a row.
                    nudged, create_told, refused_steps = True, True, 0
                    said = [
                        {
                            "role": "user",
                            "content": CREATE_NUDGE.format(tools=" hoặc ".join(due)),
                        }
                    ]
                    conversation.extend(said)
                    unseen, unseen_from = said, len(action_history)
                    served = frozenset(CREATION_KINDS)
                    logger.info("agent_create_nudge engine=o3 step=%d refused=1", index)
                    continue
                if refused_steps >= 2:
                    # ADR-222 §10, ADR-233: answer from the results, or without any, instead
                    # of failing the turn.
                    logger.info(
                        "agent_repeat_answer engine=o3 step=%d steps=%d",
                        index,
                        len(action_history),
                    )
                    stopped = "repeat"
                    return await stop("repeat")
        if cancel is not None and cancel.is_set():
            raise AgentError("agent_cancelled", 499)
        # Steps, time or the window spent: the turn is answered from what ran, and after a full
        # window also when nothing did.
        if window_full or action_history:
            if not window_full:
                stopped = stopped or "steps"
            logger.info(
                "agent_budget_answer engine=o3 steps=%d stopped=%s",
                len(action_history),
                stopped or "window",
            )
            return await stop("budget")
        raise AgentError("agent_budget_exhausted", 422)

    async def _run_o3_calls(
        self,
        calls,
        index,
        deadline,
        observations,
        steps,
        artifacts,
        action_history,
        seen,
        offered,
        previous,
        forced,
        on_event,
        trusted_urls,
        options,
        conversation=None,
        owed=None,
        asked="",
    ):
        """Validate and run one step's calls; return True when at least one executed.

        Calls run in the order the model named them. Reads run concurrently; a step with
        an A/W/X call runs ``split_calls`` of it, one after another. Rejections append their
        observation and continue with the next call. Of a step cut by its output limit only
        the complete reads run. ``owed`` (a set) receives the offered tools whose calls the
        model is told to make again. ``asked`` is the user's own message: the last user
        turn of ``conversation`` may be a reminder of the host.
        """
        cut, more = any(call.get("cut") for call in calls), 0
        owed = set() if owed is None else owed
        if len(calls) > MAX_CALLS_PER_STEP:
            more = len(calls) - MAX_CALLS_PER_STEP
            names = [call.get("name") for call in calls[MAX_CALLS_PER_STEP:]]
            owed |= {name for name in names if isinstance(name, str)} & offered
            calls = calls[:MAX_CALLS_PER_STEP]
        cut_told = False
        specs, rejected = [], []
        # Rejected calls whose reason the model must read: they join the conversation.
        shown = []
        for position, call in enumerate(calls):
            name = call.get("name")
            args = call.get("arguments")
            if not isinstance(name, str) or not name or not isinstance(args, dict):
                observation = ToolObservation(
                    f"{index}.{position}",
                    str(name)[:64],
                    "rejected",
                    "invalid_tool_args",
                    (
                        CUT_CALL_NOTE + CUT_PROGRAM_NOTE * (name == CHART_TOOL)
                        if cut
                        else UNREADABLE_NOTE
                    ),
                )
                rejected.append(observation)
                if isinstance(name, str) and name in offered:
                    # Only an offered name: the seal refuses a resent call with a bad one.
                    shown.append((position, name, None, observation))
                    cut_told = cut
                    owed.add(name)
                continue
            spec = self.registry.get(name)
            if spec is None or name not in offered:
                observation = ToolObservation(
                    f"{index}.{position}",
                    name,
                    "rejected",
                    "agent_unknown_tool",
                    UNAVAILABLE_NOTE.format(tools=", ".join(sorted(offered)) or "none"),
                )
                rejected.append(observation)
                shown.append((position, name, args, observation))
                continue
            if cut and effective_effect(spec) != "R":
                observation = ToolObservation(
                    f"{index}.{position}",
                    spec.name,
                    "rejected",
                    "incomplete_completion",
                    CUT_STEP_NOTE,
                )
                rejected.append(observation)
                shown.append((position, spec.name, args, observation))
                cut_told = True
                owed.add(spec.name)
                continue
            if spec.name == "web.fetch":
                # A long address copied with a slip is the search result it nearly is.
                near = nearest_target(args.get("url"), trusted_urls)
                args = {**args, "url": near} if near else args
            canonical = (
                spec.name,
                json.dumps(
                    args, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ),
            )
            repeats = seen.get(canonical, 0)
            if repeats >= 1 or (spec.name not in offered and spec.name in previous):
                if spec.name in self.repeatable() or code_failed(
                    earlier_run(action_history, spec.name, args)
                ):
                    # ADR-222 §10: the model sees why, in its own history (shown below).
                    observation = ToolObservation(
                        f"{index}.{position}",
                        spec.name,
                        "rejected",
                        "repeated_action",
                        repeat_note(action_history, spec.name, args),
                    )
                else:
                    observation = ToolObservation(
                        f"{index}.{position}",
                        spec.name,
                        "rejected",
                        "repeated_action",
                        "Repeated action rejected; it was not executed. Answer with the "
                        "evidence you already have or choose a different listed action.",
                    )
                shown.append((position, spec.name, args, observation))
                rejected.append(observation)
                continue
            if forced is not None and index == 0 and spec.name != forced:
                observation = ToolObservation(
                    f"{index}.{position}", spec.name, "rejected", "agent_policy_denied"
                )
                rejected.append(observation)
                continue
            if spec.name == "web.fetch" and not fetch_url_trusted(
                args.get("url") if isinstance(args, Mapping) else None,
                trusted_urls,
            ):
                logger.warning("agent_fetch_url_untrusted engine=o3 step=%d", index)
                observation = ToolObservation(
                    f"{index}.{position}",
                    spec.name,
                    "rejected",
                    "fetch_url_untrusted",
                    FETCH_URL_UNTRUSTED,
                )
                shown.append((position, spec.name, args, observation))
                rejected.append(observation)
                continue
            seen[canonical] = repeats + 1
            specs.append((position, spec, args))
        for observation in rejected:
            observations.append(observation)
            action_history.append(
                {
                    "tool": observation.tool,
                    "args": {},
                    "state": "rejected",
                    "code": observation.code,
                    "observation": observation.text,
                }
            )
            steps.append(
                {
                    "index": index,
                    "tool": observation.tool,
                    "state": "rejected",
                    "code": observation.code,
                }
            )
            if on_event:
                await on_event("tool_result", observation)
        if conversation is not None and (specs or shown):
            # The assistant turn the model just produced: its native calls, in the order
            # it named them, become the history the next step reads (ADR-212 §3.2). A
            # rejected call joins it with its host note, so the model reads why: left out, it
            # asked for the same refused page again and the turn ended in an error (ADR-233).
            named = sorted(
                [(position, spec.name, args) for position, spec, args in specs]
                + [(position, name, args) for position, name, args, _ in shown],
                key=lambda item: item[0],
            )
            conversation.append(
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": f"{index}.{position}",
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(
                                    {} if args is None else self.heard(name, args),
                                    ensure_ascii=False,
                                ),
                            },
                        }
                        for position, name, args in named
                    ],
                }
            )
            for position, _name, _args, observation in shown:
                conversation.append(
                    {
                        "role": "tool",
                        "content": tool_message(observation.text),
                        "tool_call_id": f"{index}.{position}",
                    }
                )

        def close_step():
            """Tell the model, after the step's last result, what else did not run."""
            notes = [CUT_AFTER_NOTE] if cut and not cut_told else []
            if more:
                notes.append(
                    MORE_CALLS_NOTE.format(count=more, most=MAX_CALLS_PER_STEP)
                )
            if notes and conversation and (specs or shown):
                last = conversation[-1]
                conversation[-1] = {
                    **last,
                    "content": "\n".join([last["content"], *notes]),
                }

        if more:
            logger.info("agent_calls_over engine=o3 step=%d count=%d", index, more)
        if not specs:
            close_step()
            return False
        # Approvals and the A/W/X isolation run before anything executes: a step with a
        # non-read call runs that call alone, and an unapproved W stops the run.
        for _position, spec, args in specs:
            if effective_effect(spec) in {"W", "X"}:
                await self.stop_for_approval(
                    index, spec, args, observations, steps, on_event
                )
        non_read = any(
            effective_effect(spec) in {"A", "W", "X"} for _p, spec, _a in specs
        )
        if hasattr(self.registry, "given") and any(
            effective_effect(spec) != "R" for _p, spec, _a in specs
        ):
            # What a new file may name, and a program hold: the turn's read results and the
            # owner's words.
            owner = owner_given(conversation or (), options)
            read = turn_sources(action_history, owner)
            self.registry.given, self.registry.read = read or (owner,), bool(read)
            self.registry.own_words = owner
        if non_read:
            now, later = split_calls(specs)
            now, joined = await self.without_doubles(now, asked, deadline)
            for position, _spec, _args in joined:
                if conversation is not None:
                    conversation.append(
                        {
                            "role": "tool",
                            "content": tool_message(JOINED_NOTE),
                            "tool_call_id": f"{index}.{position}",
                        }
                    )
            for position, spec, args in later:
                # Told, or the model takes a call it made for a finished one: asked for a Word
                # file and slides, it got the Word file and reported both (ADR-233).
                key = json.dumps(
                    args, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                seen[(spec.name, key)] -= 1
                owed.add(spec.name)
                if conversation is not None:
                    conversation.append(
                        {
                            "role": "tool",
                            "content": tool_message(NOT_RUN_NOTE),
                            "tool_call_id": f"{index}.{position}",
                        }
                    )
            if later:
                logger.info(
                    "agent_calls_deferred engine=o3 step=%d count=%d", index, len(later)
                )
            for position, spec, args in now:
                await self._run_o3_one(
                    index,
                    position,
                    spec,
                    args,
                    deadline,
                    observations,
                    steps,
                    artifacts,
                    action_history,
                    on_event,
                    options,
                    trusted_urls,
                    conversation,
                )
            close_step()
            return True
        # Parallel reads (ADR-212 §5.1): independent I/O calls run concurrently. The results of
        # each are kept apart and join the turn in the order of the calls: in the order they
        # ended in, a turn that runs again would ask CORE something else (ADR-259).
        lists = (observations, steps, artifacts, action_history, conversation)
        parts = [[None if of is None else [] for of in lists] for _ in specs]
        try:
            await asyncio.gather(
                *(
                    self._run_o3_one(
                        index,
                        position,
                        spec,
                        args,
                        deadline,
                        *part[:4],
                        on_event,
                        options,
                        trusted_urls,
                        conversation,
                        told=part[4],
                    )
                    for (position, spec, args), part in zip(specs, parts)
                )
            )
        finally:
            for part in parts:
                for of, rows in zip(lists, part):
                    if of is not None:
                        of.extend(rows)
        close_step()
        return True

    async def _run_o3_one(
        self,
        index,
        position,
        spec,
        args,
        deadline,
        observations,
        steps,
        artifacts,
        action_history,
        on_event,
        options,
        trusted_urls=None,
        conversation=None,
        call_id=None,
        told=None,
    ):
        """Execute one validated call and append its observation; never raises for tool failure.

        ``conversation`` is the run's growing message list: this call's role `tool`
        result (framed, with the host-issued id) is appended after execution
        (ADR-212 §3.2, §5.1). The assistant call turn was already appended by
        ``_run_o3_calls`` before the first call ran. ``trusted_urls`` is the run's
        shared set: a completed web.search adds its validated hit URLs in place
        (fetch_provenance). With ``told`` the message goes there, and the caller adds it.
        """
        call_id = call_id or f"{index}.{position}"
        if on_event:
            await on_event(
                "tool_call",
                {
                    "index": call_id,
                    "tool": spec.name,
                    "effect": effective_effect(spec),
                    "approval": "none",
                },
            )
        # The part of a page the request is about, (ADR-233): without it the loop
        # kept only a page's head and tail, whatever the user had asked for.
        focus = (
            page_focus(args.get("url"), conversation or ())
            if spec.name == "web.fetch"
            else None
        )
        focus_token, opened = FETCH_FOCUS.set(focus), 0
        try:
            result = await asyncio.wait_for(
                self.registry.execute(spec.name, args),
                max(0.001, deadline - asyncio.get_running_loop().time()),
            )
            text = result.text if hasattr(result, "text") else str(result)
            state, code = "completed", None
            opened = getattr(result, "pages", 0)
            memory = getattr(result, "memory_change", None)
            # code.run and (ADR-230 §10) file.edit_plan publish the bounded host display
            # record; the answer policy reads it from the observation, the client does not.
            display = (
                getattr(result, "display", None)
                if spec.name in ("code.run", "file.edit_plan")
                else None
            )
            truncated = getattr(result, "truncated", False) is True
            stored = created_artifacts(result)
            hits = getattr(result, "urls", None)
            if (
                spec.name == "web.search"
                and isinstance(hits, (list, tuple))
                and trusted_urls is not None
            ):
                trusted_urls |= search_targets(hits)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            text, state, code, truncated = (
                failed_text(spec, failure_code(error)),
                "failed",
                failure_code(error),
                False,
            )
            memory, display, stored = None, None, []
        finally:
            FETCH_FOCUS.reset(focus_token)
        if focus is not None and state == "completed":
            text, compacted = compact_tool_result(text, SEARCH_BYTES, page=focus)
        else:
            text, cut = bound_observation(text)
            truncated = truncated or cut
            text, compacted = compact_tool_result(
                text,
                SEARCH_BYTES
                if spec.name == "web.search" and opened
                else COMPACT_EVIDENCE_BYTES,
            )
        no_hits = (
            spec.name == "web.search"
            and state == "completed"
            and self.read_first is not None
            and not getattr(result, "urls", None)
        )
        if no_hits:
            text += "\n" + NO_HITS_NOTE
        observation = ToolObservation(
            call_id,
            spec.name,
            state,
            code,
            text,
            truncated or compacted,
            memory=memory if isinstance(memory, dict) else None,
            display=display if isinstance(display, dict) else None,
        )
        observations.append(observation)
        self.note_read(spec.name, state)
        step = {
            "tool": spec.name,
            "args": args,
            "state": state,
            "code": code,
            "observation": text,
        }
        if spec.name == GREP_TOOL and state == "completed":
            step["found"] = getattr(result, "total_matches", None)
            step["cut"] = getattr(result, "truncated", False) is True
        if no_hits:
            step["no_hits"] = True
        if (truncated or compacted) and self.from_app(spec.name):
            step["part"] = True
        if spec.name == "file.read_range" and state == "completed":
            # The line a cut read of a selected file goes on from (next_part).
            step["after"] = getattr(result, "after", None)
            step["left"] = getattr(result, "left", 0)
        if (
            spec.name == "code.run"
            and state == "completed"
            and isinstance(display, dict)
        ):
            # The program ran but failed, or counted a table the model typed out of its context;
            # the model may retry once (code_failed).
            if display.get("status") != "completed" or display.get("retyped"):
                step["code_failed"] = True
            if display.get("unchecked"):
                step["unchecked"] = display["unchecked"]
        action_history.append(step)
        steps.append({"index": call_id, "tool": spec.name, "state": state})
        artifacts.extend(stored)
        told = conversation if told is None else told
        if told is not None:
            told.append(
                {
                    "role": "tool",
                    "content": tool_message(text),
                    "tool_call_id": call_id,
                }
            )
        if on_event:
            await on_event("tool_result", observation)
            for row in stored:
                await on_event("artifact", {"call_id": call_id, "row": row})
        return state == "completed"

    async def run_host_step(
        self, index, spec, args, deadline, observations, steps, action_history, on_event
    ):
        """Execute the host's own memory.remember call on the budget-spent exit.

        No agent call is left there, so the step runs here with the same result record
        as a loop step: a failure is the measured "Tool failed." with its finite code.
        """
        effect = effective_effect(spec)
        if on_event:
            await on_event(
                "tool_call",
                {
                    "index": index,
                    "tool": spec.name,
                    "effect": effect,
                    "approval": "none",
                },
            )
        memory = None
        try:
            result = await asyncio.wait_for(
                self.registry.execute(spec.name, args),
                max(0.001, deadline - asyncio.get_running_loop().time()),
            )
            text = result.text if hasattr(result, "text") else str(result)
            state, code = "completed", None
            memory = getattr(result, "memory_change", None)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            text, state, code = "Tool failed.", "failed", failure_code(error)
        text, cut = bound_observation(text)
        text, compacted = compact_tool_result(text)
        observation = ToolObservation(
            str(index),
            spec.name,
            state,
            code,
            text,
            cut or compacted,
            memory=memory if isinstance(memory, dict) else None,
        )
        observations.append(observation)
        action_history.append(
            {
                "tool": spec.name,
                "args": args,
                "state": state,
                "code": code,
                "observation": text,
            }
        )
        steps.append({"index": index, "tool": spec.name, "state": state})
        if on_event:
            await on_event("tool_result", observation)
