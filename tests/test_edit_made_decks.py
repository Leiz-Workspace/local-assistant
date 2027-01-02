"""Edits of the decks and documents the app itself made (ADR-253, measured 2026-12-30)."""

import asyncio
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from apps.harness import (
    edit_choices,
    edit_fit,
    edit_plan_checks,
    edit_plan_tool,
    routes,
)
from src.application.services import edit_answer
from src.application.services.file_claim_guard import fold
from src.application.services.file_turn_answer import GuardedAnswer
from src.application.services.edit_plan_contract import (
    OfficePlanError,
    decode_edit_plan,
)

NAME = "Tiệm bánh mì Hoa Mai.pptx"


def deck():
    """A cover, a page with two boxes that are no placeholders, and a list."""
    from pptx import Presentation

    made = Presentation()
    cover = made.slides.add_slide(made.slide_layouts[0])
    cover.shapes.title.text = "Tiệm bánh mì Hoa Mai"
    page = made.slides.add_slide(made.slide_layouts[5])
    page.shapes.title.text = "Giới thiệu"
    for number, text in enumerate(("Địa chỉ\n……", "Giờ mở cửa\n……")):
        page.shapes.add_textbox(number * 100, 0, 100, 100).text_frame.text = text
    page = made.slides.add_slide(made.slide_layouts[1])
    page.shapes.title.text = "Menu"
    page.placeholders[1].text = "Bánh mì pate\nGiá: ……"
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


def source(content=None):
    return {"name": NAME, "suffix": "pptx", "bytes": content or deck()}


def facts():
    edit_plan_tool.use_library()
    return edit_plan_checks.read_facts("pptx", deck())


def plan(*ops):
    return json.dumps({"schema": "edit-plan-v2", "ops": list(ops)}, ensure_ascii=False)


def box():
    """The label of the box "Địa chỉ"."""
    return next(p[1] for p, text in facts().places.items() if text.startswith("Địa"))


def swap(old, new):
    return {"op": "find_replace", "find": old, "replace": new}


def tools_of(may):
    async def answer(messages, schema=None, **_):
        return json.dumps({"may": may}), {}

    service = SimpleNamespace(inference=SimpleNamespace(plan=answer))
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(product_harness=service))
    )


def run(ops, content=None, NAME=NAME):
    """Run the program of the sandbox here, on a folder of its own."""
    import re
    import tempfile
    from pathlib import Path

    edit_plan_tool.use_library()
    import aevra_office

    program = edit_plan_tool.EXECUTOR_TEMPLATE % ("plan.json", NAME)
    with tempfile.TemporaryDirectory() as folder:
        place = Path(folder)
        (place / NAME).write_bytes(content or deck())
        (place / "plan.json").write_text(json.dumps({"ops": ops}))
        program = re.sub(r"(?m)^p = ao\.save\(.*$", "SAVE(d)", program)
        program = program.replace("/work/out/", f"{folder}/")
        target = str(place / "out.file")

        def save(made):
            # The library saves only into the folder of the sandbox.
            from openpyxl.writer.excel import save_workbook

            if hasattr(made, "worksheets"):
                save_workbook(made, target)
            else:
                made.part.save(target)

        exec(program, {"ao": aevra_office, "SAVE": save})
        return Path(target).read_bytes()


def test_a_box_of_a_card_has_a_label_and_can_be_written():
    ops = decode_edit_plan(
        plan(
            {
                "op": "set_shape_text",
                "slide": 1,
                "shape": box(),
                "text": "Địa chỉ\n12 Lê Lợi",
            }
        )
    )
    lines = edit_plan_tool.text_lines("pptx", run(ops))
    assert ("Slide 2", "12 Lê Lợi") in lines and ("Slide 2", "Giờ mở cửa") in lines


@pytest.mark.asyncio
async def test_the_outline_counts_pages_as_the_user_does():
    outline = await edit_plan_tool.outline_of(source())
    assert "[1] (người dùng gọi là trang 2) layout=" in outline
    assert f"{box()}:" in outline


def test_a_page_the_user_counts_is_checked():
    ops = [swap("Giá: ……", "Giá: 20.000")]
    assert edit_plan_checks.misnumbered(ops, facts(), "viết vào trang 2") == [
        ("slide", 2, 1, 2)
    ]
    assert not edit_plan_checks.misnumbered(ops, facts(), "viết vào trang 3")


def test_a_place_left_open_is_no_cut_text():
    decode_edit_plan(plan(swap("Địa chỉ\n……", "Nơi bán\n……")))
    decode_edit_plan(plan(swap("Ngày ........", "Ngày 5/1")))
    for cut in ("Địa ch…", "Bánh mì..."):
        with pytest.raises(OfficePlanError):
            decode_edit_plan(plan(swap("Menu", cut)))


def test_a_name_swapped_twice_and_once_more_elsewhere():
    ops = [swap("Tiệm bánh mì Hoa Mai", "Tiệm bánh mì Hoa Ban"), swap("Hoa Mai", "Hoa")]
    lines = edit_plan_tool.text_lines("pptx", run(ops))
    assert ("Slide 1", "Tiệm bánh mì Hoa Ban") in lines
    with pytest.raises(LookupError):
        run([swap("Không có chữ này", "x")])


def test_the_new_name_is_not_added_to_other_titles():
    said = "tên tiệm là Hoa Ban chứ không phải Hoa Mai"
    first = swap("Tiệm bánh mì Hoa Mai", "Tiệm bánh mì Hoa Ban")
    kept = edit_plan_checks.tidied(
        plan(first, swap("Menu", "Menu Hoa Ban")), facts(), said
    )
    assert json.loads(kept)["ops"] == [first]


def test_a_text_in_other_capitals_is_found():
    op = swap("Tiệm Bánh Mì Hoa Mai", "Tiệm Bánh Mì Hoa Ban")
    assert edit_plan_checks.as_the_file_spells(op, facts()) == swap(
        "Tiệm bánh mì Hoa Mai", "Tiệm bánh mì Hoa Ban"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("said", "text", "may", "found"),
    [
        ("sửa lại đúng chữ đi", "Địa chỉ\nKronos", "ask", "asks"),
        ("sửa lại đúng chữ đi", "Địa chỉ", "ask", "asks"),
        ("bỏ các chỗ trống", "Địa chỉ", "remove", False),
        ("viết giúp vào chỗ trống", "Địa chỉ\nGóc phố nhỏ", "write", True),
        ("viết giúp vào chỗ trống", "Địa chỉ\n123 Nguyễn Huệ", "write", True),
        ("điền số liệu mẫu", "Địa chỉ\n123 Nguyễn Huệ", "sample", False),
        ("địa chỉ là 12 Lê Lợi", "Địa chỉ\n12 Lê Lợi", "ask", False),
        ("sửa lại đúng chữ đi", "Nơi bán\n……", "ask", False),
    ],
)
async def test_no_fact_is_made_up_for_an_open_place(said, text, may, found):
    ops = [{"op": "set_shape_text", "slide": 1, "shape": box(), "text": text}]
    call = edit_plan_tool.own_facts_of(tools_of(may), ops, facts(), [said])
    if found != "asks":
        assert await call is found
        return
    with pytest.raises(edit_plan_tool.EditNeedsChoice) as stopped:
        await call
    assert "“Địa chỉ: ……”" in stopped.value.question


def test_a_new_page_is_no_bare_copy():
    copy = {"op": "duplicate_slide", "from": 2}
    new = {"op": "set_shape_text", "slide": 3, "shape": "ph0", "text": "Bảng giá"}
    assert edit_plan_checks.bare_copies([copy], "tạo thêm slide về giá bánh") == [2]
    assert edit_plan_checks.bare_copies([copy, new], "tạo thêm slide về giá") == []
    assert edit_plan_checks.bare_copies([copy], "nhân đôi slide 3") == []


def test_the_question_on_an_open_place_without_a_name():
    assert "Các chỗ “……”" in edit_choices.new_text_question("……")


def test_an_edit_that_changes_nothing_is_seen():
    ops = [swap("Menu", "Menu")]
    assert edit_plan_tool.unchanged(ops, deck(), run(ops))
    ops = [swap("Menu", "Thực đơn")]
    assert not edit_plan_tool.unchanged(ops, deck(), run(ops))
    assert not edit_plan_tool.unchanged([{"op": "delete_slide"}], deck(), deck())


@pytest.mark.asyncio
async def test_the_app_tells_what_changed_from_both_files():
    ops = [swap("Hoa Mai", "Hoa Ban")]
    told = await edit_plan_tool.told_by_host(source(), run(ops), ops, ["đổi tên"], "")
    assert "- Slide 1: “Tiệm bánh mì Hoa Mai” đổi thành “Tiệm bánh mì Hoa Ban”" in told
    assert "1 chỗ" in told and "Menu" not in told
    # A message that also asks something is the model's to answer, except about a page that goes.
    assert edit_plan_tool.asks_besides(ops, ["đổi tên, tên cũ là gì?"])
    assert not edit_plan_tool.asks_besides(
        [{"op": "delete_slide", "at": 2}], ["xóa trang cuối, trang này nói gì?"]
    )


def test_an_account_of_added_removed_and_own_words():
    before = [("Slide 1", "a"), ("Slide 2", "b")]
    after = [
        ("Slide 1", "a"),
        ("Slide 1", "một góc phố nhỏ yên bình giữa lòng thành phố"),
    ]
    told = edit_answer.account(before, after, ["viết giúp"])
    assert "đổi thành" in told and edit_answer.OWN_NOTE in told
    assert "bỏ “b”" in edit_answer.account([("", "a"), ("", "b")], [("", "a")])
    assert edit_answer.account(before, before) == ""
    many = [("", str(number)) for number in range(20)]
    assert "và 12 chỗ khác" in edit_answer.account([], many)


def turn(answer_name="Hoa Ban.pptx"):
    files = SimpleNamespace(inputs=(NAME,), known=())
    return SimpleNamespace(stored=(answer_name,), files=files, failed_after_save=False)


def test_a_name_no_file_has_becomes_the_saved_one():
    saved = turn("Tiệm bánh mì Hoa Mai - bản sửa.pptx")
    text = (
        "Bản mới là **Tiệm bánh mì Hoa Ban.pptx**, sửa từ **Tiệm bánh mì Hoa Mai.pptx**.\n"
        '(trích) > Tệp mới: `"Tiệm bánh mì Hoa Ban.pptx"` (tải ở thẻ của tệp).'
    )
    assert edit_answer.with_real_names(text, saved) == (
        "Bản mới là **Tiệm bánh mì Hoa Mai - bản sửa.pptx**, sửa từ "
        "**Tiệm bánh mì Hoa Mai.pptx**."
    )


def test_the_account_is_the_answer_of_the_turn(monkeypatch):
    monkeypatch.setattr(routes, "status_line", lambda facts: "> Tệp mới")
    seen = SimpleNamespace(display={"account": "Tôi đã sửa 1 chỗ."})
    agent = SimpleNamespace(observations=[seen])
    assert routes.edit_account(agent, turn()) == "Tôi đã sửa 1 chỗ.\n\n> Tệp mới"
    # Two edits in one turn: the model answers.
    assert (
        routes.edit_account(SimpleNamespace(observations=[seen, seen]), turn()) is None
    )


def test_a_whole_page_is_told_in_one_line():
    first, second = [("Slide 1", "Bìa")], [("Slide 2", "Giá"), ("Slide 2", "20.000đ")]
    gone = edit_answer.account(first + second, first)
    assert "1 chỗ" in gone and "- Slide 2: bỏ trang này, gồm “Giá”; “20.000đ”" in gone
    come = edit_answer.account(first, [("Slide 1", "Mới"), ("Slide 2", "Bìa")])
    assert "- Slide 1: thêm trang mới, gồm “Mới”" in come and "1 chỗ" in come


def test_the_account_stands_in_for_a_refused_answer(monkeypatch):
    waits = SimpleNamespace(
        display={"account": "Đã bỏ trang 5.", "account_waits": True}
    )
    agent = SimpleNamespace(observations=[waits])
    monkeypatch.setattr(routes, "status_line", lambda facts: "> Tệp mới")
    monkeypatch.setattr(routes, "with_real_names", lambda text, facts: text)
    for policy, text in (
        ("replaced", "Đã bỏ trang 5.\n\n> Tệp mới"),
        ("appended", "x"),
    ):
        checked = GuardedAnswer("x", policy)
        monkeypatch.setattr(routes, "decide_guarded", lambda text, facts: checked)
        assert routes.guarded_answer(agent, "x", turn()).text == text
    assert routes.edit_account(agent, turn()) is None


@pytest.mark.asyncio
async def test_an_edit_waits_for_the_first_check_of_the_sandbox():
    import asyncio

    probe = asyncio.create_task(asyncio.sleep(0.01))
    await routes.probed_runner(SimpleNamespace(state=SimpleNamespace(code_probe=probe)))
    assert probe.done()
    slow = asyncio.create_task(asyncio.sleep(9))
    await routes.probed_runner(
        SimpleNamespace(state=SimpleNamespace(code_probe=slow)), 0
    )
    assert not slow.done() and slow.cancel()
    await routes.probed_runner(None)


def letter():
    from docx import Document

    made = Document()
    cells = made.add_table(1, 2).rows[0].cells
    cells[0].text, cells[1].text = (
        "Đơn vị: ……\nPhụ trách: ……",
        "Đối tượng: 15\nThời gian: 10/1",
    )
    made.add_paragraph("Đối tượng: 15")
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


def test_a_table_written_as_a_block_changes_its_lines():
    held = edit_plan_checks.read_facts("docx", letter())
    write = {"op": "set_text", "where": {"block": 0}}
    whole = "Đơn vị: ……\nPhụ trách: …… | Đối tượng: 15\nThời gian: "
    assert edit_plan_checks.table_changes({**write, "text": whole + "7h30"}, held) == [
        swap("Thời gian: 10/1", "Thời gian: 7h30")
    ]
    # A line that stands elsewhere too, or other lines than the table has: ask again.
    twice = {**write, "text": whole.replace("15", "20") + "10/1"}
    for op in (twice, {**write, "text": "7h30"}):
        assert edit_plan_checks.table_changes(op, held) == [op]
        assert any(
            "là BẢNG" in n for n in edit_plan_checks.plan_notes([op], held, "", "")
        )


def test_an_hour_does_not_take_the_place_of_the_date():
    change = [("Thời gian: 10/1", "Thời gian: 7h30")]
    assert edit_plan_checks.lost_dates(change, "đổi giờ thành 7h30") == ["10/1"]
    assert not edit_plan_checks.lost_dates(change, "đổi 10/1 thành 7h30")
    kept = [("Thời gian: 10/1", "Thời gian: 7h30, ngày 10/1")]
    assert not edit_plan_checks.lost_dates(kept, "đổi giờ thành 7h30")


def test_a_number_changes_in_its_whole_line():
    held = edit_plan_checks.FileFacts({0: "15 phần bánh hoặc cắt thành 15 phần"})
    op = {**swap("15 phần", "20 phần"), "limit": 1}
    whole = edit_plan_checks.whole_line
    assert whole(op, held, "20 khách nhé") == swap("15 phần", "20 phần")
    assert whole(op, held, "chỉ sửa chỗ đầu") == op
    two = edit_plan_checks.FileFacts({0: "15 phần", 1: "15 phần"})
    assert whole(op, two, "20 khách nhé") == op


def test_open_places_written_back_are_asked_for():
    back = {"op": "set_shape_text", "slide": 1, "shape": "s9", "text": "Địa chỉ\n……"}
    assert "“Địa chỉ: ……”" in edit_choices.left_open([back])
    assert "Các chỗ “……”" in edit_choices.left_open([back, back])
    assert edit_choices.left_open([swap("Menu", "Menu")]) is None


def test_no_price_of_its_own_stands_on_a_new_page():
    copy = {"op": "duplicate_slide", "from": 2}
    page = {
        "op": "set_slide_text",
        "slide": 3,
        "lines": ["Giá bánh", "Bánh mì: 25.000đ"],
    }
    menu = {"op": "set_shape_text", "slide": 3, "shape": "ph1"}
    text = "Có 3 món chính\n1. Pate: 22k\nMở cửa từ 6h sáng\nTrứng: 15.000đ"
    left = edit_choices.without_own_figures(
        [copy, page, {**menu, "text": text}], facts(), ["thêm slide giá, trứng 15.000đ"]
    )
    assert left[0] == copy and left[1]["lines"] == ["Giá bánh", "Bánh mì: ……"]
    assert left[2]["text"] == (
        "Có 3 món chính\n1. Pate: ……\nMở cửa từ …… sáng\nTrứng: 15.000đ"
    )


def test_a_made_up_address_leaves_the_place_as_it_was():
    write = {"op": "set_shape_text", "slide": 1, "shape": box()}
    left = edit_choices.without_own_figures(
        [{**write, "text": "Địa chỉ: 123 Nguyễn Huệ, Quận 1\n……"}],
        facts(),
        ["viết giúp"],
    )
    assert left == [{**write, "text": "Địa chỉ\n……"}]


