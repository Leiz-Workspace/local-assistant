"""Verify the native connector registry core with a fake connector (P8 8.2b, ADR-213 §3)."""

import asyncio
import dataclasses
import gc
import json
import warnings
from types import MappingProxyType, SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict, Field

from src.application.services.agent_loop import (
    FAILED_ACTION,
    FAILED_CREATION,
    AgentError,
    AgentLoop,
    effective_effect,
    failed_text,
)
from src.application.services import capabilities
from src.application.services.connectors import (
    RESERVED_IDS,
    ConnectorError,
    ConnectorManifest,
    ConnectorTool,
    network_tainting,
    signaled,
)
from src.application.services.mcp_adapter import schema_digest
from src.application.services.tool_registry import (
    EXTRA_ITEMS,
    MAX_CONNECTOR_TOOLS,
    ToolRegistry,
)
from tests.test_agent_create_tools import ReadyTools, Scripted, answer, call


class QueryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=200)


class FileArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    file_id: str = Field(min_length=1, max_length=128)


class DraftArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    to: str = Field(min_length=3, max_length=254)
    body: str = Field(min_length=1, max_length=2000)


class LimitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=5, ge=1, le=20)


def tool(name, model, effect="R", keywords=(), description=None):
    return ConnectorTool(
        name,
        name.rsplit(".", 1)[1],
        effect,
        description or f"Host-written description of {name}.",
        model,
        schema_digest(model),
        keywords if type(keywords) is list else tuple(keywords),
    )


TOOLS = (
    tool("google.drive.search", QueryArgs, keywords=("tìm trên drive",)),
    tool("google.drive.read", FileArgs),
    tool("google.gmail.search", QueryArgs, keywords=("gmail",)),
    tool("google.sheets.read", FileArgs),
    tool("google.gmail.draft", DraftArgs, effect="A", keywords=("soạn thư",)),
)


def manifest(owner=None, tools=TOOLS, **overrides):
    fields = dict(
        connector_id="google",
        owner_id=owner or uuid4(),
        base_urls=("https://www.googleapis.com",),
        scopes=("https://www.googleapis.com/auth/drive.readonly",),
        tools=tools,
    )
    fields.update(overrides)
    return ConnectorManifest(**fields)


class FakeTurn:
    """One turn instance: records calls and closes; never touches the network."""

    def __init__(self, manifest, *, fail=None):
        self.bindings = {item.name: item for item in manifest.tools}
        self.calls, self.closed, self.fail = [], 0, fail

    def catalog(self):
        return tuple(
            {"name": item.name, "effect": item.effect, "description": item.description}
            for item in self.bindings.values()
        )

    async def execute(self, owner, name, arguments):
        self.calls.append((owner, name, arguments))
        if self.fail is not None:
            raise ConnectorError(self.fail)
        return SimpleNamespace(text=f"fake result of {name}")

    async def close(self):
        self.closed += 1


class FakeConnectorRuntime:
    """A connector runtime over one manifest; ``available`` reads a flag only."""

    def __init__(self, manifest, *, ready=True, refuse=None, fail=None):
        self.manifest, self.ready, self.refuse, self.fail = (
            manifest,
            ready,
            refuse,
            fail,
        )
        self.turns = []

    def available(self):
        return self.ready

    def turn(self, owner):
        if self.refuse is not None:
            raise ConnectorError(self.refuse)
        turn = FakeTurn(self.manifest, fail=self.fail)
        self.turns.append(turn)
        return turn


def names(registry):
    return [item["name"] for item in registry.catalog()]


# --- (3) manifest and tool validation --------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        # ADR-213 §19: W and X are effects a tool may have; anything else is refused.
        lambda: tool("google.drive.write", QueryArgs, effect="M"),
        lambda: tool("google.gmail.send", QueryArgs, effect="C"),
        lambda: tool("google.gmail.send", QueryArgs, effect="w"),
        lambda: tool("Google.drive.search", QueryArgs),
        lambda: tool("google.drive", QueryArgs),
        lambda: tool("mcp.drive.search.more", QueryArgs),
        lambda: tool("google.drive.search", QueryArgs, description="x" * 513),
        lambda: tool("google.drive.search", QueryArgs, description="  "),
        lambda: tool("google.drive.search", QueryArgs, keywords=("x",)),
        lambda: tool("google.drive.search", QueryArgs, keywords=["gmail"]),
        lambda: tool("google.drive.search", QueryArgs, keywords=("aa", "aa")),
        lambda: tool(
            "google.drive.search", QueryArgs, keywords=tuple(f"k{n}" for n in range(9))
        ),
        lambda: tool("google.drive.search", QueryArgs, description=5),
        # The mcp prefix and the built-in groups are never a connector tool's first part.
        lambda: tool("mcp.git.status", QueryArgs),
        lambda: tool("file.drive.read", QueryArgs),
        lambda: tool("knowledge.drive.search", QueryArgs),
        lambda: tool("doc.drive.read", QueryArgs),
        lambda: ConnectorTool(
            "google.drive.search",
            "other",
            "R",
            "x",
            QueryArgs,
            schema_digest(QueryArgs),
        ),
        lambda: ConnectorTool(
            "google.drive.search", "search", "R", "x", QueryArgs, "0" * 64
        ),
        lambda: ConnectorTool(
            "google.drive.search", "search", "R", "x", dict, schema_digest(QueryArgs)
        ),
    ],
)
def test_a_tool_outside_the_closed_shape_is_refused(build):
    with pytest.raises(ValueError) as refused:
        build()
    assert str(refused.value) == "invalid_connector_tool"


