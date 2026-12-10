"""ADR-211 §10: the decision layer in /chat: branch table, fail-open, audit, meter, /status."""

import asyncio
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import routes
from apps.harness.decision_runtime import DecisionRuntime
from src.application.services import decision_layer as dl
from src.application.services.capability_router import Route
from src.application.services.decision_layer import Decision, SourceFact
from tests.test_context_routes import FakeLoop, FakeRegistry

FLAGS = (
    "ASSISTANT_DECISION_LAYER",
    "ASSISTANT_AGENT_ROUTER",
    "ASSISTANT_SKILL_CATALOG",
    "ASSISTANT_AGENT_TRANSFORM_TOOLS",
    "ASSISTANT_AGENT_CREATE_TOOLS",
)


@pytest.fixture(autouse=True)
def flags_off(monkeypatch):
    for name in FLAGS:
        monkeypatch.delenv(name, raising=False)


class StubRuntime(DecisionRuntime):
    """A ready runtime whose decide returns a fixed Decision (or None)."""

    def __init__(self, decision=None, state="ready"):
        super().__init__()
        self.state = state
        self.fixed = decision
        self.inputs = []

    async def decide(self, inp):
        self.inputs.append(inp)
        if self.state != "ready":
            return None, 0.0
        return self.fixed, 0.001


class Router:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def route(self, messages, *, groups, skill_rows=(), attachments=None, **kw):
        self.calls += 1
        return self.result


class Tools:
    ready = set()

    def creation_ready(self, name):
        return False


def fake_request(runtime=None, store=None):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                decision_runtime=runtime, code_runner=None, artifact_store=store
            )
        ),
        state=SimpleNamespace(),
    )


def run_turn(
    runtime, *, latest="vẽ một con rồng", inference=None, options=None, body=None
):
    service = SimpleNamespace(chat_tools=Tools(), inference=inference or Router(None))
    request = fake_request(runtime)
    body = body or SimpleNamespace(attachments=[], workspace_id=None, turn_tools=[])
    decision = asyncio.run(
        routes.turn_decision(
            service,
            request,
            uuid4(),
            body,
            [{"role": "user", "content": latest}],
            latest,
            options if options is not None else {},
        )
    )
    return decision, request, service


def test_not_ready_never_calls_the_router(monkeypatch, caplog):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    inference = Router((Route("image"), {}))
    for runtime in (
        StubRuntime(state="loading"),
        StubRuntime(state="unavailable"),
        None,
    ):
        with caplog.at_level(logging.INFO, logger=routes.LOGGER.name):
            decision, _, _ = run_turn(runtime, inference=inference)
        assert decision is None
    assert inference.calls == 0
    assert "agent_decision state=loading" in caplog.text
    assert "agent_decision state=unavailable" in caplog.text
    assert "agent_decision state=off" in caplog.text


def test_ready_decision_sets_the_route_and_meter(monkeypatch, caplog):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    runtime = StubRuntime(Decision(group="image", file_op="create", stage="knn"))
    meter = {}
    with caplog.at_level(logging.INFO, logger=routes.LOGGER.name):
        decision, request, _ = run_turn(runtime, options={"usage_meter": meter})
    assert decision.group == "image"
    assert request.state.agent_route == Route("image", False)
    assert request.state.agent_routed_skill is None
    assert meter["decider"]["stage"] == "knn" and meter["decider"]["router"] is False
    assert isinstance(meter["decider"]["ms"], int)
    line = next(
        r.getMessage() for r in caplog.records if "agent_decision" in r.getMessage()
    )
    assert "group=image" in line and "rồng" not in line


@pytest.mark.parametrize(
    "uncertain, router_on, asked",
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
        (False, False, False),
    ],
)
def test_router_only_for_uncertain_turns_with_the_router_flag(
    monkeypatch, uncertain, router_on, asked
):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    if router_on:
        monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    runtime = StubRuntime(Decision(stage="knn", uncertain=uncertain))
    inference = Router((Route("image"), {}))
    decision, request, _ = run_turn(runtime, inference=inference)
    assert inference.calls == (1 if asked else 0)
    assert decision.router_consulted is asked
    if asked:
        assert decision.group == "none" and decision.stage == "router"
        assert request.state.agent_route is None