def test_open_places_are_told():
    told = edit_answer.account([("", "a")], [("", "Giá: ……")], ["thêm giá"])
    assert edit_answer.OPEN_NOTE in told


@pytest.mark.asyncio
async def test_a_workbook_with_a_merged_title_can_be_read():
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet["A1"], sheet["A2"], sheet["B2"] = "Chi phí", "Loa", 3000000
    sheet.merge_cells("A1:C1")
    sheet["B1"].number_format = "#,##0"
    out = io.BytesIO()
    book.save(out)
    # Every workbook the app makes has a merged title; no edit of one could start.
    outline = await edit_plan_tool.outline_of(
        {"name": "a.xlsx", "suffix": "xlsx", "bytes": out.getvalue()}
    )
    assert "A1='Chi phí'" in outline and "B2=" in outline and "3000000" in outline


def costs():
    from openpyxl import Workbook

    book = Workbook()
    for row in (
        ["Nội dung", "Giá trị", "Cách tính"],
        ["Giống", 600000, "đã cho"],
        ["Phân bón", 1100000, "đã cho"],
        ["Tổng chi phí", "=B2 + B3", "Giống + Phân bón"],
        ["Sản lượng", "=B2 * 2", "Giống × 2"],
        ["Lãi", "=B5 - B4", "Sản lượng − Tổng chi phí"],
    ):
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_a_total_that_takes_a_new_row_stays_the_total():
    # The planner counts the rows after the new one; its total landed one row lower and the
    # profit became 46 billion (measured 2026-12-31).
    cell = {"op": "set_cell", "sheet": "Sheet", "outline": True}
    ops = [
        {
            "op": "insert_row",
            "sheet": "Sheet",
            "at": 4,
            "values": ["Loa", 3000000, "đã cho"],
            "outline": True,
        },
        {**cell, "cell": "B5", "value": "=B2 + B3 + B4"},
        {**cell, "cell": "C5", "value": "Giống + Phân bón + Loa"},
    ]
    made = run(ops, costs(), NAME="a.xlsx")
    rows = dict(edit_answer.sheet_rows(made)["Sheet"])
    assert rows[5] == ["Tổng chi phí", "=B2 + B3 + B4", "Giống + Phân bón + Loa"]
    assert rows[6][1] == "=B2 * 2" and rows[7][1] == "=B6 - B5"
    told = edit_answer.sheet_account(
        edit_answer.sheet_rows(costs()), edit_answer.sheet_rows(made)
    )
    assert "dòng 4: thêm “Loa | 3.000.000 | đã cho”" in told and "3 chỗ" in told
    assert "(Tổng chi phí): “=B2 + B3” đổi thành “=B2 + B3 + B4”" in told
    assert "Lưu ý" not in told


def test_a_new_amount_no_total_takes_is_said():
    ops = [
        {
            "op": "insert_row",
            "sheet": "Sheet",
            "at": 7,
            "values": ["Loa", 5],
            "outline": True,
        }
    ]
    made = edit_answer.sheet_rows(run(ops, costs(), NAME="a.xlsx"))
    told = edit_answer.sheet_account(edit_answer.sheet_rows(costs()), made)
    assert "1 chỗ" in told and "“Loa” chưa được tính vào ô tổng nào" in told


def drop(at):
    return {"op": "delete_row", "sheet": "Sheet", "at": at}


def test_a_row_goes_and_the_sums_do_without_it():
    # "xóa dòng thuê loa" wrote over the cells of other rows; no operation deleted a row.
    ops = decode_edit_plan(plan(drop(3)))
    made = edit_answer.sheet_rows(run(ops, costs(), NAME="a.xlsx"))
    rows = dict(made["Sheet"])
    assert rows[3][:2] == ["Tổng chi phí", "=B2"] and rows[5][1] == "=B4 - B3"
    told = edit_answer.sheet_account(edit_answer.sheet_rows(costs()), made)
    assert "bỏ dòng 3, “Phân bón | 1.100.000 | đã cho”" in told
    assert "(Tổng chi phí): “=B2 + B3” đổi thành “=B2”" in told and "2 chỗ" in told


def test_deletions_run_last_from_the_end_up():
    write = {"op": "set_cell", "sheet": "Sheet", "cell": "B5", "value": 1}
    ops = decode_edit_plan(plan(drop(2), write, drop(4)))
    assert [(op["op"], op.get("at")) for op in ops] == [
        ("set_cell", None),
        ("delete_row", 4),
        ("delete_row", 2),
    ]
    with pytest.raises(OfficePlanError):
        decode_edit_plan(plan(drop(0)))


def test_a_row_that_a_product_needs_is_asked_about():
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("xlsx", costs())
    assert edit_plan_checks.rows_in_use([drop(2)], held) == [("Giống", "Sản lượng")]
    assert not edit_plan_checks.rows_in_use([drop(3)], held)
    with pytest.raises(edit_plan_tool.EditNeedsChoice) as asked:
        edit_plan_tool.settle([drop(2)], held, "xóa dòng giống", [], {"name": "a.xlsx"})
    assert "“Giống”" in asked.value.question and "“Sản lượng”" in asked.value.question
    assert edit_plan_checks.unasked_deletions([drop(3)], held, "xóa dòng loa") == [
        (3, "Phân bón")
    ]
    assert not edit_plan_checks.unasked_deletions([drop(3)], held, "bỏ phân bón")


def test_ranges_merges_and_heights_follow_a_deleted_row():
    from openpyxl import Workbook, load_workbook

    book = Workbook()
    sheet = book.active
    for row in (["Thu"], ["a", 1], ["b", 2], ["c", 3], ["Tổng", "=SUM(B2:B4)"], ["x"]):
        sheet.append(row)
    sheet.merge_cells("A6:C6")
    sheet.row_dimensions[5].height, sheet.row_dimensions[6].height = 30, 40
    out = io.BytesIO()
    book.save(out)
    for at in (2, 3, 4):
        made = load_workbook(io.BytesIO(run([drop(at)], out.getvalue(), NAME="a.xlsx")))
        left = made.active
        assert left["B4"].value == "=SUM(B2:B3)" and left["A5"].value == "x"
        assert [str(area) for area in left.merged_cells.ranges] == ["A5:C5"]
        assert (
            left.row_dimensions[4].height == 30 and left.row_dimensions[5].height == 40
        )


def test_a_column_of_notes_stays_empty():
    op = {
        "op": "add_column",
        "sheet": "Sheet",
        "header": "Ghi chú",
        "formula": "=C{row}",
    }
    plain = edit_plan_checks.plain_column
    assert "formula" not in plain(op, "thêm cột ghi chú")
    assert plain(op, "thêm cột giống cột C") == op
    tax = {**op, "formula": "=B{row}*0.1"}
    assert plain(tax, "thêm cột thuế") == tax
    made = edit_answer.sheet_rows(
        run([plain(op, "thêm cột ghi chú")], costs(), NAME="a.xlsx")
    )
    told = edit_answer.sheet_account(edit_answer.sheet_rows(costs()), made)
    assert "1 chỗ" in told and "thêm cột “Ghi chú”" in told


def card():
    """A small card with a bold title and a plain line, as the app draws them."""
    from pptx import Presentation
    from pptx.util import Pt

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[6])
    frame = page.shapes.add_textbox(0, 0, Pt(260), Pt(130)).text_frame
    frame.word_wrap = True
    frame.text = "Giờ mở cửa\n……"
    for paragraph, size, bold in zip(frame.paragraphs, (28, 26), (True, False)):
        paragraph.runs[0].font.size, paragraph.runs[0].font.bold = Pt(size), bold
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


def write_card(text, heard=()):
    from pptx import Presentation

    shape = Presentation(io.BytesIO(card())).slides[0].shapes[0]
    op = {
        "op": "set_shape_text",
        "slide": 0,
        "shape": f"s{shape.shape_id}",
        "text": text,
    }
    ops, full = edit_fit.fitted([op], card(), heard)
    if full:
        return None, full
    made = Presentation(io.BytesIO(run(ops, card())))
    return [
        (p.text, p.runs[0].font.size.pt, p.runs[0].font.bold)
        for p in made.slides[0].shapes[0].text_frame.paragraphs
    ], full


def test_a_line_keeps_the_format_of_the_line_it_replaces():
    lines, _ = write_card("Giờ mở cửa\n6h đến 21h")
    assert lines == [("Giờ mở cửa", 28, True), ("6h đến 21h", 26, False)]


def test_a_longer_text_shrinks_and_then_loses_its_last_lines():
    lines, _ = write_card("Giờ mở cửa\n6h đến 21h cả tuần\nNghỉ lễ\nCó chỗ để xe")
    assert (
        len(lines) == 4 and 15.9 <= lines[1][1] < 26 and lines[0][2] and not lines[2][2]
    )
    long = (
        "Tiệm mang đến hương vị bánh mì truyền thống trong một không gian thật ấm cúng."
    )
    lines, _ = write_card("\n".join(["Giờ mở cửa", *[long] * 9]))
    assert 2 <= len(lines) < 10 and lines[-1][1] >= 15.9
    # What the user gave is never dropped: the lines of the plan's own go first.
    lines, _ = write_card(
        "\n".join(["Giờ mở cửa", *[long] * 9, "6h đến 21h"]), ["mở 6h đến 21h"]
    )
    assert lines[-1][0] == "6h đến 21h" and len(lines) < 11


def test_a_text_no_box_can_hold_is_asked_about():
    lines, full = write_card("Giờ mở cửa\n" + "một câu rất dài " * 80)
    assert lines is None and full == [(1, "Giờ mở cửa")]
    assert "slide 1" in edit_choices.too_full_question(*full[0])


def test_a_box_of_a_copied_slide_is_measured_on_its_source():
    copy = {"op": "duplicate_slide", "from": 1}
    write = {"op": "set_shape_text", "slide": 2, "shape": box(), "text": "Địa chỉ\nx"}
    ops, full = edit_fit.fitted([copy, write], deck())
    assert not full and ops[1]["text"] == "Địa chỉ\nx"
    gone = {"op": "delete_slide", "at": 0}
    assert edit_fit.fitted([gone, write], deck()) == ([gone, write], [])


def test_a_list_of_a_layout_takes_its_size_from_the_master():
    from pptx import Presentation

    page = Presentation(io.BytesIO(deck())).slides[2]
    assert edit_fit.base_size(page.placeholders[1], page) == 32
    assert edit_fit.base_size(page.shapes.title, page) == 44
    text = "\n".join(f"Bánh mì số {number} giòn tan cả ngày dài" for number in range(9))
    write = {"op": "set_shape_text", "slide": 2, "shape": "ph1", "text": text}
    (op,), full = edit_fit.fitted([write], deck())
    assert not full and op["text"] == text and op["fit"]["base"] == 32
    made = Presentation(io.BytesIO(run([op], deck()))).slides[2].placeholders[1]
    sizes = {p.runs[0].font.size.pt for p in made.text_frame.paragraphs}
    assert sizes == {round(32 * op["fit"]["scale"], 1)}


def test_only_the_changed_words_of_a_long_line_are_told():
    old = (
        "Theo dõi: Danh sách đã đối chiếu xong. "
        + "Dòng này không ai đổi, mã BÍ-MẬT-7. " * 3
    )
    told = edit_answer.account(
        [("", old)], [("", old.replace("đối chiếu xong", "khóa"))]
    )
    assert "đã đối chiếu xong. Dòng" in told and "đã khóa. Dòng" in told
    assert "BÍ-MẬT" not in told and " …”" in told
    told = edit_answer.account([("", "Giờ mở cửa: ……")], [("", "Giờ mở cửa: 6h")])
    assert "“Giờ mở cửa: ……” đổi thành “Giờ mở cửa: 6h”" in told


@pytest.mark.parametrize(
    "cell,value",
    [("B5", "=B2 + B3 + B4"), ("B4", "=B2 + B3 + B6"), ("B4", "=B3 + B4 + B2")],
)
@pytest.mark.parametrize("at", [2, 3, 4])
def test_the_host_counts_a_new_row_in_whatever_numbers_the_plan_has(cell, value, at):
    # "=B4 + B5 + B9" added a rate of 8% to the costs, and the profit read two other rows
    # (measured 2026-12-31).
    write = {"op": "set_cell", "sheet": "Sheet", "outline": True}
    ops = [
        {
            "op": "insert_row",
            "sheet": "Sheet",
            "at": at,
            "values": ["Loa", 500000, "đã cho"],
            "outline": True,
        },
        {**write, "cell": cell, "value": value},
        {**write, "cell": "B6", "value": "=B5 - B4"},
    ]
    made = edit_answer.sheet_rows(run(ops, costs(), NAME="a.xlsx"))
    rows = {values[0]: (number, values[1]) for number, values in made["Sheet"]}
    named = {name: f"B{number}" for name, (number, _) in rows.items()}
    total = set(rows["Tổng chi phí"][1][1:].split(" + "))
    assert total == {named["Giống"], named["Phân bón"], named["Loa"]}
    assert rows["Lãi"][1] == f"={named['Sản lượng']} - {named['Tổng chi phí']}"
    told = edit_answer.sheet_account(edit_answer.sheet_rows(costs()), made)
    assert "2 chỗ" in told and "(Tổng chi phí)" in told


def test_a_formula_that_reads_another_row_is_told():
    before = edit_answer.sheet_rows(costs())
    rows = [(n, list(v)) for n, v in before["Sheet"]]
    rows[5][1][1] = "=B4 - B3"
    told = edit_answer.sheet_account(before, {"Sheet": rows})
    assert "dòng 6 (Lãi): “=B5 - B4” đổi thành “=B4 - B3”" in told and "1 chỗ" in told


def test_a_new_column_has_its_title_beside_the_other_titles():
    # "Ghi chú" stood in row 1, beside the name of the table (measured 2026-12-31).
    from openpyxl import Workbook, load_workbook

    book = Workbook()
    sheet = book.active
    for row in (
        ["TÍNH LÃI"],
        [],
        ["Nội dung", "Giá trị"],
        ["Giống", 6],
        ["Tổng", "=B4"],
    ):
        sheet.append(row)
    sheet.merge_cells("A1:B1")
    out = io.BytesIO()
    book.save(out)
    op = {"op": "add_column", "sheet": "Sheet", "header": "Ghi chú"}
    made = load_workbook(io.BytesIO(run([op], out.getvalue(), NAME="a.xlsx"))).active
    assert made["C3"].value == "Ghi chú" and made["C1"].value is None


def test_a_line_that_finds_no_room_is_noted_and_then_told():
    # The asked-for introduction was dropped without a word (measured 2026-12-31).
    long = "Tiệm có không gian ấm cúng."
    shape = f"s{edit_shape_number()}"
    text = "\n".join(["Giờ mở cửa", *[long + str(n) for n in range(9)]])
    op = {"op": "set_shape_text", "slide": 0, "shape": shape, "text": text}
    (note,) = edit_fit.tight_boxes([op], card())
    assert f"khung {shape} ở slide 0 chỉ chứa khoảng" in note
    assert edit_fit.tight_boxes([{**op, "text": "Giờ mở cửa\n6h"}], card()) == []
    (made,), _ = edit_fit.fitted([op], card())
    assert made["left_out"][-1] == long + "8"
    told = edit_answer.account([("", "a")], [("", "b")], left_out=made["left_out"])
    assert "quá nhỏ nên tôi chưa đưa vào" in told and long in told


def edit_shape_number():
    from pptx import Presentation

    return Presentation(io.BytesIO(card())).slides[0].shapes[0].shape_id


@pytest.mark.parametrize(
    "above,kept", [("=B2", 40), (None, 40), (7, 40), ("MS01", "40")]
)
def test_a_number_of_a_new_row_is_a_number(above, kept):
    from openpyxl import Workbook, load_workbook

    book = Workbook()
    book.active.append(["Tên", "Số"])
    book.active.append(["x", above])
    out = io.BytesIO()
    book.save(out)
    row = {"op": "insert_row", "sheet": "Sheet", "at": 3, "values": ["Nước", "40"]}
    made = load_workbook(io.BytesIO(run([row], out.getvalue(), NAME="a.xlsx"))).active
    assert made["B3"].value == kept


def test_the_few_values_of_a_new_column_are_told():
    before = edit_answer.sheet_rows(costs())
    rows = [(n, [*v, {1: "Ghi chú", 3: "đã trả"}.get(n)]) for n, v in before["Sheet"]]
    told = edit_answer.sheet_account(before, {"Sheet": rows})
    assert "thêm cột “Ghi chú”" in told and "dòng 3, cột đó: “đã trả”" in told


def cost_row(at, *values, **more):
    row = {"op": "insert_row", "sheet": "Sheet", "outline": True, **more}
    return {**row, "at": at, "values": list(values)}


@pytest.mark.parametrize(
    "row,total",
    [
        (cost_row(3, "Điện", 300, "đã cho"), "=B2 + B4 + B3"),
        (cost_row(4, "Điện", 300, "đã cho"), "=B2 + B3 + B4"),
        (cost_row(4, "Năng suất", 300, "kg"), "=B2 + B3"),
        (cost_row(4, "Điện", 300, "đã cho", apart=True), "=B2 + B3"),
        (cost_row(7, "Điện", 300, "đã cho"), "=B2 + B3"),
    ],
)
def test_a_cost_put_among_the_costs_is_in_their_total(row, total):
    made = edit_answer.sheet_rows(run([row], costs(), NAME="a.xlsx"))["Sheet"]
    assert next(v[1] for _, v in made if v[0] == "Tổng chi phí") == total


