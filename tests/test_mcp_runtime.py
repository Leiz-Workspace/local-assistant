"""Verify the pinned MCP configuration loader and registry builder (P8 8.2, ADR-213 §7)."""

import asyncio
import hashlib
import json
from uuid import uuid4

import pytest
from test_mcp_adapter import EchoArguments

from src.application.services.mcp_adapter import McpError, schema_digest
from src.application.services.mcp_runtime import (
    build_registry,
    load_server_specs,
)


def config_row(**overrides):
    """One valid server row over the real data librarian fixture."""
    script = "tests/fixtures/mcp/data_librarian_server.py"
    return {
        "identifier": "data-root",
        "script": script,
        "script_sha256": hashlib.sha256(open(script, "rb").read()).hexdigest(),
        "args": ["/tmp/anywhere"],
        "bindings": [
            {
                "name": "mcp.data-root.csv_rows",
                "operation": "csv_rows",
                "effect": "R",
                "description": "Read rows of one approved CSV.",
                "schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"file": {"type": "string"}},
                    "required": ["file"],
                },
            }
        ],
        **overrides,
    }


def write_config(tmp_path, document):
    """Write one config file and return its path."""
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps(document))
    return path


def test_load_server_specs_reads_a_pinned_file(tmp_path):
    """One valid file yields one spec with closed bindings and pinned arguments."""
    path = write_config(tmp_path, {"version": 1, "servers": [config_row()]})
    specs = load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    assert len(specs) == 1
    spec = specs[0]
    assert spec.identifier == "data-root"
    assert spec.pinned_args == ("/tmp/anywhere",)
    assert spec.bindings[0]["name"] == "mcp.data-root.csv_rows"
    assert spec.bindings[0]["effect"] == "R"


def test_no_config_file_means_no_servers():
    """Without the path the product keeps its previous behavior: no servers."""
    assert load_server_specs({}) == ()
    assert load_server_specs() == ()


def test_malformed_or_hash_mismatched_configs_fail_closed(tmp_path):
    """A configured file that is broken refuses startup of the registry; a drifted hash refuses at build."""
    for document in (
        {},
        {"version": 2, "servers": []},
        {"version": 1, "servers": []},
        {"version": 1, "servers": [config_row(identifier="Data-Rot")]},
        {"version": 1, "servers": [config_row(args=["line\nbreak"])]},
        {
            "version": 1,
            "servers": [
                # Valid in every other way (see the R control below): only W refuses it.
                config_row(bindings=[binding_row(effect="W")])
            ],
        },
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        {
                            "name": "mcp.data-root.csv_rows",
                            "operation": "csv_rows",
                            "effect": "R",
                            "description": "Non-scalar schemas are refused.",
                            "schema": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "rows": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                    }
                                },
                            },
                        }
                    ]
                )
            ],
        },
    ):
        path = write_config(tmp_path, document)
        with pytest.raises(McpError, match="invalid_configuration"):
            load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    # A script whose on-disk bytes no longer match the pinned hash loads but never builds.
    drifted = write_config(
        tmp_path, {"version": 1, "servers": [config_row(script_sha256="0" * 64)]}
    )
    specs = load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(drifted)})
    with pytest.raises(McpError, match="invalid_configuration"):
        build_registry(uuid4(), specs)


def test_build_registry_builds_strict_models_and_both_effects(tmp_path):
    """R and A bindings build one registry whose models are strict and whose digests pin."""
    row = config_row(
        bindings=[
            config_row()["bindings"][0],
            {
                "name": "mcp.data-root.json_lookup",
                "operation": "json_lookup",
                "effect": "A",
                "description": "Action-classed lookup for the approval flow.",
                "schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"file": {"type": "string"}},
                    "required": ["file"],
                },
            },
        ]
    )
    path = write_config(tmp_path, {"version": 1, "servers": [row]})
    specs = load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    registry = build_registry(uuid4(), specs)
    try:
        assert registry is not None
        assert set(registry.bindings) == {
            "mcp.data-root.csv_rows",
            "mcp.data-root.json_lookup",
        }
        assert registry.catalog() == ()
        server = registry.adapter.servers["data-root"]
        assert all(tool.read_only is True for tool in server.tools)
        assert all(
            tool.input_model.model_config.get("strict") is True
            and tool.input_model.model_config.get("extra") == "forbid"
            for tool in server.tools
        )
    finally:
        import asyncio

        asyncio.run(registry.close())
    assert build_registry(uuid4(), ()) is None


# --- catalog slots and the A gate (ADR-213 §3) ------------------------------------------------


