"""What a turn read on the web reaches the planner of its file (ADR-233)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import document_tools
from apps.harness.chat_tools import ToolCall
from apps.harness.document_tools import (
    CUT_FILE_LINE,
    CUT_FILE_NOTE,
    READ_DATA_CHARS,
    READ_FILE_CHARS,
    READ_NOTE,
    read_data,
    with_cut_note,
)
from src.application.services.tool_registry import BRIEF_HEAD
from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_shape import tidy_blocks
from src.application.services.plan_wording import with_open_contacts


NOW = datetime(2026, 12, 27, tzinfo=timezone.utc)


def call(given, evidence=(), read=True, **more):
    return SimpleNamespace(given=given, evidence=evidence, read=read, **more)


def test_read_data_is_one_bounded_item():
    (item,) = read_data(call(("Giá RON 95: 20.150 đồng", "lời người dùng")))
    assert "20.150" in item.decode() and "lời người dùng" in item.decode()
    (cut,) = read_data(call(("a" * 20000, "b" * 20)))
    assert len(cut) <= READ_DATA_CHARS + 2 and b"b" * 20 in cut


def test_a_new_file_gets_more_of_a_selected_file_and_is_told_of_the_rest():
    """A deck of a 29,000-character file was planned from 9,000 of them."""
    text = "Bằng chứng\nTệp: hop_dong.docx\n" + "Khoản phí của căn hộ. " * 1500
    (item,) = read_data(call((text,)))
    item = item.decode()
    assert READ_DATA_CHARS < len(item) <= READ_FILE_CHARS + len(CUT_FILE_LINE)
    assert item.endswith(CUT_FILE_LINE)
    (short,) = read_data(call((text[:5000],)))
    assert CUT_FILE_LINE not in short.decode()
    # Figures take many tokens each.
    (table,) = read_data(call((text[:40] + "12.345.678 | " * 3000,)))
    assert len(table.decode()) < READ_FILE_CHARS


def test_the_parts_of_one_selected_file_are_one_source():
    """An equal share for each part cut the end of every part."""
    first, second, other = (
        f"Bằng chứng\nTệp: {name}\n{text * 7000}"
        for name, text in (("a.docx", "a"), ("a.docx", "b"), ("c.docx", "c"))
    )
    (item,) = read_data(call((first, second, other)))
    text = item.decode()
    assert text.count("a" * 7000) == 1 and text.count("c" * 5000) == 1
    assert text.count(CUT_FILE_LINE) == 1 and text.index("bbb") < text.index("ccc")


def test_the_file_read_first_gets_the_room_before_the_others():
    """A third of the named contract was translated when two more were selected."""
    texts = [
        f"Bằng chứng\nTệp: {name}\n{name[0] * 30000}" for name in ("a.docx", "b.docx")
    ]
    (item,) = read_data(call(texts))
    text = item.decode()
    assert text.count("a" * 1000) > 2 * text.count("b" * 1000) > 0


@pytest.mark.parametrize("ending", [CUT_FILE_LINE, "\n" + BRIEF_HEAD])
def test_the_answer_is_told_that_a_new_file_is_not_whole(ending):
    text = "Bằng chứng\nTệp: a.docx\nĐiều 1."
    assert with_cut_note(call((text,)), {"title": "x"}) == {"title": "x"}
    noted = with_cut_note(call((text + ending,)), {"review": ["y"]})
    assert noted["review"] == [CUT_FILE_NOTE, "y"]


def test_the_loop_hands_read_results_over_as_given():
    given = ("Agribank 12 tháng: 5,4%", "lời người dùng")
    (item,) = read_data(call(given))
    assert "5,4%" in item.decode()
    # Without a read step ``given`` holds only the owner's own words.
    assert read_data(call(given[1:], read=False)) == ()


def test_one_long_page_leaves_room_for_the_others():
    (item,) = read_data(call(("a" * 30000, "b" * 30000, "c" * 100)))
    text = item.decode()
    assert text.count("c") == 100 and abs(text.count("a") - text.count("b")) <= 1
    assert len(text) <= READ_DATA_CHARS + 4


def rates(*values):
    rows = [["Ngân hàng", "6 tháng", "12 tháng"]]
    rows += [[name, *values] for name in ("Agribank", "BIDV")]
    return {
        "title": "Lãi suất",
        "sheets": [{"name": "Bảng", "header": True, "rows": rows}],
    }


@pytest.mark.parametrize(
    "values,read,expected",
    [((None, None), True, 1), ((3.5, 5.4), True, 0), ((None, None), False, 0)],
)
def test_an_empty_workbook_after_a_read_is_planned_again(values, read, expected):
    plan = validate_plan("xlsx", rates(*values))
    asked = ToolCall(
        "xlsx", "Lãi suất", messages=(), given=("Agribank 5,4%, 3,5%",), read=read
    )
    note, faults = document_tools.plan_faults(asked, "xlsx", rates(*values), plan)
    assert faults == expected and ("left every value empty" in note) is bool(expected)


def test_a_slide_table_leaves_an_open_place_instead_of_a_remark():
    decoded = {
        "title": "Giá xăng",
        "slides": [
            {"layout": "title", "title": "Giá xăng", "subtitle": "Tháng 12"},
            {
                "layout": "table",
                "title": "Bảng giá",
                "table": [
                    ["Loại", "Giá"],
                    ["E5", "17.340"],
                    ["Diesel", "Cần kiểm tra"],
                ],
            },
        ],
    }
    asked = ToolCall("pptx", "Giá xăng", messages=(), owner_text="Làm slide giá xăng")
    plan = validate_plan("pptx", decoded, allow_images=False)
    mended, _ = document_tools.mend_plan(asked, "pptx", decoded, plan, [], NOW)
    assert mended["slides"][1]["table"][2] == ["Diesel", "………………"]


def test_nothing_read_adds_nothing():
    assert read_data(call((), read=False)) == () == read_data(call(()))
    full = (b"1",) * document_tools.MAX_EVIDENCE
    assert read_data(call(("x",), evidence=full)) == ()
    assert read_data(call(("x",), evidence=full[1:])) == (b"x",)


@pytest.mark.asyncio
@pytest.mark.parametrize("sources", [None, ("Giá RON 95: 20.150 đồng",)])
async def test_the_planner_gets_what_the_turn_read(monkeypatch, sources):
    seen = {}

    class Planner:
        async def plan(self, messages, *, schema, evidence, now):
            seen.update(task=messages[-1]["content"], evidence=evidence)
            plan = dict(title="Giá xăng", blocks=[dict(type="paragraph", text="Giá.")])
            return json.dumps(plan), {}

    monkeypatch.setattr(document_tools, "planner", lambda tools: Planner())
    now = datetime(2026, 12, 27, tzinfo=timezone.utc)
    tools = SimpleNamespace(clock=lambda: now)
    asked = ToolCall(
        "docx",
        "Giá xăng",
        messages=(),
        owner_text="Viết giá xăng",
        given=sources or (),
        read=bool(sources),
    )
    await document_tools.write_plan(tools, uuid4(), asked, "docx", [])
    assert (READ_NOTE in seen["task"]) is bool(sources)
    assert len(seen["evidence"]) == (1 if sources else 0)


def test_opening_hours_without_a_colon_are_opened_whole():
    text = with_open_contacts("Giờ mở cửa 7:00-22:00", "giới thiệu quán cà phê")
    assert text == "Giờ mở cửa ……"
    given = "quán cà phê, giờ mở cửa 7:00-22:00"
    assert with_open_contacts("Giờ mở cửa 7:00-22:00", given).endswith("7:00-22:00")


def test_a_whole_paragraph_is_not_set_in_italics():
    long = {"type": "paragraph", "text": "chữ " * 20, "italic": True, "bold": False}
    short = {"type": "paragraph", "text": "Trân trọng,", "italic": True, "bold": False}
    assert [b["italic"] for b in tidy_blocks([long, short], "viết thư")] == [
        False,
        True,
    ]


@pytest.mark.parametrize(
    ("owner", "kind", "other"),
    [
        (
            "Tạo file Word giấy mời họp và file Excel danh sách hộ",
            "xlsx",
            "a Word document",
        ),
        # A report and its workbook may hold the same figures; Word and PDF the same text.
        ("Tạo file Word giấy mời họp và file Excel danh sách hộ", "docx", None),
        ("Tạo file Word và PDF giấy mời họp phụ huynh", "pdf", None),
        ("Tạo file Word báo cáo và slide tóm tắt báo cáo đó", "pptx", None),
        ("Tạo file Excel hoặc Word danh sách hộ", "xlsx", None),
        ("Tạo file Excel danh sách hộ", "xlsx", None),
        ("", "docx", None),
    ],
)
def test_the_plan_of_one_file_leaves_the_other_file_out(owner, kind, other):
    note = document_tools.other_files_note(owner, kind)
    assert (other in note and "made separately" in note) if other else note == ""
