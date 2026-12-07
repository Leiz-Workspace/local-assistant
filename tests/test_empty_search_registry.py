"""A real web.search that reports an empty sources list is an empty search (2026-12-05).

The relevance gate can leave a search with no hit; the loop then treats it like a failed
read: one more search is offered, and the search hits stay the only trusted fetch targets.
A search result with no sources list at all reports no count and is never marked empty.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.agent_loop import AgentLoop
from src.application.services.tool_registry import ToolRegistry


class Tools:
    def __init__(self, sources):
        self.sources = sources
        self.calls = []

    async def run(self, owner, call, run_id):
        self.calls.append(call.name)
        result = {} if self.sources is None else {"sources": self.sources}
        return SimpleNamespace(
            failed=False,
            code=None,
            evidence="Không có kết quả.".encode(),
            result=result,
        )


class Scripted:
    def __init__(self, actions):
        self.actions, self.catalogs = list(actions), []

    async def action(self, messages, *, catalog=(), **_):
        self.catalogs.append(tuple(item["name"] for item in catalog))
        return self.actions.pop(0)


def search(query):
    return {"action": {"call": {"tool": "web.search", "args": {"query": query}}}}


ANSWER = {"action": {"answer": {"text": "ok"}}}


async def run(sources, actions):
    inference = Scripted(actions)
    loop = AgentLoop(inference, ToolRegistry(Tools(sources), uuid4()), mode="auto")
    result = await loop.run([{"role": "user", "content": "Tìm sách lịch sử Việt Nam"}])
    return inference, result


@pytest.mark.asyncio
async def test_an_empty_sources_list_offers_one_more_search():
    inference, result = await run([], [search("a"), search("b"), ANSWER])
    assert "web.search" in inference.catalogs[1]
    assert "web.search" not in inference.catalogs[2]
    assert [step["state"] for step in result.steps] == ["completed", "completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sources", [None, [{"id": "S1", "url": "https://x.vn/a"}]])
async def test_hits_or_no_sources_list_spend_the_search(sources):
    inference, _ = await run(sources, [search("a"), ANSWER])
    assert "web.search" not in inference.catalogs[1]
