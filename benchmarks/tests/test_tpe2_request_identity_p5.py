"""TPE-2 decision requests stay byte-identical with every P5 component present and inert.

ADR-210 §11.1. The 700 cases of ``benchmarks/fixtures/tpe2_request_digests_p4.json`` (generated
from untouched origin/production code, never regenerated) are replayed with the P4
capabilities on, as in the P4 identity test, and on top of them:

- the skill library wired but empty, with ASSISTANT_SKILL_CATALOG=1;
- ASSISTANT_AGENT_TRANSFORM_TOOLS=1 with both transform tools ready and no attachment;
- ASSISTANT_AGENT_ROUTER=1 with a stub CORE router that answers {"group":"none"}, run through
  ``routes.turn_route`` (the production step-0 block) for every case;
- the capabilities-derived constants (whatever the modules hold now).

Three guards prove the check is not vacuous: one fixture skill with the catalog on changes
every case, a stub route "image" changes en-a-001, and a kept docx with a convert request
changes a synthetic case. Any digest change blocks merging.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.harness import routes
from apps.harness.inference import router_request
from benchmarks.scripts import tpe2_production_o2 as runner
from benchmarks.scripts import tpe2_request_digests as digests
from benchmarks.scripts.tpe2_router_replay import (
    READY_RUNNER,
    EmptyLibrary,
    inert_inputs,
    p5_registry,
    recorded_routes,
    replay,
)
from src.application.services.capability_router import Route, parse_route
from src.infrastructure.skill_library import skill_view

FLAGS = (
    "ASSISTANT_SKILL_CATALOG",
    "ASSISTANT_AGENT_TRANSFORM_TOOLS",
    "ASSISTANT_AGENT_ROUTER",
    # The runner's production catalog has every creation tool enabled and ready, so the
    # router enum lists them too (routes.router_groups reads these two flags).
    "ASSISTANT_AGENT_CREATE_TOOLS",
    "ASSISTANT_AGENT_IMAGE_TOOL",
)


class NoneRouter:
    """Stub CORE router: always {"group":"none","deliberate":false}; records each request."""

    def __init__(self, answer='{"group":"none","deliberate":false}'):
        self.answer = answer
        self.requests = 0

    async def route(self, messages, *, groups, skill_rows=(), attachments=None, **_):
        # The production router request is built, then answered without CORE.
        router_request(messages, groups, skill_rows)
        self.requests += 1
        return parse_route(self.answer, groups), {"prompt_n": 1, "cache_n": 0}


async def routed(case, history, inputs, router):
    """Run the production step-0 router block for one case; returns the route."""
    service = SimpleNamespace(
        chat_tools=runner._ReadyTools(frozenset(runner.CREATE_TOOLS.values())),
        inference=router,
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(code_runner=READY_RUNNER)),
        state=SimpleNamespace(),
    )
    latest = runner.prompt_for(case)
    return await routes.turn_route(
        service,
        request,
        runner.OWNER,
        SimpleNamespace(attachments=[], workspace_id=None),
        [*history, {"role": "user", "content": latest}],
        latest,
        {"now": digests.NOW},
        memory_store=object(),
        skill_view=inputs["skill_view"],
        transform_sources=inputs["transform_sources"],
    )


def routes_for(cases, router, inputs=None):
    """The production route of every case (computed before the oracle loop runs)."""

    async def run():
        out = {}
        for case in cases:
            history = runner.CONTEXT_HISTORY.get(case.case_id, [])
            given = inert_inputs(case) if inputs is None else inputs
            out[case.case_id] = await routed(case, history, given, router)
        return out

    return asyncio.run(run())


@pytest.fixture(autouse=True)
def every_flag_on(monkeypatch):
    for name in FLAGS:
        monkeypatch.setenv(name, "1")


@pytest.fixture(scope="module")
def recorded():
    return json.loads(digests.FIXTURE.read_text(encoding="utf-8"))["cases"]


def test_every_decision_request_is_identical_with_p5_present_and_inert(recorded):
    router = NoneRouter()
    routed_cases = routes_for(digests.all_cases(), router)
    assert set(routed_cases.values()) == {Route("none", False)}
    computed = asyncio.run(
        digests.compute(
            lambda case, history: p5_registry(
                case, history, route=routed_cases[case.case_id]
            ),
            options={"skill_catalog": ()},
        )
    )
    assert len(computed) == 700
    assert sum(len(item["steps"]) for item in computed.values()) == 1440
    # The router ran for every case (R14) and never changed a decision request.
    assert router.requests == 700
    changed = sorted(c for c, item in recorded.items() if computed.get(c) != item)
    assert changed == []


def test_guard_one_fixture_skill_with_the_catalog_on_changes_every_case(recorded):
    source = runner.RecordedSkillSource()
    one = source.all_entries[:1]

    class OneSkill(EmptyLibrary):
        def entries(self, owner, workspace_id):
            return one

        def get(self, owner, workspace_id, scope, name):
            return source.get(owner, workspace_id, scope, name)

    library = OneSkill()
    view = skill_view(one, source=library)
    assert view.names == (one[0].name,)
    computed = asyncio.run(
        digests.compute(
            lambda case, history: p5_registry(
                case, history, inputs=inert_inputs(case, library)
            ),
            options={"skill_catalog": view.catalog},
        )
    )
    same = sorted(
        c for c, item in recorded.items() if computed[c]["steps"][0] == item["steps"][0]
    )
    assert same == []


def test_guard_a_route_image_changes_en_a_001(recorded):
    case = next(item for item in digests.all_cases() if item.case_id == "en-a-001")
    router = NoneRouter('{"group":"image","deliberate":false}')
    route = routes_for([case], router)[case.case_id]
    assert route == Route("image")
    forced = asyncio.run(
        digests.case_digests(
            case, lambda case, history: p5_registry(case, history, route=route)
        )
    )
    assert router.requests == 1
    assert forced["steps"][0] != recorded["en-a-001"]["steps"][0]
    # The stub route itself, without the router block, changes it the same way.
    direct = asyncio.run(
        digests.case_digests(
            case, lambda case, history: p5_registry(case, history, route=Route("image"))
        )
    )
    assert direct["steps"][0] == forced["steps"][0]


def test_guard_a_kept_docx_with_a_convert_request_changes_a_synthetic_case(recorded):
    base = next(item for item in digests.all_cases() if item.case_id == "en-a-001")
    file_id, name = runner.P5_SOURCES["docx"]
    sources = ({"id": file_id, "name": name, "suffix": "docx"},)
    case = runner.Case(
        "en-a-001", "en", base.stratum, "Convert the attached Word file to PDF.", ()
    )
    inputs = inert_inputs(case, sources=sources)
    assert inputs["transform_intent"] is not None
    registry = p5_registry(case, [], inputs=inputs)
    assert "file.convert" in {item["name"] for item in registry.catalog()}
    synthetic = asyncio.run(
        digests.case_digests(
            case, lambda case, history: p5_registry(case, history, inputs=inputs)
        )
    )
    control = asyncio.run(
        digests.case_digests(case, lambda case, history: p5_registry(case, history))
    )
    assert synthetic["steps"][0] != control["steps"][0]


def test_router_failures_leave_the_request_unchanged(recorded):
    case = next(item for item in digests.all_cases() if item.case_id == "en-a-001")
    for answer in ("not json", '{"group":"web","deliberate":false}'):
        router = NoneRouter(answer)
        route = routes_for([case], router)[case.case_id]
        assert route is None
        result = asyncio.run(
            digests.case_digests(
                case, lambda case, history: p5_registry(case, history, route=route)
            )
        )
        assert result == recorded["en-a-001"]


def test_the_p4_fixture_is_never_regenerated_here():
    record = json.loads(digests.FIXTURE.read_text(encoding="utf-8"))
    assert record["source"].startswith("origin/production")
    assert digests.FIXTURE.name == "tpe2_request_digests_p4.json"


def test_router_replay_lists_exactly_the_cases_a_route_changes():
    # A runner result shape: en-a-001 routed to image, one "none", one failed route.
    record = {
        "rows": [
            {"case_id": "en-a-001", "router_group": "image", "router_deliberate": True},
            {"case_id": "vi-a-001", "router_group": "none", "router_deliberate": False},
            {"case_id": "en-n-001", "router_group": None, "router_deliberate": None},
            {"case_id": "vi-nl-001", "router_group": "image"},
        ]
    }
    routes = recorded_routes(record)
    assert set(routes) == {"en-a-001", "vi-a-001", "en-n-001"}
    report = asyncio.run(replay(routes))
    assert report["cases"] == 700
    assert [item["case_id"] for item in report["changed"]] == ["en-a-001"]
    assert report["changed_by_group"] == {"image": 1}
    # A raw answer outside the case's enum is no route, as in production.
    raw = recorded_routes(
        {"routes": {"en-a-001": '{"group":"web","deliberate":false}'}}
    )
    assert raw == {"en-a-001": None}
    assert asyncio.run(replay(raw))["changed"] == []
