"""Verify bounded Phase 5 planning, isolated sequential children and evidence compaction."""

import asyncio
import hashlib
import json
import threading
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, ConfigDict
from test_run_planner import plan, runner
import test_workspace_reader

from src.application.ports.plan_checkpoint import PlanCheckpoint, parse_checkpoint
from src.application.services import phase5_planning
from src.application.services.agent_loop import compact_tool_result
from src.application.services.approvals import ApprovalStore
from src.application.services.phase5_planning import (
    BoundedPlanService,
    HostWriteTool,
    Phase5Error,
    PlanManager,
    SequentialSubAgents,
    image_generation_capability,
    write_step_artifact,
)
from src.application.services.run_planner import PlanError
from src.infrastructure.plan_checkpoints import PlanCheckpointStore

source_workspace = test_workspace_reader.source_workspace


def test_compaction_preserves_untrusted_framing_citation_and_continuation():
    value, truncated = compact_tool_result(
        "prefix " * 2000 + "https://example.test/source line 42 " + "suffix " * 2000,
        1024,
    )
    assert truncated is True
    assert len(value.encode()) <= 1024
    assert value.startswith("[UNTRUSTED TOOL RESULT]")
    assert value.endswith("[/UNTRUSTED TOOL RESULT]")
    assert "continue with a narrower read" in value
    assert "https://example.test/source" in value


@pytest.mark.asyncio
async def test_subagents_are_sequential_bounded_and_summary_only():
    active = 0
    maximum = 0
    seen = []

    async def execute(context):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        seen.append(context)
        await asyncio.sleep(0)
        active -= 1
        return "private result " + context

    service = SequentialSubAgents(execute)
    results = await service.run(("one", "two", "three"))
    assert maximum == 1
    assert seen == ["one", "two", "three"]
    assert len(results) == 3 and all(row.state == "complete" for row in results)
    assert all("private result" in row.summary for row in results)
    with pytest.raises(Phase5Error, match="subagent_budget"):
        await service.run(("one", "two", "three", "four"))


@pytest.mark.asyncio
async def test_plan_service_emits_safe_update_and_requires_owner_action(tmp_path):
    updates = []

    async def invoke(step, call):
        return b"private result"

    bounded, store = runner(tmp_path, invoke)

    async def publish(update):
        updates.append(update)

    service = BoundedPlanService(bounded, updates=publish)
    with pytest.raises(Phase5Error):
        await service.start(plan(count=4), explicit_start=False)
    result = await service.start(plan(count=4), explicit_start=True)
    assert result["status"] == "complete"
    assert updates[-1]["event"] == "plan.update"
    assert updates[-1]["completed"] == 4
    assert set(updates[-1]) == {
        "event",
        "run_id",
        "state",
        "step",
        "total",
        "completed",
    }
    await bounded.close()
    store.close()


@pytest.mark.asyncio
async def test_subagent_cancellation_is_fail_closed():
    cancel = asyncio.Event()
    cancel.set()
    service = SequentialSubAgents(lambda context: asyncio.sleep(0, result="ignored"))
    with pytest.raises(Phase5Error, match="cancelled"):
        await service.run(("untrusted",), cancel=cancel)


def test_image_generation_is_explicitly_not_configured():
    assert image_generation_capability() == {
        "enabled": False,
        "reason": "not_configured",
        "chat": False,
    }


def test_plan_input_above_phase5_bound_is_rejected(tmp_path):
    async def invoke(step, call):
        return b"ok"

    bounded, store = runner(tmp_path, invoke)
    raw = json.dumps(
        {
            "version": 1,
            "steps": [
                {"id": f"step-{i}", "tool": "echo", "arguments": {"text": "x"}}
                for i in range(7)
            ],
        }
    ).encode()
    with pytest.raises(PlanError, match="invalid_plan"):
        # Parsing happens before any checkpoint or invocation.
        asyncio.run(bounded.start(raw, explicit_start=True))
    asyncio.run(bounded.close())
    store.close()


# PlanManager: real read-only dispatch, approval-gated writes and restart recovery.