def test_a_512_byte_description_is_accepted():
    assert tool("google.drive.search", QueryArgs, description="x" * 512)


@pytest.mark.parametrize(
    "overrides",
    [
        dict(tools=(TOOLS[0], TOOLS[0])),
        dict(tools=()),
        dict(tools=tuple(tool(f"google.drive.op{n}", QueryArgs) for n in range(33))),
        dict(connector_id="Google"),
        dict(connector_id="mcp"),
        dict(connector_id="microsoft"),
        dict(owner_id="not-a-uuid"),
        dict(base_urls=()),
        dict(base_urls=("http://www.googleapis.com",)),
        dict(base_urls=("https://user@www.googleapis.com",)),
        dict(base_urls=("https://www.googleapis.com/?q=1",)),
        dict(base_urls=["https://www.googleapis.com"]),
        dict(base_urls=tuple(f"https://h{n}.googleapis.com" for n in range(9))),
        dict(base_urls=("https://www.googleapis.com",) * 2),
        dict(base_urls=("https://www.googleapis.com:8443",)),
        dict(base_urls=("https://www.googleapis.com#x",)),
        dict(base_urls=("https://www.googleapis.com/%2e%2e",)),
        dict(scopes=("",)),
        dict(scopes=(" drive",)),
        dict(scopes=("x" * 257,)),
        dict(tools=(TOOLS[0], "google.drive.read")),
        dict(scopes=("a",) * 9),
        dict(scopes=("dup", "dup")),
        dict(tools=[TOOLS[0]]),
    ],
)
def test_a_manifest_outside_the_closed_shape_is_refused(overrides):
    with pytest.raises(ValueError) as refused:
        manifest(**overrides)
    assert str(refused.value) == "invalid_connector_manifest"


def test_the_shape_limits_accept_their_boundaries():
    plan = manifest(
        base_urls=tuple(f"https://h{n}.googleapis.com:443" for n in range(8)),
        scopes=("x" * 256,) + tuple(f"s{n}" for n in range(7)),
    )
    assert len(plan.base_urls) == 8 and len(plan.scopes) == 8
    # 32 tools: the Google connector has 23 with every opt-in on (ADR-213 §19).
    assert (
        len(
            manifest(
                tools=tuple(tool(f"google.drive.op{n}", QueryArgs) for n in range(32))
            ).tools
        )
        == 32
    )
    for effect in ("W", "X"):
        assert tool("google.drive.change", QueryArgs, effect=effect).effect == effect
    assert tool(
        "google.drive.search", QueryArgs, keywords=tuple(f"k{n}" for n in range(8))
    )


def test_every_built_in_tool_group_is_reserved():
    groups = {name.split(".", 1)[0] for name in capabilities.names()}
    assert groups | {"mcp"} <= RESERVED_IDS
    for group in sorted(RESERVED_IDS):
        with pytest.raises(ValueError):
            tool(f"{group}.drive.search", QueryArgs)


def test_unknown_connector_codes_read_as_unavailable():
    assert ConnectorError("connector_disabled").code == "connector_disabled"
    assert ConnectorError("token=abc").code == "connector_unavailable"
    assert str(ConnectorError("anything")) == "connector_unavailable"


# --- signals -----------------------------------------------------------------------------------


def test_signals_need_a_service_phrase_a_keyword_or_a_google_link():
    plan = manifest()
    assert signaled(plan, "Mấy giờ rồi?", 3) == ()
    # A bare operation word or the connector id never signals.
    assert signaled(plan, "search the web for google news", 3) == ()
    assert signaled(plan, "Tìm trên Google Drive báo cáo quý", 3) == (
        "google.drive.search",
        "google.drive.read",
    )
    # An own keyword or "<service> <operation>" comes before the service's other tools.
    assert signaled(plan, "gmail search hóa đơn, rồi xem google drive", 2) == (
        "google.gmail.search",
        "google.drive.search",
    )
    # A docs.google.com link naming its editor signals that editor first, then Drive.
    assert signaled(
        plan, "đọc https://docs.google.com/spreadsheets/d/abc/edit giúp mình", 3
    ) == ("google.sheets.read", "google.drive.search", "google.drive.read")
    assert signaled(plan, "docs.google.com/spreadsheets/d/abc", 1) == (
        "google.sheets.read",
    )
    # A docs.google.com link without a known editor segment signals every editor service.
    assert signaled(plan, "https://docs.google.com/a/x.com/d/abc", 3) == (
        "google.drive.search",
        "google.drive.read",
        "google.sheets.read",
    )
    assert signaled(plan, "drive.google.com/file/d/xyz", 3) == (
        "google.drive.search",
        "google.drive.read",
    )
    assert signaled(plan, "https://sheets.google.com/abc", 3) == ("google.sheets.read",)
    # An own keyword alone signals its tool, without the service phrase.
    assert signaled(plan, "tìm trên drive báo cáo", 3) == ("google.drive.search",)
    # Look-alike hosts never signal.
    assert signaled(plan, "https://docs.google.com.evil.example/x", 3) == ()
    assert signaled(plan, "https://mydocs.google.com/x", 3) == ()
    assert signaled(plan, "https://evil.docs.google.com/x", 3) == ()
    assert signaled(plan, "https://a-docs.google.com/x", 3) == ()
    assert signaled(plan, "google drive", 0) == ()
    assert signaled(None, "google drive", 3) == ()