def echo_registry(owner, effect):
    """One discovered-on-demand echo tool bound as mcp.fixture.echo with the given effect."""
    from test_mcp_adapter import Peer

    from src.application.services.mcp_adapter import McpAdapter, McpServer, McpTool
    from src.application.services.mcp_registry import McpBinding, McpRegistry

    peer = Peer()
    tool = McpTool("echo", EchoArguments, schema_digest(EchoArguments), True)
    adapter = McpAdapter(
        owner, (McpServer("fixture", owner, peer, (tool,)),), profile="core"
    )
    binding = McpBinding("mcp.fixture.echo", "fixture", "echo", effect, "Echo text.")
    return McpRegistry(adapter, (binding,)), peer


@pytest.mark.asyncio
async def test_without_discovery_the_catalog_is_byte_identical_to_no_connector():
    from tests.test_agent_catalog_extras import ReadyTools

    from src.application.services.tool_registry import ToolRegistry

    owner = uuid4()
    mcp, peer = echo_registry(owner, "R")
    try:
        before = ToolRegistry(ReadyTools(), owner, mcp=mcp).catalog()
        plain = ToolRegistry(ReadyTools(), owner).catalog()
        assert json.dumps(before, sort_keys=True) == json.dumps(plain, sort_keys=True)
        assert peer.requests == []
        await mcp.begin_turn(owner)
        after = [
            item["name"]
            for item in ToolRegistry(ReadyTools(), owner, mcp=mcp).catalog()
        ]
        assert after == [item["name"] for item in plain] + ["mcp.fixture.echo"]
    finally:
        await mcp.close()


@pytest.mark.asyncio
async def test_an_action_binding_stops_the_loop_for_approval_and_never_runs():
    from tests.test_agent_catalog_extras import ReadyTools
    from tests.test_agent_memory_approval import OneCall

    from src.application.services.agent_loop import (
        AgentError,
        AgentLoop,
        effective_effect,
    )
    from src.application.services.tool_registry import ToolRegistry

    owner = uuid4()
    mcp, peer = echo_registry(owner, "A")
    try:
        await mcp.begin_turn(owner)
        registry = ToolRegistry(ReadyTools(), owner, mcp=mcp)
        entry = next(
            item for item in registry.catalog() if item["name"] == "mcp.fixture.echo"
        )
        spec = registry.get("mcp.fixture.echo")
        # The catalog keeps the binding's effect A; the host runs it under the W gate.
        assert entry["effect"] == "A"
        assert (spec.effect, effective_effect(spec)) == ("A", "W")
        loop = AgentLoop(
            OneCall("mcp.fixture.echo", {"text": "hello"}), registry, mode="auto"
        )
        with pytest.raises(AgentError) as raised:
            await loop.run([{"role": "user", "content": "echo hello"}])
        assert (raised.value.code, raised.value.status) == ("approval_required", 409)
        assert raised.value.steps[-1]["tool"] == "mcp.fixture.echo"
        assert "tools/call" not in [item["method"] for item in peer.requests]
        # A direct call without the host approval callback fails closed as well.
        with pytest.raises(McpError) as refused:
            await mcp.execute(owner, "mcp.fixture.echo", {"text": "hello"})
        assert refused.value.code == "approval_required"
        assert "tools/call" not in [item["method"] for item in peer.requests]
    finally:
        await mcp.close()


# --- startup wiring in the product harness (apps/harness/main.py) ---------------------------


def server_file(tmp_path, row):
    """Write a one-server config file and return its path."""
    return write_config(tmp_path, {"version": 1, "servers": [row]})


def test_startup_builds_the_registry_from_the_config_file_and_closes_it(
    tmp_path, monkeypatch
):
    from tests.test_product_harness import planning_app, planning_client

    monkeypatch.setenv(
        "ASSISTANT_MCP_CONFIG_FILE", str(server_file(tmp_path, config_row()))
    )
    app, spec = planning_app(tmp_path, uuid4(), tmp_path / "history")
    with planning_client(app):
        registry = app.state.mcp_registry
        assert registry is not None
        assert list(registry.bindings) == ["mcp.data-root.csv_rows"]
        # Nothing is spawned at startup: discovery happens per chat turn.
        assert registry.catalog() == ()
    assert app.state.mcp_registry is None


@pytest.mark.parametrize(
    "row",
    [
        config_row(script_sha256="0" * 64),
        config_row(identifier="Data-Root"),
    ],
)
def test_startup_with_an_invalid_config_runs_without_mcp(
    tmp_path, monkeypatch, caplog, row
):
    from tests.test_product_harness import planning_app, planning_client

    monkeypatch.setenv("ASSISTANT_MCP_CONFIG_FILE", str(server_file(tmp_path, row)))
    app, spec = planning_app(tmp_path, uuid4(), tmp_path / "history")
    with caplog.at_level("ERROR"):
        with planning_client(app):
            assert app.state.mcp_registry is None
    assert "product_mcp_disabled code=invalid_configuration" in caplog.text
    assert "/tmp/anywhere" not in caplog.text


