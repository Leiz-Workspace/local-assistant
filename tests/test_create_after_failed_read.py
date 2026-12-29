"""A failed read keeps the requested creation tools (ADR-203 §19).

Live on 2026-12-05 a search outage left only a text template for "Làm bảng tính Excel so
sánh giá 5 mẫu điện thoại": next_catalog dropped the creation tools after a failed read. They
now stay, and a rejected step still unlocks nothing.
"""

from types import SimpleNamespace

import pytest

from src.application.services.agent_loop import (
    CREATE_AFTER,
    AgentLoop,
    next_catalog,
)
from src.application.services.tool_registry import CREATE_TOOLS, CreationFlags
from tests.test_agent_create_tools import (
    ReadyTools,
    Scripted,
    answer,
    call,
    entries,
    full_registry,
    names,
)


@pytest.mark.parametrize("tool", sorted(CREATE_AFTER))
def test_a_rejected_read_step_never_unlocks_creation(tool):
    catalog = entries()
    rejected = names(next_catalog(catalog, [{"tool": tool, "state": "rejected"}]))
    # Nothing ran, so the step offers the first step's catalog again and nothing beyond it
    # (sweep 2026-12-05: it used to narrow to the tool's follow-ups, dropping the creation
    # tools step 0 had already offered).
    assert rejected == names(next_catalog(catalog, []))
    reads = [item for item in catalog if item["effect"] == "R"]
    after = names(next_catalog(reads, [{"tool": tool, "state": "rejected"}]))
    assert not set(after) & set(CREATE_TOOLS)
    failed = names(next_catalog(catalog, [{"tool": tool, "state": "failed"}]))
    assert set(CREATE_TOOLS) <= set(failed)


def test_an_untrusted_fetch_rejection_after_a_search_unlocks_nothing_new():
    """The provenance guard's refusal adds no tool and takes none the search had kept.

    Round 13 audit: a shortened copy of a search-hit URL was refused, and the next step then
    offered only web.fetch, so the requested Excel file was never created. The refusal never
    ran, so the next step offers what the step after the search offered.
    """
    searched = [{"tool": "web.search", "state": "completed"}]
    history = [
        *searched,
        {"tool": "web.fetch", "state": "rejected", "code": "fetch_url_untrusted"},
    ]
    assert names(next_catalog(entries(), history)) == names(
        next_catalog(entries(), searched)
    )
    reads = [item for item in entries() if item["effect"] == "R"]
    assert names(next_catalog(reads, history)) == ["web.fetch"]


async def run(first_state):
    tools = ReadyTools(CREATE_TOOLS.values())
    inference = Scripted(
        [
            call("web.search", {"query": "giá điện thoại"}),
            call("sheet.create_xlsx", {"request": "Bảng so sánh giá 5 mẫu điện thoại"}),
            answer("Đã tạo."),
        ]
    )
    registry = full_registry(
        tools,
        creation=CreationFlags(
            documents=True, image=True, requested=frozenset({"sheet.create_xlsx"})
        ),
    )
    original = registry.execute

    async def execute(name, args):
        if name == "web.search":
            if first_state == "failed":
                error = RuntimeError("down")
                error.code = "web_search_provider_unavailable"
                raise error
            return SimpleNamespace(text="Không có kết quả.", urls=())
        return await original(name, args)

    registry.execute = execute
    result = await AgentLoop(inference, registry).run(
        [
            {
                "role": "user",
                "content": "Làm bảng tính Excel so sánh giá 5 mẫu điện thoại",
            }
        ]
    )
    return tools, inference, result


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["failed", "empty"])
async def test_a_search_without_data_still_creates_the_file(state):
    tools, inference, result = await run(state)
    assert "sheet.create_xlsx" in inference.catalogs[1]
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    assert tools.calls[0][1].argument == "Bảng so sánh giá 5 mẫu điện thoại"


def test_an_empty_search_keeps_one_retry_like_a_failed_read():
    """Review 2026-12-05: after an empty search the model may search once more."""
    catalog = entries()
    empty = {"tool": "web.search", "state": "completed", "empty": True}
    assert "web.search" in names(next_catalog(catalog, [empty]))
    assert "web.search" not in names(next_catalog(catalog, [empty, dict(empty)]))
    failed = {"tool": "web.search", "state": "failed", "code": "x"}
    assert "web.search" not in names(next_catalog(catalog, [failed, empty]))
    found = {"tool": "web.search", "state": "completed"}
    assert "web.search" not in names(next_catalog(catalog, [found]))
    assert "web.search" not in names(next_catalog(catalog, [empty, found]))