def test_network_tainting_names():
    # Every Google service returns content other people can author (ADR-213 §17).
    for name in (
        "google.gmail.search",
        "google.drive.read",
        "google.docs.read",
        "google.sheets.read",
        "google.slides.read",
        "google.calendar.list",
    ):
        assert network_tainting(name), name
    assert not network_tainting("google.docsx.read")
    assert not network_tainting("mcp.git.status")
    assert not network_tainting(None)


# --- (1) byte identity and (6) availability at the registry ----------------------------------


def test_without_names_the_catalog_is_byte_identical_to_no_connector():
    owner = uuid4()
    turn = FakeTurn(manifest(owner))
    plain = ToolRegistry(ReadyTools(), owner).catalog()
    for registry in (
        ToolRegistry(ReadyTools(), owner, connectors=turn, connector_names=()),
        ToolRegistry(ReadyTools(), owner, connectors=None, connector_names=()),
        ToolRegistry(
            ReadyTools(), owner, connectors=object(), connector_names=(TOOLS[0].name,)
        ),
    ):
        assert json.dumps(registry.catalog(), sort_keys=True) == json.dumps(
            plain, sort_keys=True
        )
    assert turn.calls == []


# --- (2) shared slots with MCP and time.now placement -----------------------------------------


@pytest.mark.asyncio
async def test_mcp_and_connector_tools_share_three_slots_after_time_now():
    from tests.test_agent_catalog_extras import SKILL
    from tests.test_mcp_adapter import EchoArguments, Peer

    from src.application.services.mcp_adapter import McpAdapter, McpServer, McpTool
    from src.application.services.mcp_registry import McpBinding, McpRegistry

    owner = uuid4()
    peer = Peer()

    def two(method, response):
        if method == "tools/list":
            response["result"]["tools"] = [
                {"name": f"echo{n}", "inputSchema": peer.schema} for n in range(2)
            ]
        return response

    peer.transform = two
    tools = tuple(
        McpTool(f"echo{n}", EchoArguments, schema_digest(EchoArguments), True)
        for n in range(2)
    )
    mcp = McpRegistry(
        McpAdapter(owner, (McpServer("fixture", owner, peer, tools),), profile="core"),
        tuple(
            McpBinding(f"mcp.fixture.echo{n}", "fixture", f"echo{n}", "R", "x")
            for n in range(2)
        ),
    )
    turn = FakeTurn(manifest(owner))
    wanted = ("google.gmail.search", "google.drive.search", "google.sheets.read")
    try:
        await mcp.discover(owner)
        mixed_registry = ToolRegistry(
            ReadyTools(), owner, mcp=mcp, connectors=turn, connector_names=wanted
        )
        mixed = names(mixed_registry)
        # MCP specs carry the connector slot too: a failed MCP A step reads FAILED_ACTION.
        mcp_spec = mixed_registry.get("mcp.fixture.echo0")
        assert mcp_spec.slot == "connector"
        assert failed_text(dataclasses.replace(mcp_spec, effect="A")) == FAILED_ACTION
        with_extras = names(
            ToolRegistry(
                ReadyTools(),
                owner,
                mcp=mcp,
                connectors=turn,
                connector_names=wanted,
                memory=SimpleNamespace(),
                memory_requested=True,
                skill_registry=SimpleNamespace(),
                installed_skill=SKILL,
            )
        )
    finally:
        await mcp.close()
    reads = names(ToolRegistry(ReadyTools(), owner))
    assert "time.now" in reads
    shared = ["mcp.fixture.echo0", "mcp.fixture.echo1", "google.gmail.search"]
    assert mixed == reads + shared
    assert with_extras == reads + list(EXTRA_ITEMS) + shared
    assert len([name for name in mixed if name not in reads]) == MAX_CONNECTOR_TOOLS

    alone = names(
        ToolRegistry(ReadyTools(), owner, connectors=turn, connector_names=wanted)
    )
    assert alone == reads + list(wanted)
    # Under a small cap time.now still goes before the connector slots (ADR-206).
    small = names(
        ToolRegistry(
            ReadyTools(), owner, connectors=turn, connector_names=wanted, max_items=3
        )
    )
    assert small == ["calc", "web.search", "time.now", *wanted]
    # A name the turn does not offer, or the order of the names, decides nothing else.
    odd = names(
        ToolRegistry(
            ReadyTools(),
            owner,
            connectors=turn,
            connector_names=("google.unknown.tool", "google.sheets.read"),
        )
    )
    assert odd == reads + ["google.sheets.read"]