def test_a_user_may_keep_a_row_out_of_the_total():
    assert edit_plan_checks.counts_apart("thêm tiền điện nhưng đừng cộng vào tổng")
    assert not edit_plan_checks.counts_apart("thêm tiền điện và cộng vào tổng")


def test_a_text_for_the_new_column_goes_there():
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("xlsx", costs())
    said = "thêm cột ghi chú rồi ghi vào dòng phân bón là đã trả"
    column = {"op": "add_column", "sheet": "Sheet", "header": "Ghi chú", "formula": ""}
    write = {"op": "set_cell", "sheet": "Sheet", "cell": "C3", "value": "đã trả"}
    raw = edit_plan_checks.tidied(plan(column, write), held, said)
    ops = decode_edit_plan(raw)
    assert ops[1]["cell"] == "D3" and "formula" not in ops[0]
    notes = edit_plan_checks.plan_notes([write], held, said, said)
    assert any("add_column" in note and "cột D" in note for note in notes)
    # A cell the user names stays where it is.
    named = edit_plan_checks.in_new_column([column, write], held, said + " ở ô C3")
    assert named[1] == write


def test_a_circle_behind_an_icon_is_no_place_to_write():
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Pt

    made = Presentation(io.BytesIO(card()))
    page = made.slides[0]
    circle = page.shapes.add_shape(MSO_SHAPE.OVAL, 0, 0, Pt(44), Pt(44))
    empty = page.shapes.add_textbox(0, 0, Pt(200), Pt(44))
    out = io.BytesIO()
    made.save(out)
    edit_plan_tool.use_library()
    import aevra_office

    outline = "\n".join(aevra_office._pptx_outline(Presentation(out)))
    assert f"s{circle.shape_id}" not in outline and f"s{empty.shape_id}" in outline


def test_a_text_without_room_goes_into_the_free_space_of_the_slide():
    # Three of four tries to add an introduction ended in a question and no file.
    from pptx import Presentation
    from pptx.util import Pt

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[5])
    page.shapes.title.text = "Giới thiệu"
    top = page.shapes.title.top + page.shapes.title.height
    small = page.shapes.add_textbox(Pt(40), top + Pt(120), Pt(200), Pt(80))
    small.text_frame.text = "Địa chỉ\n……"
    out = io.BytesIO()
    made.save(out)
    long = "Tiệm mang đến hương vị truyền thống trong một không gian ấm cúng. " * 2
    for shape, text in (
        ("ph0", "Giới thiệu\n" + long),
        (f"s{small.shape_id}", "Địa chỉ\n12 Lê Lợi\n" + long * 2),
    ):
        op = {"op": "set_shape_text", "slide": 0, "shape": shape, "text": text}
        (op,), full = edit_fit.fitted([op], out.getvalue())
        assert not full and "left_out" not in op and long.strip() in op["band"]["text"]
        left, over, width, height = op["band"]["box"]
        assert over >= top and over + height <= small.top
        assert edit_fit.tight_boxes([op], out.getvalue()) == []
        back = Presentation(io.BytesIO(run([op], out.getvalue()))).slides[0]
        texts = [s.text_frame.text for s in back.shapes if s.has_text_frame]
        assert len(texts) == 3 and long.strip() in texts[-1]


def test_the_new_row_has_the_amount_the_user_gave():
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("xlsx", costs())
    cell = {"op": "set_cell", "sheet": "Sheet"}
    row = {"op": "insert_row", "sheet": "Sheet", "at": 3, "values": ["Tiền điện"]}
    raw = plan(
        row,
        {**cell, "cell": "B3", "value": 1100000},
        {**cell, "cell": "B4", "value": 300000},
        {**cell, "cell": "C4", "value": "đã cho"},
    )
    said = "cộng thêm một dòng tiền điện 300 nghìn vào chi phí"
    ops = edit_plan_checks.plan_ops(edit_plan_checks.tidied(raw, held, said))
    assert [op["op"] for op in ops] == ["insert_row"]
    assert ops[0]["values"] == ["Tiền điện", 300000, "đã cho"]


def test_the_titles_under_the_name_of_a_table_are_its_header():
    from openpyxl import Workbook

    book = Workbook()
    for row in (
        ["TÍNH LÃI"],
        [],
        ["Nội dung", "Giá trị", "Đơn vị"],
        ["Giống", 6, "kg"],
    ):
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("xlsx", out.getvalue())
    assert held.heads == {"Sheet": 3} and held.widths == {"Sheet": 3}


def test_page_four_is_the_fourth_slide():
    held = edit_plan_checks.FileFacts({(3, "s6"): "A", (4, "ph1"): "B"})
    op = {"op": "set_shape_text", "slide": 4, "shape": "s6", "text": "x"}
    right = edit_plan_checks.on_counted_slide([op], held, "trang 4 điền nội dung")
    assert right == [{**op, "slide": 3}]
    other = {**op, "shape": "ph1"}
    assert edit_plan_checks.on_counted_slide([other], held, "trang 4 điền") == [other]


def three_cards():
    """A slide with a title and three cards of 224 points height, as the app lays them out."""
    from pptx import Presentation
    from pptx.util import Pt

    made = Presentation()
    made.slide_width, made.slide_height = Pt(960), Pt(540)
    page = made.slides.add_slide(made.slide_layouts[5])
    for number, name in enumerate(("Địa chỉ", "Giờ mở cửa", "Điểm đặc biệt")):
        left = Pt(58 + 287 * number)
        frame = page.shapes.add_textbox(left, Pt(257), Pt(200), Pt(120)).text_frame
        frame.word_wrap = True
        frame.text = name + "\n……"
        for paragraph, size, bold in zip(frame.paragraphs, (26, 24), (True, False)):
            paragraph.runs[0].font.size = Pt(size)
            paragraph.runs[0].font.bold = bold
    out = io.BytesIO()
    made.save(out)
    return out.getvalue(), [shape.shape_id for shape in page.shapes][1:]


def test_a_row_of_cards_grows_and_keeps_one_size_of_letters():
    # Cards of one row came out in 26, 13 and 12 points, one with its text outside.
    from pptx import Presentation

    content, (first, second, third) = three_cards()
    long = "Tiệm nướng bánh mỗi sáng từ bột tươi, vỏ giòn và ruột mềm cho cả ngày."
    ops = [
        {
            "op": "set_shape_text",
            "slide": 0,
            "shape": f"s{number}",
            "text": f"{name}\n{text}\n……",
        }
        for number, name, text in (
            (first, "Địa chỉ", "12 Lê Lợi, Huế"),
            (third, "Điểm đặc biệt", long),
        )
    ]
    fits, full = edit_fit.fitted(ops, content)
    assert not full and not any(op.get("band") or op.get("left_out") for op in fits)
    assert all("……" not in op["text"] for op in fits)
    made = Presentation(io.BytesIO(run(fits, content))).slides[0]
    cards = [shape for shape in made.shapes if not shape.is_placeholder]
    assert len({card.height for card in cards}) == 1 and cards[0].height > 120 * 12700
    assert cards[0].top + cards[0].height < 540 * 12700
    bodies = {card.text_frame.paragraphs[1].runs[0].font.size for card in cards}
    assert len(bodies) == 1 and min(bodies).pt >= 12
    assert long in cards[2].text_frame.text and "……" in cards[1].text_frame.text


def test_an_open_line_goes_only_when_a_text_fills_it():
    from pptx import Presentation

    content, _ = three_cards()
    card = Presentation(io.BytesIO(content)).slides[0].shapes[1]
    assert edit_fit.filled(card, "Địa chỉ: 12 Lê Lợi\n……") == "Địa chỉ\n12 Lê Lợi"
    for same in ("Địa điểm\n……", "Địa chỉ\n……", "Địa chỉ\n12 Lê Lợi"):
        assert edit_fit.filled(card, same) == same


def plan_of_day(total=False):
    from docx import Document

    made = Document()
    made.add_paragraph("KẾ HOẠCH")
    table = made.add_table(rows=1, cols=3)
    rows = [
        ("TT", "Việc", "Người"),
        ("1", "Đón khách", "cô Mai"),
        ("2", "Ăn", "cô Hoa"),
    ]
    rows += [("Tổng", "2 việc", "")] if total else []
    for number, row in enumerate(rows):
        cells = table.rows[0].cells if not number else table.add_row().cells
        for cell, value in zip(cells, row):
            cell.text = value
    made.add_paragraph("Hết")
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


def rows_of(content):
    from docx import Document

    table = Document(io.BytesIO(content)).tables[0]
    return [[cell.text for cell in row.cells] for row in table.rows]


@pytest.mark.parametrize("total", [False, True])
def test_a_word_table_gets_a_row(total):
    op = {"op": "add_table_row", "block": 1, "values": ["", "Dọn dẹp", "cô Lan"]}
    ops = decode_edit_plan(plan(op))
    made = rows_of(run(ops, plan_of_day(total), NAME="a.docx"))
    assert made[3] == ["3", "Dọn dẹp", "cô Lan"] and len(made) == 4 + total
    ops = decode_edit_plan(plan({**op, "row": "Đón khách"}))
    assert rows_of(run(ops, plan_of_day(), NAME="a.docx"))[2][1] == "Dọn dẹp"


def test_a_word_table_loses_a_row():
    op = {"op": "delete_table_row", "block": 1, "row": "Đón khách"}
    made = rows_of(run(decode_edit_plan(plan(op)), plan_of_day(), NAME="a.docx"))
    assert [row[1] for row in made] == ["Việc", "Ăn"]
    for wrong in ("Việc", "Không có"):
        with pytest.raises((ValueError, LookupError)):
            run([{**op, "row": wrong}], plan_of_day(), NAME="a.docx")


def test_a_line_for_a_table_is_a_row_of_it():
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("docx", plan_of_day())
    said = "thêm vào cuối bảng một dòng: dọn dẹp, cô Lan"
    line = {"op": "add_paragraph_like", "src": {"block": 1}, "text": "dọn dẹp, cô Lan"}
    notes = edit_plan_checks.plan_notes([line], held, said, said)
    assert any("add_table_row" in note for note in notes)
    (op,) = edit_plan_checks.table_row_ops(
        [{**line, "text": "3 | dọn dẹp | cô Lan"}], held, said
    )
    assert op == {
        "op": "add_table_row",
        "block": 1,
        "values": ["3", "dọn dẹp", "cô Lan"],
    }
    gone = {"op": "delete_table_row", "block": 1, "row": "cô Tư"}
    assert edit_plan_checks.lost_table_rows([gone], held) == [(1, "cô Tư")]
    assert not edit_plan_checks.lost_table_rows([{**gone, "row": "Cô Mai"}], held)


def test_a_new_row_with_its_name_alone_gets_the_amount():
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("xlsx", costs())
    row = {"op": "insert_row", "sheet": "Sheet", "at": 4, "values": ["Tiền điện"]}
    said = "cộng thêm một dòng tiền điện 300 nghìn vào chi phí"
    (op,) = edit_plan_checks.with_given_amount([row], held, said)
    assert op["values"][:2] == ["Tiền điện", 300000]
    two = "thêm tiền điện 300 nghìn, tiền nước 200 nghìn"
    assert edit_plan_checks.with_given_amount([row], held, two) == [row]


def test_a_new_column_left_empty_is_asked_again():
    held = edit_plan_checks.FileFacts(widths={"Sheet": 4})
    column = {"op": "add_column", "sheet": "Sheet", "header": "Ghi chú"}
    said = "thêm cột ghi chú rồi ghi vào dòng công làm đất là đã trả tiền"
    notes = edit_plan_checks.plan_notes([column], held, said, said)
    assert any("cột E" in note for note in notes)
    assert not edit_plan_checks.empty_new_column([column], "thêm cột ghi chú")


def test_the_program_fits_the_sandbox():
    # It grew past the limit of the sandbox, so every edit failed; the tests that run it here
    # did not see that (2026-12-31).
    from src.infrastructure.code_sandbox import CodePolicy

    program = edit_plan_tool.EXECUTOR_TEMPLATE % ("edit-plan.json", "x" * 200)
    assert len(program) < CodePolicy.code_chars * 3 // 4


def test_a_row_goes_to_the_table_under_the_heading_named():
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("docx", plan_of_day())
    said = "thêm vào cuối bảng một dòng: dọn dẹp, cô Lan"
    op = {
        "op": "add_table_row",
        "block": 0,
        "values": ["", "Dọn", "Lan"],
        "row": "bottom",
    }
    (made,) = edit_plan_checks.table_row_ops([op], held, said)
    assert made == {"op": "add_table_row", "block": 1, "values": ["", "Dọn", "Lan"]}
    kept = {**op, "block": 1, "row": "Đón khách"}
    assert edit_plan_checks.table_row_ops([kept], held, said) == [kept]


def test_an_empty_line_is_no_row_of_a_table():
    held = edit_plan_checks.FileFacts(
        {0: "KẾ HOẠCH", 2: "", 3: "Hết"}, table_lines={1: ("Việc", "Dọn dẹp")}
    )
    op = {"op": "delete_block", "start": 2}
    said = "xóa dòng dọn dẹp trong bảng đi"
    assert edit_plan_checks.empty_deletions([op], held, said) == [2]
    notes = edit_plan_checks.plan_notes([op], held, said, said)
    assert any("delete_table_row" in note for note in notes)
    assert not edit_plan_checks.empty_deletions([op], held, "xóa dòng trống dưới bảng")
    for block in (0, 1):
        gone = {"op": "delete_block", "start": block}
        assert not edit_plan_checks.empty_deletions([gone], held, said)


def test_a_note_beside_a_cost_does_not_keep_the_new_one_out():
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(costs()))
    book.active["D3"] = "đã trả"
    out = io.BytesIO()
    book.save(out)
    row = cost_row(4, "Điện", 300, "đã cho", "")
    made = edit_answer.sheet_rows(run([row], out.getvalue(), NAME="a.xlsx"))["Sheet"]
    assert next(v[1] for _, v in made if v[0] == "Tổng chi phí") == "=B2 + B3 + B4"


def test_the_planner_sees_every_row_of_a_word_table():
    edit_plan_tool.use_library()
    import aevra_office
    from docx import Document

    made = Document(io.BytesIO(plan_of_day()))
    lines = aevra_office._docx_outline(made, full=True)
    assert "    dòng bảng: 1 | Đón khách | cô Mai" in lines
    # The short outline of other tools stays as it was.
    assert not any("dòng bảng" in line for line in aevra_office._docx_outline(made))
    table = made.tables[0]
    for number in range(80):
        table.add_row().cells[1].text = f"Việc {number}"
    assert len(aevra_office._table_row_lines(table)) == aevra_office.TABLE_ROWS - 1


def test_a_row_of_a_word_table_is_told_as_one_line():
    before = plan_of_day()
    op = {"op": "add_table_row", "block": 1, "values": ["", "Dọn dẹp", "cô Lan"]}
    after = run([op], before, NAME="a.docx")
    lines = [edit_plan_tool.text_lines("docx", held, True) for held in (before, after)]
    told = edit_answer.account(*lines)
    assert "1 chỗ" in told and "thêm “3 | Dọn dẹp | cô Lan”" in told


def test_a_new_page_has_one_title_and_single_bullets():
    from pptx import Presentation

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[1])
    page.shapes.title.text = "Lời kết"
    page.placeholders[1].text = "Sạch sẽ\nLiên hệ"
    out = io.BytesIO()
    made.save(out)
    op = {"op": "set_shape_text", "slide": 0}
    title = {**op, "shape": "ph0", "text": "Khuyến mãi tháng 1\nMua 2 tặng 1"}
    body = {**op, "shape": "ph1", "text": "Chi tiết:\n- Mua 2 suất\n- Tặng 1 suất\n……"}
    ops, full = edit_fit.fitted([title, body], out.getvalue())
    assert not full and ops[0]["text"] == "Khuyến mãi tháng 1: Mua 2 tặng 1"
    assert ops[1]["text"] == "Chi tiết:\nMua 2 suất\nTặng 1 suất"


def test_a_replacement_over_cells_changes_their_row():
    edit_plan_tool.use_library()
    content = plan_of_day()
    held = edit_plan_checks.read_facts("docx", content)
    op = {"op": "find_replace", "find": "khách | cô Mai", "replace": "khách | cô Tư"}
    raw = plan(op)
    made = edit_plan_checks.tidied(raw, held, "đón khách thì đổi thành cô Tư")
    ops = decode_edit_plan(made)
    assert ops[0]["op"] == "set_table_row" and ops[0]["block"] == 1
    rows = rows_of(run(ops, content, NAME="a.docx"))
    assert rows[1] == ["1", "Đón khách", "cô Tư"] and rows[2] == ["2", "Ăn", "cô Hoa"]
    assert edit_plan_checks.over_cells({**op, "find": "x | y"}, held)["find"] == "x | y"


