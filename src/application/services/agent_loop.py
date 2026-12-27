"""Bounded host-owned O2 JSON action loop for chat turns."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import itertools
import json
import re
import logging
import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from src.application.services import capabilities
from src.application.services.code_intent import chart_request
from src.application.services.song_answers import (
    SONG_NUDGE,
    SONG_TOOL,
    tells_new_song,
)
from src.application.services.source_check import owner_words
from src.application.services.memory_policy import UNTAINTED_AGENT_TOOLS
from src.application.services.assistant_prompt import QUOTED_LINE, quote_host_markers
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

CONTRACT = "aevra-agent-action-v1"
DEFAULT_STEPS = 6
# Phase 5 keeps every autonomous turn finite. Six is the shared ceiling for O2 and plans.
MAX_STEPS = 6
# The O3 loop's own ceiling (ADR-212 §4): 12 by default, more only by explicit config.
MAX_STEPS_O3 = 20
DEFAULT_STEPS_O3 = 12
# At most this many calls in one O3 step; the A/W/X rule then keeps only one (§5.1).
MAX_CALLS_PER_STEP = 3
# The call id of the host's own memory.remember before the first O3 step (ADR-212
# Amendment 2). It has the "<step>.<n>" form the seal (TOOL_CALL_ID) and the web client
# (agent.js CALL_ID) accept, and n = 9 is above any position a step can use
# (MAX_CALLS_PER_STEP), so it never collides with a model call's id.
HOST_CALL_ID = "0.9"
# The call steps keep the measured fast plan; only the stop step thinks (§5.3).
AGENT_TOOLS_SPEC = "{type: function, function: {name, description, parameters}}"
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
class ActionAnswer:
    text: str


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
    # How the loop ended: "answer" (the model chose no further tool) or "incomplete" (a
    # decision-only loop whose decision call did not finish; ADR-203 §15).
    decision: str = "answer"
    # True when the O3 loop wrote the final text itself (ADR-212 section 6); the route then
    # skips the second answer call. False for O2 and for every fallback path.
    final_text: bool = False
    # Which exit ended the loop (ADR-222 §12.3): O3 "final_text", "repeat", "budget",
    # "incomplete", "markup" or "run_cap"; O2 "repeat" or "budget". Every other exit keeps
    # "answer".
    exit: str = "answer"


def _loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        value = raw
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > 65536:
            raise AgentError("agent_invalid_action")
        try:
            value = json.loads(
                raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError())
            )
        except (ValueError, TypeError):
            raise AgentError("agent_invalid_action") from None
    else:
        raise AgentError("agent_invalid_action")
    # "thought" is an optional, bounded one-sentence reasoning note written before the
    # action (ReAct style). It is model text: never authority, never executed, never copied
    # into a host block.
    if (
        not isinstance(value, dict)
        or "action" not in value
        or not set(value) <= {"action", "thought"}
    ):
        raise AgentError("agent_invalid_action")
    if "thought" in value and (
        not isinstance(value["thought"], str) or len(value["thought"]) > THOUGHT_CHARS
    ):
        raise AgentError("agent_invalid_action")
    action = value["action"]
    if not isinstance(action, dict) or len(action) != 1:
        raise AgentError("agent_invalid_action")
    return value


def parse_action(raw: Any, *, decision_only: bool = False) -> ActionCall | ActionAnswer:
    """Parse the strict one-action envelope without repair or reinterpretation.

    With ``decision_only`` (the product path, which writes the reply afterwards on the
    normal answer path) the answer text is never shown, so a blank answer is still an
    unambiguous "no tool" decision. Without it (TPE-2, which scores the answer) a blank
    answer is refused with ``agent_answer_invalid``.
    """
    value = _loads(raw)["action"]
    if "answer" in value:
        answer = value["answer"]
        if (
            not isinstance(answer, dict)
            or set(answer) != {"text"}
            or not isinstance(answer["text"], str)
        ):
            raise AgentError("agent_answer_invalid")
        if not decision_only and not answer["text"].strip():
            raise AgentError("agent_answer_invalid")
        return ActionAnswer(answer["text"])
    call = value.get("call")
    if not isinstance(call, dict) or set(call) != {"tool", "args"}:
        raise AgentError("agent_invalid_action")
    if (
        not isinstance(call["tool"], str)
        or not call["tool"]
        or not isinstance(call["args"], dict)
    ):
        raise AgentError("agent_invalid_action")
    return ActionCall(call["tool"], call["args"])


# The measured answer variant (TPE-2 2026-12-03). A 300-character bound plus a "short note"
# policy rule was tried on 2026-12-04 and made CORE answer instead of calling tools; the
# decision call is bounded by its output tokens instead (ProductInference.action).
ANSWER_VARIANT: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer"],
    "properties": {
        "answer": {
            "type": "object",
            "additionalProperties": False,
            "required": ["text"],
            "properties": {"text": {"type": "string", "minLength": 1}},
        }
    },
}
OPEN_ARGS: dict[str, Any] = {"type": "object"}

# The narrowed catalog of a step whose every tool was spent still sends the native shape
# with zero entries (ADR-212 §5.1); the seal accepts an empty tools list on this site.
_NO_TOOLS: list[dict[str, Any]] = []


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


THOUGHT_CHARS = 300


def build_action_schema(catalog, *, thought: bool = False) -> dict[str, Any]:
    """Build the O2 response grammar from the host-owned catalog offered for this step.

    Each catalog entry becomes one call variant whose tool name is a constant and whose
    arguments follow the entry's host-declared ``args`` schema. This only constrains
    decoding: the host still parses and validates every returned action. An empty catalog
    leaves only the answer variant.
    """
    calls: list[dict[str, Any]] = []
    names: set[str] = set()
    for item in catalog:
        if not isinstance(item, Mapping):
            raise ValueError("invalid_action_catalog")
        name = item.get("name")
        if type(name) is not str or not name or name in names:
            raise ValueError("invalid_action_catalog")
        names.add(name)
        args = item.get("args")
        if not isinstance(args, Mapping) or args.get("type") != "object":
            args = OPEN_ARGS
        calls.append(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["tool", "args"],
                "properties": {
                    "tool": {"const": name},
                    "args": copy.deepcopy(dict(args)),
                },
            }
        )
    variants: list[dict[str, Any]] = []
    if calls:
        variants.append(
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["call"],
                "properties": {"call": {"anyOf": calls}},
            }
        )
    variants.append(copy.deepcopy(ANSWER_VARIANT))
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["thought", "action"] if thought else ["action"],
        "properties": (
            # Declared first so constrained decoding writes the thought before the action.
            {
                "thought": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": THOUGHT_CHARS,
                },
                "action": {"anyOf": variants},
            }
            if thought
            else {"action": {"anyOf": variants}}
        ),
    }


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
# one of its natural follow-ups, or answer. This narrows the grammar for a small model that
# otherwise explores unrelated tools; it never adds a tool the catalog did not offer.
# Tools without an entry (MCP, skills) keep the whole remaining catalog.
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


def last_executed(action_history):
    """Return the latest step that ran (completed or failed), past any rejected steps."""
    for item in reversed(list(action_history)):
        if isinstance(item, Mapping) and item.get("state") in EXECUTED:
            return item
    return None


def source_step(action_history):
    """Return the latest step that ran and is not a creation step: the data a file is made from."""
    for item in reversed(list(action_history)):
        if (
            isinstance(item, Mapping)
            and item.get("state") in EXECUTED
            and item.get("tool") not in CREATION_KINDS
        ):
            return item
    return None


# Read steps whose completed result holds source data a file can be made from. calc and
# time.now bring none: after them a failed search still leaves the figures unknown.
DATA_READS: frozenset[str] = CREATE_AFTER - {"calc", "time.now"}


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


def no_source_data(item):
    """True for a read step that brought no source data: it failed, or found nothing."""
    return isinstance(item, Mapping) and (
        (item.get("state") == "failed" and item.get("tool") in CREATE_AFTER)
        or empty_search(item)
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
    and file reads, and MCP or skill tools (review 2026-12-05). The text is each completed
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


def data_read(action_history):
    """True when a read step of this turn completed with source data (DATA_READS)."""
    return any(
        isinstance(item, Mapping)
        and item.get("state") == "completed"
        and item.get("tool") in DATA_READS
        and not empty_search(item)
        for item in action_history
    )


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


# The grammar fixes the envelope prefix, so an unfinished decision that already wrote the
# "answer" key had chosen "no tool" (with or without the leading thought).
ANSWER_PREFIX = re.compile(
    r'\s*\{\s*(?:"thought"\s*:\s*"(?:[^"\\]|\\.)*"\s*,\s*)?"action"\s*:\s*\{\s*"answer"'
)


def is_answer_prefix(partial: Any) -> bool:
    """True when the text of an unfinished decision is already the answer variant."""
    return isinstance(partial, str) and ANSWER_PREFIX.match(partial) is not None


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


def failed_text(spec, code=None) -> str:
    """The observation of a failed step: the measured texts, FAILED_ACTION for connector A.

    A connector read that failed with ``google_not_found`` says why (FAILED_NOT_FOUND);
    every other failure keeps its measured text.
    """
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
    tools it spent. Tools without a graph entry (MCP, skills) keep the whole remaining
    catalog whether they completed or failed.
    """
    effects = {item["name"]: item.get("effect") for item in catalog}
    # A search that found nothing brought no data either, so like a failed read it keeps
    # one retry with a different query (review 2026-12-05).
    completed = {
        item["tool"]
        for item in action_history
        if item.get("state") == "completed"
        and not empty_search(item)
        and not code_failed(item)
    }
    failures: dict[str, int] = {}
    for item in action_history:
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
    if last.get("state") != "completed" or empty_search(last) or code_failed(last):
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
        # Built-in creation tools only: an MCP or skill entry never gains a place here. A
        # failed read keeps them too (ADR-203 §19 item 8): they are in the catalog only when
        # the user's own message asks for that file, so a provider outage must not take the
        # requested file away. The decision then gets inference.CREATE_AFTER_FAILURE_RULE and
        # the planner a host note (after_failed_read) to leave the missing data empty.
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
    Without repeatable tools (the flag off) this is never True.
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
CHART_RETRY = (
    "[Host] Chưa có biểu đồ nào: chương trình vừa chạy bị lỗi nên không có ảnh. Hãy sửa đúng "
    "lỗi đó và gọi code.run thêm một lần; chỉ dùng numpy, pandas và matplotlib. Không nói là "
    "đã có biểu đồ khi chưa có ảnh."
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
REPEAT_STATUS_CHARS = 120
REPEAT_ERROR_CHARS = 200


SONG_PROMPT_UNITS = 1000


def song_prompt(asked):
    """The user's message, cut to the tool's limit, which counts UTF-16 units."""
    units = asked.encode("utf-16-le", "surrogatepass")[: SONG_PROMPT_UNITS * 2]
    return units.decode("utf-16-le", "ignore")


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
    """The host observation of a rejected identical repeat of a repeatable tool."""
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
        if tail:
            error = "; last error line: " + json.dumps(
                tail[-1].strip()[:REPEAT_ERROR_CHARS], ensure_ascii=False
            )
    return REPEAT_NOTE.format(status=status, error=error)


def repeat_exit(action_history, repeatable):
    """True when the trailing rejections are repeats of repeatable tools after a result.

    The loop then answers from the results it has (the budget exit) instead of raising
    agent_repeat. Without repeatable tools this is always False, so nothing changes.
    """
    if not repeatable:
        return False
    trailing = []
    for item in reversed(action_history):
        if item.get("state") != "rejected":
            break
        trailing.append(item)
    return (
        bool(trailing)
        and all(
            item.get("code") == "repeated_action" and item.get("tool") in repeatable
            for item in trailing
        )
        and any(item.get("state") == "completed" for item in action_history)
    )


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
    measured O2 graph (``next_catalog``) decides, so a completed ``web.search`` no longer
    comes back for a second query and a completed ``file.read_range`` no longer comes back
    at all (the second live run failed 87 cases by repeating a finished read). Within one
    turn the pair guard still admits several calls of one tool, each with its own args.
    A failed read keeps one retry like O2; a failed effect-A call is never offered again,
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
    # The O2 graph after this step, over the same history: a completed read narrows to its
    # follow-ups (or leaves), a failed one keeps its single retry, creation keeps its rule.
    allowed = {
        item["name"]
        for item in next_catalog(
            catalog, action_history, calc_after_reads, owner_urls, more_files
        )
    }
    allowed |= together(action_history, private)
    return tuple(item for item in remaining if item["name"] in allowed)


# Tools that combine freely in one O3 turn, and how often each may run (ADR-233). After a search
# the graph above offered only web.fetch, so a price was multiplied in the model's head and a
# poor query was never tried again.
TOGETHER = {"web.search": 3, "web.fetch": 3, "calc": 3, "time.now": 1}
# A step that read the owner's own data: after it the web gets no new query, so that text on a
# web page cannot make the model send that data out.
PRIVATE_READS = ("file.", "knowledge.", "memory.", "google.", "workspace.", "mcp")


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
    private = private or any(
        str(item.get("tool")).startswith(PRIVATE_READS)
        for item in action_history
        if item.get("state") in EXECUTED
    )
    return {
        tool
        for tool, most in TOGETHER.items()
        if counts[tool] < most and not (private and tool in ("web.search", "web.fetch"))
    }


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


# Closes an answer after a turn whose every web search failed: such an answer called what the
# model remembered "current public information" (ADR-233).
UNSEARCHED_ANSWER = (
    "\n\n**Lưu ý:** lượt này tìm trên web không thành công, nên nội dung trên không dựa trên "
    "nguồn mới và có thể đã cũ."
)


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


class AgentLoop:
    """Execute at most one validated host action per step."""

    def __init__(
        self,
        inference,
        registry,
        *,
        mode="auto",
        max_steps=None,
        timeout=300,
        decision_only=False,
        incomplete=(),
        approval=None,
        engine="o2",
        text_with_calls="answer",
        song_check=None,
    ):
        """``decision_only`` marks a caller that writes the reply itself afterwards.

        Such a loop accepts any answer variant as "no tool" (see ``parse_action``), and an
        exception listed in ``incomplete`` (the decision call did not finish) ends it as a
        "no tool" decision with ``AgentResult.decision == "incomplete"``, keeping the steps
        already executed. Without ``decision_only`` both stay finite failures, as TPE-2
        measures them.

        ``approval`` is an optional host callback ``approval(tool, args)`` awaited exactly once
        when a step stops for approval. It returns host-owned fields for that step's result
        (for example the pending request it created) or None; an ``AgentError`` it raises
        ends the step and the run with that finite code instead of ``approval_required``,
        and any other failure ends them with ``approval_unavailable``.

        ``engine="o3"`` runs the native tool-calling loop of ADR-212 §5; ``"o2"`` (the
        default) is the measured ADR-203 loop, byte-identical.

        ``text_with_calls`` decides an O3 reply that carries both text and calls
        (ADR-212 Amendment 1): ``"answer"`` (default, the measured §5.1 step 6) runs the
        calls and returns the text as the answer; ``"continue"`` runs the calls, drops the
        text (written before any result, so it is a preamble) and goes on to the next step.

        ``song_check`` is an optional host callback ``song_check(text)`` awaited at most once a
        run, when the model answers a message after a song in words only (ADR-234 §4).
        """
        if approval is not None and not callable(approval):
            raise ValueError("invalid_approval_callback")
        if engine not in {"o2", "o3"}:
            raise ValueError("invalid_engine")
        if text_with_calls not in {"answer", "continue"}:
            raise ValueError("invalid_text_with_calls")
        ceiling = MAX_STEPS_O3 if engine == "o3" else MAX_STEPS
        default_steps = DEFAULT_STEPS_O3 if engine == "o3" else DEFAULT_STEPS
        if max_steps is None:
            max_steps = default_steps
        if max_steps < 1 or max_steps > ceiling:
            raise ValueError("invalid_step_limit")
        if mode not in {"propose", "auto"}:
            raise ValueError("invalid_agent_mode")
        incomplete = tuple(incomplete)
        if incomplete and not decision_only:
            raise ValueError("incomplete_requires_decision_only")
        if not all(
            isinstance(item, type) and issubclass(item, Exception)
            for item in incomplete
        ):
            raise ValueError("invalid_incomplete_errors")
        self.inference, self.registry, self.mode = inference, registry, mode
        self.max_steps, self.timeout = max_steps, timeout
        self.decision_only, self.incomplete = decision_only is True, incomplete
        self.approval = approval
        self.engine = engine
        self.text_with_calls = text_with_calls
        self.song_check = song_check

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
        instead. It runs like the model's own call: saved at once with Undo, a proposal in a
        tainted turn, and a stop for approval only in propose mode (ADR-207 §7.3).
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

    def note_read(self, tool, state):
        """Tell the registry a completed step read outside content (taint gate, ADR-207 §3.3)."""
        if state != "completed" or tool in UNTAINTED_AGENT_TOOLS:
            return
        note = getattr(self.registry, "note_external_read", None)
        if callable(note):
            note(tool)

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
        answer matches the memory card. The step runs like the model's own call and like
        the O2 memory_fallback: saved at once with Undo, a proposal in a tainted turn, and a
        stop for approval in propose mode. The model then reads it as a completed call of
        its own turn (an assistant call row and a role `tool` result with HOST_CALL_ID).
        A turn whose first step is forced keeps its forced step; the answer exits then run
        the O2 fallback instead (_o3_memory_exit).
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
        if self.mode == "propose" or effective_effect(spec) in {"W", "X"}:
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
        """The O2 memory_fallback on an O3 answer exit, when no save was tried this turn.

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
        if self.mode == "propose" or effective_effect(spec) in {"W", "X"}:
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

    async def run_o3(
        self, messages, *, forced=None, on_event=None, cancel=None, **options
    ):
        """The ADR-212 §5 loop: native tool calls, parallel read execution, a written answer.

        Each step is one `agent_call` at the harness_agent site: the model returns native
        tool calls, plain text (the final answer) or both. The host validates each call in
        the order the model named them, runs the reads in parallel and every A/W/X call
        alone, and feeds each result back as a role `tool` message. A step whose reply
        carries text ends the run with that text — no second completion call.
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
        nudged = False
        refused_steps = 0
        asked = latest_user_text(conversation)
        # The draft a create or link reminder answered, and that reminder: the user never saw
        # them. They leave once one of ``served`` has run after it.
        unseen, unseen_from, served = [], 0, frozenset()
        chart_due = bool(getattr(self.registry, "code_inputs", ())) and chart_request(
            latest_user_text(conversation)
        )
        for index in range(self.max_steps):
            if cancel is not None and cancel.is_set():
                raise AgentError("agent_cancelled", 499)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AgentError("agent_timeout", 504)
            catalog = self.registry.catalog()
            previous = {item["tool"] for item in action_history}
            if index == 0:
                requested = [
                    item["name"]
                    for item in catalog
                    if item.get("effect") == "A"
                    and item["name"] in CREATION_KINDS
                    and not item.get("optional")
                ]
            else:
                catalog = keep_repeatable(
                    catalog,
                    next_catalog_o3(
                        catalog,
                        action_history,
                        calc_after_reads=getattr(self.registry, "calc_requested", False)
                        is True,
                        owner_urls=owner_urls,
                        more_files=len(requested) > 1 and not alternatives,
                        private=bool(getattr(self.registry, "evidence", None)),
                    ),
                    action_history,
                    getattr(self.registry, "repeatable_tools", frozenset()),
                )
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
                return AgentResult("", steps, observations, artifacts, exit="run_cap")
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
            try:
                raw = await asyncio.wait_for(
                    self.inference.agent_call(
                        conversation,
                        tools=[_tool_spec(item) for item in catalog] or _NO_TOOLS,
                        thinking=False,
                        observations=observations,
                        action_history=action_history,
                        **options,
                    ),
                    remaining,
                )
            except TimeoutError:
                raise AgentError("agent_timeout", 504) from None
            except self.incomplete as error:
                # The stop step's thinking ran out or the call did not finish: the loop
                # ends and the caller answers on the normal O2 path with the results
                # gathered so far (ADR-212 §5.5).
                status = getattr(error, "status", None)
                logger.warning(
                    "agent_call_incomplete engine=o3 step=%d status=%s",
                    index,
                    status if isinstance(status, str) and len(status) <= 32 else "-",
                )
                answered = is_answer_prefix(getattr(error, "partial", None))
                if answered:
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
                    getattr(error, "partial", None) or "",
                    steps,
                    observations,
                    artifacts,
                    "answer" if answered else "incomplete",
                    exit="incomplete",
                )
            text, calls, _report = raw
            had_calls = bool(calls)
            if (
                not calls
                and song_offered(catalog)
                and not action_history
                and not nudged
                and index < self.max_steps - 1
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
            if not calls and not nudged and index < self.max_steps - 1:
                reminder = None
                if (
                    EDIT_TOOL in offered
                    and EDIT_TOOL not in previous
                    and getattr(self.registry, "edit_expected", False) is True
                ):
                    reminder = ("edit", EDIT_NUDGE)
                elif chart_due and CHART_TOOL in offered and CHART_TOOL not in previous:
                    reminder = ("chart", CHART_NUDGE)
                elif (
                    chart_due
                    and CHART_TOOL in offered
                    and action_history
                    and code_failed(action_history[-1])
                ):
                    reminder = ("chart_retry", CHART_RETRY)
                elif not has_call_markup(text) and (
                    due := documents_due(
                        requested,
                        offered,
                        previous,
                        several=len(requested) > 1 and not alternatives,
                    )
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
                    nudged = True
                    logger.info(
                        "agent_%s_nudge engine=o3 step=%d chars=%d",
                        reminder[0],
                        index,
                        len(text),
                    )
                    said = [{"role": "user", "content": reminder[1]}]
                    if text.strip():
                        said.insert(0, {"role": "assistant", "content": text})
                    conversation.extend(said)
                    if reminder[0] in ("create", "link", "song"):
                        unseen, unseen_from = said, len(action_history)
                        served = (
                            frozenset(CREATION_KINDS)
                            if reminder[0] != "link"
                            else frozenset({"web.fetch"})
                        )
                    continue
            elif not calls and nudged and index < self.max_steps - 1:
                source = self.skipped_edit(text, offered, previous)
                if source is not None:
                    # Reminded once, the model still did not call the tool. The tool plans
                    # from the user's own message and asks back itself when that is unclear,
                    # so the host runs it and drops the model's text (ADR-230 §25).
                    logger.info("agent_edit_host_call engine=o3 step=%d", index)
                    text, calls = (
                        "",
                        [{"name": EDIT_TOOL, "arguments": {"source": source}}],
                    )
                    had_calls = True
            if text.strip() and calls and self.text_with_calls == "continue":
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
                )
                last = index == self.max_steps - 1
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
                # The calls ran once above; the stop below must not run them again.
                calls = []
            if text.strip():
                # A stop step: the answer is written; pending calls still run first.
                if calls:
                    await self._run_o3_calls(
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
                    )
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
                        "", steps, observations, artifacts, exit="markup"
                    )
                return AgentResult(
                    with_unsearched(
                        with_unmade(text, action_history, requested, alternatives),
                        action_history,
                    ),
                    steps,
                    observations,
                    artifacts,
                    final_text=True,
                    exit="final_text",
                )
            if not calls:
                # Neither a call nor an answer: one invalid step ends the run finite, as
                # an unparseable decision does in O2.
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
                    nudged, refused_steps = True, 0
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
                        "", steps, observations, artifacts, exit="repeat"
                    )
        if cancel is not None and cancel.is_set():
            raise AgentError("agent_cancelled", 499)
        # Budget exhausted: like the O2 decision_only exit, the caller answers from the
        # results gathered so far when at least one step completed.
        if action_history and any(
            item.get("state") == "completed" for item in action_history
        ):
            await self._o3_memory_exit(
                self.max_steps,
                deadline,
                observations,
                steps,
                action_history,
                on_event,
                host_history,
            )
            logger.info("agent_budget_answer engine=o3 steps=%d", len(action_history))
            note_unmade(observations, action_history, requested, alternatives)
            note_unread(observations, action_history, owner_urls)
            return AgentResult("", steps, observations, artifacts, exit="budget")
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
    ):
        """Validate and run one step's calls; return True when at least one executed.

        Calls run in the order the model named them. Reads run concurrently; a step with
        an A/W/X call runs ``split_calls`` of it, one after another. Rejections append their
        observation and continue with the next call, like an O2 rejected repeat.
        """
        if len(calls) > MAX_CALLS_PER_STEP:
            calls = calls[:MAX_CALLS_PER_STEP]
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
                )
                rejected.append(observation)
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
                if spec.name in self.repeatable():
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
                                    self.heard(name, args), ensure_ascii=False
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
                        "content": f"<tool_result>\n{observation.text}\n</tool_result>",
                        "tool_call_id": f"{index}.{position}",
                    }
                )
        if not specs:
            return False
        # Approvals and the A/W/X isolation run before anything executes: a step with a
        # non-read call runs that call alone, and an unapproved W stops the run.
        for _position, spec, args in specs:
            if self.mode == "propose" or effective_effect(spec) in {"W", "X"}:
                await self.stop_for_approval(
                    index, spec, args, observations, steps, on_event
                )
        non_read = any(
            effective_effect(spec) in {"A", "W", "X"} for _p, spec, _a in specs
        )
        if non_read:
            if hasattr(self.registry, "given"):
                # What a new file may name: the turn's read results and the owner's words.
                owner = owner_given(conversation or (), options)
                read = turn_sources(action_history, owner)
                self.registry.given, self.registry.read = read or (owner,), bool(read)
            now, later = split_calls(specs)
            for position, spec, args in later:
                # Told, or the model takes a call it made for a finished one: asked for a Word
                # file and slides, it got the Word file and reported both (ADR-233).
                key = json.dumps(
                    args, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
                seen[(spec.name, key)] -= 1
                if conversation is not None:
                    conversation.append(
                        {
                            "role": "tool",
                            "content": f"<tool_result>\n{NOT_RUN_NOTE}\n</tool_result>",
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
            return True
        # Parallel reads (ADR-212 §5.1): independent I/O calls run concurrently.
        await asyncio.gather(
            *(
                self._run_o3_one(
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
                for position, spec, args in specs
            )
        )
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
    ):
        """Execute one validated call and append its observation; never raises for tool failure.

        ``conversation`` is the run's growing message list: this call's role `tool`
        result (framed, with the host-issued id) is appended after execution
        (ADR-212 §3.2, §5.1). The assistant call turn was already appended by
        ``_run_o3_calls`` before the first call ran. ``trusted_urls`` is the run's
        shared set: a completed web.search adds its validated hit URLs in place,
        like the O2 loop does (fetch_provenance).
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
        # The part of a page the request is about, as in the O2 loop (ADR-233): the native loop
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
        if (
            spec.name == "code.run"
            and state == "completed"
            and isinstance(display, dict)
            and display.get("status") != "completed"
        ):
            # The program ran but failed; the model may retry once (code_failed), as in O2.
            step["code_failed"] = True
        action_history.append(step)
        steps.append({"index": call_id, "tool": spec.name, "state": state})
        artifacts.extend(stored)
        if conversation is not None:
            conversation.append(
                {
                    "role": "tool",
                    "content": f"<tool_result>\n{text}\n</tool_result>",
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

        No decision call is left there, so the step runs here with the same result record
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

    def calc_fallback(self, offered, previous, index):
        """The host's calc proposal when the model answered a message that is only arithmetic.

        Live 2026-12-08: CORE answered "2349242235654 + 6243523642345" by adding the digits
        in its reasoning instead of calling calc. When the user's own message is only an
        expression (ToolRegistry.calc_expression) and this step offers calc not yet tried,
        the loop runs calc with that expression; the reply is then written from its result.
        """
        expression = getattr(self.registry, "calc_expression", None)
        if not isinstance(expression, str) or not expression:
            return None
        if "calc" in previous or "calc" not in offered:
            return None
        logger.info("agent_calc_host_proposal step=%d", index)
        return ActionCall("calc", {"expression": expression})

    def host_fallback(self, offered, previous, index):
        """The host's own proposal for an answer decision, or None to let the answer stand."""
        return self.memory_fallback(offered, previous, index) or self.calc_fallback(
            offered, previous, index
        )

    async def run(
        self, messages, *, forced=None, on_event=None, cancel=None, **options
    ):
        """Run until a verified answer, finite failure, cancellation or budget exhaustion."""
        if self.engine == "o3":
            return await self.run_o3(
                messages, forced=forced, on_event=on_event, cancel=cancel, **options
            )
        observations: list[ToolObservation] = []
        steps: list[dict[str, Any]] = []
        artifacts: list[dict[str, Any]] = []
        action_history: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        repeats = 0
        # Exact fetch addresses the owner typed; web.search hits are added as they arrive.
        trusted_urls = owner_targets(owner_text(messages))
        # Pages the latest request names; a completed fetch may be followed by the next one.
        owner_urls = latest_owner_urls(messages)
        # Built-in creation tools in the turn's catalog: the kinds the user's message asks for.
        requested: list[str] = []
        # The kinds are alternatives or a fallback ("Excel hoặc CSV"): one file is wanted.
        alternatives = alternative_files(messages)
        deadline = asyncio.get_running_loop().time() + self.timeout
        for index in range(self.max_steps):
            # True when this step is the host's memory.remember in place of an answer.
            host_answer = False
            if cancel is not None and cancel.is_set():
                raise AgentError("agent_cancelled", 499)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AgentError("agent_timeout", 504)
            catalog = self.registry.catalog()
            previous = {item["tool"] for item in action_history}
            if index == 0:
                requested = [
                    item["name"]
                    for item in catalog
                    if item.get("effect") == "A"
                    and item["name"] in CREATION_KINDS
                    and not item.get("optional")
                ]
            else:
                # calc follows a read only when the user's message asks to compute.
                catalog = keep_repeatable(
                    catalog,
                    next_catalog(
                        catalog,
                        action_history,
                        calc_after_reads=getattr(self.registry, "calc_requested", False)
                        is True,
                        owner_urls=owner_urls,
                        more_files=len(requested) > 1 and not alternatives,
                    ),
                    action_history,
                    getattr(self.registry, "repeatable_tools", frozenset()),
                )
            offered = {item["name"] for item in catalog}
            # Audit: which host tools this step offered (names only, never arguments).
            logger.info(
                "agent_action_catalog step=%d tools=%s",
                index,
                ",".join(item["name"] for item in catalog) or "-",
            )
            try:
                raw = await asyncio.wait_for(
                    self.inference.action(
                        messages,
                        catalog=catalog,
                        observations=observations,
                        action_history=action_history,
                        **options,
                    ),
                    remaining,
                )
            except TimeoutError:
                # The loop deadline ended this model step: report a finite timeout code.
                raise AgentError("agent_timeout", 504) from None
            except self.incomplete as error:
                # The decision call did not finish (e.g. it hit the fast plan's output cap).
                # No tool runs for this step; the caller answers on its normal path with the
                # results gathered so far. A cut inside the answer variant had already
                # decided "no tool", so it ends as a normal answer decision; a cut call or
                # an unknown prefix is reported as "incomplete". Audit: the finite status
                # and a yes/no flag only, never the text.
                status = getattr(error, "status", None)
                answered = is_answer_prefix(getattr(error, "partial", None))
                logger.warning(
                    "agent_action_incomplete step=%d status=%s answer_prefix=%s",
                    index,
                    status if isinstance(status, str) and len(status) <= 32 else "-",
                    "yes" if answered else "no",
                )
                fallback = (
                    self.host_fallback(offered, previous, index) if answered else None
                )
                host_answer = (
                    fallback is not None and fallback.tool == "memory.remember"
                )
                if fallback is None:
                    note_unmade(observations, action_history, requested, alternatives)
                    note_unread(observations, action_history, owner_urls)
                    return AgentResult(
                        "",
                        steps,
                        observations,
                        artifacts,
                        "answer" if answered else "incomplete",
                    )
                action = fallback
            else:
                action = parse_action(raw, decision_only=self.decision_only)
            if isinstance(action, ActionAnswer):
                fallback = self.host_fallback(offered, previous, index)
                host_answer = (
                    fallback is not None and fallback.tool == "memory.remember"
                )
                if fallback is None:
                    logger.info("agent_action_answer step=%d", index)
                    note_unmade(observations, action_history, requested, alternatives)
                    note_unread(observations, action_history, owner_urls)
                    return AgentResult(action.text, steps, observations, artifacts)
                action = fallback
            logger.info("agent_action_call step=%d tool=%s", index, action.tool)
            spec = self.registry.get(action.tool)
            if spec is None:
                raise AgentError("agent_unknown_tool")
            canonical = (
                spec.name,
                json.dumps(
                    action.args,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ),
            )
            if canonical in seen or (
                spec.name not in offered and spec.name in previous
            ):
                # ADR-203 §6: a repeat never executes; it is reported and the model may
                # answer or choose a different action. A second repeat ends the run.
                repeatable = spec.name in self.repeatable()
                observation = ToolObservation(
                    str(index),
                    spec.name,
                    "rejected",
                    "repeated_action",
                    repeat_note(action_history, spec.name, action.args)
                    if repeatable
                    else "Repeated action rejected; it was not executed. Answer with the "
                    "evidence you already have or choose a different listed action.",
                )
                observations.append(observation)
                if on_event:
                    await on_event("tool_result", observation)
                repeats += 1
                if repeats > 1:
                    if repeatable and any(
                        item.get("state") == "completed" for item in action_history
                    ):
                        # ADR-222 §10: answer from the results instead of agent_repeat.
                        logger.info(
                            "agent_repeat_answer step=%d steps=%d",
                            index,
                            len(action_history),
                        )
                        note_unmade(
                            observations, action_history, requested, alternatives
                        )
                        note_unread(observations, action_history, owner_urls)
                        return AgentResult(
                            "", steps, observations, artifacts, exit="repeat"
                        )
                    raise AgentError("agent_repeat", 422)
                action_history.append(
                    {
                        "tool": spec.name,
                        "args": action.args,
                        "state": "rejected",
                        "code": "repeated_action",
                        "observation": observation.text,
                    }
                )
                continue
            if spec.name not in offered:
                # The step grammar listed only the offered tools; anything else is refused.
                raise AgentError("agent_unknown_tool")
            seen.add(canonical)
            effect = effective_effect(spec)
            if self.mode == "propose" or effect in {"W", "X"}:
                await self.stop_for_approval(
                    index, spec, action.args, observations, steps, on_event
                )
            if forced is not None and index == 0 and action.tool != forced:
                raise AgentError("agent_policy_denied")
            if spec.name == "web.fetch" and not fetch_url_trusted(
                action.args.get("url") if isinstance(action.args, Mapping) else None,
                trusted_urls,
            ):
                # Never executed: refused like a repeat, and the model may answer instead.
                logger.warning("agent_fetch_url_untrusted step=%d", index)
                observation = ToolObservation(
                    str(index),
                    spec.name,
                    "rejected",
                    "fetch_url_untrusted",
                    FETCH_URL_UNTRUSTED,
                )
                observations.append(observation)
                action_history.append(
                    {
                        "tool": spec.name,
                        "args": action.args,
                        "state": "rejected",
                        "code": "fetch_url_untrusted",
                        "observation": observation.text,
                    }
                )
                steps.append(
                    {
                        "index": index,
                        "tool": spec.name,
                        "state": "rejected",
                        "code": "fetch_url_untrusted",
                    }
                )
                if on_event:
                    await on_event(
                        "tool_call",
                        {
                            "index": index,
                            "tool": spec.name,
                            "effect": effect,
                            "approval": "denied",
                        },
                    )
                    await on_event("tool_result", observation)
                continue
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
            if (
                spec.effect == "A"
                # A transform (ADR-210 §9.4) converts or edits the user's own file; it has no
                # planner request to mark, so no UNSOURCED_NOTE.
                and getattr(spec, "slot", None) != "transform"
                and hasattr(self.registry, "after_failed_read")
            ):
                # Tell a creation tool when the read it follows failed (ADR-203 §19 item 8),
                # past a rejected retry and past an earlier creation step of the same turn,
                # unless an earlier read of the turn completed: a failed fetch after a
                # completed web.search still leaves the search figures as source data.
                source = source_step(action_history)
                self.registry.after_failed_read = bool(
                    source is not None
                    and no_source_data(source)
                    and not data_read(action_history)
                )
                if hasattr(self.registry, "sources"):
                    self.registry.sources = turn_sources(
                        action_history, owner_given(messages, options)
                    )
            focus = (
                page_focus(
                    action.args.get("url")
                    if isinstance(action.args, Mapping)
                    else None,
                    messages,
                )
                if spec.name == "web.fetch"
                else None
            )
            # tool_fetch keeps the same part of a page longer than its slot, so the cut below
            # still has the requested section to keep (audit round 13, finding 9).
            focus_token = FETCH_FOCUS.set(focus)
            try:
                result = await asyncio.wait_for(
                    self.registry.execute(spec.name, action.args),
                    max(0.001, deadline - asyncio.get_running_loop().time()),
                )
                text = result.text if hasattr(result, "text") else str(result)
                state, code = "completed", None
                found = None
                memory = getattr(result, "memory_change", None)
                # code.run and (ADR-230 §10) file.edit_plan publish the bounded host
                # display record; the answer policy reads it from the observation.
                display = (
                    getattr(result, "display", None)
                    if spec.name in ("code.run", "file.edit_plan")
                    else None
                )
                # A tool that cut its own result (file.read_range, file.outline) says so.
                truncated = getattr(result, "truncated", False) is True
                stored = created_artifacts(result)
                # The validated hit URLs of a search, never URLs parsed back out of its text.
                # A result without the attribute reports no count, so it is never "empty".
                hits = getattr(result, "urls", None)
                opened = getattr(result, "pages", 0)
                if spec.name == "web.search" and isinstance(hits, (list, tuple)):
                    trusted_urls |= search_targets(hits)
                    found = len(hits)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                found = None
                opened = 0
                memory = None
                display = None
                # The observation text is the measured one (TPE-2 2026-12-03), except a
                # google.* read that failed google_not_found (ADR-213 §24). Identical
                # failure blocks are left out by the composer as duplicates; the decision
                # call accepts that while the first copy is in the context (prepare()).
                text, state, code, truncated = (
                    failed_text(spec, failure_code(error)),
                    "failed",
                    failure_code(error),
                    False,
                )
                # A failed step never reports an artifact.
                stored = []
            finally:
                FETCH_FOCUS.reset(focus_token)
            if spec.name == "web.fetch" and state == "completed":
                # A page cannot be read again more narrowly, and the final answer reads
                # only this text, so it gets the observation cap with the requested part
                # kept (audit round 13, finding 9).
                text, compacted = compact_tool_result(
                    text, OBSERVATION_BYTES, page=focus
                )
            else:
                text, cut = bound_observation(text)
                truncated = truncated or cut
                # A search that opened pages holds more than its snippets (ADR-233).
                text, compacted = compact_tool_result(
                    text,
                    SEARCH_BYTES
                    if spec.name == "web.search" and opened
                    else COMPACT_EVIDENCE_BYTES,
                )
            observation = ToolObservation(
                str(index),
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
                "args": action.args,
                "state": state,
                "code": code,
                "observation": text,
            }
            if spec.name == "web.search" and state == "completed" and found == 0:
                # A search with no relevant hit brought no source data (empty_search).
                step["empty"] = True
            if (
                spec.name == "code.run"
                and state == "completed"
                and isinstance(display, dict)
                and display.get("status") != "completed"
            ):
                # The program ran but failed; the model may retry once (code_failed).
                step["code_failed"] = True
            action_history.append(step)
            steps.append({"index": index, "tool": spec.name, "state": state})
            artifacts.extend(stored)
            if on_event:
                await on_event("tool_result", observation)
                for row in stored:
                    await on_event("artifact", {"call_id": str(index), "row": row})
            if host_answer and self.decision_only:
                # The model had already chosen to answer; the host's save needs no second
                # decision call, so the reply is written next (one CORE call fewer).
                logger.info("agent_memory_host_answer step=%d", index)
                note_unmade(observations, action_history, requested, alternatives)
                note_unread(observations, action_history, owner_urls)
                return AgentResult("", steps, observations, artifacts)
        if cancel is not None and cancel.is_set():
            raise AgentError("agent_cancelled", 499)
        if (
            self.decision_only
            and action_history
            and action_history[-1].get("state") in EXECUTED
            and any(item.get("state") == "completed" for item in action_history)
        ):
            # The last allowed step ran and the turn holds a completed result (three typed
            # pages and three requested files fill six steps): no decision call is left, so
            # the loop ends as "answer" and the caller writes the reply from these results.
            # A loop that ends on a rejection or never completed a step stays exhausted.
            # A request to remember still gets the host's memory.remember call, as on every
            # answer exit.
            fallback = self.memory_fallback(
                set(), {item["tool"] for item in action_history}, self.max_steps
            )
            if fallback is not None:
                spec = self.registry.get(fallback.tool)
                if spec is None:
                    raise AgentError("agent_unknown_tool")
                if self.mode == "propose" or effective_effect(spec) in {"W", "X"}:
                    await self.stop_for_approval(
                        self.max_steps,
                        spec,
                        fallback.args,
                        observations,
                        steps,
                        on_event,
                    )
                await self.run_host_step(
                    self.max_steps,
                    spec,
                    fallback.args,
                    deadline,
                    observations,
                    steps,
                    action_history,
                    on_event,
                )
            logger.info("agent_budget_answer steps=%d", len(action_history))
            note_unmade(observations, action_history, requested, alternatives)
            note_unread(observations, action_history, owner_urls)
            return AgentResult("", steps, observations, artifacts, exit="budget")
        raise AgentError("agent_budget_exhausted", 422)