class NoteInput(BaseModel):
    """A strict fixture write argument model without scope or authority fields."""

    model_config = ConfigDict(extra="forbid", strict=True)
    text: str


def plan_raw(*steps):
    return json.dumps(
        {
            "version": 1,
            "steps": [
                {"id": step_id, "tool": tool, "arguments": arguments}
                for step_id, tool, arguments in steps
            ],
        }
    ).encode()


def checkpoint_files(path):
    return sorted(item.name for item in path.iterdir() if item.suffix == ".json")


@pytest.fixture
def plan_store(tmp_path):
    state = tmp_path / "harness"
    state.mkdir(mode=0o700)
    store = PlanCheckpointStore(state / "plans")
    yield store, state / "plans"
    store.close()


class WriteFixture:
    """Record host write handler calls with the scope the host (not the plan) supplied."""

    def __init__(self):
        self.calls = []

    async def handler(self, owner, workspace, arguments):
        self.calls.append((owner, workspace, arguments))
        return json.dumps({"written": arguments["text"]}).encode()

    def tool(self, kind="file_overwrite"):
        return HostWriteTool("fixture.note", NoteInput, kind, self.handler)


def manager_for(source_workspace, plan_store, **options):
    catalog, spec, _, _ = source_workspace
    store, _ = plan_store
    return PlanManager(
        spec.owner_id, spec.workspace_id, store=store, catalog=catalog, **options
    )


def approve(approvals, owner, identifier):
    review = approvals.review(owner, identifier)
    approvals.decide(
        owner, identifier, "approve", review["scope_digest"], review["review_nonce"]
    )


@pytest.mark.asyncio
async def test_plan_manager_runs_real_read_only_workspace_steps(
    source_workspace, plan_store
):
    """Every catalogue read operation executes against the real root and returns evidence."""
    _, spec, _, _ = source_workspace
    manager = manager_for(source_workspace, plan_store)
    assert {tool.effect for tool in manager.tools} == {"read"}
    raw = plan_raw(
        ("discover", "workspace.discover", {}),
        ("inventory", "workspace.inventory", {}),
        ("read", "workspace.read", {"path": "src/main.py"}),
        ("search", "workspace.search", {"query": "Cedar"}),
        ("symbols", "workspace.symbols", {}),
    )
    result = await manager.start(raw)
    assert result["status"] == "complete"
    assert result["completed_steps"] == 5
    assert [row["step_id"] for row in result["outputs"]] == [
        "discover",
        "inventory",
        "read",
        "search",
        "symbols",
    ]
    for row in result["outputs"]:
        assert row["content_trust"] == "untrusted"
        assert row["result"]["content_trust"] == "untrusted"
        assert row["result"]["workspace_id"] == str(spec.workspace_id)
        assert len(row["sha256"]) == 64
    assert result["output_sha256"] == [row["sha256"] for row in result["outputs"]]
    by_id = {row["step_id"]: row["result"] for row in result["outputs"]}
    paths = {row["path"] for row in by_id["inventory"]["files"]}
    assert "src/main.py" in paths and ".env" not in paths
    assert by_id["read"]["lines"][1]["line_text"] == "class Cedar:"
    assert {row["name"] for row in by_id["symbols"]["hints"]} == {"Cedar", "greet"}
    assert "HIDDEN-CANARY" not in json.dumps(result)
    assert "OUTSIDE-CANARY" not in json.dumps(result)
    reference = parse_checkpoint(result["checkpoint"])
    assert str(reference.run_id) == result["run_id"]
    status = manager.status(reference.run_id)
    assert status["status"] == "complete"
    assert status["checkpoint"] == reference
    # A second plan on the same manager reuses the runner.
    again = await manager.start(plan_raw(("one", "workspace.inventory", {})))
    assert again["status"] == "complete" and again["run_id"] != result["run_id"]
    await manager.close()