def test_a_longer_pair_after_its_shorter_one_is_no_failure():
    first = swap("Hoa Mai", "Hoa Ban")
    second = swap("Tiệm bánh mì Hoa Mai", "Tiệm bánh mì Hoa Ban")
    assert run([first, second])


def test_a_new_title_stays_on_one_line_beside_a_mark():
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.util import Pt

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[5])
    title = page.shapes.title
    title.left, title.top, title.width, title.height = Pt(40), Pt(20), Pt(600), Pt(70)
    title.text = "Lời kết"
    page.shapes.add_shape(MSO_SHAPE.OVAL, Pt(560), Pt(30), Pt(60), Pt(60))
    out = io.BytesIO()
    made.save(out)
    op = {"op": "set_shape_text", "slide": 0, "shape": "ph0"}
    long = {**op, "text": "Chương trình khuyến mãi tháng 1"}
    ((made_op,), full) = edit_fit.fitted([long], out.getvalue())
    longer = {
        **op,
        "text": "Chương trình khuyến mãi tháng 1: Mua 2 tặng 1 cho khách mới",
    }
    ((narrow,), _) = edit_fit.fitted([longer], out.getvalue())
    assert narrow["fit"]["wide"] == Pt(520)
    assert not full and 22 <= 44 * made_op["fit"]["scale"] < 44
    ((short,), _) = edit_fit.fitted([{**op, "text": "Kết"}], out.getvalue())
    assert "fit" not in short


def test_a_new_page_drops_what_it_took_from_its_model():
    held = edit_plan_checks.FileFacts(
        {(4, "ph0"): "Lời kết", (4, "ph1"): "Sạch sẽ\nLiên hệ: ……"}
    )
    said = "thêm một slide khuyến mãi: mua 2 tặng 1"
    copy = {"op": "duplicate_slide", "from": 4}
    lines = {
        "op": "set_slide_text",
        "slide": 5,
        "lines": ["Lời kết", "Khuyến mãi tháng 1", "Mua 2 tặng 1", "Sạch sẽ"],
    }
    title = {"op": "set_shape_text", "slide": 5, "shape": "ph0"}
    body = {**title, "shape": "ph1"}
    named = {**title, "text": "Khuyến mãi tháng 1"}
    wanted = [copy, named, {**body, "text": "Mua 2 tặng 1"}]
    assert edit_plan_checks.new_page([copy, lines], held, said) == wanted
    made = edit_plan_checks.new_page([copy, lines, named], held, said)
    assert sorted(map(str, made)) == sorted(map(str, wanted))
    both = [copy, lines, named, {**body, "text": "Mua 2 tặng 1"}]
    assert edit_plan_checks.new_page(both, held, said) == wanted
    same = edit_plan_checks.new_page([copy, lines], held, "nhân đôi slide cuối")
    assert same == [copy, lines]


def test_a_cover_title_keeps_its_two_lines():
    from pptx import Presentation
    from pptx.util import Pt

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[5])
    page.shapes.title.width = Pt(330)
    page.shapes.title.text = "Tiệm bánh mì Hoa Mai"
    out = io.BytesIO()
    made.save(out)
    op = {"op": "set_shape_text", "slide": 0, "shape": "ph0"}
    ((same,), _) = edit_fit.fitted(
        [{**op, "text": "Tiệm bánh mì Hoa Ban"}], out.getvalue()
    )
    assert "fit" not in same


def test_wide_gaps_give_way_before_the_text_leaves_its_box():
    from pptx import Presentation
    from pptx.util import Pt

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[1])
    body = page.placeholders[1]
    body.text = "Một ý ngắn\nHai ý ngắn"
    body.text_frame.paragraphs[1].space_before = Pt(21)
    out = io.BytesIO()
    made.save(out)
    lines = [f"Ý thứ {number} của trang này" for number in range(8)]
    op = {"op": "set_shape_text", "slide": 0, "shape": "ph1", "text": "\n".join(lines)}
    said = " ".join(lines)
    ((made_op,), full) = edit_fit.fitted([op], out.getvalue(), [said])
    assert not full and 6 <= made_op["fit"]["gap"] < 21
    edit_plan_tool.use_library()
    deck = Presentation(io.BytesIO(run([made_op], out.getvalue(), NAME="a.pptx")))
    after = deck.slides[0].placeholders[1].text_frame.paragraphs
    assert len(after) == 8
    assert max(p.space_before.pt for p in after if p.space_before) < 21


def test_editing_the_finished_copy_again_is_no_failure(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    async def resolved(store, owner, chosen):
        return {"name": chosen.name, "bytes": b"x", "suffix": "pptx"}

    async def failed(*args):
        raise edit_plan_tool.EditPlanError("edit_execute_failed")

    async def no_picture(*args):
        return None, None, ()

    monkeypatch.setattr(edit_plan_tool, "resolve_source", resolved)
    monkeypatch.setattr(edit_plan_tool, "edited_text", failed)
    monkeypatch.setattr(edit_plan_tool, "sandbox_ready", lambda: True)
    monkeypatch.setattr(edit_plan_tool.picture_redraw, "with_pictures", no_picture)

    def call(again):
        return asyncio.run(
            edit_plan_tool.run_edit_plan(
                None,
                "runner",
                "store",
                "owner",
                "run",
                {"source": "a - bản sửa.pptx", "request": "đổi tên tiệm"},
                office="office",
                inputs=[SimpleNamespace(name="a - bản sửa.pptx", file_id="f")],
                user_texts=("đổi tên tiệm",),
                known=(),
                outputs=(),
                again=again,
            )
        )

    done = call(True)
    assert not done.display["writes"] and "đã xong" in done.text
    with pytest.raises(edit_plan_tool.EditPlanError):
        call(False)


def test_the_same_edit_is_made_once_in_a_turn(monkeypatch):
    """A second call drew a second chart beside the first (live 2027-01-02)."""
    import asyncio
    from types import SimpleNamespace

    chart = {
        "op": "add_chart",
        "sheet": "Chi phí",
        "labels": "A3:A8",
        "values": "C3:C8",
    }
    plans = [
        [{**chart, "title": "Chi phí"}],
        [{**chart, "title": "Biểu đồ chi phí"}],
        [{**chart, "values": "D3:D8", "title": "Chi phí"}],
    ]
    kept = []

    async def resolved(store, owner, chosen):
        return {"name": chosen.name, "bytes": b"x", "suffix": "pptx"}

    async def planned(*args):
        return b"y", "a.pptx", plans.pop(0), False

    async def no_picture(*args):
        return None, None, ()

    async def keep(*args, **options):
        kept.append(args)
        return "a new file"

    monkeypatch.setattr(edit_plan_tool, "resolve_source", resolved)
    monkeypatch.setattr(edit_plan_tool, "edited_text", planned)
    monkeypatch.setattr(edit_plan_tool, "keep", keep)
    monkeypatch.setattr(edit_plan_tool, "sandbox_ready", lambda: True)
    monkeypatch.setattr(edit_plan_tool.picture_redraw, "with_pictures", no_picture)

    def call(again, charts=()):
        return asyncio.run(
            edit_plan_tool.run_edit_plan(
                None,
                "runner",
                "store",
                "owner",
                "run",
                {"source": "a.pptx", "request": "vẽ biểu đồ"},
                office="office",
                inputs=[SimpleNamespace(name="a.pptx", file_id="f")],
                user_texts=("vẽ biểu đồ",),
                known=(),
                outputs=(),
                again=again,
                charts=charts,
            )
        )

    assert call(False) == "a new file"
    drawn = edit_plan_tool.charts_of(kept[0][-2])
    assert drawn == [chart]
    assert not call(True, drawn).display["writes"] and len(kept) == 1
    assert call(True, drawn) == "a new file" and len(kept) == 2
    # Rows move: the same deletion once more takes another row (fourth review).
    plans[:] = [[{"op": "delete_row", "sheet": "Chi phí", "at": 5}]] * 2
    assert call(True) == "a new file" and call(True) == "a new file"


def test_a_body_does_not_say_the_title_again():
    from pptx import Presentation

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[1])
    page.shapes.title.text = "Khuyến mãi tháng 1: Mua 2 tặng 1"
    page.placeholders[1].text = "Áp dụng cho mọi loại bánh"
    out = io.BytesIO()
    made.save(out)
    lines = ["KHUYẾN MÃI THÁNG 1", "Áp dụng cho mọi loại bánh", "Gọi 0905 123 456"]
    op = {"op": "set_shape_text", "slide": 0, "shape": "ph1", "text": "\n".join(lines)}
    ((body,), _) = edit_fit.fitted([op], out.getvalue())
    assert body["text"].split("\n") == lines[1:]
    title = {**op, "shape": "ph0", "text": "Giá mới"}
    ((_, body), _) = edit_fit.fitted(
        [title, {**op, "text": "Giá mới\nÝ một"}], out.getvalue()
    )
    assert body["text"] == "Ý một"
    ((alone,), _) = edit_fit.fitted([{**op, "text": lines[0]}], out.getvalue())
    assert alone["text"] == lines[0]


def test_a_sheet_gets_a_new_name_and_all_that_reads_it_follows():
    import openpyxl
    from openpyxl.chart import BarChart, Reference

    from src.application.services import edit_answer

    book = openpyxl.Workbook()
    book.active.title = "Bảng tính"
    for row in (["Khoản", "Tiền"], ["Nhà", 3000000], ["Ăn", 4000000]):
        book.active.append(row)
    total = book.create_sheet("Tổng")
    total["A1"] = "=SUM('Bảng tính'!B2:B3)"
    chart = BarChart()
    chart.add_data(
        Reference(book.active, min_col=2, min_row=1, max_row=3), titles_from_data=True
    )
    total.add_chart(chart, "C3")
    out = io.BytesIO()
    book.save(out)
    plan = {
        "schema": "edit-plan-v2",
        "ops": [
            {"op": "rename_sheet", "sheet": "Bảng tính", "name": "Thu chi"},
            {"op": "set_cell", "sheet": "Thu chi", "cell": "B2", "value": 3500000},
        ],
    }
    ops = decode_edit_plan(json.dumps(plan))
    assert [op["op"] for op in ops] == ["set_cell", "rename_sheet"]
    made = run(ops, out.getvalue(), NAME="a.xlsx")
    after = openpyxl.load_workbook(io.BytesIO(made))
    assert after.sheetnames == ["Thu chi", "Tổng"]
    assert after["Tổng"]["A1"].value == "=SUM('Thu chi'!B2:B3)"
    (series,) = after["Tổng"]._charts[0].series
    assert series.val.numRef.f.startswith("'Thu chi'!")
    told = edit_answer.sheet_account(
        edit_answer.sheet_rows(out.getvalue()), edit_answer.sheet_rows(made)
    )
    assert "Đổi tên sheet “Bảng tính” thành “Thu chi”" in told
    assert "3.500.000" in told and told.startswith("Tôi đã sửa 2 chỗ")


def test_a_chart_takes_in_a_row_put_into_its_list():
    import openpyxl
    from openpyxl.chart import BarChart, Reference

    book = openpyxl.Workbook()
    book.active.title = "Chi"
    for row in (["Khoản", "Tiền"], ["Nhà", 3], ["Ăn", 4], ["Tổng", "=SUM(B2:B3)"]):
        book.active.append(row)
    chart = BarChart()
    chart.add_data(
        Reference(book.active, min_col=2, min_row=1, max_row=3), titles_from_data=True
    )
    book.active.add_chart(chart, "E2")
    out = io.BytesIO()
    book.save(out)
    op = {"op": "append_row", "sheet": "Chi", "values": ["Điện", 1]}
    made = openpyxl.load_workbook(io.BytesIO(run([op], out.getvalue(), NAME="a.xlsx")))
    (series,) = made["Chi"]._charts[0].series
    assert made["Chi"]["A4"].value == "Điện"
    assert series.val.numRef.f.replace("$", "").endswith("B2:B4")


def test_a_day_in_a_cell_is_told_as_a_day():
    from datetime import datetime

    from src.application.services import edit_answer

    assert edit_answer.cell_text(datetime(2026, 12, 31)) == "31/12/2026"
    assert edit_answer.cell_text(3500000) == "3.500.000"


def test_pages_that_changed_places_are_told_in_one_line():
    from src.application.services import edit_answer

    pages = [["Mở đầu", "Chào"], ["Lợi ích", "Khỏe"], ["Tư thế", "Cây"], ["Kết", "Hẹn"]]

    def lines(order):
        return [
            (f"Slide {number}", line)
            for number, page in enumerate(order, 1)
            for line in pages[page]
        ]

    told = edit_answer.account(lines([0, 1, 2, 3]), lines([0, 2, 1, 3]))
    assert told.startswith("Tôi đã sửa 1 chỗ")
    assert "Slide 2 (“Lợi ích”) và Slide 3 (“Tư thế”) đổi chỗ cho nhau" in told
    told = edit_answer.account(lines([0, 1, 2, 3]), lines([3, 0, 1, 2]))
    assert "Slide 4 (“Kết”) chuyển thành slide 1" in told and "1 chỗ" in told


def test_the_planner_gets_the_dates_of_lunar_days():
    from datetime import datetime
    from types import SimpleNamespace

    tools = SimpleNamespace(clock=lambda: datetime(2026, 12, 31))
    said = "đổi mùng 5 thành mùng 6"
    note = edit_plan_tool.dates_of(tools, said, "[3] nghỉ đến hết mùng 5 Tết")
    assert "mùng 6 Tết = thứ Năm 11/2/2027" in note and "thứ Sáu 12/2/2027" in note
    assert edit_plan_tool.dates_of(tools, "đổi tên tiệm", "nghỉ Tết") == ""
    assert edit_plan_tool.dates_of(SimpleNamespace(), said, "Tết") == ""


def test_one_page_moves_once():
    def moves(*places):
        return [{"op": "move_slide", "from": a, "to": b} for a, b in places]

    plan_of = edit_plan_checks.one_move
    room = moves((4, 0), (3, 4), (2, 3), (1, 2), (0, 1))
    assert plan_of(room, "chuyển trang cuối lên đầu") == room[:1]
    assert plan_of(moves((0, 2), (1, 0), (2, 1)), "đưa trang 1 xuống trang 3") == [
        room[0] | {"from": 0, "to": 2}
    ]
    two = moves((4, 0), (1, 2))
    assert plan_of(two, "chuyển trang 5 lên đầu và trang 2 xuống trang 3") == two
    assert plan_of(moves((4, 0), (1, 3)), "chuyển trang cuối lên đầu")[1:]


def test_a_row_is_deleted_by_the_name_the_user_gave():
    held = edit_plan_checks.FileFacts(
        {},
        table_lines={3: ("Việc | Giờ",)},
        table_rows={
            3: (
                ("Việc", "Giờ"),
                ("Hoạt động chào mừng", "8h"),
                ("Hoạt động trang trí và chuẩn bị", "9h"),
                ("Ăn", "10h"),
            )
        },
    )
    op = {"op": "delete_table_row", "block": 3, "row": "Hoạt động chào mừng | 8h"}
    named = edit_plan_checks.named_row
    assert named(op, held, "xóa dòng trang trí trong bảng")["row"].startswith(
        "Hoạt động trang trí"
    )
    assert named(op, held, "bỏ dòng ăn")["row"] == "Ăn | 10h"
    assert named(op, held, "xóa dòng hoạt động") == op
    assert named(op, held, "xóa dòng dọn dẹp") == op


def test_a_changed_lunar_day_takes_its_date_along():
    from datetime import date

    from src.application.services.vietnam_calendar import with_new_days

    today = date(2026, 12, 31)
    lines = {
        4: "đến hết thứ Tư, mùng 5 Tết (tương ứng ngày 10/02/2027).",
        5: "Mở cửa lại: Thứ Năm, 11/02/2027 (ngay sau mùng 5 Tết).",
    }
    held = edit_plan_checks.FileFacts(lines)
    changes = edit_plan_checks.whole_changes([swap("mùng 5", "mùng 6")], held)
    assert [with_new_days(old, new, today) for old, new in changes] == [
        "đến hết thứ Năm, mùng 6 Tết (tương ứng ngày 11/02/2027).",
        "Mở cửa lại: Thứ Sáu, 12/02/2027 (ngay sau mùng 6 Tết).",
    ]
    right = lines[4].replace("mùng 5", "mùng 6").replace("10/02", "11/02")
    right = right.replace("thứ Tư", "thứ Năm")
    assert with_new_days(lines[4], right, today) == right


def test_a_changed_date_takes_its_weekday_along():
    from datetime import date

    today = date(2026, 12, 31)
    held = edit_plan_checks.FileFacts(
        {
            3: "Nghỉ đến hết ngày thứ Tư, mùng 5 Tết (tương ứng ngày 10/02/2027).",
            4: "Họp: Thứ Hai, 4/1 tại nhà văn hóa. Thứ Ba nghỉ.",
        }
    )
    whole = {
        "op": "set_text",
        "where": {"block": 3},
        "text": "Nghỉ đến hết ngày thứ Tư, mùng 6 Tết (tương ứng ngày 11/02/2027).",
    }
    made, moved, right = edit_plan_tool.dated([whole, swap("4/1", "6/1")], held, today)
    assert "thứ Năm, mùng 6 Tết (tương ứng ngày 11/02/2027)" in made["text"]
    assert moved == swap("4/1", "6/1")
    assert right["replace"] == "Họp: Thứ Tư, 6/1 tại nhà văn hóa. Thứ Ba nghỉ."
    other = [swap("nhà văn hóa", "sân đình")]
    assert edit_plan_tool.dated(other, held, today) == other