def test_an_injected_registry_wins_over_the_config_and_closes_once(
    tmp_path, monkeypatch
):
    """The caller's registry is used as is; the product harness closes it, compose does not again."""
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from apps.harness.main import compose
    from tests.test_product_harness import (
        FixtureInference,
        fixture_assets,
        planning_client,
    )

    monkeypatch.setenv(
        "ASSISTANT_MCP_CONFIG_FILE", str(server_file(tmp_path, config_row()))
    )
    closed = []

    class Injected:
        bindings = {}

        def catalog(self):
            return ()

        async def close(self):
            closed.append(True)

    @asynccontextmanager
    async def base_lifespan(app):
        yield

    injected = Injected()
    fixture_assets(tmp_path)
    app = compose(
        FastAPI(lifespan=base_lifespan),
        inference=FixtureInference(),
        asset_root=tmp_path / "assets",
        history_dir=tmp_path / "history",
        mcp_registry=injected,
    )
    with planning_client(app):
        assert app.state.mcp_registry is injected
    assert closed == [True]


# --- review fixes: every malformed file fails closed with one finite code -------------------


def binding_row(**overrides):
    row = {
        "name": "mcp.data-root.csv_rows",
        "operation": "csv_rows",
        "effect": "R",
        "description": "Read rows of one approved CSV.",
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"file": {"type": "string"}},
            "required": ["file"],
        },
    }
    row.update(overrides)
    return row


def schema_with(properties, required=("file",)):
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(required),
    }


def test_the_w_row_loads_as_r_so_only_its_effect_refuses_it(tmp_path):
    row = config_row(bindings=[binding_row(effect="R")])
    path = server_file(tmp_path, row)
    (spec,) = load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    assert spec.bindings[0]["effect"] == "R"


@pytest.mark.parametrize(
    "document",
    [
        # Two servers whose 5 + 5 bindings exceed the registry's total of 8.
        {
            "version": 1,
            "servers": [
                config_row(
                    identifier=server,
                    bindings=[
                        binding_row(name=f"mcp.{server}.op{n}", operation=f"op{n}")
                        for n in range(5)
                    ],
                )
                for server in ("one", "two")
            ],
        },
        # A binding name that claims another server.
        {
            "version": 1,
            "servers": [config_row(bindings=[binding_row(name="mcp.gmail.send")])],
        },
        # The same operation bound twice.
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        binding_row(),
                        binding_row(name="mcp.data-root.again"),
                    ]
                )
            ],
        },
        # required is not a list of declared property names.
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        binding_row(
                            schema={
                                **schema_with({"q": {"type": "string"}}),
                                "required": None,
                            }
                        )
                    ]
                )
            ],
        },
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        binding_row(
                            schema={
                                **schema_with({"q": {"type": "string"}}),
                                "required": [{"a": 1}],
                            }
                        )
                    ]
                )
            ],
        },
        # A property name pydantic refuses, an optional field without a default, a string
        # with a numeric bound, an unknown top-level key, and an unknown row key.
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        binding_row(
                            schema=schema_with(
                                {"_x": {"type": "string"}}, required=["_x"]
                            )
                        )
                    ]
                )
            ],
        },
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        binding_row(
                            schema=schema_with(
                                {"file": {"type": "string"}, "n": {"type": "integer"}}
                            )
                        )
                    ]
                )
            ],
        },
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        binding_row(
                            schema=schema_with(
                                {"file": {"type": "string", "minimum": 1}}
                            )
                        )
                    ]
                )
            ],
        },
        {
            "version": 1,
            "servers": [
                config_row(
                    bindings=[
                        binding_row(
                            schema={
                                **schema_with({"file": {"type": "string"}}),
                                "$defs": {},
                            }
                        )
                    ]
                )
            ],
        },
        {"version": 1, "servers": [config_row(extra="x")]},
        {"version": 1, "servers": [config_row()], "comment": "x"},
        # Keywords must be a short closed list.
        {"version": 1, "servers": [config_row(keywords=["x"])]},
        {"version": 1, "servers": [config_row(keywords="gmail")]},
    ],
)
def test_more_malformed_documents_fail_closed(tmp_path, document):
    path = write_config(tmp_path, document)
    with pytest.raises(McpError) as refused:
        load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    assert refused.value.code == "invalid_configuration"


