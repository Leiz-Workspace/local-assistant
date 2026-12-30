"""A plan refused for a formula outside the grammar is asked for once more (ADR-203 §21).

Live 2026-12-05: one workbook of a six-step turn failed with formula_refused at the formula
tokenizer. The retry adds FORMULA_PLAN_NOTE and shares PLAN_SECONDS with the first attempt;
the second plan is checked in full, and a plan is never asked for more than twice.
"""

import asyncio
import copy
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools
from apps.harness.chat_tools import parse_command
from apps.harness.document_tools import (
    COMPACT_PLAN_NOTE,
    FORMULA_PLAN_NOTE,
    CreationFailure,
    write_plan,
)
from apps.harness.inference import IncompleteCompletion
from src.application.services.office_plan_contract import (
    OfficePlanError,
    character_class,
    formula_tokens,
)
from src.application.services.plan_formulas import NOT_COUNTED
from tests.test_document_tools import WORKBOOK_PLAN
from tests.test_plan_truncated_retry import Sequence


def workbook(formula):
    """Return WORKBOOK_PLAN with its total cell set to the given formula."""
    plan = copy.deepcopy(WORKBOOK_PLAN)
    plan["sheets"][0]["rows"][3][1] = {"formula": formula}
    return plan


GOOD = workbook("=SUM(B2:B3)")
OUTSIDE = workbook("=B2×B3")


def tools(planner):
    """Build the minimal tools object write_plan reads."""
    app = SimpleNamespace(
        state=SimpleNamespace(product_harness=SimpleNamespace(inference=planner))
    )
    return SimpleNamespace(app=app, clock=lambda: None)


async def plan_with(planner, text="/xlsx bảng chi phí"):
    call = parse_command([{"role": "user", "content": text}])
    call.evidence = ()
    return await write_plan(tools(planner), uuid4(), call, call.name, [])


def tasks(planner):
    return [call["messages"][-1]["content"] for call in planner.calls]


@pytest.mark.asyncio
async def test_a_formula_outside_the_grammar_is_retried_once_with_the_note(caplog):
    planner = Sequence(OUTSIDE, GOOD)
    with caplog.at_level(logging.WARNING, logger=document_tools.LOGGER.name):
        _, plan = await plan_with(planner)
    assert plan["sheets"][0]["rows"][3][1]["formula"] == "=SUM(B2:B3)"
    first, second = tasks(planner)
    assert FORMULA_PLAN_NOTE not in first
    assert second == first + FORMULA_PLAN_NOTE
    assert planner.calls[0]["schema"] == planner.calls[1]["schema"]
    retry = [
        r.getMessage()
        for r in caplog.records
        if "chat_tool_plan_retry" in r.getMessage()
    ]
    assert len(retry) == 1 and "reason=formula" in retry[0]
    assert "char=U+00D7" in retry[0]
    assert "B2" not in retry[0]


@pytest.mark.asyncio
async def test_a_second_unreadable_formula_costs_its_cell_and_not_the_file():
    """ADR-233: the answer names the cell; before, the user got no workbook at all."""
    planner = Sequence(OUTSIDE, OUTSIDE)
    _, plan = await plan_with(planner)
    assert plan["sheets"][0]["rows"][3][1]["value"] == NOT_COUNTED
    assert len(planner.calls) == 2


@pytest.mark.asyncio
async def test_a_second_refused_formula_still_ends_as_formula_refused():
    planner = Sequence(OUTSIDE, workbook('=WEBSERVICE("https://example.com")'))
    with pytest.raises(CreationFailure) as error:
        await plan_with(planner)
    assert error.value.code == "formula_refused"
    assert len(planner.calls) == 2


@pytest.mark.asyncio
async def test_a_plan_is_never_asked_for_a_third_time():
    """After the truncation retry, a refused formula ends the tool without another call."""
    planner = Sequence(IncompleteCompletion("INCOMPLETE"), OUTSIDE, GOOD)
    with pytest.raises(CreationFailure) as error:
        await plan_with(planner)
    assert error.value.code == "formula_refused"
    first, second = tasks(planner)
    assert second == first + COMPACT_PLAN_NOTE
    assert FORMULA_PLAN_NOTE not in second


@pytest.mark.asyncio
async def test_a_formula_that_would_show_as_text_is_planned_once_more():
    """ADR-249: "=PREV(...)" stood as text in five cells, so a second plan is asked for."""
    planner = Sequence(workbook("=ROW()"), GOOD)
    _, plan = await plan_with(planner)
    assert len(planner.calls) == 2
    assert plan["sheets"][0]["rows"][3][1]["formula"] == "=SUM(B2:B3)"


@pytest.mark.asyncio
async def test_a_formula_in_the_value_slot_needs_no_second_plan():
    plan = copy.deepcopy(WORKBOOK_PLAN)
    plan["sheets"][0]["rows"][3][1] = "=SUM(B2:B3)"
    planner = Sequence(plan, GOOD)
    await plan_with(planner)
    assert len(planner.calls) == 1