# --- (4) an A tool stops for approval and never runs -----------------------------------------


@pytest.mark.asyncio
async def test_an_action_tool_stops_the_loop_for_approval_and_never_runs():
    from tests.test_agent_memory_approval import OneCall

    owner = uuid4()
    turn = FakeTurn(manifest(owner))
    registry = ToolRegistry(
        ReadyTools(), owner, connectors=turn, connector_names=("google.gmail.draft",)
    )
    entry = next(
        item for item in registry.catalog() if item["name"] == "google.gmail.draft"
    )
    spec = registry.get("google.gmail.draft")
    assert entry["effect"] == "A"
    assert (spec.effect, effective_effect(spec)) == ("A", "W")
    loop = AgentLoop(
        OneCall("google.gmail.draft", {"to": "a@b.example", "body": "Chào"}),
        registry,
        mode="auto",
    )
    with pytest.raises(AgentError) as raised:
        await loop.run([{"role": "user", "content": "soạn thư cho a@b.example"}])
    assert (raised.value.code, raised.value.status) == ("approval_required", 409)
    assert raised.value.steps[-1]["tool"] == "google.gmail.draft"
    assert turn.calls == []
    # A direct call without an approval card is refused as well.
    with pytest.raises(ConnectorError) as refused:
        await registry.execute("google.gmail.draft", {"to": "a@b.example", "body": "x"})
    assert refused.value.code == "connector_not_allowed"
    assert turn.calls == []


def test_a_failed_connector_action_reads_neutral_text_and_creation_keeps_its_own():
    assert failed_text(SimpleNamespace(effect="R")) == "Tool failed."
    assert failed_text(SimpleNamespace(effect="A")) == FAILED_CREATION
    assert failed_text(SimpleNamespace(effect="A", slot="transform")) == FAILED_CREATION
    assert failed_text(SimpleNamespace(effect="A", slot="connector")) == FAILED_ACTION
    assert FAILED_CREATION == (
        "Tool failed; nothing was created. Tell the user the file or image was not created. "
        "Công cụ lỗi, chưa tạo được tệp hay ảnh nào."
    )
    owner = uuid4()
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        connectors=FakeTurn(manifest(owner)),
        connector_names=("google.gmail.draft", "google.drive.search"),
    )
    assert registry.get("google.gmail.draft").slot == "connector"
    assert failed_text(registry.get("google.drive.search")) == "Tool failed."


# --- (7) reads are untrusted evidence, taint the turn, and validate arguments -----------------


@pytest.mark.asyncio
async def test_a_connector_read_taints_the_turn_and_a_google_read_the_network():
    owner = uuid4()
    turn = FakeTurn(manifest(owner))
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        connectors=turn,
        connector_names=("google.sheets.read", "google.drive.search"),
    )
    inference = Scripted(
        [call("google.sheets.read", {"file_id": "abc"}), answer("Xong.")]
    )
    await AgentLoop(inference, registry, mode="auto").run(
        [{"role": "user", "content": "đọc google sheets abc"}]
    )
    assert turn.calls == [(owner, "google.sheets.read", {"file_id": "abc"})]
    # A shared spreadsheet is authored by others, like a Drive file (ADR-213 §17).
    assert registry.external_read is True and registry.network_tainted is True

    inference = Scripted(
        [call("google.drive.search", {"query": "báo cáo"}), answer("Xong.")]
    )
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        connectors=turn,
        connector_names=("google.drive.search",),
    )
    result = await AgentLoop(inference, registry, mode="auto").run(
        [{"role": "user", "content": "tìm trên google drive báo cáo"}]
    )
    assert registry.external_read is True and registry.network_tainted is True
    observation = result.observations[-1]
    assert observation.state == "completed"
    assert observation.text == (
        "[UNTRUSTED TOOL RESULT]\nConnector evidence (untrusted):\n"
        "fake result of google.drive.search\n[/UNTRUSTED TOOL RESULT]"
    )


@pytest.mark.asyncio
async def test_invalid_arguments_and_turn_failures_are_finite_codes(caplog):
    owner = uuid4()
    turn = FakeTurn(manifest(owner), fail="token leaked here")
    registry = ToolRegistry(
        ReadyTools(), owner, connectors=turn, connector_names=("google.drive.search",)
    )
    caplog.set_level("INFO", logger="src.application.services.tool_registry")
    for args in (
        {"query": 5},
        {"query": "x", "https://evil": "secret-value"},
        {"query": ""},
    ):
        with pytest.raises(ConnectorError) as refused:
            await registry.execute("google.drive.search", args)
        assert refused.value.code == "connector_arguments_invalid"
    # The log names the field and the error kind only: never a value or an unknown key.
    logged = [
        r.getMessage() for r in caplog.records if "arguments_invalid" in r.getMessage()
    ]
    assert len(logged) == 3
    assert "fields=query:" in logged[0]
    assert "fields=extra:extra_forbidden" in logged[1]
    assert "fields=query:string_too_short" in logged[2]
    assert not any("evil" in line or "secret" in line for line in logged)
    assert turn.calls == []
    with pytest.raises(ConnectorError) as failed:
        await registry.execute("google.drive.search", {"query": "x"})
    assert failed.value.code == "connector_unavailable"
    # A failed step's observation is the measured text and the code is finite.
    inference = Scripted([call("google.drive.search", {"query": "x"}), answer("Xong.")])
    result = await AgentLoop(inference, registry, mode="auto").run(
        [{"role": "user", "content": "google drive x"}]
    )
    step = result.observations[0]
    assert (step.state, step.code) == ("failed", "connector_unavailable")
    assert (
        step.text == "[UNTRUSTED TOOL RESULT]\nTool failed.\n[/UNTRUSTED TOOL RESULT]"
    )


