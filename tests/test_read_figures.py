"""Figures the model made up for a file after reading pages that give others (ADR-233)."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools
from apps.harness.chat_tools import ToolCall
from src.application.services import plan_review
from src.application.services.agent_loop import with_unmade
from src.application.services.office_plan_contract import validate_plan
from src.application.services.read_figures import (
    unknown_figures,
    without_citations,
    without_unknown_figures,
)
from tests.test_planner_read_data import NOW

PAGE = (
    "Agribank: 1 tháng 2,6%; 12 tháng 5,4%; 24 tháng 6%. SJC bán ra 135,5 triệu đồng."
)


def test_invented_rates_are_opened_and_read_ones_stay():
    made = "Agribank 1 tháng: 4.5%, 6 tháng: 5.5%, 12 tháng: 6.2%, 24 tháng: 6.8%"
    assert without_unknown_figures(made, [PAGE]) == (
        "Agribank 1 tháng: ……, 6 tháng: ……, 12 tháng: ……, 24 tháng: ……"
    )
    read = "Agribank 1 tháng: 2.60%, 12 tháng: 5.4%, 24 tháng: 6.0%"
    assert without_unknown_figures(read, [PAGE]) == read


def test_a_few_derived_figures_stay():
    text = "2,6% 5,4% 6% bán ra 135.500.000 đồng, chênh 2,8%"
    assert unknown_figures(text, [PAGE])[1] == 5
    assert without_unknown_figures(text, [PAGE]) == text


@pytest.mark.parametrize(
    "text",
    [
        "Ngày 27/12/2026 lúc 18:05, năm 2026, 5 ngân hàng, xăng E10, 2026-12-27",
        "Bảng 8 cột, 12 tháng, slide 3, 4 ý",
    ],
)
def test_dates_counts_and_names_are_no_figures(text):
    assert unknown_figures(text, []) == ([], 0)


def test_source_marks_are_taken_out():
    text = "Giá 17.340đ/lít [S3]. Dầu tăng [S1, S2], mục [A] giữ nguyên."
    assert without_citations(text) == "Giá 17.340đ/lít. Dầu tăng, mục [A] giữ nguyên."


def test_a_source_line_of_marks_only_still_names_a_source():
    text = "Nguồn số liệu: [S1], [S2],[S3]."
    assert without_citations(text) == "Nguồn số liệu: các trang web đã tìm"


def estimate(total, title="Thành tiền"):
    rows = [
        ["Món", "Số suất", "Đơn giá", title],
        ["Gỏi", 20, 250000, "=B2*C2"],
        ["Cá", 20, 250000, "=B3*C3"],
        ["Tổng cộng", None, None, total],
    ]
    return {
        "title": "Dự toán",
        "sheets": [{"name": "Chi", "header": True, "rows": rows}],
    }


def test_a_typed_total_is_asked_for_as_a_formula():
    plan = validate_plan("xlsx", estimate(5000000))
    assert plan_review.typed_results(plan) == ["Chi!D4"]
    call = ToolCall("xlsx", "Dự toán", messages=(), owner_text="Lập dự toán 20 người")
    note, faults = document_tools.plan_faults(call, "xlsx", {}, plan)
    assert faults == 1 and "Chi!D4" in note
    assert document_tools.typed_result_lines(call, "xlsx", plan)
    plan = validate_plan("xlsx", estimate("=SUM(D2:D3)"))
    assert document_tools.plan_faults(call, "xlsx", {}, plan) == ("", 0)
    assert document_tools.typed_result_lines(call, "xlsx", plan) == []


def test_plain_columns_and_the_users_own_figures_are_no_typed_results():
    rows = [["Tổng giám đốc", "Số người"], ["An", 5], ["Bình", 7]]
    decoded = {"title": "A", "sheets": [{"name": "B", "header": True, "rows": rows}]}
    assert plan_review.typed_results(validate_plan("xlsx", decoded)) == []
    call = ToolCall(
        "xlsx",
        "Bảng",
        messages=(),
        owner_text="Bảng: gỏi 20 suất 250000, cá 20 suất 250000, tổng 10000000, ngày 5",
    )
    plan = validate_plan("xlsx", estimate(10000000))
    assert document_tools.plan_faults(call, "xlsx", {}, plan)[1] == 0


def asked(read):
    return ToolCall(
        "xlsx",
        "Bảng: Agribank 4.5%, 5.5%, 6.2%, 6.8%",
        messages=(),
        owner_text="Tạo file Excel so sánh lãi suất",
        given=(PAGE,),
        read=read,
    )


def test_only_a_turn_that_read_something_is_checked():
    call = asked(True)
    assert document_tools.drop_invented_figures(call) and "4.5" not in call.argument
    call = asked(False)
    assert not document_tools.drop_invented_figures(call) and "4.5" in call.argument


@pytest.mark.asyncio
async def test_a_plan_in_the_wrong_form_is_asked_for_once_more(monkeypatch):
    good = {
        "title": "Lãi suất",
        "sheets": [
            {"name": "Bảng", "header": True, "rows": [["A", "B"], ["Agribank", 5.4]]}
        ],
    }
    replies, tasks = ["{}", json.dumps(good)], []

    class Planner:
        async def plan(self, messages, **_):
            tasks.append(messages[-1]["content"])
            return replies.pop(0), {}

    monkeypatch.setattr(document_tools, "planner", lambda tools: Planner())
    tools = SimpleNamespace(clock=lambda: NOW)
    decoded, _ = await document_tools.write_plan(
        tools, uuid4(), asked(True), "xlsx", []
    )
    assert decoded["sheets"][0]["rows"][1] == ["Agribank", 5.4]
    assert document_tools.INVALID_PLAN_NOTE in tasks[1] and not replies


@pytest.mark.parametrize(
    "rates,warned", [((4.5, 5.5, 6.2, 6.8), True), ((2.6, 5.4, 6.0, 135500000), False)]
)
def test_a_file_whose_figures_were_never_read_is_reported(rates, warned):
    decoded = {
        "title": "Lãi suất",
        "sheets": [
            {
                "name": "B",
                "header": True,
                "rows": [["A", "B"], *(["x", r] for r in rates)],
            }
        ],
    }
    plan = validate_plan("xlsx", decoded)
    lines = document_tools.unread_figures(asked(True), "xlsx", decoded, plan)
    assert bool(lines) is warned
    assert document_tools.unread_figures(asked(False), "xlsx", decoded, plan) == []
    note, faults = document_tools.plan_faults(asked(True), "xlsx", decoded, plan)
    assert (faults, "not in the evidence" in note) == (
        (4, True) if warned else (0, False)
    )


def test_an_answer_after_a_failed_file_says_there_is_none():
    failed = [{"tool": "sheet.create_xlsx", "state": "failed"}]
    text = with_unmade("Bảng lãi suất: ...", failed, ["sheet.create_xlsx"])
    assert "chưa tạo được tệp Excel" in text
    said = "Tôi chưa tạo được tệp Excel."
    assert with_unmade(said, failed, ["sheet.create_xlsx"]) == said
    done = [*failed, {"tool": "sheet.create_xlsx", "state": "completed"}]
    assert with_unmade("Xong.", done, ["sheet.create_xlsx"]) == "Xong."