@pytest.mark.parametrize(
    "step",
    [
        ("x", "workspace.read", {"path": "src/main.py", "root": "/"}),
        ("x", "workspace.inventory", {"owner_id": str(uuid4())}),
        ("x", "workspace.inventory", {"workspace_id": str(uuid4())}),
        ("x", "workspace.write", {"path": "a"}),
        ("x", "shell", {"command": "id"}),
    ],
)
@pytest.mark.asyncio
async def test_plan_cannot_carry_scope_or_unknown_tools(
    source_workspace, plan_store, step
):
    manager = manager_for(source_workspace, plan_store)
    with pytest.raises(Phase5Error, match="invalid_plan"):
        await manager.start(plan_raw(step))
    assert checkpoint_files(plan_store[1]) == []
    await manager.close()


@pytest.mark.asyncio
async def test_failed_read_step_is_reported_not_skipped(source_workspace, plan_store):
    manager = manager_for(source_workspace, plan_store)
    result = await manager.start(
        plan_raw(
            ("ok", "workspace.inventory", {}),
            ("hidden", "workspace.read", {"path": ".env"}),
            ("never", "workspace.inventory", {}),
        )
    )
    assert result["status"] == "failed"
    assert result["completed_steps"] == 1
    assert [row["step_id"] for row in result["outputs"]] == ["ok"]
    assert "HIDDEN-CANARY" not in json.dumps(result)
    await manager.close()


@pytest.mark.asyncio
async def test_read_step_runs_off_loop_and_joins_thread_on_cancel(
    source_workspace, plan_store, monkeypatch
):
    """Cancellation signals the cooperative stop event and waits for the worker thread."""
    entered, finished = threading.Event(), threading.Event()
    seen = {}

    def blocking(catalog, owner, workspace, operation, value, stop):
        seen["stop"] = stop
        entered.set()
        stop.wait(10)
        finished.set()
        raise RuntimeError("stopped")

    monkeypatch.setattr(phase5_planning, "build_snapshot", blocking)
    manager = manager_for(source_workspace, plan_store)
    task = asyncio.create_task(
        manager.start(plan_raw(("slow", "workspace.inventory", {})))
    )
    for _ in range(500):
        if entered.is_set():
            break
        # The loop keeps running while the read blocks in its worker thread.
        await asyncio.sleep(0.01)
    assert entered.is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert seen["stop"].is_set()
    assert finished.is_set()
    run_id = manager.runner.run_id
    assert manager.status(run_id)["status"] == "cancelled"
    await manager.close()


@pytest.mark.asyncio
async def test_plan_read_waits_for_shared_workspace_admission(
    source_workspace, plan_store, monkeypatch
):
    """A read never runs beside a held WorkspaceService admission; it fails busy instead."""
    built = []
    original = phase5_planning.build_snapshot

    def counting(*args):
        built.append(1)
        return original(*args)

    monkeypatch.setattr(phase5_planning, "build_snapshot", counting)
    monkeypatch.setattr(phase5_planning, "READ_ADMISSION_SECONDS", 0.05)
    admission = asyncio.Lock()
    await admission.acquire()
    manager = manager_for(source_workspace, plan_store, admission=admission)
    result = await manager.start(plan_raw(("one", "workspace.inventory", {})))
    assert result["status"] == "failed" and result["completed_steps"] == 0
    assert built == []
    admission.release()
    again = await manager.start(plan_raw(("two", "workspace.inventory", {})))
    assert again["status"] == "complete" and built == [1]
    # The read released the shared lock, so an HTTP workspace operation can run next.
    assert not admission.locked()
    await manager.close()


