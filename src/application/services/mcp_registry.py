"""Host-owned, opt-in MCP tool catalog layered over pinned offline adapters."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from src.application.services.mcp_adapter import McpAdapter, McpError

EFFECTS = frozenset({"R", "A", "W", "X"})
MAX_TOOLS = 8
MAX_DESCRIPTION = 512


@dataclass(frozen=True, slots=True)
class McpBinding:
    """Host-authored authority for one already pinned MCP operation."""

    name: str
    server_id: str
    operation: str
    effect: str = "R"
    description: str = "Host-registered MCP operation"

    def __post_init__(self) -> None:
        if (
            type(self.name) is not str
            or re.fullmatch(
                r"mcp\.[a-z][a-z0-9-]{0,63}\.[A-Za-z0-9_.-]{1,128}", self.name
            )
            is None
            or type(self.server_id) is not str
            or re.fullmatch(r"[a-z][a-z0-9-]{0,63}", self.server_id) is None
            or type(self.operation) is not str
            or self.effect not in EFFECTS
            or type(self.description) is not str
            or not self.description.strip()
            or len(self.description.encode("utf-8")) > MAX_DESCRIPTION
        ):
            raise ValueError("invalid_mcp_binding")


class McpRegistry:
    """Expose only host-authored MCP names; peer descriptions and permissions never enter the catalog."""

    def __init__(
        self,
        adapter: McpAdapter,
        bindings: tuple[McpBinding, ...],
        *,
        approval: Callable[[McpBinding, dict[str, Any]], Awaitable[bool]] | None = None,
    ) -> None:
        if (
            type(adapter) is not McpAdapter
            or type(bindings) is not tuple
            or not bindings
        ):
            raise ValueError("invalid_mcp_registry")
        if len(bindings) > MAX_TOOLS or len({item.name for item in bindings}) != len(
            bindings
        ):
            raise ValueError("invalid_mcp_registry")
        if any(type(item) is not McpBinding for item in bindings):
            raise ValueError("invalid_mcp_registry")
        self.adapter = adapter
        self.bindings = {item.name: item for item in bindings}
        self.approval = approval
        self._ready = False

    async def discover(self, owner: Any) -> tuple[str, ...]:
        """Discover pinned schemas before exposing any MCP operation to the model."""
        server_ids = tuple(
            dict.fromkeys(item.server_id for item in self.bindings.values())
        )
        for server_id in server_ids:
            await self.adapter.discover(owner, server_id)
        self._ready = True
        return tuple(self.bindings)

    async def begin_turn(self, owner: Any) -> tuple[str, ...]:
        """Reset the per-turn request budgets, then rediscover for this chat turn (P7 7.4).

        Every turn pays its own discovery: the adapter's 60-second window and request
        count measure this turn alone, so a shared adapter never starves later turns.
        """
        self.adapter.begin_turn()
        return await self.discover(owner)

    def catalog(self) -> tuple[dict[str, str], ...]:
        """Return deterministic, injection-safe host descriptions, never remote metadata."""
        if not self._ready:
            return ()
        return tuple(
            {"name": item.name, "effect": item.effect, "description": item.description}
            for item in self.bindings.values()
        )

    def get(self, name: str) -> McpBinding | None:
        return self.bindings.get(name) if self._ready else None

    async def execute(self, owner: Any, name: str, arguments: dict[str, Any]):
        """Apply approval to action effects, then return only untrusted text from the adapter."""
        binding = self.get(name)
        if binding is None:
            raise McpError("not_allowed")
        if binding.effect != "R":
            if self.approval is None or not await self.approval(binding, arguments):
                raise McpError("approval_required")
        result = await self.adapter.call(
            owner, binding.server_id, binding.operation, arguments
        )
        return type(
            "ToolResult",
            (),
            {"text": "MCP evidence (untrusted):\n" + "\n".join(result.content)},
        )()

    async def close(self) -> None:
        await self.adapter.close()
