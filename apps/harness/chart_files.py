"""Draw the charts the user asks for when the plan of a workbook lacks them (ADR-240 §6)."""

import contextlib
import logging
import re

from apps.harness.core_pool import working
from src.application.services import cost_sheet, plan_charts, plan_review, sheet_charts
from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import (
    MAX_CHARTS,
    OfficePlanError,
    validate_plan,
)

LOGGER = logging.getLogger(__name__)
ASK_SECONDS = 30
# The user wants the chart on a sheet of its own.
APART = re.compile(
    r"\b(?:(?:work)?sheets?|tabs?|(?:\d+|mot|hai) trang"
    r"|trang (?:tinh|rieng|khac|thu|hai|ba|sau|ben|bieu do|do thi|\d+))\b"
)
LINES = {
    "failed": [sheet_charts.NO_ANSWER],
    "no_table": [sheet_charts.NO_PLACE],
    "no_place": [sheet_charts.NO_PLACE],
}


def types_in(decoded):
    """The kinds of the charts a plan holds."""
    return [c["type"] for s in decoded["sheets"] for c in s.get("charts") or ()]


def in_right_kinds(decoded, kinds):
    """(The plan with its charts in the kind the user names, the kinds still missing)."""
    sheets = decoded["sheets"]
    charts = [chart for sheet in sheets for chart in sheet.get("charts") or ()]
    charts, lacking = sheet_charts.right_kinds(charts, kinds)
    left = iter(charts)
    turned = [
        {**sheet, "charts": [next(left) for _ in sheet["charts"]]}
        if sheet.get("charts")
        else sheet
        for sheet in sheets
    ]
    return {**decoded, "sheets": turned}, lacking


async def with_asked_charts(tools, call, decoded, plan):
    """(The plan with the charts asked for, its checked form, whether any was added, lines)."""
    from apps.harness import document_tools

    request = plan_review.read_words(document_tools.owner_request(call))
    wording = document_tools.request_text(call)
    if not any(map(sheet_charts.about_chart, (request, wording))):
        return decoded, plan, False, []
    kinds = sheet_charts.named_kinds(request)
    shown, lacking = in_right_kinds(decoded, kinds)
    if shown != decoded:
        decoded = shown
        plan = {**plan, "sheets": validate_plan("xlsx", shown)["sheets"]}
    own = types_in(decoded)
    found = plan_charts.tables(decoded)
    held = plan_charts.choices(found, decoded)
    if own and plan_charts.misses(found, held, decoded, request):
        # These show something else: they stay only when nothing better can be drawn.
        own, lacking = [], kinds
    if own and kinds and not lacking:
        return decoded, plan, False, []
    offered = [k for k in sheet_charts.open_kinds(request) if k not in own]
    if own and not kinds:
        # The planner knew the wish; the user may still have said that they want no chart.
        held = dict(held, values={})
    bare = decoded
    if not own and not APART.search(fold(request)):
        # A sheet that copies the table for the wrong chart goes with that chart.
        bare, found = plan_charts.without_copies(decoded, found)
        held = plan_charts.choices(found, bare)
    outcome, drawn, left = "failed", {}, 0
    # The file is ready: whatever goes wrong here only costs its chart.
    safely = contextlib.suppress(
        document_tools.CreationFailure, OfficePlanError, KeyError, TypeError
    )
    with safely, document_tools.plan_failures(call, "xlsx"):
        async with working(ASK_SECONDS):
            raw, _ = await document_tools.planner(tools).plan(
                [
                    dict(
                        role="user",
                        content=sheet_charts.question(held, request, wording, own),
                    )
                ],
                schema=sheet_charts.schema(held, offered),
                now=tools.clock(),
            )
        answer = document_tools.decode_plan(raw)
        english = cost_sheet.is_english(request)
        if not answer["wanted"]:
            outcome = "not_wanted"
            shown = plan_charts.without_charts(decoded)
        elif own and not kinds:
            outcome = "kept"
        elif not held["values"]:
            outcome = "no_table"
        else:
            room = min(sheet_charts.MOST_DRAWN, MAX_CHARTS - len(own))
            answer = sheet_charts.as_told(answer, request, held)
            drawn, left = plan_charts.specs(found, held, answer, room, english)
            base = decoded if own or not drawn else plan_charts.without_charts(bare)
            shown = plan_charts.with_charts(base, drawn)
            outcome = "no_place"
        checked = validate_plan("xlsx", shown)
        # A sheet "Biểu đồ" may be left with its title alone.
        if (spared := plan_charts.without_spare_charts(shown, checked)) is not shown:
            shown, checked = spared, validate_plan("xlsx", spared)
        sheets = checked["sheets"]
        if drawn:
            outcome = "drawn"
        decoded, plan = shown, {**plan, "sheets": sheets}
    LOGGER.info(
        "chat_tool_charts tool_call_id=%s tables=%d outcome=%s",
        call.identifier,
        len(found),
        outcome,
    )
    refused = outcome == "failed" and sheet_charts.is_refused(request)
    if outcome == "not_wanted" or refused:
        return decoded, plan, False, []
    there = [dict(type=kind) for kind in types_in(decoded)]
    lines = (
        sheet_charts.undrawn(kinds, there, left) if there else LINES.get(outcome, [])
    )
    return decoded, plan, outcome == "drawn", lines