def test_one_of_two_lunar_days_takes_its_date_along():
    from datetime import date

    line = (
        "Đóng cửa từ thứ Năm, 28 tháng Chạp (tương ứng ngày 04/02/2027) đến hết ngày thứ "
        "Tư, mùng 5 Tết (tương ứng ngày 10/02/2027)."
    )
    held = edit_plan_checks.FileFacts({3: line})
    plan_ = [swap("mùng 5 Tết", "mùng 6 Tết")]
    made = edit_plan_tool.dated(plan_, held, date(2026, 12, 31))[-1]["replace"]
    assert "04/02/2027" in made and "thứ Năm, 28 tháng Chạp" in made
    assert made.endswith("thứ Năm, mùng 6 Tết (tương ứng ngày 11/02/2027).")


def test_a_new_page_is_copied_from_one_that_has_its_boxes():
    places = {(n, "ph0"): f"T{n}" for n in range(5)}
    places |= {(1, "ph1"): "a", (3, "ph1"): "b", (4, "s3"): "c"}
    held = edit_plan_checks.FileFacts(places)

    def write(slide, shape, text):
        return {"op": "set_shape_text", "slide": slide, "shape": shape, "text": text}

    ops = [
        {"op": "duplicate_slide", "from": 4},
        write(5, "ph0", "Câu hỏi"),
        write(5, "ph1", "Có\nKhông"),
    ]
    made = edit_plan_checks.new_page(ops, held, "thêm trang câu hỏi")
    assert made[0]["from"] == 3
    assert {(op["slide"], op["shape"]) for op in made[1:-1]} == {(4, "ph0"), (4, "ph1")}
    # It stays behind the page that the plan had copied.
    assert made[-1] == {"op": "move_slide", "from": 4, "to": 5}
    pictured = edit_plan_checks.FileFacts(places, pictured=frozenset({3}))
    assert edit_plan_checks.new_page(ops, pictured, "thêm trang")[0]["from"] == 1
    last = [*ops, {"op": "move_slide", "from": 5, "to": 2}]
    moved = edit_plan_checks.new_page(last, held, "thêm trang câu hỏi")
    assert moved[-1] == {"op": "move_slide", "from": 4, "to": 2}


def deck_of_cards():
    """A list, then a page of four contact cards."""
    from pptx import Presentation
    from pptx.util import Pt

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[1])
    page.shapes.title.text, page.placeholders[1].text = "Đối tượng", "Học sinh"
    page = made.slides.add_slide(made.slide_layouts[5])
    page.shapes.title.text = "Liên hệ"
    for number, line in enumerate(("Địa điểm: P1", "Hotline: ……", "Email: ……", "QR")):
        box = page.shapes.add_textbox(Pt(40), Pt(130 + 60 * number), Pt(300), Pt(40))
        box.text_frame.text = line
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


def test_a_new_page_that_fills_no_cards_is_a_list():
    from pptx import Presentation

    content = deck_of_cards()
    held = edit_plan_checks.read_facts("pptx", content)
    cards = [label for page, label in held.places if page == 1 and label != "ph0"]

    def write(shape, text):
        return {"op": "set_shape_text", "slide": 2, "shape": shape, "text": text}

    copy = {"op": "duplicate_slide", "from": 1}
    letter = "Kính gửi Quý phụ huynh\nXin cảm ơn\nTrân trọng!"
    ops = [copy, write("ph0", "Lời cảm ơn"), write(cards[0], letter)]
    made = edit_plan_checks.new_page(ops, held, "thêm trang cuối cảm ơn")
    edit_plan_tool.use_library()
    slides = Presentation(io.BytesIO(run(made, content, "t.pptx"))).slides
    assert [page.shapes.title.text for page in slides] == [
        "Đối tượng",
        "Liên hệ",
        "Lời cảm ơn",
    ]
    assert slides[2].placeholders[1].text == letter
    assert len(slides[2].shapes) == 2 and len(slides[1].shapes) == 5
    # Every card has its own new text: the page keeps the look of the cards.
    full = [copy, *(write(label, f"Ý {label}") for label in cards)]
    assert edit_plan_checks.new_page(full, held, "thêm trang") == full


def test_a_limit_the_user_did_not_give_is_dropped():
    op = {**swap("mùng 5 Tết", "mùng 6 Tết"), "limit": 1}
    free = edit_plan_checks.everywhere
    assert "limit" not in free(op, "đổi mùng 5 thành mùng 6")
    assert free(op, "đổi mùng 5 ở dòng đầu thành mùng 6") == op
    assert free(op, "chỉ đổi mùng 5 đầu tiên thành mùng 6") == op
    held = edit_plan_checks.FileFacts({1: "mùng 5 Tết", 2: "sau mùng 5 Tết"})
    assert edit_plan_checks.whole_changes([op], held) == [("mùng 5 Tết", "mùng 6 Tết")]


def test_a_new_column_goes_down_to_the_last_row():
    import openpyxl

    book = openpyxl.Workbook()
    book.active.title = "A"
    thin = openpyxl.styles.Border(top=openpyxl.styles.Side("thin"))
    for row in (("Mục", "Số"), ("a", 1), ("Tổng", "=B2"), ("Lãi", 3)):
        book.active.append(row)
        for cell in book.active[book.active.max_row]:
            cell.border = thin
    out = io.BytesIO()
    book.save(out)
    op = {"op": "add_column", "sheet": "A", "header": "Ghi chú"}
    sheet = openpyxl.load_workbook(io.BytesIO(run([op], out.getvalue(), "t.xlsx")))["A"]
    assert [sheet.cell(n, 3).border.top.style for n in range(1, 5)] == ["thin"] * 4
    assert sheet["C4"].value is None


def test_only_the_asked_look_is_given():
    op = {"op": "style_block", "block": 1, "italic": True, "align": "center"}
    seen = edit_plan_checks.asked_look(op, "in nghiêng dòng trò chơi tập thể")
    assert seen == {"op": "style_block", "block": 1, "italic": True}
    assert edit_plan_checks.asked_look(op, "làm nổi bật dòng này") == op


def test_a_centred_title_stays_left_of_a_mark():
    from pptx import Presentation
    from pptx.util import Pt

    made = Presentation()
    page = made.slides.add_slide(made.slide_layouts[5])
    title = page.shapes.title
    title.text = "Các tư thế"
    mark = title.left + title.width - Pt(60)
    page.shapes.add_shape(9, mark, title.top, Pt(50), Pt(50))
    out = io.BytesIO()
    made.save(out)
    op = {"op": "style_shape", "slide": 0, "shape": "ph0", "align": "center"}
    (ops, _) = edit_fit.fitted([op], out.getvalue())
    after = Presentation(io.BytesIO(run(ops, out.getvalue())))
    title = after.slides[0].shapes.title
    assert title.left + title.width == mark


def test_a_look_goes_to_the_named_row():
    rows = (("Việc", "Giờ"), ("Đón khách", "8h"), ("Ăn bánh", "9h"))
    held = edit_plan_checks.FileFacts({}, table_rows={3: rows}, heads={"A": 3})
    look, row_of = (
        {"op": "style_block", "block": 3, "bold": True},
        (edit_plan_checks.styled_row),
    )
    assert row_of(look, held, "tô đậm dòng tiêu đề của bảng")["row"] == "Việc | Giờ"
    assert row_of(look, held, "tô đậm dòng ăn bánh")["row"] == "Ăn bánh | 9h"
    assert row_of(look, held, "tô đậm cả bảng") is look
    cells = {"op": "style_cells", "sheet": "A", "area": "A1:D1", "bold": True}
    assert row_of(cells, held, "tô nền dòng tiêu đề cột")["area"] == "A3:D3"
    assert row_of(cells, held, "tô nền dòng tiêu đề") is cells


def test_a_size_really_goes_up_or_down():
    op = {"op": "style_shape", "slide": 0, "shape": "ph0", "size": 44}
    said = "chữ trang 1 nhỏ quá, cho to lên"
    ((up,), content) = edit_fit.as_asked([op], "pptx", deck(), said), deck()
    assert up["size"] == 53
    (down,) = edit_fit.as_asked([op], "pptx", content, "chữ to quá, thu nhỏ lại")
    assert down["size"] == 37
    assert edit_fit.as_asked([op], "pptx", content, "cho to lên 44") == [op]


def test_a_page_goes_to_the_place_the_user_names():
    def move(a, b):
        return [{"op": "move_slide", "from": a, "to": b}]

    plan_of = edit_plan_checks.one_move
    assert plan_of(move(4, 1), "chuyển trang cuối lên đầu", 5) == move(4, 0)
    assert plan_of(move(1, 3), "đưa trang 2 xuống cuối", 5) == move(1, 4)
    assert plan_of(move(4, 1), "chuyển trang cuối lên sau trang bìa", 5) == move(4, 1)
    assert plan_of(move(2, 1), "chuyển trang 3 lên trên", 5) == move(2, 1)


def test_an_amount_the_user_gave_in_words_is_no_figure_of_the_model():
    held = edit_plan_checks.FileFacts({(5, "s3"): "……"})
    numbers = edit_choices.given_numbers(held, ["buổi lẻ 100 nghìn, 1,5 triệu"])
    assert edit_choices.own_figures("Buổi lẻ: 100.000 VNĐ", numbers) == []
    assert edit_choices.own_figures("Gói: 1.500.000 đồng", numbers) == []
    assert edit_choices.own_figures("Gói: 250.000 đồng", numbers)


def test_a_row_is_deleted_and_not_its_table():
    row = (("Việc", "Giờ"), ("Trang trí phòng", "9h"), ("Ăn bánh", "10h"))
    held = edit_plan_checks.FileFacts(
        {},
        table_lines={0: ("Đơn vị: …",), 3: ("Việc | Giờ",)},
        table_rows={0: (("Đơn vị:", ""),), 3: row},
    )
    op = {"op": "delete_block", "start": 0, "end": 0}
    made = edit_plan_checks.row_not_table(op, held, "xóa dòng trang trí trong bảng")
    assert made == {
        "op": "delete_table_row",
        "block": 3,
        "row": "Trang trí phòng | 9h",
    }
    lost = edit_plan_checks.row_not_table(op, held, "xóa dòng dọn dẹp trong bảng")
    assert edit_plan_checks.lost_table_rows([lost], held)
    assert edit_plan_checks.row_not_table(op, held, "xóa bảng đầu tiên") is op


def test_new_lines_become_paragraphs_of_their_own():
    held = edit_plan_checks.FileFacts({9: "- Vui vẻ và an toàn"})
    op = {"op": "set_text", "where": {"block": 9}}
    (made,) = edit_plan_checks.own_paragraphs(
        [{**op, "text": "- Vui vẻ và an toàn\n  - Bánh kem 500 nghìn"}], held
    )
    assert made == {
        "op": "add_paragraph_like",
        "src": {"block": 9},
        "text": "- Bánh kem 500 nghìn",
        "after": 9,
    }
    whole = [{**op, "text": "Một đoạn khác hẳn\nHai dòng"}]
    assert edit_plan_checks.own_paragraphs(whole, held) == whole


def test_a_row_of_a_sheet_is_made_bold_and_keeps_its_text():
    import openpyxl

    book = openpyxl.Workbook()
    book.active.title = "Lãi"
    for row in (("Mục", "Số"), ("Chi phí", 5), ("Lợi nhuận", 7)):
        book.active.append(row)
    book.active["A3"].font = openpyxl.styles.Font(name="Arial", size=13)
    out = io.BytesIO()
    book.save(out)
    look = {"op": "style_cells", "sheet": "Lãi", "area": "A3:B3", "bold": True}
    look = {**look, "fill": "#FFFF00", "color": "#FF0000"}
    first = {"op": "insert_row", "sheet": "Lãi", "at": 2, "values": ["Mới", 1]}
    ops = decode_edit_plan(plan(first, look))
    sheet = openpyxl.load_workbook(io.BytesIO(run(ops, out.getvalue(), "t.xlsx")))[
        "Lãi"
    ]
    font = sheet["A4"].font
    assert (sheet["A4"].value, font.b, font.name, font.sz) == (
        "Lợi nhuận",
        True,
        "Arial",
        13,
    )
    assert font.color.rgb == "FFFF0000" and sheet["B4"].fill.fgColor.rgb == "FFFFFF00"
    assert not sheet["A3"].font.b
    assert edit_answer.styled_lines([look], {}) == [
        "- Sheet “Lãi”, ô A3:B3: in đậm, chữ màu đỏ, nền màu vàng"
    ]


def test_words_of_a_word_file_get_another_look():
    from docx import Document

    made = Document()
    line = made.add_paragraph("Hạn nộp: ")
    line.add_run("ngày 5 tháng 1").italic = True
    line.add_run(" tại lớp")
    table = made.add_table(rows=2, cols=2)
    table.cell(1, 0).text = "Ăn"
    out = io.BytesIO()
    made.save(out)
    words = {"op": "style_block", "block": 0, "text": "nộp: ngày 5", "bold": True}
    row = {"op": "style_block", "block": 1, "row": "Ăn", "size": 15, "align": "center"}
    after = Document(
        io.BytesIO(run(decode_edit_plan(plan(words, row)), out.getvalue(), "t.docx"))
    )
    line = after.paragraphs[0]
    assert line.text == "Hạn nộp: ngày 5 tháng 1 tại lớp"
    assert "".join(r.text for r in line.runs if r.bold) == "nộp: ngày 5"
    assert "".join(r.text for r in line.runs if r.italic) == "ngày 5 tháng 1"
    cell = after.tables[0].cell(1, 0).paragraphs[0]
    assert cell.runs[0].font.size.pt == 15 and cell.alignment == 1


def test_a_box_of_a_slide_gets_another_look():
    from pptx import Presentation

    op = {"op": "style_shape", "slide": 0, "shape": "ph0", "color": "#0000FF"}
    op = {**op, "size": 30, "align": "right", "text": "Hoa Mai"}
    after = Presentation(io.BytesIO(run(decode_edit_plan(plan(op)))))
    line = after.slides[0].shapes.title.text_frame.paragraphs[0]
    assert line.text == "Tiệm bánh mì Hoa Mai"
    held = [run_.text for run_ in line.runs if run_.font.size]
    assert held == ["Hoa Mai"] and str(line.runs[-1].font.color.rgb) == "0000FF"
    assert edit_answer.styled_lines([op], {}) == [
        "- Slide 1, “Hoa Mai”: cỡ chữ 30, chữ màu xanh dương, căn phải"
    ]


@pytest.mark.parametrize(
    "look",
    [{}, {"size": 500}, {"color": "đỏ"}, {"bold": "có"}, {"align": "middle"}],
)
def test_a_look_out_of_bounds_is_refused(look):
    with pytest.raises(OfficePlanError):
        decode_edit_plan(plan({"op": "style_block", "block": 0, **look}))


def test_a_style_joins_the_account_of_the_texts():
    told = (
        "Tôi đã sửa 1 chỗ trong tệp:\n- “a” đổi thành “b”\n\nCác phần khác giữ nguyên."
    )
    assert edit_answer.with_styles(told, ["- “b”: in đậm"]) == (
        "Tôi đã sửa 2 chỗ trong tệp:\n- “b”: in đậm\n- “a” đổi thành “b”\n\n"
        "Các phần khác giữ nguyên."
    )
    assert edit_answer.with_styles("", ["- “b”: in đậm"]).endswith(
        "in đậm\n\nCác phần khác giữ nguyên."
    )


def test_two_named_rows_are_two_deletions_and_one_name_is_one():
    rows = (("Việc", "Giờ"), ("Đón khách", "8h"), ("Trang trí phòng", "9h"))
    held = edit_plan_checks.FileFacts(
        {},
        table_lines={3: tuple(" | ".join(row) for row in rows)},
        table_rows={3: rows},
    )
    ops = [
        {"op": "delete_table_row", "block": 3, "row": " | ".join(row)}
        for row in rows[1:]
    ]
    both = edit_plan_checks.table_row_ops(
        ops, held, "xóa dòng đón khách và dòng trang trí phòng"
    )
    assert both == ops
    one = edit_plan_checks.table_row_ops(ops, held, "xóa dòng trang trí trong bảng")
    assert one == ops[1:]


def test_a_larger_size_stays_inside_the_frame_and_is_told():
    small = {"op": "style_shape", "slide": 0, "shape": "ph0", "size": 96}
    ((op,), full) = edit_fit.fitted([small], deck())
    assert not full and op["size"] < 96 and op["wanted"] == 96
    (line,) = edit_answer.styled_lines([op], {})
    assert line.endswith("(lớn nhất còn vừa khung)")
    assert not op["stuck"]
    down = {**small, "size": 12}
    assert edit_fit.fitted([down], deck()) == ([down], [])
    run(decode_edit_plan(plan(small)))