@pytest.mark.asyncio
async def test_checkpoints_survive_a_restart_and_stay_owner_bound(
    source_workspace, tmp_path
):
    catalog, spec, _, _ = source_workspace
    state = tmp_path / "harness"
    state.mkdir(mode=0o700)
    store = PlanCheckpointStore(state / "plans")
    manager = PlanManager(
        spec.owner_id, spec.workspace_id, store=store, catalog=catalog
    )
    result = await manager.start(plan_raw(("one", "workspace.inventory", {})))
    await manager.close()
    store.close()
    with pytest.raises(Phase5Error, match="closed"):
        manager.status(UUID(result["run_id"]))

    reopened = PlanCheckpointStore(state / "plans")
    recovered = PlanManager(
        spec.owner_id, spec.workspace_id, store=reopened, catalog=catalog
    )
    status = recovered.status(UUID(result["run_id"]))
    assert status["status"] == "complete"
    assert status["completed_steps"] == status["total_steps"] == 1
    assert status["checkpoint"] == parse_checkpoint(result["checkpoint"])
    for owner, workspace in (
        (uuid4(), spec.workspace_id),
        (spec.owner_id, uuid4()),
    ):
        other = PlanManager(owner, workspace, store=reopened, catalog=catalog)
        with pytest.raises(Phase5Error, match="not_found"):
            other.status(UUID(result["run_id"]))
    with pytest.raises(Phase5Error, match="not_found"):
        recovered.status(uuid4())
    await recovered.close()
    reopened.close()


@pytest.mark.asyncio
async def test_resume_refuses_another_workspace_checkpoint(
    source_workspace, plan_store
):
    catalog, spec, _, _ = source_workspace
    manager = manager_for(source_workspace, plan_store)
    raw = plan_raw(("one", "workspace.inventory", {}))
    result = await manager.start(raw)
    reference = parse_checkpoint(result["checkpoint"])
    other = PlanManager(spec.owner_id, uuid4(), store=plan_store[0], catalog=catalog)
    with pytest.raises(Phase5Error, match="stale"):
        await other.resume(raw, reference)
    with pytest.raises(Phase5Error, match="stale"):
        await manager.resume(raw, PlanCheckpoint(reference.run_id, 1, "0" * 64))
    await manager.close()
    await other.close()


@pytest.mark.asyncio
async def test_write_step_is_refused_without_an_approval_store(
    source_workspace, plan_store
):
    writes = WriteFixture()
    manager = manager_for(source_workspace, plan_store, write_tools=(writes.tool(),))
    with pytest.raises(Phase5Error, match="approval_unavailable") as error:
        await manager.start(plan_raw(("w", "fixture.note", {"text": "hi"})))
    assert error.value.status == 503
    assert writes.calls == []
    assert checkpoint_files(plan_store[1]) == []
    await manager.close()


@pytest.mark.asyncio
async def test_write_step_requires_an_exact_owner_approval(
    source_workspace, plan_store
):
    catalog, spec, _, _ = source_workspace
    approvals = ApprovalStore(catalog)
    writes = WriteFixture()
    manager = manager_for(
        source_workspace,
        plan_store,
        approval=approvals,
        write_tools=(writes.tool(),),
    )
    raw = plan_raw(
        ("look", "workspace.inventory", {}),
        ("w", "fixture.note", {"text": "hi"}),
    )
    # No approval named: refused before any checkpoint, nothing silently skipped.
    with pytest.raises(Phase5Error, match="approval_required") as error:
        await manager.start(raw)
    assert error.value.status == 409
    # Approvals may only name write steps of this plan.
    with pytest.raises(Phase5Error, match="invalid_approvals"):
        await manager.start(raw, approvals={"look": uuid4()})
    # A pending (undecided) request is not an approval.
    pending = UUID(manager.request_approval(raw, "w")["request_id"])
    with pytest.raises(Phase5Error, match="approval_required"):
        await manager.start(raw, approvals={"w": pending})
    # An approval for different arguments does not cover this step.
    other_raw = plan_raw(
        ("look", "workspace.inventory", {}),
        ("w", "fixture.note", {"text": "other"}),
    )
    other = UUID(manager.request_approval(other_raw, "w")["request_id"])
    approve(approvals, spec.owner_id, other)
    with pytest.raises(Phase5Error, match="approval_scope_changed"):
        await manager.start(raw, approvals={"w": other})
    # Another owner's identity never resolves the request.
    with pytest.raises(Phase5Error, match="approval_not_found"):
        await PlanManager(
            uuid4(),
            spec.workspace_id,
            store=plan_store[0],
            catalog=catalog,
            approval=approvals,
            write_tools=(writes.tool(),),
        ).start(raw, approvals={"w": pending})
    assert writes.calls == []
    assert checkpoint_files(plan_store[1]) == []

    approve(approvals, spec.owner_id, pending)
    review = approvals.review(spec.owner_id, pending)
    artifact = json.loads(review["artifact"])
    assert artifact["plan_sha256"] == hashlib.sha256(raw).hexdigest()
    assert artifact["step_id"] == "w" and artifact["tool"] == "fixture.note"
    result = await manager.start(raw, approvals={"w": pending})
    assert result["status"] == "complete"
    assert writes.calls == [(spec.owner_id, spec.workspace_id, {"text": "hi"})]
    assert approvals.review(spec.owner_id, pending)["state"] == "consumed"
    # The grant is one-shot.
    with pytest.raises(Phase5Error, match="approval_required"):
        await manager.start(raw, approvals={"w": pending})
    assert len(writes.calls) == 1
    await manager.close()
    approvals.close()


