"""Finite Phase 5 orchestration primitives built on the host-owned plan contracts.

This module deliberately does not call an inference provider. A caller supplies an already
validated plan and host-owned callbacks; all model text and tool output remain untrusted evidence.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from dataclasses import dataclass
from typing import Awaitable, Callable, Sequence
from uuid import UUID, uuid4

from src.application.ports.plan_checkpoint import (
    CheckpointError,
    PlanCheckpoint,
    serialize_checkpoint,
)
from src.application.services.agent_loop import compact_tool_result
from src.application.services.approvals import KINDS, ApprovalError, scope_for
from src.application.services.run_planner import (
    BoundedPlanRunner,
    PlanError,
    PlanTool,
    parse_plan,
)
from src.application.services.web_fetch_tasks import finish_owned
from src.application.services.workspace_tool_contracts import TOOL_REGISTRY
from src.infrastructure.workspace_reader import build_snapshot

MAX_PLAN_STEPS = 6
MAX_SUBAGENTS = 3
SUMMARY_BYTES = 4096
MAX_ACTIVE_RUNS = 8
READ_TOOL_REVISION = "0" * 64
READ_OPERATIONS = frozenset({"discover", "inventory", "read", "search", "symbols"})
logger = logging.getLogger(__name__)


# A plan read waits this long for the shared workspace admission before failing busy.
READ_ADMISSION_SECONDS = 30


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


@dataclass(frozen=True, slots=True, repr=False)
class HostWriteTool:
    """Bind one host-reviewed write operation to its approval kind and trusted handler.

    The host constructs these; a plan can only name the tool. The handler receives the
    manager's owner and workspace, never values taken from the plan document.
    """

    name: str
    input_model: type
    approval_kind: str
    handler: Callable[[UUID, UUID, dict], Awaitable[bytes]]


@dataclass(frozen=True, slots=True, repr=False)
class _WriteGrant:
    """Track one owner-supplied approval for one exact write step of the admitted plan."""

    step_id: str
    tool: str
    arguments_sha256: str
    approval_id: UUID
    kind: str
    artifact: bytes


def write_step_artifact(plan_sha256: str, step_id: str, tool: str, arguments: bytes):
    """Build the exact review bytes an owner approves for one write step of one plan."""
    return json.dumps(
        {
            "description": "Approve one exact write step of one bounded plan.",
            "plan_sha256": plan_sha256,
            "step_id": step_id,
            "tool": tool,
            "arguments": json.loads(arguments),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()


def _public_output(step_id: str, raw: bytes) -> dict:
    """Expose one completed step output as untrusted evidence with its exact digest."""
    row = {
        "step_id": step_id,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "content_trust": "untrusted",
    }
    try:
        row["result"] = json.loads(raw)
    except ValueError:
        row["text"] = raw.decode("utf-8", "replace")
    return row


class PlanManager:
    """Own one bounded plan runner and expose only owner-bound lifecycle operations.

    Read steps run the host's read-only workspace snapshot operations in a worker thread with a
    cooperative stop event. Write steps exist only when the host injects a HostWriteTool, and each
    one requires an exact owner/workspace/plan/step-bound approval consumed at execution time.
    """

    def __init__(
        self,
        owner: UUID,
        workspace: UUID,
        *,
        store,
        catalog,
        approval=None,
        write_tools: Sequence[HostWriteTool] = (),
        admission: asyncio.Lock | None = None,
    ):
        if type(owner) is not UUID or type(workspace) is not UUID:
            raise Phase5Error("invalid_scope")
        if store is None or catalog is None:
            raise Phase5Error("not_wired", 503)
        if approval is not None and not all(
            callable(getattr(approval, name, None)) for name in ("review", "consume")
        ):
            raise Phase5Error("invalid_approval_store", 503)
        self.owner = owner
        self.workspace = workspace
        self.store = store
        self.catalog = catalog
        self.approval = approval
        # Share the WorkspaceService admission so plan reads never run beside an HTTP
        # workspace operation or another manager's read on the same host catalog.
        self.admission = admission if admission is not None else asyncio.Lock()
        self.write_tools = self._checked_write_tools(write_tools)
        self.tools = self._plan_tools() + tuple(
            PlanTool(
                tool.name,
                tool.input_model,
                "write",
                hashlib.sha256(
                    f"{tool.name}:{tool.approval_kind}".encode()
                ).hexdigest(),
            )
            for tool in self.write_tools.values()
        )
        self.effects = {tool.name: tool.effect for tool in self.tools}
        self.runner = None
        self._grants: tuple[_WriteGrant, ...] = ()
        self._consumed: dict[UUID, UUID] = {}
        self._closed = False

    @staticmethod
    def _checked_write_tools(tools):
        """Accept only distinct host write tools with a known approval kind and a handler."""
        if not isinstance(tools, (tuple, list)):
            raise Phase5Error("invalid_write_tools", 503)
        checked = {}
        for tool in tools:
            if (
                type(tool) is not HostWriteTool
                or type(tool.name) is not str
                or tool.name in TOOL_REGISTRY
                or tool.name in checked
                or tool.approval_kind not in KINDS
                or not callable(tool.handler)
            ):
                raise Phase5Error("invalid_write_tools", 503)
            checked[tool.name] = tool
        return checked

    @staticmethod
    def _plan_tools():
        """Publish the fixed read-only host catalog; callers cannot add tools or effects."""
        return tuple(
            PlanTool(name, model, "read", READ_TOOL_REVISION)
            for name, (operation, model) in TOOL_REGISTRY.items()
            if operation in READ_OPERATIONS
        )

    def _tool_effect(self, name):
        """Return the host-declared effect; an unknown tool fails closed as a write."""
        return self.effects.get(name, "write")

    def _read_step(self, operation, value, stop):
        """Build, fence and encode one read-only workspace snapshot inside a worker thread."""
        snapshot = build_snapshot(
            self.catalog, self.owner, self.workspace, operation, value, stop
        )
        try:
            snapshot.validate()
            return json.dumps(
                snapshot.payload, ensure_ascii=False, separators=(",", ":")
            ).encode()
        finally:
            snapshot.close()

    async def _run_read(self, operation, value):
        """Hold the shared workspace admission for one bounded read, then run it off the loop."""
        try:
            async with asyncio.timeout(READ_ADMISSION_SECONDS):
                await self.admission.acquire()
        except TimeoutError:
            raise PlanError("busy") from None
        try:
            return await self._run_read_admitted(operation, value)
        finally:
            self.admission.release()

    async def _run_read_admitted(self, operation, value):
        """Run file work off the event loop and join the thread after signalling stop on cancel."""
        stop = threading.Event()
        task = asyncio.ensure_future(
            asyncio.to_thread(self._read_step, operation, value, stop)
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            try:
                await finish_owned(task)
            except BaseException:
                logger.info("plan_read_cancelled_thread_joined")
            raise

    async def _authorize(self, call):
        """Bind every call to the host scope; consume one exact approval per write step."""
        if call.owner_id != self.owner or call.workspace_id != self.workspace:
            raise PlanError("invalid_scope")
        if self._tool_effect(call.tool) != "write":
            return None
        if call.call_id in self._consumed:
            # The guard re-checks authorization after the handler; the grant is already spent.
            return None
        if self.approval is None:
            raise PlanError("explicit_action_required")
        consumed = set(self._consumed.values())
        grant = next(
            (
                item
                for item in self._grants
                if item.approval_id not in consumed
                and item.tool == call.tool
                and item.arguments_sha256 == call.arguments_sha256
            ),
            None,
        )
        if grant is None:
            raise PlanError("explicit_action_required")
        try:
            self.approval.consume(
                self.owner,
                grant.approval_id,
                self.workspace,
                grant.kind,
                grant.artifact,
            )
        except ApprovalError:
            raise PlanError("explicit_action_required") from None
        self._consumed[call.call_id] = grant.approval_id
        logger.info(
            "plan_write_step_approved step_id=%s approval_id=%s",
            grant.step_id,
            grant.approval_id,
        )
        return None

    async def _invoke(self, step, scope):
        """Dispatch one frozen step to the host operation bound to this manager's scope."""
        if scope.owner_id != self.owner or scope.workspace_id != self.workspace:
            raise PlanError("invalid_scope")
        value = json.loads(step.arguments)
        tool = self.write_tools.get(step.tool)
        if tool is not None:
            result = await tool.handler(self.owner, self.workspace, value)
            if type(result) is not bytes:
                raise PlanError("failed")
            return result
        entry = TOOL_REGISTRY.get(step.tool)
        if entry is None or entry[0] not in READ_OPERATIONS:
            raise PlanError("invalid_plan")
        return await self._run_read(entry[0], value)

    def _new_runner(self):
        self.runner = BoundedPlanRunner(
            self.owner,
            self.workspace,
            profile="core",
            store=self.store,
            tools=self.tools,
            authorize=self._authorize,
            invoke=self._invoke,
        )
        return self.runner

    def _get_runner(self):
        if self._closed:
            raise Phase5Error("closed", 503)
        return self.runner or self._new_runner()

    def _admit(self, raw: bytes, approvals, *, first_step: int):
        """Check write-step approvals before any checkpoint; read-only plans need none."""
        runner = self._get_runner()
        if runner.active or runner.pending is not None:
            raise Phase5Error("busy", 409)
        if approvals is None:
            approvals = {}
        if not isinstance(approvals, dict) or any(
            type(key) is not str or type(value) is not UUID
            for key, value in approvals.items()
        ):
            raise Phase5Error("invalid_approvals")
        if not isinstance(raw, bytes):
            raise Phase5Error("invalid_plan")
        try:
            plan = parse_plan(raw, self.tools)
        except PlanError:
            raise Phase5Error("invalid_plan") from None
        writes = {
            step.identifier: step
            for step in plan.steps[first_step:]
            if self._tool_effect(step.tool) == "write"
        }
        if set(approvals) - set(writes):
            raise Phase5Error("invalid_approvals")
        grants = []
        for step_id, step in writes.items():
            if self.approval is None:
                raise Phase5Error("approval_unavailable", 503)
            if step_id not in approvals:
                raise Phase5Error("approval_required", 409)
            kind = self.write_tools[step.tool].approval_kind
            artifact = write_step_artifact(
                plan.sha256, step_id, step.tool, step.arguments
            )
            try:
                expected, _ = scope_for(self.owner, self.workspace, kind, artifact)
                review = self.approval.review(self.owner, approvals[step_id])
            except ApprovalError as error:
                raise Phase5Error(error.code, error.status_code) from None
            if review.get("state") != "approved":
                raise Phase5Error("approval_required", 409)
            if review.get("scope_digest") != expected.digest:
                raise Phase5Error("approval_scope_changed", 409)
            grants.append(
                _WriteGrant(
                    step_id,
                    step.tool,
                    hashlib.sha256(step.arguments).hexdigest(),
                    approvals[step_id],
                    kind,
                    artifact,
                )
            )
        self._grants = tuple(grants)
        self._consumed = {}
        return runner

    def _public(self, result):
        """Return identifiers, counters and untrusted step evidence; never raw state or grants."""
        value = dict(result)
        reference = value.get("checkpoint")
        if type(reference) is PlanCheckpoint:
            value["run_id"] = str(reference.run_id)
            value["checkpoint"] = serialize_checkpoint(reference)
        value["outputs"] = [
            _public_output(step_id, raw) for step_id, raw in value.get("outputs", ())
        ]
        if "output_sha256" in value:
            value["output_sha256"] = list(value["output_sha256"])
        return value

    def request_approval(self, raw: bytes, step_id: str):
        """Create a pending owner review for one exact write step; it grants nothing by itself."""
        if self.approval is None or not callable(
            getattr(self.approval, "create", None)
        ):
            raise Phase5Error("approval_unavailable", 503)
        try:
            plan = parse_plan(raw, self.tools)
        except PlanError:
            raise Phase5Error("invalid_plan") from None
        step = next((item for item in plan.steps if item.identifier == step_id), None)
        if step is None or self._tool_effect(step.tool) != "write":
            raise Phase5Error("not_write_step")
        artifact = write_step_artifact(plan.sha256, step_id, step.tool, step.arguments)
        try:
            identifier = self.approval.create(
                self.owner,
                self.workspace,
                self.write_tools[step.tool].approval_kind,
                artifact,
            )
        except ApprovalError as error:
            raise Phase5Error(error.code, error.status_code) from None
        return {"request_id": str(identifier), "state": "pending"}

    async def start(self, raw: bytes, *, approvals=None):
        runner = self._admit(raw, approvals, first_step=0)
        try:
            result = await BoundedPlanService(runner).start(raw, explicit_start=True)
        finally:
            self._grants, self._consumed = (), {}
        return self._public(result)

    async def resume(self, raw: bytes, reference: PlanCheckpoint, *, approvals=None):
        if type(reference) is not PlanCheckpoint:
            raise Phase5Error("stale", 409)
        try:
            state, latest = self.store.latest(reference.run_id)
        except CheckpointError as error:
            raise Phase5Error(error.code, 409) from None
        if (
            state is None
            or latest != reference
            or state["owner_id"] != str(self.owner)
            or state["workspace_id"] != str(self.workspace)
        ):
            raise Phase5Error("stale", 409)
        runner = self._admit(raw, approvals, first_step=state["next_step"])
        try:
            result = await BoundedPlanService(runner).resume(
                raw, reference, explicit_resume=True
            )
        finally:
            self._grants, self._consumed = (), {}
        return self._public(result)

    def status(self, run_id: UUID):
        """Report one owner/workspace-bound run from the signed chain, including after restart."""
        self._get_runner()
        try:
            state, reference = self.store.latest(run_id)
        except CheckpointError as error:
            # A damaged chain is not attributable to an owner, so it is reported as absent.
            if error.code == "invalid":
                raise Phase5Error("not_found", 404) from None
            raise Phase5Error(
                error.code, 503 if error.code == "closed" else 409
            ) from None
        if (
            state is None
            or reference is None
            or state["owner_id"] != str(self.owner)
            or state["workspace_id"] != str(self.workspace)
        ):
            raise Phase5Error("not_found", 404)
        return dict(
            run_id=str(run_id),
            status=state["status"],
            completed_steps=state["next_step"],
            total_steps=len(state["step_attempts"]),
            attempts=state["attempts"],
            checkpoint=reference,
        )

    def pause(self, run_id: UUID):
        runner = self._get_runner()
        if runner.run_id != run_id:
            raise Phase5Error("not_resumable")
        try:
            runner.request_pause(self.owner, run_id)
        except PlanError as error:
            raise Phase5Error(error.code) from None
        return {"run_id": str(run_id), "status": "pause_requested"}

    async def close(self):
        self._closed = True
        self._grants, self._consumed = (), {}
        if self.runner is not None:
            await self.runner.close()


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


def planning_capability(*, enabled: bool = False, reason: str | None = None) -> dict:
    """Report whether the host has supplied every capability required for plan execution."""
    if enabled:
        reason = "enabled"
    elif reason not in {
        "not_wired",
        "planning_disabled",
        "workspace_unavailable",
        "checkpoint_unavailable",
    }:
        reason = "not_wired"
    return {
        "enabled": enabled,
        "reason": reason,
        "start": enabled,
        "resume": enabled,
        "status": enabled,
        "pause": enabled,
        "max_steps": MAX_PLAN_STEPS,
        "max_subagents": MAX_SUBAGENTS,
        "approval_required_for_writes": True,
    }


def image_generation_capability(
    enabled: bool = False, reason: str | None = None, chat: bool = False
) -> dict:
    """Report image generation truthfully from an explicitly injected backend only.

    ``reason`` is the backend's finite readiness reason; ``chat`` says whether /image can run.
    """
    if reason is None:
        reason = "configured" if enabled else "not_configured"
    return {"enabled": enabled, "reason": reason, "chat": bool(enabled and chat)}
