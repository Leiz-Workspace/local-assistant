"""TPE-2 decision requests stay byte-identical with the P5.1 decision layer present and inert.

ADR-211 §11.1. The 700 cases of ``benchmarks/fixtures/tpe2_request_digests_p4.json`` (never
regenerated) are replayed with the P4 and P5 capabilities on, as in the P5 identity test:

- ASSISTANT_DECISION_LAYER off: 700/700 equal;
- the flag on with a ready runtime whose decision is group "none", nothing withheld and no
  deliberate flag, run through ``routes.turn_decision`` (the production block) for every
  case: 700/700 equal;
- guards: a "document:pdf" decision changes en-a-001; withholding doc.create_docx changes a
  C case; a loading runtime gives exactly the flag-off requests.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.harness import routes
from apps.harness.decision_runtime import DecisionRuntime
from benchmarks.scripts import tpe2_production_o2 as runner
from benchmarks.scripts import tpe2_request_digests as digests
from benchmarks.scripts.tpe2_router_replay import READY_RUNNER, inert_inputs
from src.application.services.code_intent import code_intent
from src.application.services.decision_layer import Decision

FLAGS = (
    "ASSISTANT_SKILL_CATALOG",
    "ASSISTANT_AGENT_TRANSFORM_TOOLS",
    "ASSISTANT_AGENT_ROUTER",
    "ASSISTANT_AGENT_CREATE_TOOLS",
    "ASSISTANT_AGENT_IMAGE_TOOL",
)


class FixedRuntime(DecisionRuntime):
    """A runtime in a given state whose decision is fixed; counts the decided turns."""

    def __init__(self, decision=None, state="ready"):
        super().__init__()
        self.state = state
        self.fixed = decision or Decision()
        self.turns = 0

    async def decide(self, inp):
        if self.state != "ready":
            return None, 0.0
        self.turns += 1
        return self.fixed, 0.001


class NoRouter:
    def __init__(self):
        self.requests = 0

    async def route(self, *args, **kwargs):
        self.requests += 1
        raise AssertionError("the router is never asked on a certain turn")


def p51_registry(case, history, *, route=None, withheld=frozenset()):
    """The runner registry of one case (P4 capabilities, inert P5 inputs) and a decision."""
    registry = runner.case_registry(
        case,
        history=history,
        p5_inputs=inert_inputs(case),
        route=route,
        withheld_create=withheld,
    )
    creation = getattr(registry, "creation", None)
    registry.code_runner = READY_RUNNER
    registry.code_requested = registry.code_requested or code_intent(
        runner.prompt_for(case),
        creating=bool(getattr(creation, "requested", None)),
    )
    registry.rag_scope = ()
    registry.workspace_tools = None
    registry._specs = registry._build()
    return registry


async def decided(case, history, runtime, router):
    service = SimpleNamespace(
        chat_tools=runner._ReadyTools(frozenset(runner.CREATE_TOOLS.values())),
        inference=router,
    )
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                code_runner=READY_RUNNER, decision_runtime=runtime, artifact_store=None
            )
        ),
        state=SimpleNamespace(),
    )
    latest = runner.prompt_for(case)
    inputs = inert_inputs(case)
    return await routes.turn_decision(
        service,
        request,
        runner.OWNER,
        SimpleNamespace(attachments=[], workspace_id=None, turn_tools=[]),
        [*history, {"role": "user", "content": latest}],
        latest,
        {"now": digests.NOW},
        memory_store=object(),
        skill_view=inputs["skill_view"],
        transform_sources=inputs["transform_sources"],
    )


def decisions_for(cases, runtime, router):
    async def run():
        out = {}
        for case in cases:
            history = runner.CONTEXT_HISTORY.get(case.case_id, [])
            out[case.case_id] = await decided(case, history, runtime, router)
        return out

    return asyncio.run(run())


@pytest.fixture(autouse=True)
def every_flag_on(monkeypatch):
    for name in FLAGS:
        monkeypatch.setenv(name, "1")
    monkeypatch.delenv("ASSISTANT_DECISION_LAYER", raising=False)


@pytest.fixture(scope="module")
def recorded():
    return json.loads(digests.FIXTURE.read_text(encoding="utf-8"))["cases"]


def from_decisions(made):
    def factory(case, history):
        decision = made.get(case.case_id)
        return p51_registry(
            case,
            history,
            route=decision.route() if decision is not None else None,
            withheld=decision.withheld_create if decision is not None else frozenset(),
        )

    return factory


def test_flag_off_is_identical(recorded):
    computed = asyncio.run(
        digests.compute(lambda case, history: p51_registry(case, history))
    )
    assert len(computed) == 700
    changed = sorted(c for c, item in recorded.items() if computed.get(c) != item)
    assert changed == []


def test_flag_on_with_an_inert_decision_is_identical(recorded, monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    runtime, router = FixedRuntime(), NoRouter()
    made = decisions_for(digests.all_cases(), runtime, router)
    assert runtime.turns == 700 and router.requests == 0
    assert {d.group for d in made.values()} == {"none"}
    computed = asyncio.run(digests.compute(from_decisions(made)))
    assert len(computed) == 700
    assert sum(len(item["steps"]) for item in computed.values()) == 1440
    changed = sorted(c for c, item in recorded.items() if computed.get(c) != item)
    assert changed == []


def test_guard_a_pdf_decision_changes_en_a_001(recorded, monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    case = next(item for item in digests.all_cases() if item.case_id == "en-a-001")
    runtime = FixedRuntime(
        Decision(group="document:pdf", file_op="create", stage="knn")
    )
    made = decisions_for([case], runtime, NoRouter())
    forced = asyncio.run(digests.case_digests(case, from_decisions(made)))
    assert forced["steps"][0] != recorded["en-a-001"]["steps"][0]


def test_guard_withholding_docx_changes_a_c_case(recorded):
    case = next(
        item
        for item in digests.all_cases()
        if item.stratum == "C" and "doc.create_docx" in item.oracle_tools
    )
    forced = asyncio.run(
        digests.case_digests(
            case,
            lambda case, history: p51_registry(
                case, history, withheld=frozenset({"doc.create_docx"})
            ),
        )
    )
    assert forced["steps"][0] != recorded[case.case_id]["steps"][0]


def test_guard_a_loading_runtime_equals_flag_off(recorded, monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    runtime = FixedRuntime(Decision(group="image"), state="loading")
    cases = [c for c in digests.all_cases() if c.case_id in {"en-a-001", "vi-g-001"}]
    made = decisions_for(cases, runtime, NoRouter())
    assert set(made.values()) == {None}
    for case in cases:
        result = asyncio.run(digests.case_digests(case, from_decisions(made)))
        assert result == recorded[case.case_id]