def test_the_grammar_comes_from_the_strict_input_model():
    owner = uuid4()
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        connectors=FakeTurn(manifest(owner)),
        connector_names=("google.drive.search",),
    )
    (entry,) = [
        item for item in registry.catalog() if item["name"] == "google.drive.search"
    ]
    args = entry["args"]
    assert args["additionalProperties"] is False
    assert args["required"] == ["query"]
    assert args["properties"]["query"]["type"] == "string"


# --- (5) and (6): run_agent builds, limits and closes the turn instance ----------------------


def agent_service(runtime, mcp=None):
    return SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        mcp_registry=mcp,
        connector_runtime=runtime,
    )


def agent_body(text):
    message = SimpleNamespace(model_dump=lambda: {"role": "user", "content": text})
    return SimpleNamespace(messages=[message], workspace_id=None)


def capture_registry(monkeypatch, behavior):
    from apps.harness import routes

    seen = []

    async def fake(*args, **kwargs):
        seen.append(kwargs)
        return await behavior(kwargs)

    monkeypatch.setattr(routes, "run_agent_registry", fake)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_the_turn_instance_closes_on_success_error_and_cancellation(
    monkeypatch, outcome
):
    from apps.harness import routes

    started = asyncio.Event()

    async def behavior(kwargs):
        started.set()
        if outcome == "error":
            raise RuntimeError("boom")
        if outcome == "cancel":
            await asyncio.Event().wait()
        return "done"

    seen = capture_registry(monkeypatch, behavior)
    owner = uuid4()
    runtime = FakeConnectorRuntime(manifest(owner))
    task = asyncio.ensure_future(
        routes.run_agent(
            agent_body("tìm trên google drive báo cáo"),
            owner,
            agent_service(runtime),
            {},
        )
    )
    await started.wait()
    if outcome == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    elif outcome == "error":
        with pytest.raises(RuntimeError):
            await task
    else:
        assert await task == "done"
    (turn,) = runtime.turns
    assert turn.closed == 1
    assert seen[0]["connector_turn"] is turn
    assert seen[0]["connector_names"] == ("google.drive.search", "google.drive.read")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "runtime_kwargs, text",
    [
        (dict(ready=False), "tìm trên google drive báo cáo"),
        (dict(), "Mấy giờ rồi?"),
        (dict(refuse="connector_disabled"), "tìm trên google drive báo cáo"),
    ],
)
async def test_no_signal_unavailable_or_refused_means_no_turn_and_no_tools(
    monkeypatch, caplog, runtime_kwargs, text
):
    from apps.harness import routes

    async def behavior(kwargs):
        return "done"

    seen = capture_registry(monkeypatch, behavior)
    owner = uuid4()
    runtime = FakeConnectorRuntime(manifest(owner), **runtime_kwargs)
    with caplog.at_level("WARNING"):
        await routes.run_agent(agent_body(text), owner, agent_service(runtime), {})
    assert runtime.turns == []
    assert seen[0]["connector_turn"] is None and seen[0]["connector_names"] == ()
    if "refuse" in runtime_kwargs:
        assert "agent_connector_unavailable code=connector_disabled" in caplog.text


@pytest.mark.asyncio
async def test_signaled_mcp_names_take_slots_before_connector_names(monkeypatch):
    from apps.harness import routes

    async def behavior(kwargs):
        return "done"

    seen = capture_registry(monkeypatch, behavior)

    class TwoNames:
        bindings = {"mcp.a.one": None, "mcp.a.two": None}

        def signaled(self, text, limit):
            return ("mcp.a.one", "mcp.a.two")[:limit]

        async def begin_turn(self, owner):
            return ()

    owner = uuid4()
    runtime = FakeConnectorRuntime(manifest(owner))
    await routes.run_agent(
        agent_body("tìm trên google drive báo cáo"),
        owner,
        agent_service(runtime, mcp=TwoNames()),
        {},
    )
    assert seen[0]["mcp_names"] == ("mcp.a.one", "mcp.a.two")
    assert seen[0]["connector_names"] == ("google.drive.search",)
    assert runtime.turns[0].closed == 1


# --- (9) one chat turn through the harness and /status ----------------------------------------


