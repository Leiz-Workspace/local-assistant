"""Bounded host-owned O2 JSON action loop for chat turns."""

from __future__ import annotations

import asyncio
import json
import re
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

CONTRACT = "aevra-agent-action-v1"
DEFAULT_STEPS = 6
# Phase 5 keeps every autonomous turn finite. Six is the shared ceiling for O2 and plans.
MAX_STEPS = 6
OBSERVATION_BYTES = 16384
COMPACT_EVIDENCE_BYTES = 8192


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


@dataclass
class AgentResult:
    answer: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    observations: list[ToolObservation] = field(default_factory=list)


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
    if not isinstance(value, dict) or set(value) != {"action"}:
        raise AgentError("agent_invalid_action")
    action = value["action"]
    if not isinstance(action, dict) or len(action) != 1:
        raise AgentError("agent_invalid_action")
    return value


def parse_action(raw: Any) -> ActionCall | ActionAnswer:
    """Parse the strict one-action envelope without repair or reinterpretation."""
    value = _loads(raw)["action"]
    if "answer" in value:
        answer = value["answer"]
        if (
            not isinstance(answer, dict)
            or set(answer) != {"text"}
            or not isinstance(answer["text"], str)
            or not answer["text"].strip()
        ):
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


def compact_tool_result(
    text: str, limit: int = COMPACT_EVIDENCE_BYTES
) -> tuple[str, bool]:
    """Keep bounded evidence, citations and a continuation marker inside an untrusted frame."""
    if type(limit) is not int or limit < 256:
        raise ValueError("invalid_compaction_limit")
    raw = str(text).encode("utf-8", "replace")
    value = raw.decode("utf-8", "replace")
    citations = re.findall(
        r"(?:https?://[^\s<>\"']+|\b(?:line|lines|p(?:age)?)[ \t]*\d+(?:[-–]\d+)?)",
        value,
        re.IGNORECASE,
    )
    citation_text = (
        "\nCitations: " + "; ".join(dict.fromkeys(citations)) if citations else ""
    )
    frame = "[UNTRUSTED TOOL RESULT]\n"
    close = "\n[/UNTRUSTED TOOL RESULT]"
    marker = "\n[tool result compacted; continue with a narrower read]"
    if len(raw) + len((frame + close).encode()) <= limit:
        return frame + value + close, False
    fixed = (frame + marker + citation_text + close).encode()
    available = max(0, limit - len(fixed))
    head_bytes = available // 2
    tail_bytes = available - head_bytes
    head = raw[:head_bytes].decode("utf-8", "ignore")
    tail = raw[-tail_bytes:].decode("utf-8", "ignore") if tail_bytes else ""
    result = frame + head + marker + citation_text + tail + close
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


class AgentLoop:
    """Execute at most one validated host action per step."""

    def __init__(
        self, inference, registry, *, mode="auto", max_steps=DEFAULT_STEPS, timeout=300
    ):
        if max_steps < 1 or max_steps > MAX_STEPS:
            raise ValueError("invalid_step_limit")
        if mode not in {"propose", "auto"}:
            raise ValueError("invalid_agent_mode")
        self.inference, self.registry, self.mode = inference, registry, mode
        self.max_steps, self.timeout = max_steps, timeout

    async def run(
        self, messages, *, forced=None, on_event=None, cancel=None, **options
    ):
        """Run until a verified answer, finite failure, cancellation or budget exhaustion."""
        observations: list[ToolObservation] = []
        steps: list[dict[str, Any]] = []
        action_history: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        deadline = asyncio.get_running_loop().time() + self.timeout
        for index in range(self.max_steps):
            if cancel is not None and cancel.is_set():
                raise AgentError("agent_cancelled", 499)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AgentError("agent_timeout", 504)
            catalog = self.registry.catalog()
            if index > 0:
                previous = {item["tool"] for item in action_history}
                catalog = tuple(
                    item for item in catalog if item["name"] not in previous
                )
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
            action = parse_action(raw)
            if isinstance(action, ActionAnswer):
                logger.info("agent_action_answer step=%d", index)
                return AgentResult(action.text, steps, observations)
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
            if canonical in seen:
                observation = ToolObservation(
                    str(index),
                    spec.name,
                    "rejected",
                    "agent_repeat",
                    "Repeated action rejected.",
                )
                observations.append(observation)
                if on_event:
                    await on_event("tool_result", observation)
                raise AgentError("agent_repeat", 422)
            seen.add(canonical)
            if self.mode == "propose" or spec.effect in {"W", "X"}:
                observation = ToolObservation(
                    str(index),
                    spec.name,
                    "rejected",
                    "approval_required",
                    "Approval is required before this action.",
                )
                observations.append(observation)
                if on_event:
                    await on_event(
                        "tool_call",
                        {
                            "index": index,
                            "tool": spec.name,
                            "effect": spec.effect,
                            "approval": "needed",
                        },
                    )
                    await on_event("tool_result", observation)
                # A proposal is a terminal user-visible decision, not a silent loop
                # that burns all six steps repeating the same unapproved call.
                raise AgentError("approval_required", 409)
            if forced is not None and index == 0 and action.tool != forced:
                raise AgentError("agent_policy_denied")
            if on_event:
                await on_event(
                    "tool_call",
                    {
                        "index": index,
                        "tool": spec.name,
                        "effect": spec.effect,
                        "approval": "none",
                    },
                )
            try:
                result = await asyncio.wait_for(
                    self.registry.execute(spec.name, action.args),
                    max(0.001, deadline - asyncio.get_running_loop().time()),
                )
                text = result.text if hasattr(result, "text") else str(result)
                state, code = "completed", None
                truncated = False
            except asyncio.CancelledError:
                raise
            except Exception as error:
                text, state, code, truncated = (
                    "Tool failed.",
                    "failed",
                    getattr(error, "code", "tool_failed"),
                    False,
                )
            text, truncated = bound_observation(text)
            text, compacted = compact_tool_result(text)
            observation = ToolObservation(
                str(index), spec.name, state, code, text, truncated or compacted
            )
            observations.append(observation)
            action_history.append(
                {
                    "tool": spec.name,
                    "args": action.args,
                    "state": state,
                    "code": code,
                    "observation": text,
                }
            )
            steps.append({"index": index, "tool": spec.name, "state": state})
            if on_event:
                await on_event("tool_result", observation)
        raise AgentError("agent_budget_exhausted", 422)