def test_the_planner_is_told_the_sizes_of_now():
    from docx import Document
    from docx.shared import Pt

    edit_plan_tool.use_library()
    made = Document()
    made.add_paragraph("Một").runs[0].font.size = Pt(15)
    made.styles["Normal"].font.size = Pt(13)
    made.add_table(rows=1, cols=1).cell(0, 0).text = "Hai"
    out = io.BytesIO()
    made.save(out)
    note = edit_fit.size_note("docx", out.getvalue())
    assert "- cỡ 13: [1]" in note and "- cỡ 15: [0]" in note
    assert "- cỡ 44: [0] ph0" in edit_fit.size_note("pptx", deck())
    words = edit_plan_tool.SIZE_WORDS
    assert words.search("trang 3 chu nho qua") and words.search("cho tieu de to len")
    assert not words.search("doi chu nhat thanh thu hai")


def numbered_costs():
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Chi"
    for row in (
        ("TT", "Khoản", "Tiền", "Tỷ lệ"),
        (1, "Giống", 600, "=C2/C5"),
        (2, "Phân", 1100, "=C3/C5"),
        (3, "Nước", 200, "=C4/C5"),
        ("", "Tổng", "=SUM(C2:C4)", "=B3"),
    ):
        sheet.append(row)
    sheet["B3"].font = openpyxl.styles.Font(bold=True)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_rows_are_sorted_and_the_formulas_follow():
    import openpyxl

    op = {"op": "sort_rows", "sheet": "Chi", "column": "C", "first": 2, "last": 4}
    op["descending"] = True
    made = run(decode_edit_plan(plan(op)), numbered_costs(), "t.xlsx")
    sheet = openpyxl.load_workbook(io.BytesIO(made))["Chi"]
    rows = [[cell.value for cell in row] for row in sheet.iter_rows()]
    assert rows[1:] == [
        [1, "Phân", 1100, "=C2/C5"],
        [2, "Giống", 600, "=C3/C5"],
        [3, "Nước", 200, "=C4/C5"],
        [None, "Tổng", "=SUM(C2:C4)", "=B2"],
    ]
    assert sheet["B2"].font.b and not sheet["B3"].font.b
    assert edit_answer.styled_lines([op], {}) == [
        "- Sheet “Chi”: sắp xếp dòng 2 đến 4 theo cột C, từ lớn đến nhỏ"
    ]


def test_a_part_of_a_summed_range_is_not_sorted():
    import openpyxl

    edit_plan_tool.use_library()
    import aevra_office

    sheet = openpyxl.load_workbook(io.BytesIO(numbered_costs()))["Chi"]
    with pytest.raises(ValueError, match="only a part"):
        sheet["D5"] = "=SUM(C2:C3)"
        aevra_office.sort_rows(sheet, "C", 2, 4)


def test_rows_put_in_a_second_time_are_refused():
    edit_plan_tool.use_library()
    held = edit_plan_checks.read_facts("xlsx", numbered_costs())
    ops = [
        {"op": "insert_row", "sheet": "Chi", "at": 2, "values": ["", name, 1]}
        for name in ("Phân", "Giống")
    ]
    said = "sắp xếp các khoản từ lớn đến nhỏ"
    assert len(edit_plan_checks.repeated_rows(ops, held, said)) == 2
    assert edit_plan_checks.refused(ops, held, said, said)
    assert not edit_plan_checks.repeated_rows(ops[:1], held, "thêm khoản phân")


def test_a_word_table_gets_a_column_and_keeps_its_width():
    from docx import Document

    op = {"op": "add_table_column", "block": 1, "header": "Ghi chú", "values": ["x"]}
    after = Document(
        io.BytesIO(run(decode_edit_plan(plan(op)), plan_of_day(), "t.docx"))
    )
    rows = [[cell.text for cell in row.cells] for row in after.tables[0].rows]
    assert [row[-1] for row in rows] == ["Ghi chú", "x", ""]
    before = Document(io.BytesIO(plan_of_day())).tables[0]
    wide = [
        sum(column.width for column in table.columns)
        for table in (before, after.tables[0])
    ]
    assert abs(wide[0] - wide[1]) < wide[0] * 0.01
    blank = {"op": "add_table_row", "block": 1, "values": ["", "", ""]}
    assert edit_plan_checks.blank_rows([blank], "thêm cột ghi chú vào bảng")


def test_a_table_and_cells_get_lines():
    import openpyxl
    from docx import Document

    op = {"op": "style_block", "block": 1, "border": "medium"}
    after = Document(
        io.BytesIO(run(decode_edit_plan(plan(op)), plan_of_day(), "t.docx"))
    )
    assert after.tables[0]._tbl.tblPr.xpath("w:tblBorders/w:top/@w:sz") == ["12"]
    op = {"op": "style_cells", "sheet": "Chi", "area": "A1:D5", "border": "medium"}
    made = run(decode_edit_plan(plan(op)), numbered_costs(), "t.xlsx")
    sheet = openpyxl.load_workbook(io.BytesIO(made))["Chi"]
    assert sheet["B2"].border.left.style == "medium" and sheet["B3"].font.b


def test_a_moved_section_moves_as_a_whole_and_is_told_as_one():
    ops = [
        {"op": "copy_block", "start": 38, "after": 33},
        {"op": "delete_block", "start": 38, "end": 42},
    ]
    said = "chuyển mục lưu ý lên trước mục đánh giá"
    made = edit_plan_checks.whole_moves(ops, said)
    assert made[0]["end"] == 42 and made[1] == ops[1]
    assert edit_plan_checks.whole_moves(ops, "xóa mục lưu ý") == ops
    old = [("", line) for line in ("a", "b", "LƯU Ý", "một", "hai")]
    new = [old[0], *old[2:], old[1]]
    told = edit_answer.account(old, new)
    assert told.count("\n- ") == 1 and "chuyển" in told


def test_two_pages_become_one():
    places = {(1, "ph0"): "Lợi ích", (1, "ph1"): "a\nb", (2, "ph0"): "Tư thế"}
    held = edit_plan_checks.FileFacts({**places, (2, "ph1"): "c"})
    ops = [{"op": "delete_slide", "at": 1}, {"op": "delete_slide", "at": 1}]
    made = edit_plan_checks.merged_pages(ops, held, "gộp trang 2 và 3")
    assert made[0]["text"] == "a\nb\nTư thế:\nc" and made[0]["slide"] == 1
    assert made[1] == {"op": "delete_slide", "at": 2}
    assert edit_plan_checks.merged_pages(ops, held, "bỏ trang 2 và 3") is ops


def test_a_named_section_moves_and_the_headings_count_on():
    texts = ["TÊN", "I. MỤC TIÊU", "a", "II. ĐÁNH GIÁ", "b", "III. LƯU Ý", "c", "d"]
    held = edit_plan_checks.FileFacts(
        dict(enumerate(texts)),
        sections=((1, 2, texts[1]), (3, 4, texts[3]), (5, None, texts[5])),
    )
    ops = [
        {"op": "copy_block", "start": 5, "after": 3},
        {"op": "delete_block", "start": 5},
    ]
    said = "chuyển mục lưu ý lên trước mục đánh giá"
    made = edit_plan_checks.moved_section(ops, held, said)
    assert made[-2:] == [
        {"op": "copy_block", "start": 5, "end": 7, "after": 2},
        {"op": "delete_block", "start": 5, "end": 7},
    ]
    assert {op["where"]["block"]: op["text"] for op in made[:-2]} == {
        5: "II. LƯU Ý",
        3: "III. ĐÁNH GIÁ",
    }
    decode_edit_plan(plan(*made))
    assert edit_plan_checks.moved_section(ops, held, "chuyển mục lưu ý đi") == ops


def test_a_new_column_of_a_table_does_not_repeat_its_title():
    rows = (("Việc", "Giờ"), ("Đón", "8h"), ("Ăn", "9h"))
    held = edit_plan_checks.FileFacts({}, table_rows={3: rows})
    add = {"op": "add_table_column", "block": 3, "header": "Người", "values": ["Người"]}
    again = {"op": "set_table_row", "block": 3, "row": "Ăn"}
    again["values"] = ["Ăn", "9h", "cô Lan"]
    (made,) = edit_plan_checks.new_table_column([add, again], held)
    assert made["values"] == ["", "cô Lan"]


def test_a_half_open_date_keeps_the_old_words():
    held = edit_plan_checks.FileFacts({1: "Nghỉ từ 28 tháng Chạp đến hết 10/02/2027."})
    op = {"op": "set_text", "where": {"block": 1}, "text": "Nghỉ từ 28/01/2027."}
    (made,) = edit_choices.without_own_figures([op], held, ["ngắn hơn"])
    assert made["text"] == held.places[1]


def test_a_joined_page_is_told_as_one():
    old = [("Slide 1", "Bìa"), ("Slide 2", "A"), ("Slide 2", "a")]
    old += [("Slide 3", "B"), ("Slide 3", "b"), ("Slide 4", "Hết")]
    new = [*old[:3], ("Slide 2", "B:"), ("Slide 2", "b"), ("Slide 3", "Hết")]
    told = edit_answer.account(old, new)
    assert "- gộp slide 3 (“B”) vào slide 2 (“A”)" in told and told.count("\n- ") == 1


def test_a_split_page_keeps_each_line_once():
    held = edit_plan_checks.FileFacts(
        {(1, "ph0"): "A", (1, "ph1"): "a\nb\nTư thế:\nc\nd"}
    )
    new = {"op": "set_shape_text", "slide": 2}
    ops = [
        {"op": "duplicate_slide", "from": 1},
        {**new, "shape": "ph0", "text": "Tư thế"},
    ]
    ops.append({**new, "shape": "ph1", "text": "c\nd"})
    said = "tách trang 2 thành hai trang"
    made = edit_plan_checks.split_page(ops, held, said)
    assert [op.get("text") for op in made] == [None, "a\nb", "Tư thế", "c\nd"]
    decode_edit_plan(plan(*made))
    halves = edit_plan_checks.split_page(ops[:1], held, said)
    assert [op.get("text") for op in halves][1:] == [
        "a\nb\nTư thế:",
        "A (tiếp)",
        "c\nd",
    ]
    assert edit_plan_checks.split_page(ops, held, "xóa trang 2") == ops


def test_a_new_column_does_not_copy_the_column_beside_it():
    rows = (("Việc", "Cách"), ("Đón", "Đứng ở cửa"), ("Ăn", "Mời ngồi"))
    held = edit_plan_checks.FileFacts({}, table_rows={3: rows})
    add = {"op": "add_table_column", "block": 3, "header": "Người"}
    add["values"] = ["Đứng ở cửa", "cô Lan"]
    (made,) = edit_plan_checks.new_table_column([add], held)
    assert made["values"] == ["", "cô Lan"]


def test_what_no_operation_does_is_said_and_not_replaced():
    ops = decode_edit_plan(plan({"op": "unsupported", "what": "chèn video."}))
    with pytest.raises(edit_plan_tool.EditNeedsChoice) as raised:
        edit_plan_tool.can_not(ops)
    assert "“chèn video”. Tệp giữ nguyên" in raised.value.question
    with pytest.raises(edit_plan_tool.EditNeedsChoice) as raised:
        edit_plan_tool.can_not(ops, ("thêm video giới thiệu",))
    assert "“thêm video giới thiệu”" in raised.value.question


def run_ops(d, *ops):
    """The library calls of the program for structure operations."""
    import aevra_office

    for op in decode_edit_plan(plan(*ops)):
        name, sheet = op["op"], op.get("sheet")
        if name == "delete_column":
            aevra_office.delete_column(d[sheet], op["header"])
        elif name == "add_sheet":
            aevra_office.add_sheet(d, op["name"], op["rows"])
        elif name == "add_chart":
            keys = ("kind", "labels", "values", "title")
            aevra_office.add_chart(d[sheet], *(op[key] for key in keys))


def cost_book():
    """Two costs with a unit column between the name and the amount, and their total."""
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Chi phí"
    for row in (
        ["Khoản", "Đơn vị", "Tiền"],
        ["Giống", "đồng", 5],
        ["Phân", "đồng", 7],
        ["Tổng", "đồng", "=SUM(C2:C3)"],
    ):
        sheet.append(row)
    return book


def test_a_deleted_column_takes_the_formulas_along():
    book = cost_book()
    other = book.create_sheet("Khác")
    other["A1"] = "='Chi phí'!C4"
    run_ops(book, {"op": "delete_column", "sheet": "Chi phí", "header": "đơn vị"})
    sheet = book["Chi phí"]
    assert [cell.value for cell in sheet[1]] == ["Khoản", "Tiền"]
    assert sheet["B4"].value == "=SUM(B2:B3)"
    assert other["A1"].value == "='Chi phí'!B4"


def test_a_column_that_a_formula_reads_is_not_deleted():
    import aevra_office

    with pytest.raises(ValueError):
        aevra_office.delete_column(formula_beside(cost_book()), "Tiền")


def formula_beside(book):
    """The sheet with a column that doubles the amounts."""
    sheet = book.active
    sheet["D1"], sheet["D2"] = "Gấp đôi", "=C2*2"
    return sheet


def test_a_new_sheet_and_a_chart_read_the_table():
    import openpyxl

    book = cost_book()
    rows = [["Mục", "Tiền"], ["Tổng", "='Chi phí'!C4"]]
    chart = {
        "op": "add_chart",
        "sheet": "Chi phí",
        "kind": "column",
        "title": "Chi phí",
    }
    run_ops(
        book,
        {"op": "add_sheet", "name": "Tóm tắt", "rows": rows},
        {**chart, "labels": "A2:A3", "values": "C2:C3"},
    )
    held = io.BytesIO()
    book.save(held)
    again = openpyxl.load_workbook(io.BytesIO(held.getvalue()))
    assert again["Tóm tắt"]["B2"].value == "='Chi phí'!C4"
    (drawn,) = again["Chi phí"]._charts
    assert drawn.series[0].val.numRef.f == "'Chi phí'!$C$2:$C$3"


def test_word_tables_get_added_and_lose_a_column():
    import aevra_office
    from docx import Document

    document = Document()
    document.add_paragraph("Lịch nghỉ")
    document.add_paragraph("Trân trọng")
    rows = [["Ngày", "Việc", "Ghi chú"], ["5/2", "Nghỉ", "Tết"]]
    aevra_office.add_table(document, rows, after=0)
    kinds = [item.tag.rsplit("}", 1)[1] for item in document.element.body]
    assert kinds[:3] == ["p", "tbl", "p"]
    (table,) = document.tables
    aevra_office.delete_table_column(table, "việc")
    assert [[c.text for c in row.cells] for row in table.rows] == [
        ["Ngày", "Ghi chú"],
        ["5/2", "Tết"],
    ]
    with pytest.raises(LookupError):
        aevra_office.delete_table_column(table, "Giá")


def test_a_column_planned_as_a_row_is_deleted_as_a_column():
    rows = (("Việc", "Kết quả"), ("Đón", "Vui"))
    held = edit_plan_checks.FileFacts({}, table_rows={3: rows})
    op = {"op": "delete_table_row", "block": 3, "row": "kết quả"}
    made = edit_plan_checks.column_not_row(op, held, "bỏ cột kết quả")
    assert made == {"op": "delete_table_column", "block": 3, "header": "Kết quả"}
    assert edit_plan_checks.column_not_row(op, held, "bỏ dòng kết quả") == op


def test_a_chart_holds_the_rows_of_one_unit():
    cells = {("S", "C1"): "Đơn vị"}
    for row, unit in enumerate(("đồng", "đồng", "kg", "đồng"), 2):
        cells[("S", f"C{row}")] = unit
    held = edit_plan_checks.FileFacts({}, cells=cells)
    op = {"op": "add_chart", "sheet": "S", "labels": "A2:A5", "values": "B2:B5"}
    made = edit_plan_checks.one_unit(op, held)
    assert (made["labels"], made["values"]) == ("A2:A3", "B2:B3")
    bare = edit_plan_checks.FileFacts({}, cells={})
    assert edit_plan_checks.one_unit(op, bare) == op


def test_a_new_table_has_no_date_of_its_own_and_no_empty_column():
    held = edit_plan_checks.FileFacts({1: "Nghỉ từ 04/02/2027"})
    rows = [["LỊCH", "Ngày", "Ghi chú"], ["", "28/01/2027", "Nghỉ"]]
    rows.append(["", "04/02/2027", ""])
    op = {"op": "add_table", "after": 1, "rows": rows}
    (made,) = edit_choices.given_tables([op], held, ["thêm bảng gồm ngày và ghi chú"])
    assert made["rows"] == [["Ngày", "Ghi chú"], ["……", "Nghỉ"], ["04/02/2027", ""]]
    (line,) = edit_answer.styled_lines([made], {})
    assert "thêm bảng gồm 3 dòng" in line and "chưa có thông tin" in line