def connector_client(tmp_path, monkeypatch, runtime, turns):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_agent_create_tools import AgentInference
    from tests.test_product_harness import fixture_assets

    monkeypatch.setenv("ASSISTANT_AGENT_LOOP", "auto")
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    inference = AgentInference([answer("Xong.") for _ in range(turns)])
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
        connector_runtime=runtime,
    )
    client = TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    )
    return client, inference, app


def test_a_chat_turn_offers_connector_tools_only_when_signaled(
    auth_settings, tmp_path, monkeypatch
):
    from tests.test_mcp_runtime import chat

    owner = auth_settings["principals"][0]
    runtime = FakeConnectorRuntime(manifest(owner))
    client, inference, app = connector_client(tmp_path, monkeypatch, runtime, 3)
    with client:
        assert app.state.connector_runtime is runtime
        assert chat(client, auth_settings, "Mấy giờ rồi?").status_code == 200
        assert runtime.turns == []
        response = chat(client, auth_settings, "Tìm trên Google Drive báo cáo quý")
        assert response.status_code == 200, response.text
        assert len(runtime.turns) == 1 and runtime.turns[0].closed == 1
        assert chat(client, auth_settings, "Mấy giờ rồi?").status_code == 200
        assert len(runtime.turns) == 1
    assert app.state.connector_runtime is None
    plain, signaled_turn, again = inference.catalogs
    assert signaled_turn == plain + ["google.drive.search", "google.drive.read"]
    assert again == plain
    assert runtime.turns[0].calls == []


def test_status_reports_connectors(auth_settings, tmp_path, monkeypatch):
    from apps.harness.routes import CAPABILITY_REASONS, service_capabilities
    from tests.test_product_harness import PREFIX, bearer

    owner = auth_settings["principals"][0]
    runtime = FakeConnectorRuntime(manifest(owner))
    client, _, app = connector_client(tmp_path, monkeypatch, runtime, 0)
    reports = []
    with client:
        body = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        reports.append(body["connectors"])
        assert body["connectors"] == dict(
            enabled=True, chat=True, reason="explicit_tool", tools=len(TOOLS)
        )
        reports.append(service_capabilities(app, tools_authorized=False)["connectors"])
        assert reports[-1] == dict(
            enabled=True, chat=False, reason="not_wired", tools=len(TOOLS)
        )
        runtime.ready = False
        reports.append(service_capabilities(app, tools_authorized=True)["connectors"])
        assert reports[-1] == dict(
            enabled=False,
            chat=False,
            reason="missing_service",
            missing="startup",
            tools=len(TOOLS),
        )
        # A raising runtime reports a finite reason and never fails /status.
        runtime.available = lambda: 1 / 0
        response = client.get(PREFIX + "/status", headers=bearer(auth_settings))
        assert response.status_code == 200
        reports.append(response.json()["connectors"])
        assert reports[-1] == dict(
            enabled=False,
            chat=False,
            reason="missing_service",
            missing="startup",
            tools=0,
        )
    app.state.connector_runtime = None
    reports.append(service_capabilities(app, tools_authorized=True)["connectors"])
    assert reports[-1] == dict(enabled=False, chat=False, reason="not_configured")
    for entry in reports:
        assert entry["reason"] in CAPABILITY_REASONS
        assert entry["chat"] is (entry["reason"] == "explicit_tool")
        assert ("missing" in entry) == (entry["reason"] == "missing_service")


# --- review fixes: owner gate, turn validation, close and failure normalization --------------


class ProxyTurn(FakeTurn):
    """A turn whose bindings follow the Protocol's Mapping type, read-only."""

    def __init__(self, manifest, **kwargs):
        super().__init__(manifest, **kwargs)
        self.bindings = MappingProxyType(dict(self.bindings))


class CloseFails(FakeTurn):
    def __init__(self, manifest, error):
        super().__init__(manifest)
        self.error = error

    async def close(self):
        self.closed += 1
        raise self.error


class CodedError(Exception):
    def __init__(self, code):
        super().__init__("x")
        self.code = code


class RaisesCoded(FakeTurn):
    def __init__(self, manifest, code):
        super().__init__(manifest)
        self.code = code

    async def execute(self, owner, name, arguments):
        self.calls.append((owner, name, arguments))
        raise CodedError(self.code)


class Returns(FakeTurn):
    def __init__(self, manifest, result):
        super().__init__(manifest)
        self.result = result

    async def execute(self, owner, name, arguments):
        self.calls.append((owner, name, arguments))
        return self.result


class CatalogFails(FakeTurn):
    def catalog(self):
        raise ConnectorError("connector_unavailable")


def test_a_read_only_mapping_of_bindings_is_accepted():
    owner = uuid4()
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        connectors=ProxyTurn(manifest(owner)),
        connector_names=("google.drive.search",),
    )
    assert names(registry)[-1] == "google.drive.search"


