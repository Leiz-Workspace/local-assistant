"""Verify bounded Phase 5 planning, isolated sequential children and evidence compaction."""

import asyncio
import json

import pytest
from test_run_planner import plan, runner

from src.application.services.agent_loop import compact_tool_result
from src.application.services.phase5_planning import (
    BoundedPlanService,
    Phase5Error,
    SequentialSubAgents,
    image_generation_capability,
)
from src.application.services.run_planner import PlanError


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
