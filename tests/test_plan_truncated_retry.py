"""A plan cut at the output cap is asked for once more, shorter (ADR-203 §21).

Live 2026-12-05: a workbook with two charts hit plan_truncated in one of three runs. The
retry adds COMPACT_PLAN_NOTE and shares PLAN_SECONDS with the first attempt; a second cut,
or any other incomplete answer, still ends the tool with its finite code.
"""

import asyncio
import json

import pytest

from apps.harness import document_tools
from apps.harness.document_tools import COMPACT_PLAN_NOTE
from apps.harness.inference import IncompleteCompletion
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_document_tools import FakeOffice, Planner, run_turn, tools_for

PLAN = {"title": "Bảng", "header": ["Tên"], "rows": [["A"]]}


@pytest.fixture
def store(tmp_path):
    """Open a private on-disk artifact store."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root)
    yield opened
    opened.close()


class Sequence(Planner):
    """Answer each plan call with the next item: an error to raise or a reply."""

    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers)

    async def plan(self, messages, *, schema, evidence=(), now=None):
        self.calls.append(dict(messages=messages, schema=schema))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer), {}


@pytest.mark.asyncio
async def test_a_truncated_plan_is_retried_once_with_the_compact_note(store):
    planner = Sequence(IncompleteCompletion("INCOMPLETE"), PLAN)
    tools = tools_for(store, planner, FakeOffice(b"a,b\n"))
    outcome = await run_turn(tools, "/csv danh sách")
    assert outcome.state == "done"
    assert len(planner.calls) == 2
    first, second = (call["messages"][-1]["content"] for call in planner.calls)
    assert COMPACT_PLAN_NOTE not in first
    assert second == first + COMPACT_PLAN_NOTE
    assert planner.calls[0]["schema"] == planner.calls[1]["schema"]


@pytest.mark.asyncio
async def test_a_second_cut_still_ends_as_plan_truncated(store):
    planner = Sequence(
        IncompleteCompletion("INCOMPLETE"), IncompleteCompletion("INCOMPLETE")
    )
    outcome = await run_turn(tools_for(store, planner, FakeOffice(b"x")), "/csv x")
    assert (outcome.state, outcome.code) == ("failed", "plan_truncated")
    assert len(planner.calls) == 2


@pytest.mark.asyncio
async def test_an_unverified_answer_is_not_retried(store):
    planner = Sequence(IncompleteCompletion("UNVERIFIED"), PLAN)
    outcome = await run_turn(tools_for(store, planner, FakeOffice(b"x")), "/csv x")
    assert (outcome.state, outcome.code) == ("failed", "plan_invalid")
    assert len(planner.calls) == 1


@pytest.mark.asyncio
async def test_the_retry_shares_the_plan_bound(store, monkeypatch):
    """The second attempt runs inside the same PLAN_SECONDS, never a fresh one."""
    monkeypatch.setattr(document_tools, "PLAN_SECONDS", 0.3)

    class Slow(Sequence):
        async def plan(self, messages, *, schema, evidence=(), now=None):
            await asyncio.sleep(0.2)
            return await super().plan(messages, schema=schema)

    planner = Slow(IncompleteCompletion("INCOMPLETE"), PLAN)
    outcome = await run_turn(tools_for(store, planner, FakeOffice(b"x")), "/csv x")
    assert (outcome.state, outcome.code) == ("failed", "plan_timeout")


def test_the_compact_note_keeps_the_requested_charts():
    """Live 2026-12-05: the first compact note made CORE drop both charts of a two-chart plan."""
    assert "Keep each requested chart as an entry" in COMPACT_PLAN_NOTE
    assert (
        "every cell, formula, chart and block the request asks for" in COMPACT_PLAN_NOTE
    )