@pytest.mark.asyncio
async def test_read_only_plan_needs_no_approval_even_when_store_is_wired(
    source_workspace, plan_store
):
    catalog, _, _, _ = source_workspace
    approvals = ApprovalStore(catalog)
    manager = manager_for(source_workspace, plan_store, approval=approvals)
    result = await manager.start(plan_raw(("one", "workspace.inventory", {})))
    assert result["status"] == "complete"
    with pytest.raises(Phase5Error, match="not_write_step"):
        manager.request_approval(plan_raw(("one", "workspace.inventory", {})), "one")
    await manager.close()
    approvals.close()


@pytest.mark.asyncio
async def test_approval_expiring_before_the_write_step_refuses_it(
    source_workspace, plan_store
):
    """The pre-check is advisory; the step itself consumes the grant or does not run."""
    catalog, spec, _, _ = source_workspace
    now = [0.0]
    approvals = ApprovalStore(catalog, clock=lambda: now[0])
    writes = WriteFixture()
    manager = manager_for(
        source_workspace,
        plan_store,
        approval=approvals,
        write_tools=(writes.tool(),),
    )
    raw = plan_raw(("w", "fixture.note", {"text": "hi"}))
    identifier = UUID(manager.request_approval(raw, "w")["request_id"])
    approve(approvals, spec.owner_id, identifier)
    original = approvals.consume

    def late(*arguments):
        now[0] += 10_000
        return original(*arguments)

    approvals.consume = late
    result = await manager.start(raw, approvals={"w": identifier})
    assert result["status"] != "complete"
    assert result["completed_steps"] == 0
    assert writes.calls == []
    assert approvals.review(spec.owner_id, identifier)["state"] == "expired"
    await manager.close()
    approvals.close()


def test_host_write_tools_are_validated(source_workspace, plan_store):
    writes = WriteFixture()
    for tools in (
        (HostWriteTool("workspace.read", NoteInput, "file_overwrite", writes.handler),),
        (writes.tool(kind="plan_write"),),
        (writes.tool(), writes.tool()),
        (HostWriteTool("fixture.note", NoteInput, "file_overwrite", None),),
        ("fixture.note",),
    ):
        with pytest.raises(Phase5Error, match="invalid_write_tools"):
            manager_for(source_workspace, plan_store, write_tools=tools)
    with pytest.raises(Phase5Error, match="invalid_approval_store"):
        manager_for(source_workspace, plan_store, approval=object())
    manager = manager_for(source_workspace, plan_store)
    assert manager._tool_effect("unknown.tool") == "write"


def test_write_step_artifact_binds_plan_step_and_arguments():
    base = write_step_artifact("a" * 64, "w", "fixture.note", b'{"text":"hi"}')
    assert base != write_step_artifact("b" * 64, "w", "fixture.note", b'{"text":"hi"}')
    assert base != write_step_artifact("a" * 64, "v", "fixture.note", b'{"text":"hi"}')
    assert base != write_step_artifact("a" * 64, "w", "fixture.note", b'{"text":"x"}')
    assert json.loads(base)["arguments"] == {"text": "hi"}
