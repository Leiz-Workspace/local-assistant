"""Host-owned registry for the small O2 chat catalog."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from uuid import uuid4

from apps.harness import chat_tools


@dataclass(frozen=True)
class ToolSpec:
    name: str
    effect: str
    description: str
    handler: Callable[[dict[str, Any]], Awaitable[Any]]


class ToolRegistry:
    """Immutable-per-turn catalog wrapping existing explicit chat tools."""

    def __init__(self, tools, owner, *, forced=None, max_items=8):
        self.tools, self.owner, self.forced, self.max_items = tools, owner, forced, max_items
        self._specs = self._build()

    def _build(self):
        names = ("time.now", "calc", "web.search", "web.fetch", "file.read_range")
        specs = {}
        for name in names[: self.max_items]:
            explicit = {"time.now": "time", "web.search": "search", "web.fetch": "fetch", "file.read_range": "read"}[name] if name != "calc" else "calc"
            if explicit not in chat_tools.TOOLS:
                continue
            effect = chat_tools.TOOLS[explicit].effect

            async def execute(args, _name=name, _explicit=explicit):
                call = chat_tools.ToolCall(_explicit, self._argument(_name, args))
                outcome = await self.tools.run(self.owner, call, run_id=uuid4())
                if outcome.failed:
                    error = RuntimeError(outcome.code or "tool_failed")
                    error.code = outcome.code or "tool_failed"
                    raise error
                return type("ToolResult", (), {"text": outcome.evidence.decode("utf-8", "replace")})()

            specs[name] = ToolSpec(name, effect, "Host-validated chat tool", execute)
        return specs

    def _argument(self, name, args):
        if not isinstance(args, dict):
            raise ValueError("invalid_tool_args")
        if name == "time.now":
            return str(args.get("timezone", ""))
        if name == "calc":
            return str(args.get("expression", ""))
        if name == "web.search":
            return str(args.get("query", ""))
        if name == "web.fetch":
            return str(args.get("url", ""))
        if name == "file.read_range":
            return " ".join(str(args.get(k, "")) for k in ("path", "start_line", "end_line")).strip()
        return str(args.get("request", ""))

    def catalog(self):
        return tuple({"name": s.name, "effect": s.effect, "description": s.description} for s in self._specs.values())

    def get(self, name):
        return self._specs.get(name)

    async def execute(self, name, args):
        spec = self.get(name)
        if spec is None:
            raise KeyError(name)
        return await spec.handler(args)
