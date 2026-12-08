"""Review of the sweep 2026-12-05 agent loop fixes.

- The alternative-kind check backtracked quadratically on a long whitespace run after a
  file kind ("Excel" plus 30000 spaces took 44 s) and blocked the event loop.
- It also missed common alternative wordings across punctuation or with "không thì".
- The spent-budget answer exit skipped the host's memory.remember call.
"""

import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.agent_loop import (
    AgentError,
    AgentLoop,
    alternative_files,
)
from src.application.services.harness_memory import HarnessMemoryStore
from src.application.services.tool_registry import CreationFlags
from tests.test_agent_create_tools import (
    CREATE_TOOLS,
    ReadyTools,
    Scripted,
    call,
    full_registry,
)
from tests.test_agent_round13 import DOCX, XLSX, user
from tests.test_sweep_agentloop import GOOD_WORDS

# --- the alternative check runs in linear time ----------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "tạo file excel" + " " * 50000 + "x",
        "excel" + "\n" * 50000,
        ("excel" + " " * 3000) * 10,
        "excel" + " " * 50000 + "hoặc" + " " * 50000 + "csv",
        "excel hoặc " * 20000,
        "excel, " * 30000,
        ("excel hay " + " " * 3000) * 20,
    ],
)
def test_long_whitespace_after_a_kind_is_checked_quickly(text):
    """Before the fix 50000 spaces after "excel" took over a minute."""
    started = time.perf_counter()
    alternative_files(user(text))
    assert time.perf_counter() - started < 1.0


# --- strong connectives across punctuation --------------------------------------------------

REVIEW_ALTERNATIVES = [
    "Tạo file Excel, không thì CSV cũng được",
    "Tạo bảng giá vàng dạng Excel. Nếu không được thì CSV",
    "Tạo Excel; CSV cũng được",
    "Tạo file Excel hoặc nếu không thể thì một file CSV đơn giản",
    "Tạo file Excel về giá vàng hôm nay hoặc CSV",
    "Make an Excel workbook or, if that's hard, a CSV file",
    "Make either a Word document with the summary or an Excel sheet",
    "Tạo file Excel" + " " * 4000 + "hoặc CSV",
]


@pytest.mark.parametrize("text", REVIEW_ALTERNATIVES)
def test_common_alternative_wordings_are_detected(text):
    assert alternative_files(user(text))


@pytest.mark.parametrize(
    "text",
    [
        # A joining word on either side keeps two separate files.
        "Tạo file Word 5 hoặc 6 trang và file Excel số liệu",
        "Create a Word report with 5 or 6 pages and an Excel sheet",
        "Tạo file Word về chó và mèo hoặc thỏ, file Excel giá",
        # The kind after the connective is in the next sentence or too far on.
        "Tạo file Word về Python. Nếu không biết thì hỏi. File Excel bảng lương",
        "Tạo file Word, hoặc gửi cho mình bản tóm tắt dài khoảng mười dòng thôi, "
        "kèm file Excel",
        "Create a Word report or a summary of the whole quarter for the team plus a CSV",
        # A connective between two numbers is a range.
        "Tạo file Word 2 hoặc 3 trang, file Excel số liệu",
        "Create a Word report of 2 or 3 pages, an Excel sheet of figures",
        *GOOD_WORDS,
    ],
)
def test_separate_files_with_a_connective_stay_separate(text):
    assert not alternative_files(user(text))


# --- the spent-budget answer still runs memory.remember ---------------------------------------


def remember_registry(fact, memory=None):
    """A production registry offering web.search, the Word tool and memory.remember."""
    registry = full_registry(
        ReadyTools(CREATE_TOOLS.values()),
        creation=CreationFlags(
            documents=True, image=True, requested=frozenset({DOCX, XLSX})
        ),
        memory_requested=fact is not None,
        memory_fact=fact,
    )
    if memory is not None:
        registry.memory = memory
    original = registry.execute
    executed = []

    async def execute(name, args):
        executed.append(name)
        if name in CREATE_TOOLS or name == "memory.remember":
            return await original(name, args)
        return SimpleNamespace(text="[S1] doanh thu 10", urls=())

    registry.execute = execute
    return registry, executed


REMEMBER = (
    "Tìm doanh thu rồi tạo một file Word báo cáo và một file Excel số liệu. "
    "Hãy nhớ giúp mình: mình thích báo cáo ngắn."
)


def two_steps():
    return Scripted(
        [call("web.search", {"query": "doanh thu"}), call(DOCX, {"request": "Báo cáo"})]
    )


@pytest.mark.asyncio
async def test_a_spent_budget_with_a_request_to_remember_runs_the_host_memory_step(
    tmp_path,
):
    """Before the fix the turn ended as "answer" and the reply could claim "Đã lưu".

    ADR-207: the host's memory.remember call now runs (host effect M) instead of stopping;
    the turn read a web search, so it only proposes the fact for the owner's approval.
    """
    memory = HarnessMemoryStore(tmp_path)
    registry, executed = remember_registry("Mình thích báo cáo ngắn.", memory)
    assert "memory.remember" in {item["name"] for item in registry.catalog()}
    calls = []

    async def approval(tool, args):
        calls.append((tool, dict(args)))
        return {"request_id": str(uuid4()), "kind": "memory_remember"}

    events = []

    async def on_event(kind, payload):
        events.append((kind, payload))

    loop = AgentLoop(
        two_steps(), registry, max_steps=2, approval=approval, decision_only=True
    )
    result = await loop.run(user(REMEMBER), on_event=on_event)
    assert result.decision == "answer"
    assert calls == []
    assert executed == ["web.search", DOCX, "memory.remember"]
    assert [(step["tool"], step["state"]) for step in result.steps] == [
        ("web.search", "completed"),
        (DOCX, "completed"),
        ("memory.remember", "completed"),
    ]
    observation = result.observations[-1]
    assert observation.memory["type"] == "proposed"
    assert observation.memory["reason"] == "external_content"
    view = memory.view(registry.owner)
    assert view.entries == ()
    # The host rewrites the user's first-person fact about the user (owner_fact_text).
    assert view.proposals[0]["ops"][0]["text"] == "Người dùng thích báo cáo ngắn."
    (memory_call,) = [
        payload
        for kind, payload in events
        if kind == "tool_call" and payload["tool"] == "memory.remember"
    ]
    assert memory_call["effect"] == "M" and memory_call["approval"] == "none"


@pytest.mark.asyncio
async def test_a_spent_budget_in_propose_mode_still_stops_for_approval(tmp_path):
    registry, executed = remember_registry(
        "Mình thích báo cáo ngắn.", HarnessMemoryStore(tmp_path)
    )
    loop = AgentLoop(two_steps(), registry, max_steps=2, decision_only=True)
    loop.mode = "propose"
    with pytest.raises(AgentError) as raised:
        await loop.run(user(REMEMBER))
    # Propose mode stops at the first tool, before any read runs.
    assert raised.value.code == "approval_required"
    assert executed == []


@pytest.mark.asyncio
async def test_a_spent_budget_without_a_request_to_remember_still_answers():
    """Boundary: with no fact the budget exit stays an answer decision."""
    registry, _ = remember_registry(None)
    calls = []

    async def approval(tool, args):
        calls.append(tool)
        return None

    result = await AgentLoop(
        two_steps(), registry, max_steps=2, approval=approval, decision_only=True
    ).run(user(REMEMBER))
    assert result.decision == "answer"
    assert calls == []
