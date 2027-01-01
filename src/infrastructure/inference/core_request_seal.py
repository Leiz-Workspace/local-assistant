"""Seal every outbound CORE request body so no content string carries a pinned special-token literal (ADR-195 Layer 2).

seal_payload(payload, site) returns (payload, counts):
- payload is the same object when nothing needs a substitution; otherwise a shallow
  copy in the same key order whose changed messages and parts are new objects. The
  input is never mutated.
- counts is a SealCounts with the neutralized content literals and the literals left
  under the exempt fields, each split by kind (control, user_defined).

It raises SpecialLiteralsStale first when this process recorded a stale model binding,
and CoreRequestRejected (closed reason codes) for any message key other than role and
content, any role outside ROLES, any part type other than text and image_url, any
top-level key outside ALLOWED_TOP_LEVEL, or chat_template_kwargs other than exactly
{"enable_thinking": bool}. Roles are closed because a non-Jinja chat format would
insert the role text verbatim; every builder sends only these three.

The template joins adjacent text parts without a separator, so a literal can be split
across parts. Each run of consecutive text parts (empty parts included; an image part
ends a run) is neutralized as one joined string with the shared neutralizer, and every
substitution is written back into the part that holds the literal's leading "<". The
re-split parts therefore concatenate to exactly neutralize(joined), which is checked.

The exempt fields become a grammar under the pinned template handler and are never
rendered into the prompt; re-check that when the template or the llama.cpp pin changes.
"""

import json
import logging
import re
from dataclasses import dataclass

from src.application.services.special_literals import (
    CORE_SPECIAL_TOKENS,
    ESCAPED_LT,
    SpecialLiteralsStale,
    neutralize,
    require_current_binding,
)

logger = logging.getLogger(__name__)

# The outbound bodies: every function that posts one names its site here.
SITES = frozenset(
    {
        "gateway_apply_template",
        "gateway_classifier",
        "gateway_complete",
        "harness_structured",
        "harness_stream",
        "harness_agent",
        "summarizer",
        "structured_profile",
        "structured_excerpt",
        "core_vision_chat",
        "vision_ocr",
    }
)
# Never rendered into the prompt by the pinned template handler; literals stay and are counted.
# The O3 agent site carries its tool specs as an exempt grammar field, exactly like
# response_format (ADR-212 §3.1); re-check that rule when the template or the pin changes.
EXEMPT_FIELDS = frozenset({"response_format", "json_schema", "grammar", "tools"})
# Known risky keys; the allowlist below already rejects them, they are named for the tests.
REJECTED_TOP_LEVEL = (
    "tools",
    "reasoning_budget_message",
    "reasoning_effort",
    "continue_final_message",
    "add_generation_prompt",
)


def _number(value):
    """Accept a finite JSON number that is not a boolean."""
    return type(value) in (int, float) and value == value and abs(value) != float("inf")


def _integer(value):
    """Accept a JSON integer that is not a boolean."""
    return type(value) is int


def _boolean(value):
    """Accept a JSON boolean."""
    return type(value) is bool


def _string(value):
    """Accept a string that carries no pinned literal."""
    return type(value) is str and not _find(value)


def _stream_options(value):
    """Accept only the usage switch that the structured profile stream sends."""
    return (
        type(value) is dict
        and set(value) == {"include_usage"}
        and type(value["include_usage"]) is bool
    )