@pytest.mark.parametrize(
    "raw",
    [
        b"[" * 100000,
        b'{"version": 1, "version": 1, "servers": []}',
        b"",
        b"\xff\xfe",
    ],
)
def test_unparsable_or_duplicate_key_files_fail_closed(tmp_path, raw):
    path = tmp_path / "mcp.json"
    path.write_bytes(raw)
    with pytest.raises(McpError) as refused:
        load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    assert refused.value.code == "invalid_configuration"


def test_a_symlink_fifo_or_oversized_config_is_refused_without_blocking(tmp_path):
    import os

    real = server_file(tmp_path, config_row())
    link = tmp_path / "link.json"
    link.symlink_to(real)
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    big = tmp_path / "big.json"
    big.write_bytes(b" " * 262145)
    for path in (link, fifo, big, tmp_path / "missing.json"):
        with pytest.raises(McpError) as refused:
            load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
        assert refused.value.code == "invalid_configuration"


def librarian_schema(operation):
    """The fixture server's own published inputSchema of one operation."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "data_librarian_fixture", "tests/fixtures/mcp/data_librarian_server.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (row,) = [item for item in module.SHEETS if item["name"] == operation]
    return row["inputSchema"]


@pytest.mark.asyncio
async def test_a_config_built_registry_discovers_and_reads_the_real_fixture(tmp_path):
    """The declared schema is the server's verbatim: discovery matches and one read runs."""
    data = tmp_path / "data"
    data.mkdir()
    (data / "t.csv").write_text("a,b\n1,2\n3,4\n")
    row = config_row(
        args=[str(data)],
        keywords=["bảng tính"],
        bindings=[
            binding_row(schema=librarian_schema("csv_rows")),
            binding_row(
                name="mcp.data-root.text_search",
                operation="text_search",
                description="Find a term in one approved text file.",
                schema=librarian_schema("text_search"),
            ),
        ],
    )
    owner = uuid4()
    specs = load_server_specs(
        {"ASSISTANT_MCP_CONFIG_FILE": str(server_file(tmp_path, row))}
    )
    registry = build_registry(owner, specs)
    try:
        assert registry.signaled("mấy giờ rồi?", 3) == ()
        assert registry.signaled("digital data-rooted", 3) == ()
        assert registry.signaled("Đọc BẢNG TÍNH t.csv", 3) == (
            "mcp.data-root.csv_rows",
            "mcp.data-root.text_search",
        )
        # A named operation comes before the server's other bindings.
        assert registry.signaled("data root: text search 'abc'", 1) == (
            "mcp.data-root.text_search",
        )
        await registry.begin_turn(owner)
        assert [item["name"] for item in registry.catalog()] == [
            "mcp.data-root.csv_rows",
            "mcp.data-root.text_search",
        ]
        result = await registry.execute(
            owner, "mcp.data-root.csv_rows", {"file": "t.csv"}
        )
        # Untrusted peer text, carried as evidence only.
        assert "1" in result.text and "4" in result.text
        assert result.text.startswith("MCP evidence (untrusted):")
    finally:
        await registry.close()


# --- one chat turn: signal gate and failed discovery (apps/harness/routes.py) ---------------


def signal_client(tmp_path, monkeypatch, registry, turns):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_agent_create_tools import AgentInference, answer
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
        mcp_registry=registry,
    )
    client = TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    )
    return client, inference


def echo_configured(owner, *, fail=None):
    from test_mcp_adapter import Peer

    from src.application.services.mcp_adapter import McpAdapter, McpServer, McpTool
    from src.application.services.mcp_registry import McpBinding
    from src.application.services.mcp_runtime import ConfiguredMcpRegistry

    peer = Peer()
    tool = McpTool("echo", EchoArguments, schema_digest(EchoArguments), True)
    adapter = McpAdapter(
        owner, (McpServer("fixture", owner, peer, (tool,)),), profile="core"
    )
    registry = ConfiguredMcpRegistry(
        adapter,
        (McpBinding("mcp.fixture.echo", "fixture", "echo", "R", "Echo text."),),
        signals=[("mcp.fixture.echo", "fixture", ("echo",), ("fixture",))],
    )
    if fail is not None:

        async def refuse(owner, names=None):
            raise McpError(fail)

        registry.begin_turn = refuse
    return registry, peer


def chat(client, auth_settings, text):
    from tests.test_agent_turn_context import chat_body
    from tests.test_product_harness import PREFIX, bearer

    return client.post(
        PREFIX + "/chat", headers=bearer(auth_settings), json=chat_body(text)
    )