def test_a_split_page_is_told_as_one():
    old = [("Slide 1", "Bìa"), ("Slide 2", "A"), ("Slide 2", "a"), ("Slide 2", "b")]
    new = [*old[:3], ("Slide 3", "A (tiếp)"), ("Slide 3", "b")]
    told = edit_answer.account(old, new)
    assert "- tách slide 2 (“A”) thành hai trang" in told and told.count("\n- ") == 1


def test_the_same_words_in_other_runs_are_no_change():
    def deck_of(xml):
        held = io.BytesIO()
        with zipfile.ZipFile(held, "w") as archive:
            archive.writestr("ppt/slides/slide1.xml", xml)
        return held.getvalue()

    ops = [{"op": "set_shape_text"}]
    parts = deck_of("<a:p><a:t>Chào </a:t><a:t>bạn</a:t></a:p>")
    whole = deck_of("<a:p><a:t>Chào bạn</a:t></a:p>")
    two = deck_of("<a:p><a:t>Chào</a:t></a:p><a:p><a:t>bạn</a:t></a:p>")
    assert edit_plan_tool.unchanged(ops, parts, whole)
    assert not edit_plan_tool.unchanged(ops, parts, two)


def test_a_named_column_is_deleted_and_not_its_rows():
    rows = (("Việc", "Sản phẩm, kết quả"), ("Đón", "Vui"), ("Ăn", "No"))
    held = edit_plan_checks.FileFacts({}, table_rows={3: rows})
    ops = [{"op": "delete_table_row", "block": 3, "row": row} for row in ("Vui", "No")]
    (made,) = edit_plan_checks.named_column(ops, held, "bỏ cột sản phẩm, kết quả")
    assert made["op"] == "delete_table_column" and made["header"] == rows[0][1]
    assert edit_plan_checks.named_column(ops, held, "bỏ hai dòng cuối") == ops


def numbered_file():
    texts = ["KẾ HOẠCH", "I. MỤC TIÊU", "a", "II. LƯU Ý", "b", "c"]
    return edit_plan_checks.FileFacts(
        dict(enumerate(texts)), sections=((1, 2, texts[1]), (3, None, texts[3]))
    )


def test_a_heading_has_one_number():
    texts = {0: "1. KẾ HOẠCH", 1: "1. I. MỤC TIÊU", 3: "2. II. LƯU Ý"}
    ops = [
        {"op": "set_text", "where": {"block": n}, "text": text}
        for n, text in texts.items()
    ]
    made = edit_plan_checks.renumbered(ops, numbered_file())
    assert [op["text"] for op in made] == ["1. MỤC TIÊU", "2. LƯU Ý"]
    assert edit_plan_checks.renumbered(ops[:1], numbered_file()) == ops[:1]


def test_a_new_section_stands_behind_the_lines_of_the_last_one():
    new = {"op": "add_paragraph_like", "src": {"block": 3}, "after": 3}
    ops = [{**new, "text": "III. KINH PHÍ"}, {**new, "text": "- Bánh"}]
    made = edit_plan_checks.after_section(ops, numbered_file())
    assert [op["after"] for op in made] == [5, 5]
    assert edit_plan_checks.after_section(ops[1:], numbered_file()) == ops[1:]


def test_a_formula_without_its_spaces_is_the_same_formula():
    held = edit_plan_checks.FileFacts({}, cells={("S", "B3"): "=B1 + B2"})
    op = {"op": "set_cell", "sheet": "S", "cell": "b3", "value": "=B1+B2"}
    assert edit_plan_checks.writes_same_text(op, [op], held)
    op["value"] = "=B1-B2"
    assert not edit_plan_checks.writes_same_text(op, [op], held)


def test_a_formula_written_again_with_other_spaces_is_no_change():
    def book_of(formula, value):
        held = io.BytesIO()
        with zipfile.ZipFile(held, "w") as archive:
            cell = f'<c r="B3"><f>{formula}</f>{value}</c>'
            archive.writestr("xl/worksheets/sheet1.xml", cell)
        return held.getvalue()

    before = book_of("B1 + B2", "<v>12</v>")
    ops = [{"op": "set_cell"}]
    assert edit_plan_tool.unchanged(ops, before, book_of("B1+B2", "<v></v>"))
    assert not edit_plan_tool.unchanged(ops, before, book_of("B1-B2", "<v/>"))


def test_a_named_row_goes_and_not_its_table():
    rows = (("Hoạt động", "Giờ"), ("Đón khách", "8h"), ("Trao quà và kết thúc", "9h"))
    held = edit_plan_checks.FileFacts({}, table_rows={31: rows})
    ops = [{"op": "delete_block", "start": 30, "end": 32}]
    (made,) = edit_plan_checks.row_not_whole_table(ops, held, "xóa trao quà đi")
    assert made == {"op": "delete_table_row", "block": 31, "row": rows[2][0]}
    for said in ("xóa bảng trao quà", "xóa mục tiến trình", "xóa hết"):
        assert edit_plan_checks.row_not_whole_table(ops, held, said) == ops


def test_rows_are_sorted_where_they_stand():
    rows = [["Khoản", "Tiền"], ["Giống", "= 'Chi phí'!B4"], ["Phân", "='Chi phí'!B5"]]
    new = {"op": "add_sheet", "name": "Mới", "rows": rows}
    sort = {"op": "sort_rows", "sheet": "Mới", "column": "B", "first": 2, "last": 3}
    (made,) = edit_plan_checks.sorted_in_place([new, sort], "sắp xếp từ lớn đến nhỏ")
    assert made == {**sort, "sheet": "Chi phí", "first": 4, "last": 5}
    said = "sắp xếp rồi để ở sheet mới"
    assert edit_plan_checks.sorted_in_place([new, sort], said) == [new, sort]


@pytest.mark.parametrize(
    ("said", "does", "stopped"),
    [("thêm hiệu ứng chuyển trang", False, True), ("làm tiêu đề nổi bật", True, False)]
    + [("in đậm tiêu đề", None, False)],
)
def test_a_look_is_no_answer_to_another_wish(monkeypatch, said, does, stopped):
    import asyncio

    asked = []

    async def ask(*args):
        asked.append(args[1])
        return {"does": does}

    monkeypatch.setattr(edit_plan_tool.request_intent, "ask", ask)
    tools = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    ops = [{"op": "style_shape", "slide": 0, "shape": "ph0", "bold": True}]
    call = edit_plan_tool.fits_the_wish(tools, ops, (said,))
    if stopped:
        with pytest.raises(edit_plan_tool.EditNeedsChoice):
            asyncio.run(call)
    else:
        asyncio.run(call)
    assert bool(asked) == (does is not None)


def test_a_request_after_what_can_not_be_done_stands_alone():
    status = edit_choices.NOTHING_SAVED
    first = {"role": "user", "content": "thêm hiệu ứng chuyển trang vào tệp"}
    reply = {"role": "user", "content": "trang 2"}
    asked = f"Bạn muốn sửa trang nào?\n\n{status}"
    turns = [first, {"role": "assistant", "content": asked}, reply]
    assert edit_choices.answered(turns)
    turns[1] = {
        "role": "assistant",
        "content": f"{edit_choices.NO_SUCH_EDIT}: x.\n{status}",
    }
    assert edit_choices.answered(turns) is None


def test_a_sort_holds_the_rows_of_one_unit():
    cells = {("S", "C1"): "Đơn vị", ("S", "C4"): "kg"}
    cells |= {("S", "C2"): "đồng", ("S", "C3"): "đồng"}
    held = edit_plan_checks.FileFacts({}, cells=cells)
    op = {"op": "sort_rows", "sheet": "S", "column": "B", "first": 2, "last": 4}
    assert edit_plan_checks.one_unit(op, held) == {**op, "last": 3}


def test_lines_that_speak_of_a_named_row_stay():
    rows = (("Hoạt động", "Giờ"), ("Hoạt động trao quà và kết thúc", "9h"))
    held = edit_plan_checks.FileFacts({7: "- Mua quà"}, table_rows={31: rows})
    ops = [{"op": "delete_block", "start": 7}]
    said = "xóa hoạt động trao quà"
    (made,) = edit_plan_checks.row_not_whole_table(ops, held, said)
    assert made == {"op": "delete_table_row", "block": 31, "row": rows[1][0]}


def test_the_colors_of_a_deck_stay_unless_one_is_named():
    op = {"op": "style_shape", "slide": 0, "shape": "ph0"}
    look = {**op, "bold": True, "color": "#0000FF"}
    assert edit_plan_checks.asked_look(look, "làm tiêu đề nổi bật hơn") == {
        **op,
        "bold": True,
    }
    assert edit_plan_checks.asked_look(look, "tiêu đề màu xanh") == look


def test_a_name_never_takes_the_place_of_the_one_who_tells():
    held = edit_plan_checks.FileFacts(
        {
            1: "Sương làm lạnh run da tôi. Tôi chui xuống thuyền.",
            2: "– Cháu muốn gì thế?",
        }
    )
    said = "Đổi tên cậu bé thành Tí"
    over = edit_choices.named_over([swap("tôi", "Tí")], held, said)
    assert over == ("tôi", "Tí")
    assert "KHÔNG thay “tôi”" in edit_choices.name_note(over)
    assert edit_choices.name_question(over).endswith("câu nào?")
    called = swap("Cháu muốn gì thế?", "Tí, cháu muốn gì thế?")
    assert edit_choices.named_over([called], held, said) is None
    # The user's own words name the word that goes.
    asked = edit_choices.named_over([swap("tôi", "Tí")], held, "đổi chữ “tôi” thành Tí")
    assert asked is None


def test_a_passage_to_write_anew_is_not_only_made_longer():
    end = "Ánh hoàng hôn tắt dần, chiếc phao trở nên gần gũi hơn bao giờ hết."
    held = edit_plan_checks.FileFacts({7: end})
    longer = [swap("bao giờ hết.", "bao giờ hết. Tí cười vang.")]
    assert edit_choices.only_added(longer, held, "Viết lại đoạn kết cho vui hơn") == [7]
    assert edit_choices.only_added(longer, held, "Viết thêm vào đoạn kết") == []
    new = {"op": "set_text", "where": {"block": 7}, "text": "Tí cười vang cả bến sông."}
    assert edit_choices.only_added([new], held, "Viết lại đoạn kết cho vui hơn") == []


def test_lines_without_a_word_of_the_message_are_looked_at_before_they_go():
    held = edit_plan_checks.FileFacts(
        {
            0: "THÔNG BÁO TIÊM PHÒNG DẠI",
            1: "",
            2: "Kính gửi: Người dân",
            3: "Lưu ý chung",
        }
    )
    gone = [{"op": "delete_block", "start": 0, "end": 0}]
    assert edit_choices.gone_unnamed(gone, held, "Bỏ phần quốc hiệu đi") == [0]
    assert edit_choices.gone_unnamed(gone, held, "Bỏ dòng thông báo đi") == []
    shown = edit_choices.shown_lines(held, [0])
    assert shown[0].startswith("REMOVED 1 of 3") and shown[1].startswith("2 of 3")


def test_a_section_is_known_by_a_part_of_its_heading():
    held = edit_plan_checks.FileFacts(
        {
            0: "I. MỤC ĐÍCH",
            1: "Vui tươi",
            2: "II. BẢNG PHÂN CÔNG",
            3: "Cô Lan",
            4: "III. DỰ TRÙ KINH PHÍ",
            5: "Quà",
        },
        sections=(
            (0, 1, "I. MỤC ĐÍCH"),
            (2, 3, "II. BẢNG PHÂN CÔNG"),
            (4, None, "III. DỰ TRÙ KINH PHÍ"),
        ),
    )
    ops = [{"op": "copy_block", "start": 4, "end": 4, "after": 1}]
    said = "Chuyển phần kinh phí lên trước phần phân công"
    moved = edit_plan_checks.moved_section(ops, held, said)
    assert moved[-2:] == [
        {"op": "copy_block", "start": 4, "end": 5, "after": 1},
        {"op": "delete_block", "start": 4, "end": 5},
    ]
    assert [op["text"] for op in moved[:-2]] == [
        "II. DỰ TRÙ KINH PHÍ",
        "III. BẢNG PHÂN CÔNG",
    ]


def test_cells_left_empty_in_a_changed_row_stay():
    held = edit_plan_checks.FileFacts(
        {}, table_rows={3: [["STT", "Mục", "Giá"], ["3", "Giải nhất", "500.000"]]}
    )
    op = {"op": "set_table_row", "block": 3, "row": "Giải nhất"}
    op["values"] = ["", "Giải nhất", "3.000.000"]
    kept = edit_plan_checks.kept_cells(op, held, "Giải nhất tăng lên 3 triệu")
    assert kept["values"] == ["3", "Giải nhất", "3.000.000"]
    bare = edit_plan_checks.kept_cells(op, held, "bỏ số thứ tự, giá 3 triệu")
    assert bare["values"] == op["values"]


def test_a_row_without_its_first_cell_is_put_into_its_columns():
    rows = [
        ["STT", "MỤC", "TỔNG CỘNG"],
        ["3", "Giải nhất", "500.000"],
        ["", "TỔNG CỘNG", "Cần tính"],
    ]
    held = edit_plan_checks.FileFacts({}, table_rows={3: rows})

    def row(name, *values):
        return {"op": "set_table_row", "block": 3, "row": name, "values": [*values]}

    plan = [
        row("Giải nhất", "Giải nhất", "3.000.000"),
        row("TỔNG CỘNG", "TỔNG CỘNG", "Cần tính"),
    ]
    said = "Giải nhất tăng lên 3 triệu"
    assert edit_plan_checks.table_row_ops(plan, held, said) == [
        row("3 | Giải nhất | 500.000", "3", "Giải nhất", "3.000.000")
    ]


def test_a_moved_section_is_told_as_one_move():
    places = {0: "I. A", 1: "a", 2: "II. BẢNG PHÂN CÔNG", 4: "III. KINH PHÍ", 5: "b"}
    move = {"op": "copy_block", "start": 4, "end": 5, "after": 1}
    # The copy stands above it, so the part is two blocks further down when it goes.
    gone = {"op": "delete_block", "start": 6, "end": 7}
    text = {"op": "set_text", "where": {"block": 4}, "text": "II. KINH PHÍ"}
    told = edit_answer.moved_section([text, move, gone], places)
    assert "Tôi đã sửa 2 chỗ" in told
    assert "chuyển “III. KINH PHÍ” cùng toàn bộ nội dung" in told
    assert "ngay trước “II. BẢNG PHÂN CÔNG”" in told and "“II. KINH PHÍ”" in told
    down = [{**move, "start": 0, "end": 1, "after": 5}, {**gone, "start": 0, "end": 1}]
    assert "xuống cuối tệp" in edit_answer.moved_section(down, places)
    assert edit_answer.moved_section([move], places) == ""
    assert edit_answer.moved_section([move, {**gone, "end": 6}], places) == ""


def test_a_person_gets_another_name_without_a_plan():
    held = edit_plan_checks.FileFacts(
        {0: "CHUYỆN CỦA TÈO", 1: "Tèo chạy ra sông.", 2: "– Tèo ơi! – ông gọi."}
    )
    said = "Đổi tên Tèo thành Tí đi"

    def ops(now, new="Tí", what="person", facts=held, text=said):
        answer = {"what": what, "now": now, "new": new}
        return edit_choices.renaming(answer, facts, text)

    assert edit_choices.RENAMES.match(fold(said))
    for other in ("Đổi tên Tèo thành Tí, thêm đoạn cuối", "đổi giá thành 5 triệu"):
        assert not edit_choices.RENAMES.match(fold(other))
    assert ops("Tèo") == [
        {"op": "find_replace", "find": "Tèo", "replace": "Tí"},
        {"op": "find_replace", "find": "TÈO", "replace": "TÍ"},
    ]
    assert ops("Tèo", what="other") is None and ops("Tèo", new="Tủn") is None
    # "An" also stands in "Anh": the planner has to look at every place.
    near = edit_plan_checks.FileFacts({0: "An gọi Anh Ba."})
    assert ops("An", facts=near) is None
    teller = edit_plan_checks.FileFacts({0: "Tôi chạy ra sông.", 1: "– Cháu muốn gì?"})
    asked = ops("", facts=teller, text="Đổi tên cậu bé thành Tí")
    assert "chưa có tên" in asked and asked.endswith("câu nào?")
    role = edit_plan_checks.FileFacts({0: "Tôi thấy cậu bé chạy."})
    assert ops("", facts=role, text="Đổi tên cậu bé thành Tí") is None


def test_a_whole_new_name_is_no_reply_to_the_question_before():
    asked = (
        edit_choices.name_question(("tôi", "Tí")) + "\n\n" + edit_choices.NOTHING_SAVED
    )

    def turns(reply):
        said = ("Đổi tên cậu bé thành Tí", asked, reply)
        roles = ("user", "assistant", "user")
        return [dict(role=role, content=text) for role, text in zip(roles, said)]

    assert edit_choices.answered(turns("câu đầu tiên")) is not None
    assert edit_choices.answered(turns("Đổi tên ông Ba thành ông Tư")) is None