# Every top-level key today's builders send, with the value shape each may carry.
SCALAR_FIELDS = {
    "model": _string,
    "temperature": _number,
    "top_p": _number,
    "top_k": _integer,
    "max_tokens": _integer,
    "stream": _boolean,
    "stream_options": _stream_options,
    "cache_prompt": _boolean,
    "seed": _integer,
    # Numbers of the DRY sampler, for a page whose first reading got stuck (ADR-260).
    "dry_multiplier": _number,
    "dry_base": _number,
    "dry_allowed_length": _integer,
    "dry_penalty_last_n": _integer,
    # What comes back with the answer; neither reaches the prompt.
    "logprobs": _boolean,
    "top_logprobs": _integer,
    "thinking_budget_tokens": _integer,
    "reasoning_format": _string,
    "reasoning_budget_tokens": _integer,
}
ALLOWED_TOP_LEVEL = frozenset(
    {
        "messages",
        "chat_template_kwargs",
        *SCALAR_FIELDS,
        *EXEMPT_FIELDS,
        # Agent-site only: the seal branch checks both against the site before accepting.
        "tool_choice",
    }
)
ROLES = frozenset({"system", "user", "assistant"})
# The O3 agent loop reports a tool result the model itself produced: the host frames it as
# untrusted data before the seal ever sees it, so only the shape is checked here (ADR-212 §3.2).
AGENT_ROLES = frozenset({*ROLES, "tool"})
PART_KEYS = {
    "text": frozenset({"type", "text"}),
    "image_url": frozenset({"type", "image_url"}),
}
# A tool call id the host issued: a short bounded string with a safe charset, never model
# text. The O3 loop issues both shapes: "call_<n>" for the call a step makes and
# "<step>.<position>" for the resent record of one.
TOOL_CALL_ID = re.compile(r"^(call_[0-9a-z]{1,63}|[0-9]{1,4}\.[0-9]{1,3})$")
# The fixed choice the O3 request sends; the seal refuses anything else so no request can
# switch the model's selection mode through this field.
AGENT_TOOL_CHOICE = "auto"
# At most this many native calls ride in one resent assistant turn (ADR-212 §5.1).
MAX_CALLS_RESENT = 3
REASONS = frozenset(
    {
        "unknown_site",
        "payload_shape",
        "top_level_key",
        "field_value",
        "chat_template_kwargs",
        "messages_shape",
        "message_key",
        "message_value",
        "part_type",
        "part_shape",
        "exempt_value",
        "seal_mismatch",
        "tools_shape",
        "tool_spec",
        "tool_choice",
        "tool_message",
    }
)

_KIND_BY_TAIL = {text[1:]: kind for _, kind, text in CORE_SPECIAL_TOKENS}
_FINDER = re.compile(
    "<(?=("
    + "|".join(
        re.escape(tail)
        for tail in sorted(_KIND_BY_TAIL, key=lambda tail: (-len(tail), tail))
    )
    + "))"
)


class CoreRequestRejected(Exception):
    """Refuse an outbound CORE request whose shape the seal does not cover."""

    code = "core_request_rejected"

    def __init__(self, reason):
        """Keep only a closed reason code, never request text."""
        self.reason = reason if reason in REASONS else "payload_shape"
        super().__init__(self.reason)


@dataclass(frozen=True, slots=True)
class SealCounts:
    """Count neutralized content literals and literals left under exempt fields, per kind."""

    control: int = 0
    user_defined: int = 0
    exempt_control: int = 0
    exempt_user_defined: int = 0

    @property
    def neutralized(self):
        """Return the number of literals neutralized in message content."""
        return self.control + self.user_defined

    @property
    def exempt(self):
        """Return the number of literals kept under the exempt fields."""
        return self.exempt_control + self.exempt_user_defined


def _find(text):
    """Return the kind of every pinned literal in text, in order."""
    if "<" not in text:
        return []
    return [_KIND_BY_TAIL[match.group(1)] for match in _FINDER.finditer(text)]


def seal_run(texts):
    """Neutralize adjacent text segments as one joined string; return the new segments and literal kinds.

    Unchanged segments come back as the same objects.
    """
    joined = "".join(texts)
    if "<" not in joined:
        return list(texts), []
    hits = [
        (match.start(), _KIND_BY_TAIL[match.group(1)])
        for match in _FINDER.finditer(joined)
    ]
    if not hits:
        return list(texts), []
    out, offset, index = [], 0, 0
    for text in texts:
        end = offset + len(text)
        pieces, last = [], 0
        while index < len(hits) and hits[index][0] < end:
            local = hits[index][0] - offset
            pieces += [text[last:local], ESCAPED_LT]
            last = local + 1
            index += 1
        out.append("".join(pieces) + text[last:] if pieces else text)
        offset = end
    expected, count = neutralize(joined)
    if count != len(hits) or "".join(out) != expected:
        raise CoreRequestRejected("seal_mismatch")
    return out, [kind for _, kind in hits]