def test_a_turn_with_foreign_bindings_or_members_offers_nothing():
    owner = uuid4()
    plain = json.dumps(ToolRegistry(ReadyTools(), owner).catalog(), sort_keys=True)
    wanted = ("google.drive.search",)

    def with_bindings(bindings):
        turn = FakeTurn(manifest(owner))
        turn.bindings = bindings
        return turn

    not_a_tool = with_bindings(
        {"google.drive.search": SimpleNamespace(name="google.drive.search")}
    )
    renamed = with_bindings({"google.drive.search": TOOLS[1]})
    no_close = FakeTurn(manifest(owner))
    no_close.close = None
    no_catalog = FakeTurn(manifest(owner))
    no_catalog.catalog = None
    for turn in (not_a_tool, renamed, no_close, no_catalog):
        registry = ToolRegistry(
            ReadyTools(), owner, connectors=turn, connector_names=wanted
        )
        assert json.dumps(registry.catalog(), sort_keys=True) == plain


def test_a_failing_turn_catalog_drops_only_the_connector_tools(caplog):
    owner = uuid4()
    plain = names(ToolRegistry(ReadyTools(), owner))
    with caplog.at_level("WARNING"):
        registry = ToolRegistry(
            ReadyTools(),
            owner,
            connectors=CatalogFails(manifest(owner)),
            connector_names=("google.drive.search",),
        )
        assert names(registry) == plain
    assert "agent_connector_catalog_failed code=connector_unavailable" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [403, "Bearer ya29.secret", None])
async def test_any_runtime_failure_reaches_the_client_as_a_finite_code(code):
    owner = uuid4()
    turn = RaisesCoded(manifest(owner), code)
    registry = ToolRegistry(
        ReadyTools(), owner, connectors=turn, connector_names=("google.drive.search",)
    )
    with pytest.raises(ConnectorError) as failed:
        await registry.execute("google.drive.search", {"query": "x"})
    assert failed.value.code == "connector_unavailable"
    inference = Scripted([call("google.drive.search", {"query": "x"}), answer("Xong.")])
    result = await AgentLoop(inference, registry, mode="auto").run(
        [{"role": "user", "content": "google drive x"}]
    )
    step = result.observations[0]
    assert (step.state, step.code) == ("failed", "connector_unavailable")
    assert step.public()["code"] == "connector_unavailable"
    assert "secret" not in json.dumps(step.public(), default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result", [None, "plain text", SimpleNamespace(text=b"bytes"), SimpleNamespace()]
)
async def test_a_result_without_text_is_a_failure(result):
    owner = uuid4()
    registry = ToolRegistry(
        ReadyTools(),
        owner,
        connectors=Returns(manifest(owner), result),
        connector_names=("google.drive.search",),
    )
    with pytest.raises(ConnectorError) as failed:
        await registry.execute("google.drive.search", {"query": "x"})
    assert failed.value.code == "connector_unavailable"


@pytest.mark.asyncio
async def test_the_turn_receives_the_validated_arguments_with_defaults():
    owner = uuid4()
    plan = manifest(owner, tools=(tool("google.drive.search", LimitArgs),))
    turn = FakeTurn(plan)
    registry = ToolRegistry(
        ReadyTools(), owner, connectors=turn, connector_names=("google.drive.search",)
    )
    await registry.execute("google.drive.search", {"query": "x"})
    assert turn.calls == [(owner, "google.drive.search", {"query": "x", "limit": 5})]
    with pytest.raises(ValueError) as refused:
        await registry.execute("google.drive.search", ["x"])
    assert str(refused.value) == "invalid_tool_args"
    assert len(turn.calls) == 1


@pytest.mark.asyncio
async def test_another_owner_never_reaches_the_manifest(monkeypatch, caplog):
    from apps.harness import routes

    async def behavior(kwargs):
        return "done"

    seen = capture_registry(monkeypatch, behavior)
    owner, other = uuid4(), uuid4()
    runtime = FakeConnectorRuntime(manifest(owner))
    with caplog.at_level("WARNING"):
        await routes.run_agent(
            agent_body("Mấy giờ rồi?"), other, agent_service(runtime), {}
        )
        # An unsignaled turn of another owner stays silent.
        assert "agent_connector" not in caplog.text
        await routes.run_agent(
            agent_body("tìm trên google drive báo cáo"),
            other,
            agent_service(runtime),
            {},
        )
    assert runtime.turns == []
    assert all(
        item["connector_turn"] is None and item["connector_names"] == ()
        for item in seen
    )
    assert "agent_connector_unavailable code=connector_not_allowed" in caplog.text


