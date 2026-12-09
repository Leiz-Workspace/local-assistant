"""A failed read keeps the requested creation tools, with the missing data marked (ADR-203 §19).

Live on 2026-12-05 a search outage left only a text template for "Làm bảng tính Excel so
sánh giá 5 mẫu điện thoại": next_catalog dropped the creation tools after a failed read. They
now stay, a rejected step still unlocks nothing, the decision is told not to write remembered
figures, and the planner gets a host note that no source data reached the request.
"""

from types import SimpleNamespace

import pytest

from apps.harness.inference import (
    CREATE_AFTER_FAILURE_RULE,
    build_action_request,
    create_after_failure,
    create_after_reads,
)
from src.application.services.agent_loop import (
    CREATE_AFTER,
    AgentLoop,
    data_read,
    empty_search,
    next_catalog,
    no_source_data,
)
from src.application.services.tool_registry import CREATE_TOOLS, UNSOURCED_NOTE
from tests.test_agent_create_tools import (
    MEASURED_CREATE,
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


def test_the_decision_rule_appears_only_after_a_failed_read_with_creation_offered():
    catalog = entries()
    failed = [{"tool": "web.search", "state": "failed", "code": "x"}]
    assert create_after_failure(next_catalog(catalog, failed), failed)
    content, _, _ = build_action_request(
        [{"role": "user", "content": "Làm bảng tính Excel so sánh giá"}],
        catalog=next_catalog(catalog, failed),
        action_history=failed,
    )
    assert CREATE_AFTER_FAILURE_RULE in content[-1]["content"]
    done = [{"tool": "web.search", "state": "completed"}]
    assert not create_after_failure(next_catalog(catalog, done), done)
    reads = [item for item in catalog if item["effect"] == "R"]
    assert not create_after_failure(next_catalog(reads, failed), failed)
    rejected = [{"tool": "web.fetch", "state": "rejected"}]
    assert not create_after_failure(catalog, rejected)
    assert not create_after_failure(catalog, [])


async def run(first_state):
    tools = ReadyTools(CREATE_TOOLS.values())
    inference = Scripted(
        [
            call("web.search", {"query": "giá điện thoại"}),
            call("sheet.create_xlsx", {"request": "Bảng so sánh giá 5 mẫu điện thoại"}),
            answer("Đã tạo."),
        ]
    )
    registry = full_registry(tools)
    original = registry.execute

    async def execute(name, args):
        if name == "web.search":
            if first_state == "failed":
                error = RuntimeError("down")
                error.code = "web_search_provider_unavailable"
                raise error
            if first_state == "empty":
                return SimpleNamespace(text="Không có kết quả.", urls=())
            if first_state == "found":
                return SimpleNamespace(
                    text="[S1] https://example.org giá", urls=("https://example.org",)
                )
            return SimpleNamespace(text="[S1] https://example.org giá")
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
async def test_a_failed_search_still_creates_the_file_with_the_host_note():
    tools, inference, result = await run("failed")
    assert set(MEASURED_CREATE) <= set(inference.catalogs[1])
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    argument = tools.calls[0][1].argument
    assert argument.startswith("Bảng so sánh giá 5 mẫu điện thoại")
    assert argument.endswith(UNSOURCED_NOTE)


@pytest.mark.asyncio
async def test_a_creation_after_a_completed_read_gets_no_note():
    tools, _, _ = await run("completed")
    assert UNSOURCED_NOTE not in tools.calls[0][1].argument


@pytest.mark.asyncio
async def test_an_image_after_a_failed_read_gets_no_figure_note():
    tools = ReadyTools(CREATE_TOOLS.values())
    registry = full_registry(tools)
    registry.after_failed_read = True
    await registry.execute("image.generate", {"prompt": "Phố cổ Hội An về đêm"})
    assert UNSOURCED_NOTE not in tools.calls[0][1].argument


@pytest.mark.asyncio
async def test_an_empty_search_counts_as_missing_data():
    """Live 2026-12-05: with unrelated hits dropped, an empty search brought no source data;
    the file must say the data could not be retrieved instead of filling it from memory."""
    tools, inference, result = await run("empty")
    assert tools.calls[0][1].argument.endswith(UNSOURCED_NOTE)
    assert [row["name"] for row in result.artifacts] == ["xlsx.out"]
    assert set(MEASURED_CREATE) <= set(inference.catalogs[1])


@pytest.mark.asyncio
async def test_a_search_with_hits_gets_no_note():
    tools, _, _ = await run("found")
    assert UNSOURCED_NOTE not in tools.calls[0][1].argument


def test_the_rules_treat_an_empty_search_as_no_data():
    catalog = entries()
    empty = [{"tool": "web.search", "state": "completed", "empty": True}]
    assert create_after_failure(next_catalog(catalog, empty), empty)
    content, _, _ = build_action_request(
        [{"role": "user", "content": "Làm bảng tính Excel so sánh giá"}],
        catalog=next_catalog(catalog, empty),
        action_history=empty,
    )
    assert CREATE_AFTER_FAILURE_RULE in content[-1]["content"]
    only_create = [item for item in catalog if item["name"] in CREATE_TOOLS]
    assert only_create and not create_after_reads(only_create, empty)
    assert create_after_reads(
        only_create, [{"tool": "web.search", "state": "completed"}]
    )
    assert not data_read(empty)
    assert no_source_data(empty[0]) and empty_search(empty[0])
    found = [{"tool": "web.search", "state": "completed"}]
    assert data_read(found) and not no_source_data(found[0])
    # Only web.search is ever marked empty; the flag on another tool means nothing.
    assert not empty_search({"tool": "web.fetch", "state": "completed", "empty": True})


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
