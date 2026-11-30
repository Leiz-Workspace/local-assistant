"""Bounded host-owned O2 JSON action loop for chat turns."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

CONTRACT = "aevra-agent-action-v1"
DEFAULT_STEPS = 6
MAX_STEPS = 8
OBSERVATION_BYTES = 16384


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
        seen: set[tuple[str, str]] = set()
        deadline = asyncio.get_running_loop().time() + self.timeout
        for index in range(self.max_steps):
            if cancel is not None and cancel.is_set():
                raise AgentError("agent_cancelled", 499)
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AgentError("agent_timeout", 504)
            catalog = self.registry.catalog()
            raw = await asyncio.wait_for(
                self.inference.action(
                    messages, catalog=catalog, observations=observations, **options
                ),
                remaining,
            )
            action = parse_action(raw)
            if isinstance(action, ActionAnswer):
                return AgentResult(action.text, steps, observations)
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
                continue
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
            observation = ToolObservation(
                str(index), spec.name, state, code, text, truncated
            )
            observations.append(observation)
            steps.append({"index": index, "tool": spec.name, "state": state})
            if on_event:
                await on_event("tool_result", observation)
        raise AgentError("agent_budget_exhausted", 422)
