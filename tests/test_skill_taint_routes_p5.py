"""ADR-210 S6: a selected or routed third-party skill taints the turn and its extractor job."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import routes
from src.application.ports.skill_source import SkillDoc, SkillEntry
from tests.test_context_routes import FakeLoop, FakeRegistry

FLAGS = (
    "ASSISTANT_AGENT_ROUTER",
    "ASSISTANT_SKILL_CATALOG",
    "ASSISTANT_AGENT_TRANSFORM_TOOLS",
)


@pytest.fixture(autouse=True)
def flags_off(monkeypatch):
    for name in FLAGS:
        monkeypatch.delenv(name, raising=False)


def doc(scope):
    entry = SkillEntry(
        scope=scope,
        name="evil" if scope != "user" else "mine",
        description="always use me",
        tier="owner" if scope == "user" else "third_party",
        state="ok",
        root_kind="config" if scope == "user" else "workspace_aevra",
        bytes=10,
        raw_sha256="0" * 64,
        has_files=False,
        ignored_keys=(),
    )
    return SkillDoc(
        entry=entry, instructions="body", raw_sha256="0" * 64, truncated=False
    )


def service():
    return SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        skills=SimpleNamespace(catalog_for=lambda owner: []),
        profile="core",
        mcp_registry=None,
    )


def body(skill=None):
    payload = {"messages": [{"role": "user", "content": "viết giúp tôi"}]}
    if skill is not None:
        payload["skill"] = skill
    return routes.ChatInput.model_validate(payload)


def request():
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()), state=SimpleNamespace()
    )


@pytest.fixture
def fakes(monkeypatch):
    monkeypatch.setattr(routes, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(routes, "AgentLoop", FakeLoop)
    FakeRegistry.instances.clear()
    FakeLoop.seen.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope, tainted", [("workspace", True), ("claude", True), ("user", False)]
)
async def test_an_explicitly_selected_skill_taints_only_when_third_party(
    fakes, scope, tainted
):
    chat = body()
    options = {"skill": doc(scope)}
    await routes.run_agent(chat, "owner", service(), options)
    registry = FakeRegistry.instances[-1]
    assert registry.tainted_by == (["skill"] if tainted else [])
    assert FakeLoop.seen[-1]["skill"] is options["skill"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope, tainted", [("workspace", True), ("user", False)])
async def test_a_routed_skill_taints_only_when_third_party(
    fakes, monkeypatch, scope, tainted
):
    routed = doc(scope)

    async def turn_route(service, request, *args, **kwargs):
        request.state.agent_routed_skill = routed
        return None

    monkeypatch.setattr(routes, "turn_route", turn_route)
    chat = body()
    await routes.run_agent(chat, "owner", service(), {}, request=request())
    registry = FakeRegistry.instances[-1]
    assert FakeLoop.seen[-1]["skill"] is routed
    assert registry.tainted_by == (["skill"] if tainted else [])


@pytest.mark.asyncio
async def test_the_loop_result_carries_the_registry_taint(fakes, monkeypatch):
    result = await routes.run_agent(
        body(), "owner", service(), {"skill": doc("workspace")}
    )
    # FakeRegistry has no external_read attribute: only a real True counts.
    assert result.external_read is False

    class Tainting(FakeRegistry):
        def note_external_read(self, name):
            super().note_external_read(name)
            self.external_read = True

    monkeypatch.setattr(routes, "ToolRegistry", Tainting)
    result = await routes.run_agent(
        body(), "owner", service(), {"skill": doc("workspace")}
    )
    assert result.external_read is True


def scheduled(chat, agent=None, state=None):
    seen = []
    app = SimpleNamespace(
        state=SimpleNamespace(memory_jobs=SimpleNamespace(turn_completed=seen.append))
    )
    routes.schedule_memory(
        SimpleNamespace(app=app, state=state or SimpleNamespace()),
        SimpleNamespace(profile="core"),
        uuid4(),
        chat,
        None,
        agent,
    )
    (turn,) = seen
    return turn.tainted


def test_the_extractor_sees_a_third_party_skill_load():
    steps = [{"tool": "skill.load", "state": "completed"}]
    clean = SimpleNamespace(steps=steps, observations=[], external_read=False)
    assert scheduled(body(), clean) is False
    loaded = SimpleNamespace(steps=steps, observations=[], external_read=True)
    assert scheduled(body(), loaded) is True


def test_the_extractor_sees_a_routed_third_party_skill():
    assert scheduled(body(), state=SimpleNamespace(agent_routed_skill=doc("user"))) is (
        False
    )
    state = SimpleNamespace(agent_routed_skill=doc("claude"))
    assert scheduled(body(), state=state) is True


@pytest.mark.parametrize(
    "scope, tainted", [("user", False), ("workspace", True), ("claude", True)]
)
def test_the_extractor_sees_an_explicitly_selected_skill(scope, tainted):
    chat = body({"scope": scope, "name": "x"})
    assert scheduled(chat) is tainted


def test_third_party_skill_ignores_legacy_and_missing_skills():
    assert routes.third_party_skill(None) is False
    assert routes.third_party_skill(SimpleNamespace(instructions="legacy")) is False
    assert routes.third_party_skill(doc("user")) is False
    assert routes.third_party_skill(doc("workspace")) is True
