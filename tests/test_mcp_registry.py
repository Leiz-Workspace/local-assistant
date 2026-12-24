"""Compliance tests for the host-owned opt-in MCP registry."""

from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict, Field

from src.application.services.mcp_adapter import (
    McpAdapter,
    McpServer,
    McpTool,
    schema_digest,
)
from src.application.services.mcp_registry import McpBinding, McpRegistry

from test_mcp_adapter import EchoArguments, Peer


def make_registry(*, effect="R", approval=None):
    owner = uuid4()
    peer = Peer()
    tool = McpTool("echo", EchoArguments, schema_digest(EchoArguments), True)
    server = McpServer("fixture", owner, peer, (tool,))
    adapter = McpAdapter(owner, (server,), profile="core")
    registry = McpRegistry(
        adapter,
        (
            McpBinding(
                "mcp.fixture.echo", "fixture", "echo", effect, "Read fixture evidence"
            ),
        ),
        approval=approval,
    )
    return owner, peer, registry


@pytest.mark.asyncio
async def test_registry_is_disabled_until_host_discovery_and_ignores_peer_description():
    owner, peer, registry = make_registry()
    try:
        assert registry.catalog() == ()
        assert await registry.discover(owner) == ("mcp.fixture.echo",)
        assert registry.catalog() == (
            {
                "name": "mcp.fixture.echo",
                "effect": "R",
                "description": "Read fixture evidence",
            },
        )
        result = await registry.execute(owner, "mcp.fixture.echo", {"text": "evidence"})
        assert result.text == "MCP evidence (untrusted):\nevidence"
        assert "grant_admin" not in str(registry.catalog())
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_non_read_mcp_binding_requires_explicit_approval():
    calls = []

    async def approval(binding, arguments):
        calls.append((binding.name, arguments))
        return False

    owner, _, registry = make_registry(effect="A", approval=approval)
    try:
        await registry.discover(owner)
        with pytest.raises(Exception, match="approval_required"):
            await registry.execute(owner, "mcp.fixture.echo", {"text": "write"})
        assert calls == [("mcp.fixture.echo", {"text": "write"})]
    finally:
        await registry.close()


def test_registry_rejects_untrusted_or_unbounded_host_descriptions():
    with pytest.raises(ValueError):
        McpBinding("mcp.fixture.echo", "fixture", "echo", "R", "x" * 513)
    with pytest.raises(ValueError):
        McpBinding("mcp.fixture.echo", "fixture", "echo", "Z", "valid")
    with pytest.raises(ValueError):
        McpBinding("mcp.fixture.echo", "https://attacker", "echo", "R", "valid")


def test_registry_caps_tools_and_rejects_duplicate_host_names():
    owner, _, adapter_registry = make_registry()
    adapter = adapter_registry.adapter
    bindings = tuple(
        McpBinding(f"mcp.fixture.echo{i}", "fixture", "echo", "R", "valid")
        for i in range(9)
    )
    with pytest.raises(ValueError):
        McpRegistry(adapter, bindings)
    with pytest.raises(ValueError):
        McpRegistry(adapter, (bindings[0], bindings[0]))


class StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=128)


@pytest.mark.asyncio
async def test_begin_turn_restarts_budgets_then_rediscoveries_for_this_turn():
    """Each chat turn resets the adapter budget and pays its own discovery (P7 7.4)."""
    owner, _, registry = make_registry()
    assert await registry.begin_turn(owner) == ("mcp.fixture.echo",)
    assert registry.catalog() == (
        {
            "name": "mcp.fixture.echo",
            "effect": "R",
            "description": "Read fixture evidence",
        },
    )
    # A closed adapter stays closed across turn boundaries (fail-closed).
    await registry.close()
    from src.application.services.mcp_adapter import McpError

    with pytest.raises(McpError, match="closed"):
        await registry.begin_turn(owner)