def _seal_content(content, kinds):
    """Seal one message content (a string or a list of parts) and return the possibly new value."""
    if type(content) is str:
        (sealed,), found = seal_run([content])
        kinds += found
        return sealed
    if type(content) is not list:
        raise CoreRequestRejected("message_value")
    runs, run = [], []
    for index, part in enumerate(content):
        if type(part) is not dict or part.get("type") not in PART_KEYS:
            raise CoreRequestRejected("part_type")
        if set(part) != PART_KEYS[part["type"]]:
            raise CoreRequestRejected("part_shape")
        if part["type"] == "text":
            if type(part["text"]) is not str:
                raise CoreRequestRejected("part_shape")
            run.append(index)
            continue
        if type(part["image_url"]) is not dict:
            raise CoreRequestRejected("part_shape")
        if run:
            runs.append(run)
        run = []
    if run:
        runs.append(run)
    sealed = None
    for run in runs:
        texts = [content[index]["text"] for index in run]
        new_texts, found = seal_run(texts)
        kinds += found
        for index, old, new in zip(run, texts, new_texts):
            if new is not old:
                if sealed is None:
                    sealed = list(content)
                part = dict(content[index])
                part["text"] = new
                sealed[index] = part
    return content if sealed is None else sealed


def _seal_messages(messages, kinds, agent_site=False):
    """Seal every message and return the possibly new list."""
    if type(messages) is not list:
        raise CoreRequestRejected("messages_shape")
    sealed = None
    for index, message in enumerate(messages):
        if type(message) is not dict:
            raise CoreRequestRejected("messages_shape")
        roles = AGENT_ROLES if agent_site else ROLES
        keys = set(message)
        if keys == {"role", "content"}:
            identifier = None
        elif (
            agent_site
            and message.get("role") == "assistant"
            and keys == {"role", "content", "tool_calls"}
        ):
            # The resent native call turn: the host built it from its own validated
            # records; the shape is closed and the call ids are host-issued.
            if _validate_resent_calls(message["tool_calls"]):
                identifier = None
            else:
                raise CoreRequestRejected("message_key")
        elif keys == {"role", "content", "tool_call_id"}:
            identifier = message.get("tool_call_id")
        else:
            raise CoreRequestRejected("message_key")
        if type(message["role"]) is not str or message["role"] not in roles:
            raise CoreRequestRejected("message_value")
        if message["role"] == "tool":
            # The id names the host-issued call this result answers; a model-invented or
            # reused id cannot frame host text, so the shape alone is bounded here.
            if type(identifier) is not str or not TOOL_CALL_ID.match(identifier):
                raise CoreRequestRejected("tool_message")
            if type(message["content"]) is not str:
                raise CoreRequestRejected("tool_message")
        content = _seal_content(message["content"], kinds)
        if content is not message["content"]:
            if sealed is None:
                sealed = list(messages)
            changed = dict(message)
            changed["content"] = content
            sealed[index] = changed
    return messages if sealed is None else sealed


def _count_exempt(value, kinds, depth=0):
    """Count literals in every string key and value of an exempt JSON field without changing it."""
    if depth > 64:
        raise CoreRequestRejected("exempt_value")
    if type(value) is str:
        kinds += _find(value)
    elif type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise CoreRequestRejected("exempt_value")
            kinds += _find(key)
            _count_exempt(item, kinds, depth + 1)
    elif type(value) is list:
        for item in value:
            _count_exempt(item, kinds, depth + 1)
    elif value is not None and type(value) not in (bool, int, float):
        raise CoreRequestRejected("exempt_value")


def _validate_resent_calls(tool_calls):
    """The assistant turn's resent native calls: a closed shape with host-issued ids.

    Each call is {id, type: "function", function: {name, arguments}}; the id must match
    the host pattern and the arguments must be a JSON string of bounded size. True when
    every call fits; the caller turns a False into the closed message_key rejection.
    """
    if type(tool_calls) is not list or len(tool_calls) > MAX_CALLS_RESENT:
        return False
    for call in tool_calls:
        if type(call) is not dict or set(call) != {"id", "type", "function"}:
            return False
        if call["type"] != "function":
            return False
        if type(call["id"]) is not str or not TOOL_CALL_ID.match(call["id"]):
            return False
        function = call["function"]
        if type(function) is not dict or set(function) != {"name", "arguments"}:
            return False
        if type(function["name"]) is not str or not re.match(
            r"^[a-z][a-z0-9_.]{0,63}$", function["name"]
        ):
            return False
        arguments = function["arguments"]
        if type(arguments) is not str or len(arguments.encode("utf-8")) > 16384:
            return False
    return True


