"""Ask CORE for one calculation from single figures and build its workbook (ADR-233 §2.8)."""

import contextlib
import logging
import re

from apps.harness.core_pool import working
from src.application.services import cost_sheet, figure_sheet, plan_review
from src.application.services.office_plan_contract import OfficePlanError, validate_plan

LOGGER = logging.getLogger(__name__)
ASK_SECONDS = 60
# "Tháng 1", "ngày 5/1", "năm 2027" name a time, they are no figures to calculate with.
TIMES = re.compile(
    r"(?:tháng|ngày|năm|quý|tuần|lớp|khóa|phòng) \d+(?:/\d+)*(?![\d.,%])|\d+/\d+(?:/\d+)?",
    re.IGNORECASE,
)


def figures_said(request):
    """(Every way the figures may be read, those that have to stand in the sheet)."""
    from apps.harness import document_tools

    text = plan_review.read_words(request)
    decimals = cost_sheet.numbers(text)
    # "1,1 triệu" is 1.100.000 and no 1,1.
    bare = cost_sheet.numbers(cost_sheet.MONEY.sub(" ", text))
    held = {float(n) for n in document_tools.given_numbers(text)} | decimals
    money = {float(n) for n in document_tools.amounts(plan_review.flat(text))}
    rates = {float(rate) for rate in cost_sheet.asked_rates(text)}
    asked = {n for n in money if n >= 1000} | bare | rates
    return held | rates, asked


def leaves_out(plan, request):
    """Whether a cost list holds less than the user gave: two figures or more stand nowhere.

    "640 km, 7,5 lít trên 100 km, 21 nghìn một lít" became one line of petrol without its litres
    (2026-12-30).
    """
    text = plan_review.read_words(request)
    held = set()
    for sheet in plan["sheets"]:
        for cell in (cell for row in sheet["rows"] for cell in row):
            for part in (cell.get("value"), cell.get("formula")):
                if type(part) in (int, float):
                    held.add(float(part))
                elif type(part) is str:
                    held |= {float(n) for n in re.findall(r"\d+(?:\.\d+)?", part)}
                    held |= cost_sheet.numbers(part)
    lost = 0
    for found in re.finditer(r"(?<![\w.,])\d+(?:[.,]\d+)*(?!\w)", TIMES.sub(" ", text)):
        from apps.harness import document_tools

        around = TIMES.sub(" ", text)[found.start() : found.end() + 12]
        ways = {float(n) for n in document_tools.given_numbers(around)}
        ways |= cost_sheet.numbers(around)
        lost += not ways & held
    return lost > 1


async def figure_plan(tools, call):
    """(The decoded workbook, its checked plan, the results in words), or None."""
    from apps.harness import document_tools

    request = document_tools.owner_request(call)
    count = len(re.findall(r"\d+(?:[.,]\d+)*", TIMES.sub(" ", request)))
    if count < figure_sheet.LEAST_FIGURES:
        return None
    held, asked = figures_said(request)
    said = (
        f"{figure_sheet.TASK}The user's own line: “{plan_review.read_words(request)}”"
    )
    messages, outcome = [dict(role="user", content=said)], "failed"
    schema = document_tools.plan_schema(call, figure_sheet.SCHEMA)
    refused = contextlib.suppress(document_tools.CreationFailure, KeyError, TypeError)
    with refused, document_tools.plan_failures(call, "xlsx"):
        async with working(ASK_SECONDS):
            for _ in range(2):
                raw, _meter = await document_tools.planner(tools).plan(
                    messages, schema=schema, evidence=(), now=tools.clock()
                )
                plan = document_tools.decode_plan(raw)
                if not plan["fits"]:
                    outcome = "other_sheet"
                    break
                plan = figure_sheet.tidy(plan)
                wrong = figure_sheet.faults(plan, held, asked)
                outcome = "faults" if wrong else "built"
                if not wrong:
                    break
                messages = document_tools.noted_messages(
                    messages,
                    "\n\nHost note: the previous answer was wrong: "
                    + "; ".join(wrong[:8])
                    + ".",
                )
    LOGGER.info(
        "chat_tool_figure_sheet tool_call_id=%s outcome=%s", call.identifier, outcome
    )
    if outcome != "built":
        return None
    decoded = figure_sheet.workbook(plan)
    decoded["title"] = plan_review.readable_title(
        decoded["title"], document_tools.request_text(call), request
    )
    with contextlib.suppress(OfficePlanError):
        return decoded, validate_plan("xlsx", decoded), figure_sheet.told(plan)
    return None