def test_a_turn_without_a_signal_never_discovers_and_keeps_the_catalog(
    auth_settings, tmp_path, monkeypatch
):
    owner = auth_settings["principals"][0]
    registry, peer = echo_configured(owner)
    client, inference = signal_client(tmp_path, monkeypatch, registry, 3)
    with client:
        assert chat(client, auth_settings, "Mấy giờ rồi?").status_code == 200
        assert peer.requests == []
        assert (
            chat(client, auth_settings, "Dùng fixture echo chữ hello").status_code
            == 200
        )
        assert "server/discover" in [item["method"] for item in peer.requests]
        # The registry stays discovered, yet a later plain turn offers no MCP tool.
        assert chat(client, auth_settings, "Mấy giờ rồi?").status_code == 200
    plain, signaled, again = inference.catalogs
    assert "mcp.fixture.echo" not in plain
    assert signaled == plain + ["mcp.fixture.echo"]
    assert again == plain


def test_a_failed_discovery_costs_the_turn_its_mcp_tools_only(
    auth_settings, tmp_path, monkeypatch, caplog
):
    owner = auth_settings["principals"][0]
    registry, peer = echo_configured(owner, fail="closed")
    client, inference = signal_client(tmp_path, monkeypatch, registry, 1)
    with caplog.at_level("WARNING"):
        with client:
            response = chat(client, auth_settings, "Dùng fixture echo chữ hello")
    assert response.status_code == 200, response.text
    (catalog,) = inference.catalogs
    assert "mcp.fixture.echo" not in catalog
    assert "agent_mcp_unavailable code=closed" in caplog.text


# --- second review round -------------------------------------------------------------------


def librarian_row(tmp_path, identifier, *, schema=None, keywords=()):
    """One data-librarian server row with a csv_rows binding under ``identifier``."""
    data = tmp_path / f"data-{identifier}"
    data.mkdir(exist_ok=True)
    (data / "t.csv").write_text("a,b\n1,2\n")
    return config_row(
        identifier=identifier,
        args=[str(data)],
        keywords=list(keywords),
        bindings=[
            binding_row(
                name=f"mcp.{identifier}.csv_rows",
                schema=schema or librarian_schema("csv_rows"),
            )
        ],
    )


def registry_over(tmp_path, document, owner=None):
    path = write_config(tmp_path, document)
    return build_registry(
        owner or uuid4(), load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    )


@pytest.mark.asyncio
async def test_a_turn_discovers_only_the_named_server(tmp_path):
    """A drifted server nobody named neither spawns nor costs the named one its tools."""
    drifted = schema_with({"file": {"type": "string", "title": "Other"}})
    document = {
        "version": 1,
        "servers": [
            librarian_row(tmp_path, "data-root"),
            librarian_row(tmp_path, "notes", schema=drifted),
        ],
    }
    owner = uuid4()
    registry = registry_over(tmp_path, document, owner)
    try:
        names = registry.signaled("đọc data root t.csv", 3)
        assert names == ("mcp.data-root.csv_rows",)
        assert await registry.begin_turn(owner, names) == names
        assert [item["name"] for item in registry.catalog()] == list(names)
        assert registry.get("mcp.notes.csv_rows") is None
        result = await registry.execute(
            owner, "mcp.data-root.csv_rows", {"file": "t.csv"}
        )
        assert "1" in result.text
        # Naming the drifted server fails only that turn's discovery and exposes nothing.
        with pytest.raises(McpError) as drift:
            await registry.begin_turn(owner, registry.signaled("notes", 3))
        assert drift.value.code == "schema_drift"
        assert registry.catalog() == ()
    finally:
        await registry.close()


def test_a_turn_names_at_most_two_servers(tmp_path):
    document = {
        "version": 1,
        "servers": [
            librarian_row(tmp_path, name, keywords=["sổ sách"])
            for name in ("one", "two", "three")
        ],
    }
    registry = registry_over(tmp_path, document)
    assert registry.signaled("mở sổ sách", 3) == (
        "mcp.one.csv_rows",
        "mcp.two.csv_rows",
    )