def test_router_failure_keeps_the_knn_decision(monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")

    class Failing(Router):
        async def route(self, *args, **kwargs):
            self.calls += 1
            raise RuntimeError("x")

    runtime = StubRuntime(Decision(stage="knn", uncertain=True))
    decision, request, _ = run_turn(runtime, inference=Failing(None))
    assert decision.router_consulted and decision.group == "none"
    assert decision.stage == "knn"


def test_runtime_error_fails_open(monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")

    class Broken(StubRuntime):
        async def decide(self, inp):
            raise RuntimeError("boom")

    decision, request, _ = run_turn(Broken())
    assert decision is None and request.state.agent_route is None


def test_empty_message_never_decides(monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    runtime = StubRuntime(Decision(group="image"))
    assert run_turn(runtime, latest="   ")[0] is None and runtime.inputs == []


def test_decision_input_uses_the_production_heuristics(monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    runtime = StubRuntime(Decision())
    run_turn(runtime, latest="Ghi đè file nguồn giúp mình\n[Host: a]")
    inp = runtime.inputs[0]
    assert inp.text == "Ghi đè file nguồn giúp mình"
    assert inp.regex.overwrite is True and inp.groups[0] == "none"
    assert inp.sources == ()


def test_skill_decision_resolves_through_the_library(monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    runtime = StubRuntime(Decision(group="skill:a", stage="skill"))
    doc = object()
    view = SimpleNamespace(entry=lambda name: SimpleNamespace(scope="user", name=name))
    service = SimpleNamespace(
        chat_tools=Tools(),
        inference=Router(None),
        resolve_skill=lambda owner, workspace_id, scope, name: doc,
    )
    request = fake_request(runtime)
    monkeypatch.setattr(routes, "routed_skill", lambda *a: doc)
    asyncio.run(
        routes.turn_decision(
            service,
            request,
            uuid4(),
            SimpleNamespace(attachments=[], workspace_id=None, turn_tools=[]),
            [{"role": "user", "content": "x"}],
            "x",
            {},
            skill_view=view,
        )
    )
    assert request.state.agent_route.skill_name == "a"
    assert request.state.agent_routed_skill is doc


def test_router_skill_route_is_resolved_once(monkeypatch):
    # Arm h: turn_route already resolved the routed skill (R6); turn_decision reuses that
    # document instead of a second resolve and a second skill_routed audit line.
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    monkeypatch.setenv("ASSISTANT_AGENT_ROUTER", "1")
    resolved = []
    doc = object()

    def routed_skill(service, owner, body, skill_view, name):
        resolved.append(name)
        return doc

    monkeypatch.setattr(routes, "routed_skill", routed_skill)
    monkeypatch.setattr(
        dl,
        "apply_router",
        lambda decision, route, inp, tools: dl.replace(
            decision, group=route.group, stage="router", router_consulted=True
        ),
    )
    runtime = StubRuntime(Decision(stage="knn", uncertain=True))
    decision, request, _ = run_turn(runtime, inference=Router((Route("skill:a"), {})))
    assert decision.group == "skill:a" and resolved == ["a"]
    assert request.state.agent_routed_skill is doc
    # A decided skill the router did not resolve is still resolved once.
    resolved.clear()
    monkeypatch.delenv("ASSISTANT_AGENT_ROUTER")
    runtime = StubRuntime(Decision(group="skill:b", stage="skill"))
    decision, request, _ = run_turn(runtime)
    assert resolved == ["b"] and request.state.agent_routed_skill is doc


def test_agent_seconds_adds_the_decision_bound_only_when_on(monkeypatch):
    service = SimpleNamespace(chat_tools=None)
    off = routes.agent_seconds(service)
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    assert routes.agent_seconds(service) == pytest.approx(off + dl.DECISION_SECONDS)
    assert routes.DECISION_LAYER_SECONDS == dl.DECISION_SECONDS


def test_status_record(monkeypatch):
    app = SimpleNamespace(state=SimpleNamespace(decision_runtime=None))
    assert routes.decision_layer_status(app)["state"] == "off"
    assert routes.decision_layer_status(app)["enabled"] is False
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    app.state.decision_runtime = StubRuntime(state="loading")
    status = routes.decision_layer_status(app)
    assert status["enabled"] is True and status["state"] == "loading"
    assert set(status) == {"enabled", "state", "reason", "model", "bank"}


class Store:
    def __init__(self, names):
        self.names = names

    def get(self, owner, identifier, kind):
        name = self.names.get(str(identifier))
        if name is None:
            raise KeyError("absent")
        return {"id": str(identifier), "name": name}


def test_turn_file_sources_lists_kept_inline_and_artifacts():
    kept, artifact, missing = uuid4(), uuid4(), uuid4()
    store = Store({str(kept): "plan.DOCX", str(artifact): "out.xlsx"})
    body = SimpleNamespace(
        attachments=[
            SimpleNamespace(name="a.csv", file_id=None),
            SimpleNamespace(name="x", file_id=kept),
            SimpleNamespace(name="y", file_id=missing),
        ],
        turn_tools=[
            SimpleNamespace(message=0, calls=[SimpleNamespace(artifacts=[artifact])])
        ],
    )
    sources = routes.turn_file_sources(fake_request(store=store), "o", body)
    assert sources == (
        SourceFact("csv", "inline"),
        SourceFact("docx", "kept"),
        SourceFact("xlsx", "artifact"),
    )


def test_turn_file_sources_caps_and_needs_no_store():
    body = SimpleNamespace(
        attachments=[SimpleNamespace(name=f"{i}.txt", file_id=None) for i in range(12)],
        turn_tools=[],
    )
    sources = routes.turn_file_sources(fake_request(), "o", body)
    assert len(sources) == dl.MAX_SOURCES
    assert (
        routes.turn_file_sources(
            fake_request(), "o", SimpleNamespace(attachments=[], turn_tools=[])
        )
        == ()
    )


# --- run_agent_registry branch -----------------------------------------------------------------


class RecordingRegistry(FakeRegistry):
    kwargs = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        RecordingRegistry.kwargs.append(kwargs)


@pytest.fixture
def fakes(monkeypatch):
    monkeypatch.setattr(routes, "ToolRegistry", RecordingRegistry)
    monkeypatch.setattr(routes, "AgentLoop", FakeLoop)
    RecordingRegistry.kwargs.clear()
    FakeLoop.seen.clear()


def chat_service():
    return SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        skills=SimpleNamespace(catalog_for=lambda owner: []),
        profile="core",
        mcp_registry=None,
    )


def chat_body():
    return routes.ChatInput.model_validate(
        {"messages": [{"role": "user", "content": "sửa file này"}]}
    )


@pytest.mark.asyncio
async def test_flag_off_uses_the_router_path(fakes, monkeypatch):
    calls = []

    async def turn_route(*args, **kwargs):
        calls.append("route")
        return None

    async def turn_decision(*args, **kwargs):
        calls.append("decision")
        return None

    monkeypatch.setattr(routes, "turn_route", turn_route)
    monkeypatch.setattr(routes, "turn_decision", turn_decision)
    await routes.run_agent(
        chat_body(), "owner", chat_service(), {}, request=fake_request()
    )
    assert calls == ["route"]
    assert RecordingRegistry.kwargs[-1]["withheld_create"] == frozenset()
    assert RecordingRegistry.kwargs[-1]["route"] is None


@pytest.mark.asyncio
async def test_flag_on_uses_the_decision_and_withholds(fakes, monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")
    calls = []
    decided = Decision(
        group="edit_docx",
        file_op="edit",
        withheld_create=frozenset({"doc.create_docx"}),
        stage="rule",
    )

    async def turn_route(*args, **kwargs):
        calls.append("route")
        return None

    async def turn_decision(*args, **kwargs):
        calls.append("decision")
        return decided

    monkeypatch.setattr(routes, "turn_route", turn_route)
    monkeypatch.setattr(routes, "turn_decision", turn_decision)
    await routes.run_agent(
        chat_body(), "owner", chat_service(), {}, request=fake_request()
    )
    assert calls == ["decision"]
    kwargs = RecordingRegistry.kwargs[-1]
    assert kwargs["withheld_create"] == frozenset({"doc.create_docx"})
    assert kwargs["route"] == Route("edit_docx", False)


@pytest.mark.asyncio
async def test_flag_on_without_decision_is_regex_only(fakes, monkeypatch):
    monkeypatch.setenv("ASSISTANT_DECISION_LAYER", "1")

    async def turn_decision(*args, **kwargs):
        return None

    monkeypatch.setattr(routes, "turn_decision", turn_decision)
    await routes.run_agent(
        chat_body(), "owner", chat_service(), {}, request=fake_request()
    )
    kwargs = RecordingRegistry.kwargs[-1]
    assert kwargs["route"] is None and kwargs["withheld_create"] == frozenset()
