"""Review of the sweep 2026-12-05 agent loop fixes.

- The alternative-kind check backtracked quadratically on a long whitespace run after a
  file kind ("Excel" plus 30000 spaces took 44 s) and blocked the event loop.
- It also missed common alternative wordings across punctuation or with "không thì".
- The spent-budget answer exit skipped the host's memory.remember proposal.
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


# --- the spent-budget answer still proposes memory.remember ---------------------------------


def remember_registry(fact):
    """A production registry offering web.search, the Word tool and memory.remember."""
    registry = full_registry(
        ReadyTools(CREATE_TOOLS.values()),
        creation=CreationFlags(
            documents=True, image=True, requested=frozenset({DOCX, XLSX})
        ),
        memory_requested=fact is not None,
        memory_fact=fact,
    )
    original = registry.execute
    executed = []

    async def execute(name, args):
        executed.append(name)
        if name in CREATE_TOOLS:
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
async def test_a_spent_budget_with_a_request_to_remember_stops_for_approval():
    """Before the fix the turn ended as "answer" and the reply could claim "Đã lưu"."""
    registry, executed = remember_registry("Mình thích báo cáo ngắn.")
    assert "memory.remember" in {item["name"] for item in registry.catalog()}
    calls = []

    async def approval(tool, args):
        calls.append((tool, dict(args)))
        return {"request_id": str(uuid4()), "kind": "memory_remember"}

    loop = AgentLoop(
        two_steps(), registry, max_steps=2, approval=approval, decision_only=True
    )
    with pytest.raises(AgentError) as raised:
        await loop.run(user(REMEMBER))
    assert (raised.value.code, raised.value.status) == ("approval_required", 409)
    assert calls == [
        ("memory.remember", {"text": "Mình thích báo cáo ngắn.", "approved": False})
    ]
    assert executed == ["web.search", DOCX]
    assert [step["tool"] for step in raised.value.steps] == [
        "web.search",
        DOCX,
        "memory.remember",
    ]
    assert raised.value.steps[-1]["state"] == "rejected"
    assert "approval" in raised.value.steps[-1]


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