@pytest.mark.asyncio
async def test_a_closed_adapter_is_rebuilt_on_the_next_signaled_turn(tmp_path):
    document = {"version": 1, "servers": [librarian_row(tmp_path, "data-root")]}
    owner = uuid4()
    registry = registry_over(tmp_path, document, owner)
    try:
        names = ("mcp.data-root.csv_rows",)
        await registry.begin_turn(owner, names)
        first = registry.adapter
        # As after a timeout or a cancelled turn.
        await first.close()
        assert first.closed
        await registry.begin_turn(owner, names)
        assert registry.adapter is not first and not registry.adapter.closed
        result = await registry.execute(owner, names[0], {"file": "t.csv"})
        assert "1" in result.text
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_a_crashed_server_transport_is_rebuilt_on_the_next_signaled_turn(
    tmp_path,
):
    """A server that died or sent a bad frame closes only its transport, not the adapter."""
    document = {"version": 1, "servers": [librarian_row(tmp_path, "data-root")]}
    owner = uuid4()
    registry = registry_over(tmp_path, document, owner)
    try:
        names = ("mcp.data-root.csv_rows",)
        await registry.begin_turn(owner, names)
        first = registry.adapter
        await first.servers["data-root"].transport.close()
        assert not first.closed
        await registry.begin_turn(owner, names)
        assert registry.adapter is not first
        result = await registry.execute(owner, names[0], {"file": "t.csv"})
        assert "1" in result.text
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_a_registry_closed_by_the_host_never_respawns_servers(tmp_path):
    document = {"version": 1, "servers": [librarian_row(tmp_path, "data-root")]}
    owner = uuid4()
    registry = registry_over(tmp_path, document, owner)
    names = ("mcp.data-root.csv_rows",)
    await registry.begin_turn(owner, names)
    first = registry.adapter
    await registry.close()
    with pytest.raises(McpError) as refused:
        await registry.begin_turn(owner, names)
    assert refused.value.code == "closed"
    assert registry.adapter is first and registry.catalog() == ()


@pytest.mark.asyncio
async def test_a_server_that_exited_on_its_own_is_rebuilt_on_the_next_turn(tmp_path):
    """A CPU-ceiling retirement ends the process without closing the transport."""
    document = {"version": 1, "servers": [librarian_row(tmp_path, "data-root")]}
    owner = uuid4()
    registry = registry_over(tmp_path, document, owner)
    try:
        names = ("mcp.data-root.csv_rows",)
        await registry.begin_turn(owner, names)
        first = registry.adapter
        transport = first.servers["data-root"].transport
        transport.process.kill()
        await transport.process.wait()
        assert transport.closed is False
        await registry.begin_turn(owner, names)
        assert registry.adapter is not first
        result = await registry.execute(owner, names[0], {"file": "t.csv"})
        assert "1" in result.text
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_reads_a_step_runs_together_are_served_one_after_another(tmp_path):
    document = {"version": 1, "servers": [librarian_row(tmp_path, "data-root")]}
    owner = uuid4()
    registry = registry_over(tmp_path, document, owner)
    try:
        names = ("mcp.data-root.csv_rows",)
        await registry.begin_turn(owner, names)
        results = await asyncio.gather(
            *(registry.execute(owner, names[0], {"file": "t.csv"}) for _ in range(3))
        )
        assert all("1" in result.text for result in results)
    finally:
        await registry.close()


def test_one_letter_identifiers_and_operations_are_not_signals(tmp_path):
    row = config_row(
        identifier="a",
        bindings=[binding_row(name="mcp.a.q", operation="q")],
    )
    registry = registry_over(tmp_path, {"version": 1, "servers": [row]})
    assert registry.signaled("what is a CSV? q", 3) == ()


@pytest.mark.parametrize(
    "properties, required",
    [
        ({"model_config": {"type": "string"}}, ["model_config"]),
        ({"json": {"type": "string"}}, ["json"]),
        ({"n": {"type": "integer", "minimum": 1, "default": 0}}, []),
        ({"s": {"type": "string", "maxLength": 2, "default": "abc"}}, []),
        ({"n": {"type": "integer", "default": "10"}}, []),
        ({"b": {"type": "boolean", "default": 1}}, []),
        ({"file": {"type": "string"}}, ["file", "file"]),
        ({"file": {"type": "string"}}, ["file", "other"]),
        ({"file": {"type": "string", "default": "x"}}, ["file"]),
    ],
)
def test_schemas_the_model_cannot_honor_exactly_are_refused(
    tmp_path, properties, required
):
    row = config_row(
        bindings=[binding_row(schema=schema_with(properties, required=required))]
    )
    with pytest.raises(McpError) as refused:
        load_server_specs(
            {"ASSISTANT_MCP_CONFIG_FILE": str(server_file(tmp_path, row))}
        )
    assert refused.value.code == "invalid_configuration"


def test_a_bounded_default_inside_its_bounds_is_admitted(tmp_path):
    properties = {
        "file": {"type": "string"},
        "n": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
    }
    row = config_row(bindings=[binding_row(schema=schema_with(properties))])
    assert load_server_specs(
        {"ASSISTANT_MCP_CONFIG_FILE": str(server_file(tmp_path, row))}
    )


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_are_invalid_configuration(tmp_path, constant):
    properties = {"file": {"type": "string"}, "n": {"type": "number", "default": 1.5}}
    document = {
        "version": 1,
        "servers": [config_row(bindings=[binding_row(schema=schema_with(properties))])],
    }
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps(document).replace("1.5", constant))
    with pytest.raises(McpError) as refused:
        load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    assert refused.value.code == "invalid_configuration"


