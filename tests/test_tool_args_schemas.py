"""The argument schemas the model sees agree with the host's validators."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict, Field

from apps.harness import chat_tools
from src.application.services.mcp_adapter import (
    McpAdapter,
    McpServer,
    McpTool,
    schema_digest,
)
from src.application.services.mcp_registry import McpBinding, McpRegistry
from src.application.services.tool_registry import (
    ARGS_SCHEMAS,
    CALC_EXPRESSION_CHARS,
    OPEN_ARGS,
    ToolRegistry,
    mcp_args_schema,
)

from test_mcp_adapter import EchoArguments, Peer
from schema_check import conforms


class FakeTools:
    def __init__(self):
        self.calls = []

    async def run(self, owner, call, run_id):
        self.calls.append((call.name, call.argument))
        return SimpleNamespace(
            failed=False, code=None, evidence=f"{call.name}:{call.argument}".encode()
        )


class FakeRetrieval:
    def __init__(self):
        self.calls = []

    def operation(self, owner, query, *, top_k=5, file_ids=None):
        self.calls.append((query, top_k, file_ids))
        return Operation()


class Operation:
    async def __aenter__(self):
        return {"hits": []}, ()

    async def __aexit__(self, *_):
        return False


def builtin_registry(**kwargs):
    return ToolRegistry(FakeTools(), uuid4(), max_items=16, **kwargs)


def test_catalog_schema_copies_cannot_mutate_host_schema():
    registry = builtin_registry()
    position = [item["name"] for item in registry.catalog()].index("web.search")
    entry = registry.catalog()[position]
    entry["args"]["properties"]["query"]["maxLength"] = 10**9
    entry["args"]["required"].clear()
    assert ARGS_SCHEMAS["web.search"]["properties"]["query"]["maxLength"] == 513
    assert ARGS_SCHEMAS["web.search"]["required"] == ["query"]
    assert registry.catalog()[position]["args"] == ARGS_SCHEMAS["web.search"]


def test_no_schema_lets_the_model_supply_owner_root_namespace_or_workspace():
    forbidden = {"owner", "owner_id", "root", "namespace", "workspace", "path"}
    for name, schema in ARGS_SCHEMAS.items():
        # workspace.read takes a path relative to the selected workspace, which the
        # workspace service resolves and confines (ADR-209 §11); never a host path.
        allowed = {"path"} if name == "workspace.read" else set()
        assert not (forbidden - allowed) & set(schema["properties"]), name
        assert schema["additionalProperties"] is False


@pytest.mark.asyncio
async def test_explicit_tool_args_reach_validator_as_declared():
    tools = FakeTools()
    registry = ToolRegistry(tools, uuid4())
    for name, args, expected in [
        ("web.search", {"query": "tin tức"}, ("search", "tin tức")),
        ("web.fetch", {"url": "https://example.org"}, ("fetch", "https://example.org")),
        ("calc", {"expression": "1+2"}, ("calc", "1+2")),
        ("time.now", {}, ("time", "")),
    ]:
        assert conforms(registry.get(name).args_schema, args)
        await registry.execute(name, args)
        assert tools.calls[-1] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["knowledge.search", "file.search"])
@pytest.mark.parametrize(
    "args",
    [
        {"query": "x"},
        {"query": "x", "top_k": 1},
        {"query": "x", "top_k": 10},
        {"query": "x", "file_ids": [str(uuid4())]},
        {"query": "x", "file_ids": []},
        {"query": ""},
        {"query": "x", "top_k": 0},
        {"query": "x", "top_k": 11},
        {"query": "x", "top_k": True},
        {"query": "x", "top_k": 2.0},
        {"query": "x", "file_ids": ["not-a-uuid"]},
        {"query": "x", "file_ids": "not-a-list"},
        {"query": 3},
        {},
    ],
)
async def test_search_schema_agrees_with_validator(tool, args):
    """The grammar never excludes a host-valid value; past a bound only the host decides.

    A value one past a bound (top_k 11, a 17th file id) is admitted on purpose, so a value the
    grammar would otherwise have cut is refused by the host instead of running cut.
    """
    registry = builtin_registry(retrieval=FakeRetrieval())
    try:
        await registry.execute(tool, args)
        accepted = True
    except ValueError as error:
        assert str(error) == "invalid_tool_args"
        accepted = False
    admitted = conforms(registry.get(tool).args_schema, args)
    assert admitted or not accepted
    if args.get("top_k") == 11:
        assert admitted and not accepted


def test_byte_bounded_text_never_excludes_a_host_valid_value():
    # One ASCII character per byte: the longest host-valid ASCII text fits the grammar.
    # One past each host bound is admitted, so a grammar cut is always refused by the host.
    search = ARGS_SCHEMAS["web.search"]["properties"]["query"]
    assert conforms(search, "a" * 513) and not conforms(search, "a" * 514)
    knowledge = ARGS_SCHEMAS["knowledge.search"]["properties"]["query"]
    assert conforms(knowledge, "a" * 4097) and not conforms(knowledge, "a" * 4098)
    calc = ARGS_SCHEMAS["calc"]["properties"]["expression"]
    # One character over the host bound is admitted on purpose: the host refuses it.
    assert conforms(calc, "1" * 1024) and conforms(calc, "1" * 1025)
    assert not conforms(calc, "1" * 1026)
    url = ARGS_SCHEMAS["web.fetch"]["properties"]["url"]
    assert not conforms(url, "")
    assert conforms(url, "h" * 2049) and not conforms(url, "h" * 2050)


def test_file_schemas_match_file_tool_bounds():
    read = ARGS_SCHEMAS["file.read_range"]
    file_id = str(uuid4())
    assert conforms(read, {"file_id": file_id})
    assert conforms(read, {"file_id": file_id, "unit": "page", "start": 1, "end": 3})
    assert not conforms(read, {"file_id": file_id, "unit": "chapter"})
    assert not conforms(read, {"file_id": file_id, "start": 0})
    assert not conforms(read, {"file_id": "x"})
    assert not conforms(read, {"start": 1})
    grep = ARGS_SCHEMAS["file.grep"]
    assert conforms(grep, {"file_id": file_id, "pattern": "a", "max_matches": 50})
    assert not conforms(grep, {"file_id": file_id, "pattern": ""})
    # No grammar maximum: 100 must not decode as 10; the host refuses more than 50.
    assert conforms(grep, {"file_id": file_id, "pattern": "a", "max_matches": 100})
    assert conforms(grep, {"file_id": file_id, "pattern": "a" * 1025})
    assert not conforms(grep, {"file_id": file_id, "pattern": "a" * 1026})
    assert not conforms(grep, {"file_id": file_id, "pattern": "a", "max_matches": 0})
    assert ARGS_SCHEMAS["file.outline"]["required"] == ["file_id"]


def test_memory_schema_matches_exact_key_set_validator():
    memory = ARGS_SCHEMAS["memory.remember"]
    assert set(memory["required"]) == {"text", "approved"} == set(memory["properties"])
    assert conforms(memory, {"text": "x", "approved": False})
    # The model can never decode approval authority; only the owner's record grants it.
    assert not conforms(memory, {"text": "x", "approved": True})
    assert not conforms(memory, {"text": "x"})
    assert not conforms(memory, {"text": "x", "approved": "yes"})


class NestedArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    inner: EchoArguments


class OptionalArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str | None = None


class BoundedArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    count: int = Field(default=1, ge=1, le=5)
    flag: bool = False


def test_mcp_plain_bounded_schema_is_kept_and_metadata_is_dropped():
    schema = mcp_args_schema(EchoArguments.model_json_schema())
    assert schema == {
        "type": "object",
        "additionalProperties": False,
        "required": ["text"],
        # 2n+1 grammar units: a cut string has at least n+1 code points, so the peer's
        # validator refuses it even when the grammar counted escaped astral characters.
        "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 257}},
    }
    bounded = mcp_args_schema(BoundedArguments.model_json_schema())
    # No grammar maximum (digits would be cut); the peer's validator refuses over 5.
    assert bounded["properties"]["count"] == {"type": "integer", "minimum": 1}
    assert "title" not in json.dumps(bounded)


@pytest.mark.parametrize(
    "declared",
    [
        NestedArguments.model_json_schema(),
        OptionalArguments.model_json_schema(),
        {"type": "object", "properties": {"x": {"$ref": "#/$defs/x"}}},
        {"type": "object", "additionalProperties": True},
        {"type": "object", "properties": {"x": {"type": "object"}}},
        {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["y"]},
        {
            "type": "object",
            "properties": {f"k{index}": {"type": "string"} for index in range(17)},
        },
        {"type": "array"},
        "not a schema",
        None,
    ],
)
def test_mcp_non_plain_schema_falls_back_to_generic_object(declared):
    assert mcp_args_schema(declared) == OPEN_ARGS


@pytest.mark.asyncio
async def test_mcp_catalog_uses_host_reviewed_local_model_schema():
    owner = uuid4()
    tool = McpTool("echo", EchoArguments, schema_digest(EchoArguments), True)
    adapter = McpAdapter(
        owner, (McpServer("fixture", owner, Peer(), (tool,)),), profile="core"
    )
    mcp = McpRegistry(
        adapter,
        (McpBinding("mcp.fixture.echo", "fixture", "echo", "R", "Read fixture"),),
    )
    try:
        await mcp.discover(owner)
        registry = ToolRegistry(FakeTools(), owner, mcp=mcp)
        entry = next(
            item for item in registry.catalog() if item["name"] == "mcp.fixture.echo"
        )
        assert entry["args"] == mcp_args_schema(EchoArguments.model_json_schema())
        assert set(entry) == {"name", "effect", "description", "args"}
    finally:
        await mcp.close()


@pytest.mark.asyncio
async def test_grammar_valid_but_host_invalid_args_still_fail_in_validator():
    """Blank text satisfies minLength yet the host validator still refuses it."""
    registry = builtin_registry(retrieval=FakeRetrieval())
    args = {"query": "   "}
    assert conforms(registry.get("knowledge.search").args_schema, args)
    with pytest.raises(ValueError, match="invalid_tool_args"):
        await registry.execute("knowledge.search", args)


def test_chat_tool_bounds_still_match_declared_schemas():
    # The grammar admits one character over the host bound, so a cut is always refused.
    limit = chat_tools.CALC_INPUT_CHARS
    assert chat_tools.CALC_CHARS == limit == CALC_EXPRESSION_CHARS
    assert ARGS_SCHEMAS["calc"]["properties"]["expression"]["maxLength"] == limit + 1


def test_stream_maps_agent_outcomes_to_their_own_code():
    """/chat/stream reports agent_timeout (and other agent codes) instead of a generic failure."""
    from apps.harness.routes import AGENT_STREAM_CODES, stream_error_code
    from apps.harness.service import HarnessError

    for code in ("agent_timeout", "approval_required", "agent_budget_exhausted"):
        assert code in AGENT_STREAM_CODES
        assert stream_error_code(HarnessError(code, 504), None, started=True) == code
    assert (
        stream_error_code(HarnessError("something_else", 500), None, started=True)
        != "something_else"
    )


# --- ADR-209: code.run arguments ------------------------------------------------------------


def test_code_run_schema_variant():
    schema = ARGS_SCHEMAS["code.run"]
    ident = str(uuid4())
    assert conforms(schema, {"code": "print(1)"})
    # Without code inputs the closed object has no files property (ADR-209 §7.1).
    assert not conforms(schema, {"code": "print(1)", "files": [ident]})
    assert not conforms(schema, {})
    assert not conforms(schema, {"code": ""})
    assert not conforms(schema, {"code": "x", "path": "/etc"})
    assert not conforms(schema, {"code": "x", "files": ["bad"]})
    # One character past the host bound, so a closed string is refused, not cut.
    assert conforms(schema, {"code": "x" * 12001})
    assert not conforms(schema, {"code": "x" * 12002})


def test_code_run_files_admit_only_the_turn_input_ids():
    from src.application.services.tool_registry import code_run_args_schema

    ident = str(uuid4())
    schema = code_run_args_schema([ident, "inline-1"])
    for files in ([ident], ["inline-1"], [ident, "inline-1"]):
        assert conforms(schema, {"code": "x", "files": files})
    for files in ([str(uuid4())], ["inline-2"], [1], "inline-1"):
        assert not conforms(schema, {"code": "x", "files": files})
    assert code_run_args_schema() == ARGS_SCHEMAS["code.run"]
    assert code_run_args_schema(["", 3]) == ARGS_SCHEMAS["code.run"]
