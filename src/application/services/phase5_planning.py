"""Finite Phase 5 orchestration primitives built on the host-owned plan contracts.

This module deliberately does not call an inference provider. A caller supplies an already
validated plan and host-owned callbacks; all model text remains untrusted evidence.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from typing import Awaitable, Callable, Sequence
from uuid import UUID, uuid4

from src.application.services.agent_loop import compact_tool_result
from src.application.services.run_planner import (
    BoundedPlanRunner,
    PlanError,
)

MAX_PLAN_STEPS = 6
MAX_SUBAGENTS = 3
SUMMARY_BYTES = 4096


class Phase5Error(Exception):
    """Finite public failure code without prompt, result or credential contents."""

    def __init__(self, code: str, status: int = 422):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class PlanUpdate:
    """A safe progress card containing identifiers and counters, never prompt or tool bodies."""

    run_id: UUID
    state: str
    step: int
    total: int
    completed: int

    def public(self) -> dict:
        return {
            "event": "plan.update",
            "run_id": str(self.run_id),
            "state": self.state,
            "step": self.step,
            "total": self.total,
            "completed": self.completed,
        }


@dataclass(frozen=True, slots=True)
class SubAgentSummary:
    """A bounded child result; only the checked summary crosses the child context boundary."""

    identifier: UUID
    state: str
    summary: str
    evidence_sha256: str

    def public(self) -> dict:
        return {
            "id": str(self.identifier),
            "state": self.state,
            "summary": self.summary,
            "evidence_sha256": self.evidence_sha256,
        }


def compact_evidence(text: str, limit: int = SUMMARY_BYTES) -> tuple[str, bool]:
    """Compact tool evidence while retaining citations, state and a continuation instruction."""
    if type(limit) is not int or not 256 <= limit <= SUMMARY_BYTES:
        raise Phase5Error("invalid_compaction_limit")
    value, truncated = compact_tool_result(text, limit)
    if len(value.encode("utf-8")) > limit:
        value = value.encode("utf-8")[:limit].decode("utf-8", "ignore")
        truncated = True
    return value, truncated


class SequentialSubAgents:
    """Run at most three isolated children sequentially and return summaries only."""

    def __init__(
        self,
        execute: Callable[[str], Awaitable[str]],
        *,
        max_agents: int = MAX_SUBAGENTS,
    ):
        if type(max_agents) is not int or not 1 <= max_agents <= MAX_SUBAGENTS:
            raise Phase5Error("invalid_subagent_budget")
        if not callable(execute):
            raise Phase5Error("invalid_subagent_executor")
        self.execute = execute
        self.max_agents = max_agents

    async def run(
        self, contexts: Sequence[str], *, cancel: asyncio.Event | None = None
    ) -> tuple[SubAgentSummary, ...]:
        if len(contexts) > self.max_agents:
            raise Phase5Error("subagent_budget")
        results = []
        for context in contexts:
            if cancel is not None and cancel.is_set():
                raise Phase5Error("cancelled", 499)
            if (
                not isinstance(context, str)
                or not context.strip()
                or len(context.encode()) > 32768
            ):
                raise Phase5Error("invalid_subagent_context")
            child_id = uuid4()
            try:
                # Passing one context per call prevents children from seeing sibling prompts/results.
                raw = await self.execute(context)
                summary, _ = compact_evidence(raw)
                state = "complete"
            except asyncio.CancelledError:
                raise
            except Exception:
                summary, state = "Child failed; no result available.", "failed"
            results.append(
                SubAgentSummary(
                    child_id,
                    state,
                    summary,
                    hashlib.sha256(summary.encode()).hexdigest(),
                )
            )
        return tuple(results)


class BoundedPlanService:
    """Admit only finite plans and expose safe progress cards around BoundedPlanRunner."""

    def __init__(
        self,
        runner: BoundedPlanRunner,
        *,
        updates: Callable[[dict], Awaitable[None]] | None = None,
    ):
        if not isinstance(runner, BoundedPlanRunner):
            raise Phase5Error("invalid_plan_runner")
        self.runner = runner
        self.updates = updates

    async def _update(
        self, run_id: UUID, state: str, step: int, total: int, completed: int
    ):
        if self.updates is not None:
            await self.updates(
                PlanUpdate(run_id, state, step, total, completed).public()
            )

    async def start(self, raw: bytes, *, explicit_start: bool = False):
        """Start only after an owner action; plans with more than three steps use plan cards."""
        if not isinstance(raw, bytes):
            raise Phase5Error("invalid_plan")
        try:
            result = await self.runner.start(raw, explicit_start=explicit_start)
        except PlanError as error:
            raise Phase5Error(
                error.code, 409 if error.code == "explicit_action_required" else 422
            ) from None
        if self.runner.run_id is not None:
            completed = result.get("completed_steps", 0)
            total = (
                len(self.runner.plan.steps)
                if self.runner.plan is not None
                else completed
            )
            await self._update(
                self.runner.run_id, result["status"], completed, total, completed
            )
        return result

    async def resume(self, raw: bytes, reference, *, explicit_resume: bool = False):
        """Resume only with the exact signed checkpoint and explicit owner action."""
        try:
            result = await self.runner.resume(
                raw, reference, explicit_resume=explicit_resume
            )
        except PlanError as error:
            raise Phase5Error(
                error.code, 409 if error.code == "explicit_action_required" else 422
            ) from None
        if self.runner.run_id is not None:
            completed = result.get("completed_steps", 0)
            total = (
                len(self.runner.plan.steps)
                if self.runner.plan is not None
                else completed
            )
            await self._update(
                self.runner.run_id, result["status"], completed, total, completed
            )
        return result

    def pause(self, owner: UUID):
        if self.runner.run_id is None:
            raise Phase5Error("not_resumable")
        try:
            self.runner.request_pause(owner, self.runner.run_id)
        except PlanError as error:
            raise Phase5Error(error.code) from None


def planning_capability(*, enabled: bool = False) -> dict:
    """Report whether the host has supplied every capability required for plan execution."""
    return {
        "enabled": False,
        "reason": "not_wired" if not enabled else "adr_pending",
        "start": False,
        "resume": False,
        "status": False,
        "pause": False,
        "max_steps": MAX_PLAN_STEPS,
        "max_subagents": MAX_SUBAGENTS,
        "approval_required_for_writes": True,
    }


def image_generation_capability(enabled: bool = False) -> dict:
    """Expose the intentional non-image Phase 5 boundary without implying a backend exists."""
    return {
        "enabled": False,
        "reason": "not_configured" if not enabled else "adr_pending",
        "chat": False,
    }