def _validate_tools(tools):
    """Refuse a tools array the pinned template handler and grammar cannot bound (ADR-212 §3.1).

    The specs never render as prompt text under the pinned handler; they become the function
    grammar, exactly like response_format. The shape is therefore closed: whole objects with
    one function each, a bounded name, a bounded description and a JSON-schema parameters
    object of bounded size. Counting happens afterwards in _count_exempt.
    """
    if type(tools) is not list or len(tools) > 16:
        raise CoreRequestRejected("tools_shape")
    for tool in tools:
        if type(tool) is not dict or set(tool) != {"type", "function"}:
            raise CoreRequestRejected("tools_shape")
        if tool["type"] != "function":
            raise CoreRequestRejected("tool_spec")
        function = tool["function"]
        if type(function) is not dict or set(function) != {
            "name",
            "description",
            "parameters",
        }:
            raise CoreRequestRejected("tool_spec")
        name = function["name"]
        if type(name) is not str or not re.match(r"^[a-z][a-z0-9_.]{0,63}$", name):
            raise CoreRequestRejected("tool_spec")
        description = function["description"]
        if type(description) is not str or len(description.encode("utf-8")) > 2048:
            raise CoreRequestRejected("tool_spec")
        parameters = function["parameters"]
        if type(parameters) is not dict:
            raise CoreRequestRejected("tool_spec")
        try:
            size = len(json.dumps(parameters).encode("utf-8"))
        except (TypeError, ValueError):
            raise CoreRequestRejected("tool_spec") from None
        if size > 8192:
            raise CoreRequestRejected("tool_spec")


def seal_payload(payload, site):
    """Refuse a stale binding or an uncovered shape, then neutralize every content literal of one CORE body."""
    label = site if site in SITES else "unknown"
    try:
        require_current_binding()
    except SpecialLiteralsStale as error:
        logger.warning(
            "core_request_refused site=%s code=%s roles=%d",
            label,
            error.code,
            len(error.roles),
        )
        raise
    try:
        if site not in SITES:
            raise CoreRequestRejected("unknown_site")
        if type(payload) is not dict or "messages" not in payload:
            raise CoreRequestRejected("payload_shape")
        agent_site = site == "harness_agent"
        content, exempt, sealed = [], [], None
        for key, value in payload.items():
            if key not in ALLOWED_TOP_LEVEL:
                raise CoreRequestRejected("top_level_key")
            if key == "messages":
                messages = _seal_messages(value, content, agent_site)
                if messages is not value:
                    sealed = dict(payload)
                    sealed["messages"] = messages
            elif key == "chat_template_kwargs":
                if (
                    type(value) is not dict
                    or set(value) != {"enable_thinking"}
                    or type(value["enable_thinking"]) is not bool
                ):
                    raise CoreRequestRejected("chat_template_kwargs")
            elif key == "tools":
                # The tool specs are an exempt grammar only at the agent site; elsewhere the
                # top_level_key branch above already refused them (REJECTED_TOP_LEVEL note).
                if not agent_site:
                    raise CoreRequestRejected("top_level_key")
                _validate_tools(value)
                _count_exempt(value, exempt)
            elif key == "tool_choice":
                if not agent_site:
                    raise CoreRequestRejected("top_level_key")
                if value is not AGENT_TOOL_CHOICE:
                    raise CoreRequestRejected("tool_choice")
            elif key in EXEMPT_FIELDS:
                _count_exempt(value, exempt)
            elif not SCALAR_FIELDS[key](value):
                raise CoreRequestRejected("field_value")
    except CoreRequestRejected as error:
        logger.warning("core_request_rejected site=%s reason=%s", label, error.reason)
        raise
    counts = SealCounts(
        content.count("control"),
        content.count("user_defined"),
        exempt.count("control"),
        exempt.count("user_defined"),
    )
    logger.info(
        "core_request_sealed site=%s neutralized=%d control=%d user_defined=%d "
        "exempt=%d exempt_control=%d exempt_user_defined=%d",
        site,
        counts.neutralized,
        counts.control,
        counts.user_defined,
        counts.exempt,
        counts.exempt_control,
        counts.exempt_user_defined,
    )
    return (payload if sealed is None else sealed), counts
