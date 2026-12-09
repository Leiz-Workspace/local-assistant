"""ADR-209 §11: workspace tools in chat, offered only for an owned workspace and a code question."""

import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.api.services.workspace_tools import WorkspaceToolRun
from apps.harness import routes
from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services.tool_registry import (
    ARGS_SCHEMAS,
    WORKSPACE_DESCRIPTIONS,
    WORKSPACE_TOOLS,
    ToolRegistry,
)
from src.application.services.workspace_intent import workspace_intent
from src.application.services.workspace_policy import WorkspaceAccessError

OWNER = UUID("00000000-0000-0000-0000-0000000000a1")
OTHER = UUID("00000000-0000-0000-0000-0000000000a2")
SPACE = UUID("00000000-0000-0000-0000-0000000000b1")
QUESTION = "Hàm parse_args trong repo làm gì?"


@pytest.mark.parametrize(
    "text",
    [
        "Trong repo này có những tệp nào?",
        "codebase dùng framework gì",
        "Đọc apps/harness/routes.py giúp mình",
        "mã nguồn xử lý đăng nhập ở đâu",
        "Hàm parse_args làm gì?",
        "class FooBar được định nghĩa ở đâu",
        "method load() trả về gì",
        "function `main` gọi gì",
        "Tìm trong dự án chỗ gọi API",
    ],
)
def test_intent_positive(text):
    assert workspace_intent(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Hàm số bậc hai là gì?",
        "y is a function of x",
        "class A in school",
        "Python là gì?",
        "Viết cho mình một bài thơ",
        "",
        None,
    ],
)
def test_intent_negative(text):
    assert workspace_intent(text) is False


def test_every_tpe2_runner_prompt_is_false():
    cases = runner.select_cases(
        runner.STRATA + runner.CREATE_STRATA + runner.EXTRA_STRATA
    )
    assert len(cases) == 700
    assert [c.case_id for c in cases if workspace_intent(runner.prompt_for(c))] == []


def service_for(owner=OWNER, authorized=True, workspace=True):
    spec = SimpleNamespace(owner_id=owner, workspace_id=SPACE)
    service_workspace = (
        SimpleNamespace(catalog=SimpleNamespace(specifications=[spec]))
        if workspace
        else None
    )
    return SimpleNamespace(workspace=service_workspace, tools_authorized=authorized)


def body_for(workspace_id=SPACE, text=QUESTION):
    return routes.ChatInput(
        messages=[{"role": "user", "content": text}], workspace_id=workspace_id
    )


REQUEST = SimpleNamespace()


def test_offered_for_an_owned_workspace_and_a_code_question():
    run = routes.workspace_tools_for(
        REQUEST, service_for(), OWNER, body_for(), QUESTION
    )
    assert isinstance(run, WorkspaceToolRun)
    assert (run.scope.owner_id, run.scope.workspace_id) == (OWNER, SPACE)


@pytest.mark.parametrize(
    "case",
    ["no-request", "no-workspace", "not-authorized", "no-id", "foreign", "no-intent"],
)
def test_not_offered(case):
    service = service_for(
        owner=OTHER if case == "foreign" else OWNER,
        authorized=case != "not-authorized",
        workspace=case != "no-workspace",
    )
    body = body_for(None if case == "no-id" else SPACE)
    latest = "Viết một bài thơ" if case == "no-intent" else QUESTION
    request = None if case == "no-request" else REQUEST
    assert routes.workspace_tools_for(request, service, OWNER, body, latest) is None


class Run:
    def __init__(self, error=None):
        self.error, self.calls, self.closed = error, [], False

    async def execute(self, raw):
        self.calls.append(json.loads(raw))
        if self.error is not None:
            raise self.error
        return b'{"data":{"files":["a.py"]}}'

    async def close(self):
        self.closed = True


class Tools:
    def creation_ready(self, name):
        return False


def registry(run):
    return ToolRegistry(Tools(), OWNER, workspace_tools=run)


def test_catalog_entries_beyond_the_cap():
    plain = [item["name"] for item in registry(None).catalog()]
    catalog = registry(Run()).catalog()
    listed = [item["name"] for item in catalog]
    assert not set(WORKSPACE_TOOLS) & set(plain)
    assert listed[-3:] == list(WORKSPACE_TOOLS)
    for item in catalog[-3:]:
        assert item["effect"] == "R"
        assert item["description"] == WORKSPACE_DESCRIPTIONS[item["name"]]


@pytest.mark.asyncio
async def test_executes_through_the_run_without_a_workspace_id():
    run = Run()
    result = await registry(run).execute("workspace.search", {"query": "parse_args"})
    assert run.calls == [
        {"name": "workspace.search", "arguments": {"query": "parse_args"}}
    ]
    assert "a.py" in result.text


@pytest.mark.asyncio
async def test_access_errors_become_finite_codes():
    run = Run(WorkspaceAccessError("workspace_path_invalid", 422))
    spec = registry(run).get("workspace.read")
    with pytest.raises(RuntimeError) as caught:
        await spec.handler({"path": "../etc/passwd"})
    assert caught.value.code == "workspace_path_invalid"


@pytest.mark.asyncio
async def test_bad_args_are_refused():
    spec = registry(Run()).get("workspace.inventory")
    with pytest.raises(ValueError):
        await spec.handler(["x"])


def test_args_schemas_exist():
    assert all(name in ARGS_SCHEMAS for name in WORKSPACE_TOOLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["returns", "raises"])
async def test_run_is_closed_at_turn_end(monkeypatch, outcome):
    run = Run()
    monkeypatch.setattr(routes, "workspace_tools_for", lambda *args: run)

    async def fake(*args, **kwargs):
        assert kwargs["workspace_run"] is run
        if outcome == "raises":
            raise routes.HarnessError("agent_timeout", 504)
        return "done"

    monkeypatch.setattr(routes, "run_agent_registry", fake)
    service = SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        mcp_registry=None,
    )
    body = body_for()
    if outcome == "raises":
        with pytest.raises(routes.HarnessError):
            await routes.run_agent(body, OWNER, service, {})
    else:
        assert await routes.run_agent(body, OWNER, service, {}) == "done"
    assert run.closed is True


@pytest.mark.asyncio
async def test_real_run_rejects_calls_after_close():
    class Workspace:
        catalog = SimpleNamespace(specifications=())

    run = WorkspaceToolRun(Workspace(), OWNER, SPACE)
    await run.close()
    spec = registry(run).get("workspace.inventory")
    with pytest.raises(RuntimeError) as caught:
        await spec.handler({})
    assert caught.value.code == "tool_run_closed"