def test_a_repeated_key_inside_a_valid_row_is_refused(tmp_path):
    good = json.dumps({"version": 1, "servers": [config_row()]})
    path = tmp_path / "good.json"
    path.write_text(good)
    assert load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    repeated = good.replace(
        '"identifier": "data-root"', '"identifier": "other", "identifier": "data-root"'
    )
    assert repeated != good
    path.write_text(repeated)
    with pytest.raises(McpError) as refused:
        load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(path)})
    assert refused.value.code == "invalid_configuration"


def test_a_valid_but_oversized_file_and_a_written_fifo_are_refused(tmp_path):
    import os

    good = json.dumps({"version": 1, "servers": [config_row()]}).encode()
    fine = tmp_path / "fine.json"
    fine.write_bytes(good + b" " * (262144 - len(good)))
    assert load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(fine)})
    big = tmp_path / "big.json"
    big.write_bytes(good + b" " * (262145 - len(good)))
    with pytest.raises(McpError):
        load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(big)})
    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)
    holder = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        # A writer has put a whole valid document in the pipe: only S_ISREG refuses it.
        os.write(holder, good)
        with pytest.raises(McpError):
            load_server_specs({"ASSISTANT_MCP_CONFIG_FILE": str(fifo)})
    finally:
        os.close(holder)


def test_an_unexpected_build_error_becomes_invalid_configuration(tmp_path, monkeypatch):
    from src.application.services import mcp_runtime

    specs = load_server_specs(
        {"ASSISTANT_MCP_CONFIG_FILE": str(server_file(tmp_path, config_row()))}
    )

    def broken(*args, **kwargs):
        raise ValueError("invalid_mcp_registry")

    monkeypatch.setattr(mcp_runtime, "McpAdapter", broken)
    with pytest.raises(McpError) as refused:
        build_registry(uuid4(), specs)
    assert refused.value.code == "invalid_configuration"


@pytest.mark.asyncio
async def test_the_tool_registry_offers_only_the_signaled_names_in_signal_order():
    from test_mcp_adapter import Peer
    from tests.test_agent_catalog_extras import ReadyTools

    from src.application.services.mcp_adapter import McpAdapter, McpServer, McpTool
    from src.application.services.mcp_registry import McpBinding, McpRegistry
    from src.application.services.tool_registry import ToolRegistry

    owner = uuid4()
    peer = Peer()
    operations = ("echo", "echo2")
    tools = tuple(
        McpTool(name, EchoArguments, schema_digest(EchoArguments), True)
        for name in operations
    )

    def both(method, response):
        if method == "tools/list":
            response["result"]["tools"] = [
                {"name": name, "inputSchema": peer.schema} for name in operations
            ]
        return response

    peer.transform = both
    mcp = McpRegistry(
        McpAdapter(owner, (McpServer("fixture", owner, peer, tools),), profile="core"),
        (
            McpBinding("mcp.fixture.echo", "fixture", "echo", "R", "One."),
            McpBinding("mcp.fixture.echo2", "fixture", "echo2", "R", "Two."),
        ),
    )
    try:
        await mcp.discover(owner)

        def offered(selected):
            return [
                item["name"]
                for item in ToolRegistry(
                    ReadyTools(), owner, mcp=mcp, mcp_names=selected
                ).catalog()
                if item["name"].startswith("mcp.")
            ]

        assert offered(None) == ["mcp.fixture.echo", "mcp.fixture.echo2"]
        assert offered(("mcp.fixture.echo2",)) == ["mcp.fixture.echo2"]
        assert offered(("mcp.fixture.echo2", "mcp.fixture.echo")) == [
            "mcp.fixture.echo2",
            "mcp.fixture.echo",
        ]
        assert offered(()) == []
        assert offered(("mcp.fixture.unknown",)) == []
    finally:
        await mcp.close()


def test_startup_without_a_workspace_owner_logs_why_mcp_is_off(
    tmp_path, monkeypatch, caplog
):
    from tests.test_product_harness import planning_app, planning_client

    monkeypatch.setenv(
        "ASSISTANT_MCP_CONFIG_FILE", str(server_file(tmp_path, config_row()))
    )
    app, spec = planning_app(tmp_path, uuid4(), tmp_path / "history", workspaces=0)
    with caplog.at_level("ERROR"):
        with planning_client(app):
            assert app.state.mcp_registry is None
    assert "product_mcp_disabled code=no_workspace_owner" in caplog.text


