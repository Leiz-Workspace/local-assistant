"""Render host-written stubs of prior-turn tool runs into history user messages (ADR-208 §4.2.2).

A stub is built only from validated enums, patterns and UUIDs, so no model or tool text
can reach it. The allowed tool names are passed in by the caller because src/ never
imports the apps/ tool registries.
"""

import json
import logging
import re

LOGGER = logging.getLogger(__name__)
STUB_HEADER = "[Host: tools run for this message]"
STUB_STATES = ("done", "failed", "rejected", "cancelled")
MAX_CALLS = 8
MAX_ARTIFACTS = 4
MAX_ROWS = 128
TOOL_PATTERN = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
CODE_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")
UUID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)


class StubError(ValueError):
    """A turn_tools row that does not name a history user message with an answer."""

    def __init__(self, code="turn_tools_invalid"):
        self.code = code
        super().__init__(code)


def valid_call(call):
    """Report a closed stub call: tool, state, optional code and at most four artifact ids."""
    if not isinstance(call, dict) or not set(call) <= {
        "tool",
        "state",
        "code",
        "artifacts",
    }:
        return False
    tool, state = call.get("tool"), call.get("state")
    code, artifacts = call.get("code"), call.get("artifacts", [])
    return (
        isinstance(tool, str)
        and TOOL_PATTERN.fullmatch(tool) is not None
        and state in STUB_STATES
        and (code is None or (isinstance(code, str) and CODE_PATTERN.fullmatch(code)))
        and isinstance(artifacts, (list, tuple))
        and len(artifacts) <= MAX_ARTIFACTS
        and all(
            isinstance(item, str) and UUID_PATTERN.fullmatch(item) for item in artifacts
        )
    )


def validate_rows(messages, turn_tools):
    """Refuse rows that do not point at a history user message followed by its answer.

    The current (last) message is never a target, indices are unique and every call has
    the closed shape. Raises StubError("turn_tools_invalid").
    """
    if len(turn_tools) > MAX_ROWS:
        raise StubError()
    seen = set()
    for row in turn_tools:
        index = row.get("message") if isinstance(row, dict) else None
        calls = row.get("calls") if isinstance(row, dict) else None
        if (
            type(index) is not int
            or index < 0
            or index in seen
            or index >= len(messages) - 1
            or messages[index]["role"] != "user"
            or messages[index + 1]["role"] != "assistant"
            or not isinstance(calls, (list, tuple))
            or not 1 <= len(calls) <= MAX_CALLS
            or not all(valid_call(call) for call in calls)
        ):
            raise StubError()
        seen.add(index)


def admit_calls(calls, allowed_names):
    """Keep calls whose tool is in the allowed set (None keeps all); return (kept, dropped)."""
    kept, dropped = [], 0
    for call in calls:
        if allowed_names is not None and call["tool"] not in allowed_names:
            dropped += 1
            continue
        kept.append(call)
    return kept, dropped


def stub_text(calls):
    """Render one host stub block: compact JSON in call order, empty keys omitted."""
    rows = []
    for call in calls:
        row = {"tool": call["tool"], "state": call["state"]}
        if call.get("code"):
            row["code"] = call["code"]
        if call.get("artifacts"):
            row["artifacts"] = list(call["artifacts"])
        rows.append(row)
    return (
        "\n\n"
        + STUB_HEADER
        + "\n"
        + json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    )


def apply_tool_stubs(messages, turn_tools, allowed_names=None):
    """Append one stub block to each referenced history user message.

    Returns ``(messages, stub_spans)``: a new list (referenced rows are copied, others are
    the same objects) and ``{index: (start, end)}`` character spans of each stub inside its
    message. ``allowed_names`` None means the caller already filtered the names. Rows whose
    calls are all dropped add nothing; dropped calls are counted in the audit log only.
    """
    if not turn_tools:
        return messages, {}
    validate_rows(messages, turn_tools)
    result = list(messages)
    spans, dropped = {}, 0
    for row in sorted(turn_tools, key=lambda item: item["message"]):
        kept, lost = admit_calls(row["calls"], allowed_names)
        dropped += lost
        if not kept:
            continue
        index = row["message"]
        content = result[index]["content"]
        stub = stub_text(kept)
        result[index] = {"role": "user", "content": content + stub}
        spans[index] = (len(content), len(content) + len(stub))
    LOGGER.info(
        "context_tool_stubs_applied messages=%d dropped_calls=%d",
        len(spans),
        dropped,
    )
    return result, spans


def filter_rows(turn_tools, allowed_names):
    """Drop calls with names outside ``allowed_names`` before composition; return (rows, dropped)."""
    rows, dropped = [], 0
    for row in turn_tools:
        kept, lost = admit_calls(row["calls"], allowed_names)
        dropped += lost
        if kept:
            rows.append({"message": row["message"], "calls": kept})
    return rows, dropped
