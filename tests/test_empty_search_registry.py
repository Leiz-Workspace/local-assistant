"""What a web.search step tells the loop beside its text (2026-12-05).

The validated hit addresses are the only trusted fetch targets of a search. An empty sources
list is a count of zero; a result with no sources list at all reports no count.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.tool_registry import ToolRegistry


class Tools:
    def __init__(self, sources):
        self.sources = sources

    async def run(self, owner, call, run_id):
        result = {} if self.sources is None else {"sources": self.sources}
        return SimpleNamespace(
            failed=False,
            code=None,
            evidence="Không có kết quả.".encode(),
            result=result,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sources, urls",
    [
        ([], ()),
        (None, None),
        ([{"id": "S1", "url": "https://x.vn/a"}, {"id": "S2"}], ("https://x.vn/a",)),
    ],
)
async def test_a_search_reports_its_validated_hit_addresses(sources, urls):
    registry = ToolRegistry(Tools(sources), uuid4())
    result = await registry.execute("web.search", {"query": "sách lịch sử Việt Nam"})
    assert result.urls == urls