def test_status_reports_a_configured_registry_as_chat_ready(tmp_path):
    from types import SimpleNamespace

    from apps.harness.routes import service_capabilities

    registry = registry_over(tmp_path, {"version": 1, "servers": [config_row()]})
    app = SimpleNamespace(state=SimpleNamespace(mcp_registry=registry))
    report = service_capabilities(app, tools_authorized=True)["mcp"]
    assert (report["chat"], report["reason"]) == (True, "explicit_tool")
    assert service_capabilities(app, tools_authorized=False)["mcp"]["chat"] is False


# --- the Kết nối panel's server list (GET /mcp/servers) -------------------------------------


def test_describe_lists_the_configured_servers_without_spawning(tmp_path):
    second = config_row(
        identifier="notes",
        args=["/srv/notes"],
        keywords=["ghi chú"],
        bindings=[{**config_row()["bindings"][0], "name": "mcp.notes.csv_rows"}],
    )
    registry = registry_over(
        tmp_path, {"version": 1, "servers": [config_row(), second]}
    )
    assert registry.describe() == [
        {
            "id": "data-root",
            "scope": ["/tmp/anywhere"],
            "keywords": [],
            "tools": [
                {
                    "name": "mcp.data-root.csv_rows",
                    "operation": "csv_rows",
                    "effect": "R",
                    "description": "Read rows of one approved CSV.",
                }
            ],
        },
        {
            "id": "notes",
            "scope": ["/srv/notes"],
            "keywords": ["ghi chú"],
            "tools": [
                {
                    "name": "mcp.notes.csv_rows",
                    "operation": "csv_rows",
                    "effect": "R",
                    "description": "Read rows of one approved CSV.",
                }
            ],
        },
    ]
    # Nothing was spawned: the transports only checked their script hashes.
    assert registry.turn_names == frozenset()


def servers_client(tmp_path, monkeypatch, registry, name="app"):
    root = tmp_path / name
    root.mkdir()
    return signal_client(root, monkeypatch, registry, 0)[0]


def test_mcp_servers_route_shows_the_owner_its_servers_with_home_paths(
    auth_settings, tmp_path, monkeypatch
):
    from tests.test_product_harness import PREFIX

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    owner, other = auth_settings["principals"]
    row = config_row(args=[str(home / "AevraWorkspace")], keywords=["thư mục"])
    registry = registry_over(tmp_path, {"version": 1, "servers": [row]}, owner)
    client = servers_client(tmp_path, monkeypatch, registry)
    with client:
        mine = client.get(PREFIX + "/mcp/servers", headers=auth_settings["headers"][0])
        theirs = client.get(
            PREFIX + "/mcp/servers", headers=auth_settings["headers"][1]
        )
        anonymous = client.get(PREFIX + "/mcp/servers")
    assert mine.status_code == 200
    body = mine.json()
    assert body["enabled"] is True
    assert [server["id"] for server in body["servers"]] == ["data-root"]
    assert body["servers"][0]["scope"] == ["~/AevraWorkspace"]
    assert body["servers"][0]["keywords"] == ["thư mục"]
    assert body["servers"][0]["tools"][0]["operation"] == "csv_rows"
    # Another principal never learns the owner's folders.
    assert theirs.json() == {"enabled": False, "servers": [], "reason": "other_owner"}
    assert anonymous.status_code == 401
    assert other != owner


def test_mcp_servers_route_without_a_registry_or_with_a_failing_one(
    auth_settings, tmp_path, monkeypatch, caplog
):
    from tests.test_product_harness import PREFIX

    owner = auth_settings["principals"][0]
    client = servers_client(tmp_path, monkeypatch, None, "bare")
    with client:
        none = client.get(PREFIX + "/mcp/servers", headers=auth_settings["headers"][0])
    assert none.json() == {"enabled": False, "servers": []}
    registry = registry_over(tmp_path, {"version": 1, "servers": [config_row()]}, owner)

    def broken():
        raise RuntimeError("config gone")

    registry.describe = broken
    client = servers_client(tmp_path, monkeypatch, registry)
    with caplog.at_level("WARNING"):
        with client:
            failed = client.get(
                PREFIX + "/mcp/servers", headers=auth_settings["headers"][0]
            )
    assert failed.json() == {
        "enabled": True,
        "servers": [],
        "reason": "describe_failed",
    }
    assert "product_mcp_servers_unavailable" in caplog.text
    assert "config gone" not in caplog.text


def test_home_relative_shortens_only_paths_under_home(monkeypatch):
    from apps.harness.routes import home_relative

    monkeypatch.setenv("HOME", "/home/owner")
    assert home_relative("/home/owner") == "~"
    assert home_relative("/home/owner/AevraWorkspace") == "~/AevraWorkspace"
    assert home_relative("/home/owner2/x") == "/home/owner2/x"
    assert home_relative("/srv/data") == "/srv/data"
    assert home_relative(3) == 3