def test_a_request_to_add_keeps_the_words_that_are_there():
    held = edit_plan_checks.FileFacts(
        {4: "Lý do: Gia đình em chuyển nhà", 5: "Nơi ở mới: ………………"}
    )

    def written(block, text):
        return [{"op": "set_text", "where": {"block": block}, "text": text}]

    said = "Thêm lý do là bố mẹ đổi chỗ làm"
    over = written(4, "Lý do: Bố mẹ em đổi chỗ làm")
    assert edit_choices.lost_by_adding(over, held, said) == [(4, held.places[4])]
    both = written(4, "Lý do: Gia đình em chuyển nhà vì bố mẹ đổi chỗ làm")
    assert edit_choices.lost_by_adding(both, held, said) == []
    assert edit_choices.lost_by_adding(over, held, "Sửa lý do: bố mẹ đổi chỗ làm") == []
    filled = written(5, "Nơi ở mới: Huế")
    assert edit_choices.lost_by_adding(filled, held, "Thêm nơi ở mới: Huế") == []


def test_a_column_goes_to_the_table_under_the_prices():
    """The workbook of rented rooms has lines of a price each over its table."""
    import openpyxl

    edit_plan_tool.use_library()
    import aevra_office

    book = openpyxl.Workbook()
    sheet = book.active
    for row in (
        ["TIỀN PHÒNG"],
        [],
        ["Giá điện một kWh", None, 3500],
        ["Giá nước", None, 100000],
        [],
        ["Phòng", "Số người", "Phải trả"],
        ["Phòng 1", 2, 2000000],
        ["Phòng 2", 1, 1900000],
    ):
        sheet.append(row)
    assert aevra_office._header_rows(sheet) == (6, 6)
    assert edit_plan_checks.head_row(sheet) == 6
    assert aevra_office.add_column_like(sheet, "Đã đóng tiền") == "D"
    assert sheet["D6"].value == "Đã đóng tiền"


def test_the_background_of_the_pages_is_not_the_color_of_the_titles():
    pink = [
        {"op": "style_shape", "slide": n, "shape": "ph0", "color": "#F8BBD0"}
        for n in (0, 1)
    ]
    whole = [{"op": "page_color", "color": "#F8BBD0"}]
    assert edit_plan_checks.page_colored(pink, "đổi màu nền sang hồng nhạt") == whole
    one = edit_plan_checks.page_colored(pink[:1], "nền trang bìa màu hồng")
    assert one == [{**whole[0], "slide": 0}]
    for said in ("tiêu đề màu hồng", "đổi chữ trên nền xanh sang hồng"):
        assert edit_plan_checks.page_colored(pink, said) == pink


def test_a_page_with_another_background_stays_readable():
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Inches

    edit_plan_tool.use_library()
    import aevra_office

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.background.fill.solid()
    slide.background.fill.fore_color.rgb = RGBColor(0x7B, 0x2B, 0x1A)
    slide.shapes.title.text = "Lộ trình"
    card = slide.shapes.add_shape(1, Inches(1), Inches(3), Inches(3), Inches(1))
    card.fill.solid()
    card.text_frame.text = "Trên thẻ"
    aevra_office.page_color(slide, "#FCE4EC")
    assert str(slide.background.fill.fore_color.rgb) == "FCE4EC"
    run = slide.shapes.title.text_frame.paragraphs[0].runs[0]
    assert str(run.font.color.rgb) == "262626"
    assert card.text_frame.paragraphs[0].runs[0].font.color.type is None
    # From light to light the colors of the design stay.
    aevra_office.page_color(slide, "#FFFFFF")
    assert str(run.font.color.rgb) == "262626"
    aevra_office.page_color(slide, "#102040")
    assert str(run.font.color.rgb) == "FFFFFF"
    told = edit_answer.styled_lines([{"op": "page_color", "color": "#102040"}], {})
    assert told[0].startswith("- Mọi trang: nền trang màu")


def bills():
    """A table of bills with two rows of titles and a column that adds two others up."""
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Điện nước"
    for row in (
        ["Tháng", "Điện", None, "Nước", "Cộng tiền"],
        [None, "Số kWh", "Tiền điện", "Tiền nước", None],
        ["Tháng 1", None, 450000, 120000, '=IF(AND(C3="",D3=""),"",C3+D3)'],
        ["Tháng 2", None, None, None, '=IF(AND(C4="",D4=""),"",C4+D4)'],
        ["Tổng cộng", None, "=SUM(C3:C4)", "=SUM(D3:D4)", "=SUM(E3:E4)"],
    ):
        sheet.append(row)
    for area in ("A1:A2", "B1:C1", "E1:E2"):
        sheet.merge_cells(area)
    return book


def test_one_new_column_with_an_amount_joins_the_totals():
    edit_plan_tool.use_library()
    import aevra_office

    said = "Thêm cột internet 220k mỗi tháng"
    names = ("Internet", "Chỉ số cũ", "Số GB", "Tiền internet", "Cộng tiền")
    plan = [dict(op="add_column", sheet="Điện nước", header=name) for name in names]
    plan[0]["formula"] = "=220000"
    (op,) = edit_plan_checks.one_column(plan, said)
    assert op["header"] == "Internet" and op["amount"] == 220000 and op["counted"]
    several = edit_plan_checks.one_column(plan, "thêm hai cột internet và số GB")
    assert len(several) == 5
    apart = edit_plan_checks.one_column(plan[:1], said + ", đừng cộng vào tổng")
    assert not apart[0]["counted"]

    book = bills()
    before = edit_answer.sheet_rows(saved(book))
    sheet = book.active
    aevra_office.add_column_like(sheet, "Internet", op["amount"], counted=True)
    assert sheet["F3"].value == sheet["F4"].value == 220000
    assert sheet["E3"].value == '=IF(AND(C3="",D3=""),"",C3+D3+F3)'
    assert sheet["F5"].value == "=SUM(F3:F4)"
    assert sheet["C5"].value == "=SUM(C3:C4)" and sheet["E5"].value == "=SUM(E3:E4)"
    told = edit_answer.sheet_account(before, edit_answer.sheet_rows(saved(book)))
    assert "thêm cột “Internet”, mỗi dòng 220.000" in told
    assert told.count("cột “Cộng tiền” cộng thêm cột mới") == 1 and "=IF" not in told


def saved(book):
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_a_row_that_went_is_told_without_its_formulas():
    edit_plan_tool.use_library()
    import aevra_office

    book = bills()
    before = edit_answer.sheet_rows(saved(book))
    aevra_office.delete_row(book.active, 3)
    told = edit_answer.sheet_account(before, edit_answer.sheet_rows(saved(book)))
    assert "bỏ dòng 3, “Tháng 1 | 450.000 | 120.000”" in told


def test_a_larger_text_is_the_whole_text():
    from docx import Document
    from docx.shared import Pt

    from apps.harness import edit_fit

    edit_plan_tool.use_library()
    import aevra_office

    said = "chữ trong bài to hơn chút"
    held = edit_plan_checks.FileFacts({n: f"dòng {n}" for n in range(30)})
    plan = [dict(op="style_block", block=n, size=16) for n in range(12)]
    (op,) = edit_plan_checks.whole_text_look(plan, held, said)
    assert (op["block"], op["end"]) == (0, 29)
    for other in ("dòng đầu to hơn", "tiêu đề chữ to hơn chút"):
        assert edit_plan_checks.whole_text_look(plan, held, other) == plan
    document = Document()
    for text, size in (("TIÊU ĐỀ", 16), ("một", 13), ("hai", 13), ("ba", 13)):
        document.add_paragraph().add_run(text).font.size = Pt(size)
    out = io.BytesIO()
    document.save(out)
    (op,) = edit_fit.as_asked([{**op, "end": 3}], "docx", out.getvalue(), said)
    assert (op["size"], op["step"]) == (15, 2)
    less = {**op, "size": 9, "end": 3}
    (small,) = edit_fit.as_asked(
        [less], "docx", out.getvalue(), "cho chữ cả bài nhỏ lại một chút"
    )
    assert small["step"] == -2
    aevra_office.style_blocks(document, 0, 3, op, op["step"])
    sizes = [line.runs[0].font.size.pt for line in document.paragraphs]
    assert sizes == [18, 15, 15, 15]
    (told,) = edit_answer.styled_lines([op], {})
    assert told == (
        "- Toàn bộ chữ trong tệp: cỡ chữ 15 (trước là 13); tiêu đề và các phần khác cũng "
        "tăng 2"
    )


def test_a_time_the_user_said_is_not_told_as_made_up():
    from src.application.services.detail_check import is_given

    ask = "biên bản họp phụ huynh lớp 3A, họp sáng chủ nhật tuần này, có 28 phụ huynh"
    assert is_given("sáng chủ nhật tuần này, ngày 3/1/2027", ask)
    assert not is_given("Phòng họp lớp 3A", ask) and not is_given("ngày 3/1/2027", ask)
    assert not is_given("chiều thứ Hai, ngày 4/1/2027", ask)


def cafe():
    """The places of a deck: a cover, a page with a list, and one with two columns."""
    return edit_plan_checks.FileFacts(
        {
            (0, "ph0"): "Chào mừng",
            (0, "ph1"): "Nơi gặp gỡ",
            (1, "ph0"): "Không gian",
            (1, "ph1"): "Sạch\nĐẹp",
            (2, "ph0"): "Liên hệ",
            (2, "ph1"): "Địa chỉ: ……",
            (2, "ph2"): "Số điện thoại: ……",
        }
    )


def added(title, text):
    return [
        {"op": "duplicate_slide", "from": 2},
        {"op": "set_shape_text", "slide": 3, "shape": "ph0", "text": title},
        {"op": "set_shape_text", "slide": 3, "shape": "ph1", "text": text},
    ]


def test_a_page_of_thanks_is_made_like_the_cover():
    plan = added("Cảm ơn", "Rất mong được gặp bạn.\nSố điện thoại: ……")
    made = edit_plan_checks.new_page(plan, cafe(), "Thêm trang cuối cảm ơn")
    assert made[0] == {"op": "duplicate_slide", "from": 0}
    assert [op["text"] for op in made[1:3]] == ["Cảm ơn", "Rất mong được gặp bạn."]
    assert made[-1] == {"op": "move_slide", "from": 1, "to": 3}


def test_a_new_page_leaves_no_column_of_its_model():
    plan = added("Giải thưởng", "Giải nhất\nGiải nhì")
    made = edit_plan_checks.new_page(plan, cafe(), "Thêm trang giải thưởng")
    assert made[0]["from"] == 1 and made[-1] == {
        "op": "move_slide",
        "from": 2,
        "to": 3,
    }
    left = {key: text for key, text in cafe().places.items() if key[0] != 1}
    held = edit_plan_checks.FileFacts(left)
    made = edit_plan_checks.without_left_boxes(plan, 2, held)
    assert made[-1]["shape"] == "ph2" and made[-1]["text"] == ""


def test_a_shorter_text_fills_nothing_in():
    assert edit_choices.only_shorter("trang 3 viết ngắn lại")
    assert edit_choices.only_shorter("rút gọn trang 2 giúp tôi")
    assert not edit_choices.only_shorter("điền thực đơn vào trang 3, viết ngắn gọn")
    assert not edit_choices.only_shorter("thêm trang cảm ơn")


def test_a_change_the_file_has_already_is_not_made_twice():
    held = edit_plan_checks.FileFacts(
        {5: "……………… trân trọng kính mời: Các đồng hương", 6: "Tới dự: Họp mặt"}
    )
    said = "đổi 'kính mời' thành 'trân trọng kính mời'"
    assert edit_choices.already_so(held, said) == "trân trọng kính mời"
    more = edit_plan_checks.FileFacts({**held.places, 7: "Kính mời ông bà"})
    assert edit_choices.already_so(more, said) is None
    assert edit_choices.already_so(held, "đổi Họp mặt thành Gặp mặt") is None


def pupils():
    """A list of pupils with sixteen lessons between the names and the money."""
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Điểm danh"
    sheet.append(["ĐIỂM DANH VÀ HỌC PHÍ"])
    sheet.append([])
    sheet.append(["STT", "Họ và tên", *range(1, 13), "Phải thu", "Đã thu"])
    for number in range(1, 7):
        sheet.append([number, "Bảo An" if number == 1 else None])
    return book


def test_every_column_of_a_wide_sheet_is_shown_to_the_planner():
    held = {"suffix": "xlsx", "bytes": saved(pupils()), "name": "a.xlsx"}
    outline = asyncio.run(edit_plan_tool.outline_of(held))
    assert "P3='Đã thu'" in outline and "A9='6'" in outline
    assert "C4=''" not in outline


def test_the_sixth_pupil_is_the_row_with_number_six():
    held = {"suffix": "xlsx", "bytes": saved(pupils()), "name": "a.xlsx"}
    facts = asyncio.run(edit_plan_tool.facts_of(held))
    gone = [{"op": "delete_row", "sheet": "Điểm danh", "at": 4}]
    (op,) = edit_plan_checks.on_numbered_row(gone, facts, "Em thứ 6 nghỉ rồi, xóa đi")
    assert op["at"] == 9
    paid = [
        {"op": "set_cell", "sheet": "Điểm danh", "cell": "B4", "value": "Hà"},
        {"op": "set_cell", "sheet": "Điểm danh", "cell": "P4", "value": 600000},
    ]
    said = "em thứ 2 tên Hà đã đóng 600 nghìn"
    moved = edit_plan_checks.on_numbered_row(paid, facts, said)
    assert [op["cell"] for op in moved] == ["B5", "P5"]
    # A weekday, and a number that the list does not have, move nothing.
    for other in ("thứ 6 nghỉ rồi, xóa đi", "em thứ 9 nghỉ rồi, xóa đi"):
        assert edit_plan_checks.on_numbered_row(gone, facts, other) == gone


def test_the_color_of_a_row_is_for_the_whole_row():
    held = {"suffix": "xlsx", "bytes": saved(pupils()), "name": "a.xlsx"}
    facts = asyncio.run(edit_plan_tool.facts_of(held))
    op = {"op": "style_cells", "sheet": "Điểm danh", "area": "B4", "fill": "#FFFF00"}
    whole = edit_plan_checks.styled_row(op, facts, "Tô nền vàng dòng Bảo An")
    assert whole["area"] == "A4:P4"
    assert edit_plan_checks.styled_row(op, facts, "tô vàng ô Bảo An") == op


def test_a_new_page_before_the_last_one_keeps_the_last_one():
    body = {"op": "set_shape_text", "slide": 2, "shape": "ph1", "text": "Câu 1\nCâu 2"}
    title = {**body, "shape": "ph0", "text": "Câu hỏi ôn tập"}
    plan = [
        {"op": "duplicate_slide", "from": 2},
        {"op": "delete_slide", "at": 2},
        title,
        body,
    ]
    said = "thêm 1 trang câu hỏi ôn tập trước trang cuối"
    ops = edit_plan_checks.beside_its_model(plan, said)
    assert [op["op"] for op in ops].count("delete_slide") == 0
    assert ops[1]["slide"] == ops[2]["slide"] == 3
    placed = edit_plan_checks.in_said_place(ops, cafe(), said)
    assert placed[-1] == {"op": "move_slide", "from": 3, "to": 2}
    after = edit_plan_checks.in_said_place(ops, cafe(), "thêm trang ôn tập sau trang 1")
    assert after[-1]["to"] == 1
    other = "thay trang cuối bằng trang câu hỏi"
    assert edit_plan_checks.beside_its_model(plan, other) == plan


def test_thanks_are_said_not_named():
    op = {"op": "set_shape_text", "slide": 1, "shape": "ph1", "text": "Hết\nLời cảm ơn"}
    (made,) = edit_plan_checks.real_thanks([op])
    assert made["text"] == "Hết\nCảm ơn mọi người đã lắng nghe!"


def test_one_background_for_every_page_is_told_once():
    plan = [{"op": "page_color", "slide": n, "color": "#E3F2FD"} for n in range(3)]
    whole = edit_plan_checks.page_colored(plan, "nền màu xanh nhạt nhé", 3)
    assert whole == [{"op": "page_color", "color": "#E3F2FD"}]
    assert edit_plan_checks.page_colored(plan[:2], "nền xanh", 3) == plan[:2]


def test_the_number_of_a_question_is_no_made_up_detail():
    from src.application.services.detail_check import is_given

    assert is_given("Câu hỏi 1", "slide ôn tập") and not is_given("Bài 19", "slide")


def test_a_chart_brings_no_column_of_its_own_name():
    """A chart put into the sheet came with a column "Biểu đồ" (live 2027-01-02)."""
    chart = {"op": "add_chart", "sheet": "Chi", "values": "C3:C8"}
    named = {
        "op": "add_column",
        "sheet": "Chi",
        "header": "Biểu đồ",
        "formula": "=C{row}",
    }
    share = {
        "op": "add_column",
        "sheet": "Chi",
        "header": "Tỷ lệ",
        "formula": "=C{row}",
    }
    said = "Vẽ thêm biểu đồ cột các khoản chi vào tệp đó."
    assert edit_plan_checks.one_column([chart, named], said) == [chart]
    assert edit_plan_checks.one_column([chart, share], said) == [chart, share]
    assert edit_plan_checks.one_column([named], "thêm cột biểu đồ") == [named]