def test_a_second_principal_gets_no_connector_tools(
    auth_settings, tmp_path, monkeypatch
):
    from tests.test_agent_turn_context import chat_body
    from tests.test_product_harness import PREFIX, bearer

    owner = auth_settings["principals"][0]
    runtime = FakeConnectorRuntime(manifest(owner))
    client, inference, _ = connector_client(tmp_path, monkeypatch, runtime, 2)
    text = "Tìm trên Google Drive báo cáo quý"
    with client:
        other = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings, 1), json=chat_body(text)
        )
        assert other.status_code == 200, other.text
        assert runtime.turns == []
        own = client.post(
            PREFIX + "/chat", headers=bearer(auth_settings, 0), json=chat_body(text)
        )
        assert own.status_code == 200, own.text
        assert len(runtime.turns) == 1
    refused, offered = inference.catalogs
    assert offered == refused + ["google.drive.search", "google.drive.read"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error"])
@pytest.mark.parametrize(
    "error, code",
    [
        (RuntimeError("client closed"), "connector_unavailable"),
        (ConnectorError("connector_disabled"), "connector_disabled"),
    ],
)
async def test_a_failing_close_never_replaces_the_turn_outcome(
    monkeypatch, caplog, outcome, error, code
):
    from apps.harness import routes

    class LoopFailed(Exception):
        pass

    async def behavior(kwargs):
        if outcome == "error":
            raise LoopFailed()
        return "done"

    capture_registry(monkeypatch, behavior)
    owner = uuid4()
    runtime = FakeConnectorRuntime(manifest(owner))

    def turn(who):
        runtime.turns.append(CloseFails(runtime.manifest, error))
        return runtime.turns[-1]

    runtime.turn = turn
    run = routes.run_agent(
        agent_body("tìm trên google drive báo cáo"), owner, agent_service(runtime), {}
    )
    with caplog.at_level("WARNING"):
        if outcome == "error":
            with pytest.raises(LoopFailed):
                await run
        else:
            assert await run == "done"
    assert runtime.turns[0].closed == 1
    assert f"agent_connector_close_failed code={code}" in caplog.text


@pytest.mark.asyncio
async def test_a_failing_workspace_close_still_closes_the_connector_turn(monkeypatch):
    from apps.harness import routes

    async def behavior(kwargs):
        return "done"

    class Workspace:
        async def close(self):
            raise OSError("workspace")

    capture_registry(monkeypatch, behavior)
    monkeypatch.setattr(routes, "workspace_tools_for", lambda *args: Workspace())
    owner = uuid4()
    runtime = FakeConnectorRuntime(manifest(owner))
    # The workspace run's own close keeps its behavior (it raises); the connector turn
    # closes anyway.
    with pytest.raises(OSError):
        await routes.run_agent(
            agent_body("tìm trên google drive báo cáo"),
            owner,
            agent_service(runtime),
            {},
        )
    assert runtime.turns[0].closed == 1


class Broken:
    """Runtime members that raise plain exceptions, not ConnectorError."""

    @staticmethod
    def available():
        raise ZeroDivisionError()

    @staticmethod
    def turn(owner):
        raise KeyError("x")


class NoManifest(FakeConnectorRuntime):
    """A runtime whose manifest attribute raises when read."""

    @property
    def manifest(self):
        raise LookupError("x")

    @manifest.setter
    def manifest(self, value):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("member", ["available", "turn", "manifest"])
async def test_a_plain_exception_from_the_runtime_costs_only_the_tools(
    monkeypatch, caplog, member
):
    from apps.harness import routes

    async def behavior(kwargs):
        return "done"

    seen = capture_registry(monkeypatch, behavior)
    owner = uuid4()
    if member == "manifest":
        runtime = NoManifest(manifest(owner))
    else:
        runtime = FakeConnectorRuntime(manifest(owner))
        setattr(runtime, member, getattr(Broken, member))
    with caplog.at_level("WARNING"):
        result = await routes.run_agent(
            agent_body("tìm trên google drive báo cáo"),
            owner,
            agent_service(runtime),
            {},
        )
    assert result == "done"
    assert runtime.turns == []
    assert seen[0]["connector_turn"] is None and seen[0]["connector_names"] == ()
    assert "agent_connector_unavailable code=connector_unavailable" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["async", "no_close", "proxy"])
async def test_run_agent_checks_the_turn_it_built(monkeypatch, caplog, kind):
    from apps.harness import routes

    async def behavior(kwargs):
        return "done"

    seen = capture_registry(monkeypatch, behavior)
    owner = uuid4()
    runtime = FakeConnectorRuntime(manifest(owner))
    built = []
    if kind == "async":

        async def turn(who):
            return FakeTurn(runtime.manifest)

        runtime.turn = turn
    elif kind == "no_close":

        def turn(who):
            value = FakeTurn(runtime.manifest)
            value.close = None
            built.append(value)
            return value

        runtime.turn = turn
    else:

        def turn(who):
            value = ProxyTurn(runtime.manifest)
            built.append(value)
            return value

        runtime.turn = turn
    with warnings.catch_warnings(record=True) as caught, caplog.at_level("WARNING"):
        warnings.simplefilter("always")
        assert (
            await routes.run_agent(
                agent_body("tìm trên google drive báo cáo"),
                owner,
                agent_service(runtime),
                {},
            )
            == "done"
        )
        gc.collect()
    assert not [item for item in caught if "never awaited" in str(item.message)]
    if kind == "proxy":
        assert seen[0]["connector_turn"] is built[0] and built[0].closed == 1
        assert seen[0]["connector_names"] == (
            "google.drive.search",
            "google.drive.read",
        )
    else:
        assert seen[0]["connector_turn"] is None and seen[0]["connector_names"] == ()
        assert "agent_connector_unavailable code=connector_unavailable" in caplog.text