@pytest.mark.asyncio
async def test_a_dangerous_formula_is_retried_and_never_kept():
    """An external reference fails the plan; the retried plan must pass the full check."""
    planner = Sequence(workbook("=[1]Sheet1!A1"), workbook("=[1]Sheet1!A1"))
    with pytest.raises(CreationFailure) as error:
        await plan_with(planner)
    assert error.value.code == "formula_refused"
    assert len(planner.calls) == 2


@pytest.mark.asyncio
async def test_a_plan_in_the_wrong_form_is_retried_once_and_checked_in_full():
    """2026-12-27: one refused workbook ended the turn without a file (ADR-233)."""
    bad = copy.deepcopy(GOOD)
    bad["sheets"][0]["unknown"] = 1
    planner = Sequence(bad, GOOD)
    await plan_with(planner)
    assert len(planner.calls) == 2
    planner = Sequence(bad, bad)
    with pytest.raises(CreationFailure) as error:
        await plan_with(planner)
    assert error.value.code != "formula_refused"
    assert len(planner.calls) == 2


@pytest.mark.asyncio
async def test_unparsable_json_is_retried_only_once():
    class Raw(Sequence):
        async def plan(self, messages, *, schema, evidence=(), now=None):
            self.calls.append(dict(messages=messages, schema=schema))
            return "{not json", {}

    planner = Raw()
    with pytest.raises(CreationFailure) as error:
        await plan_with(planner)
    assert error.value.code == "plan_invalid"
    assert len(planner.calls) == 2


@pytest.mark.asyncio
async def test_the_formula_retry_shares_the_plan_bound(monkeypatch):
    monkeypatch.setattr(document_tools, "PLAN_SECONDS", 0.3)

    class Slow(Sequence):
        async def plan(self, messages, *, schema, evidence=(), now=None):
            await asyncio.sleep(0.2)
            return await super().plan(messages, schema=schema)

    with pytest.raises(CreationFailure) as error:
        await plan_with(Slow(OUTSIDE, GOOD))
    assert error.value.code == "plan_timeout"


@pytest.mark.asyncio
async def test_a_cancelled_retry_propagates():
    class Cancelled(Sequence):
        async def plan(self, messages, *, schema, evidence=(), now=None):
            if self.calls:
                self.calls.append(dict(messages=messages, schema=schema))
                raise asyncio.CancelledError
            return await super().plan(messages, schema=schema)

    with pytest.raises(asyncio.CancelledError):
        await plan_with(Cancelled(OUTSIDE))


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("B2×B3", "U+00D7"),
        ("Danh sách!B2", "letter"),
        ("B2:B", "':'"),
        ("IF(A1>0,“x”,1)", "U+201C"),
        ("A1 +1", "U+00A0"),
        ("#REF!", "'#'"),
    ],
)
def test_the_refusal_names_the_character_class_only(body, expected):
    with pytest.raises(OfficePlanError) as error:
        formula_tokens(body)
    assert error.value.code == "formula_refused"
    assert error.value.check.endswith(f"char={expected}")


def test_character_class_never_names_a_letter_or_digit():
    assert character_class("é") == "letter:Ll"
    assert character_class("Z") == "letter"
    assert character_class("7") == "digit"
    assert character_class("٣") == "digit"


def test_the_formula_note_offers_header_references_and_stays_short():
    assert "[@Header]" in FORMULA_PLAN_NOTE
    assert "exactly as in the first row" in FORMULA_PLAN_NOTE
    # Live 2026-12-05: a longer note listing the refused symbols made CORE drop every
    # diacritic and divide the wrong columns.
    assert "×" not in FORMULA_PLAN_NOTE and "diacritic" not in FORMULA_PLAN_NOTE
    assert json.dumps(FORMULA_PLAN_NOTE)


@pytest.mark.asyncio
async def test_the_accepted_log_counts_the_accepted_plan(caplog):
    """Review 2026-12-05: plan_bytes named the refused first plan after a formula retry."""
    planner = Sequence(OUTSIDE, GOOD)
    with caplog.at_level(logging.INFO, logger=document_tools.LOGGER.name):
        await plan_with(planner)
    accepted = [
        r.getMessage()
        for r in caplog.records
        if "chat_tool_plan_accepted" in r.getMessage()
    ]
    size = len(json.dumps(GOOD).encode("utf-8"))
    assert len(accepted) == 1 and accepted[0].endswith(f"plan_bytes={size}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "working", ["Tổng là cộng các khoản chi: 10 + 20.", "", None, []]
)
async def test_the_working_of_a_workbook_is_asked_for_first_and_not_kept(working):
    """ADR-233: the model works a calculation out before the cells; the file has none of it."""
    planner = Sequence({"working": working, **GOOD})
    _, plan = await plan_with(planner)
    assert len(planner.calls) == 1
    assert "working" not in plan
    schema = json.dumps(planner.calls[0]["schema"])
    assert schema.index('"working"') < schema.index('"sheets"')
    assert '"working"' in tasks(planner)[0]
