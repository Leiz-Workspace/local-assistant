"""Faults a trial with fresh files found in the work on files in the chat (ADR-252).

Software checks only: the model's steps and CORE's closed answers are scripted.
"""

import csv
import io
import json
from uuid import uuid4

import pytest
from openpyxl import Workbook

from apps.harness import edit_plan_checks as checks
from apps.harness import edit_plan_tool
from apps.harness.program_files import header_notes
from apps.harness.workbook_sums import workbook_line
from src.application.services import agent_loop, file_turn_answer
from src.application.services.edit_plan_contract import OPS
from src.application.services.table_sums import sums_line
from tests.test_agent_file_code import store, turn, upload
from tests.test_file_third_check import chat, wants
from tests.test_file_turn_faults import (
    FakeRunner,
    facts,
    plan_run,
    registry_for,
    stored,
)
from tests.test_agent_create_tools import agent_client, answer, call

__all__ = ["store"]

SALES = (
    "\ufeffngay;san_pham;so_luong;don_gia\n"
    "01/01/2026;Gạo;9;35500,50\n02/01/2026;Cà phê;19;120000,50\n"
    "03/01/2026;Cà phê;16;120000,50\n04/01/2026;Gạo;16;35500,50\n"
)


# --- a program cut at the output limit, then one that fails ----------------------------------------


def step(state="completed", **fields):
    return {"tool": "code.run", "state": state, "args": {}, **fields}


CUT = step("rejected", code="invalid_tool_args")
FAILED = step(code_failed=True)


@pytest.mark.parametrize(
    ("history", "again"),
    [
        ([CUT], True),
        ([CUT, FAILED], True),
        ([FAILED], True),
        ([FAILED, FAILED], False),
        ([CUT, FAILED, FAILED], False),
        ([CUT, CUT, FAILED], False),
    ],
)
def test_a_cut_program_does_not_use_up_the_second_try(history, again):
    catalog = ({"name": "code.run", "effect": "C"}, {"name": "calc", "effect": "R"})
    history = [dict(item) for item in history]
    for narrowing in (agent_loop.next_catalog, agent_loop.next_catalog_o3):
        names = {item["name"] for item in narrowing(catalog, history)}
        assert ("code.run" in names) is again


def test_figures_after_a_failed_program_are_told_as_the_models_own():
    text = "Cà phê bán 1,225 đơn vị, doanh thu 147.000.000; 300 dòng, năm 2026."
    sources = ({"content": "Tệp có 01/01/2026"}, {"attachments": (b"x;120000,50",)})
    noted = agent_loop.with_own_figures(text, [dict(CUT), dict(FAILED)], sources)
    assert noted.startswith(text) and "tự nhẩm" in noted
    assert "1,225, 147.000.000." in noted and "2026." not in noted[len(text) :]
    known = ({"content": "1225 và 147000000"}, sources)
    assert agent_loop.with_own_figures(text, [dict(FAILED)], known) == text
    # A program that ran, or none at all, leaves the answer as it is.
    for history in ([], [dict(FAILED), step()], [step()]):
        assert agent_loop.with_own_figures(text, history, sources) == text


# --- a table split at semicolons --------------------------------------------------------------------


def test_a_failed_program_reads_how_the_table_is_split():
    (note,) = header_notes([("ban-hang.csv", SALES.encode())])
    assert 'pd.read_csv("ban-hang.csv", sep=";", decimal=",")' in note
    assert 'delimiter=";", and numbers need float(' in note and '"san_pham"' in note
    rows = list(csv.DictReader(io.StringIO(SALES.lstrip("\ufeff")), delimiter=";"))
    assert rows[0]["san_pham"] == "Gạo"
    assert header_notes([("a.csv", b"a,b\n1,2\n3,4\n")]) == []
    assert header_notes([("a.csv", b"\xef\xbb\xbfa,b\nx,2\ny,4\n")]) != []


def test_the_line_of_a_table_adds_up_by_name():
    line = sums_line(SALES)
    assert "“ngay”" in line and "\ufeff" not in line
    assert (
        "Tổng theo “san_pham”: Gạo (2 dòng): so_luong 25, don_gia 35500.5 mỗi dòng, "
        "so_luong × don_gia 887512.5; Cà phê (2 dòng): so_luong 35, don_gia 120000.5 mỗi "
        "dòng, so_luong × don_gia 4200017.5. Tổng so_luong × don_gia của mọi dòng: 5087530. "
        "Các cột trong tệp cách nhau bằng dấu chấm phẩy. Phần lẻ của số trong tệp viết sau "
        "dấu phẩy.]"
    ) in line


@pytest.mark.parametrize(
    "text",
    [
        # A name in every row, one name, too many names, an empty cell.
        "ten,so\nA,5\nB,6\nC,7\n",
        "ten,so\nA,5\nA,6\nA,7\n",
        "ten,so\n" + "".join(f"T{i % 13},{i}\n" for i in range(5, 57)),
        "ten,so\nA,5\nA,6\n,7\nB,8\nB,9\n",
    ],
)
def test_no_sums_by_name_without_a_column_of_groups(text):
    assert "Tổng theo" not in sums_line(text)


# --- the slide the user counts out ------------------------------------------------------------------


def deck_plan(slide, shape="ph0"):
    op = {
        "op": "set_shape_text",
        "slide": slide,
        "shape": shape,
        "text": "Lộ trình 2027",
    }
    return json.dumps({"schema": "edit-plan-v2", "ops": [op]}, ensure_ascii=False)


@pytest.mark.parametrize(
    ("said", "used", "right"),
    [
        ("Đổi tiêu đề slide 4 thành Lộ trình 2027.", 4, 3),
        ("doi tieu de cua slide thu tu thanh Lo trinh 2027", 4, 3),
        ("Change the title of slide 4 to Lộ trình 2027", 4, 3),
        ("Đổi tiêu đề slide 4 thành Lộ trình 2027.", 3, 3),
        # Another slide stands beside it, or the number is not of the title to change.
        ("Đổi tiêu đề slide cuối cho giống slide 4", 4, 4),
        ("Đổi tiêu đề slide cuối cho giống tiêu đề slide 4", 4, 4),
        ("Đổi tiêu đề slide 4 giống slide 2", 4, 4),
        ("Đổi tiêu đề slide 9 thành Lộ trình 2027", 4, 4),
    ],
)
def test_a_new_title_goes_on_the_slide_the_user_counts_out(said, used, right):
    facts = checks.FileFacts(
        {(i, f"ph{n}"): f"{i}{n}" for i in range(5) for n in (0, 1)}
    )
    (op,) = checks.plan_ops(checks.tidied(deck_plan(used), facts, said))
    assert op["slide"] == right
    (body,) = checks.plan_ops(checks.tidied(deck_plan(used, "ph1"), facts, said))
    assert body["slide"] == used


def test_the_answer_reads_what_was_done():
    ops = [{"op": "set_shape_text", "slide": 3, "shape": "ph0", "text": "A"}]
    told = edit_plan_tool.done_text(ops, False)
    assert "viết lại một khung chữ của slide (1 chỗ)" in told
    assert "Slide được sửa: 4." in told
    assert set(OPS) == set(edit_plan_tool.DONE_WORDS)


# --- an order without a word of an edit -------------------------------------------------------------


@pytest.mark.parametrize("beside", [(), ("nhan-vien.xlsx",)])
def test_http_an_order_that_names_no_edit_changes_the_file(
    auth_settings, tmp_path, monkeypatch, beside
):
    edit = {"source": "cau-hinh.json", "request": "Đổi bat thành true"}
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Bật sao lưu trong file này giúp mình.",
        [call("file.edit_plan", edit), answer("Đã bật sao lưu.")],
        kept=["cau-hinh.json", *beside],
        core=wants("change_file"),
    )
    assert "file.edit_plan" in seen.tools and seen.sources == ["cau-hinh.json"]


def test_http_a_question_about_a_text_file_keeps_its_tools(
    auth_settings, tmp_path, monkeypatch
):
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "File này nói gì vậy?",
        [answer("Tệp cấu hình.")],
        kept=["cau-hinh.json"],
        core=wants("about_file"),
    )
    assert "file.edit_plan" not in seen.tools and "web.search" in seen.tools


# --- the line over the sheets of a workbook ---------------------------------------------------------


def staff_book(change=None):
    book = Workbook()
    sheet = book.active
    sheet.title = "Nhân viên"
    sheet.append(["Mã", "Phòng", "Lương", "Tỷ lệ"])
    rows = [("NV1", "Kho", 7.125, 0.1), ("NV2", "Kho", 19, 0.25)]
    rows += [("NV3", "Bán", 8.5, 0.5), ("NV4", "Bán", 9, 0.15)]
    for row in rows:
        sheet.append(row)
        sheet.cell(sheet.max_row, 4).number_format = "0%"
    if change:
        change(book, sheet)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_each_sheet_of_a_workbook_is_added_up():
    line = workbook_line(staff_book())
    assert line.startswith(
        "[Aevra tính từ toàn bộ tệp, trang tính “Nhân viên”: 4 dòng dữ liệu"
    )
    assert "Cột “Lương”: tổng 43.625; nhỏ nhất 7.125 (NV1); lớn nhất 19 (NV2)" in line
    assert "“Phòng”: Kho (2 dòng): Lương 26.125; Bán (2 dòng): Lương 17.5" in line
    assert "nhỏ nhất 10% (NV1)" in line

    def second(book, sheet):
        other = book.create_sheet("Nghỉ")
        for row in (["Mã", "Ngày"], ["NV1", 3], ["NV2", 5]):
            other.append(row)

    assert "trang tính “Nghỉ”: 2 dòng dữ liệu" in workbook_line(staff_book(second))


def test_a_total_that_was_never_saved_is_worked_out():
    line = workbook_line(
        staff_book(lambda _, sheet: sheet.append(["Tổng cộng", None, "=SUM(C2:C5)"]))
    )
    # The total is no row of data, and it is not the largest.
    assert "4 dòng dữ liệu" in line and "lớn nhất 19 (NV2)" in line


@pytest.mark.parametrize(
    "change",
    [
        # A formula nobody can work out here, a hidden row, column or sheet.
        lambda book, sheet: sheet.append(["NV5", "Kho", "=NOSUCH(C2)", 0]),
        lambda book, sheet: sheet.append(["NV5", "Kho", "=EDATE(1,2)", 0]),
        lambda book, sheet: setattr(sheet.row_dimensions[3], "hidden", True),
        lambda book, sheet: setattr(sheet.column_dimensions["C"], "hidden", True),
        lambda book, sheet: (
            book.create_sheet("Trống"),
            setattr(sheet, "sheet_state", "hidden"),
            setattr(book, "active", 1),
        ),
    ],
)
def test_a_sheet_that_could_mislead_gets_no_line(change):
    assert workbook_line(staff_book(change)) == ""


def test_http_the_model_reads_the_line_of_a_workbook(
    auth_settings, tmp_path, monkeypatch
):
    client, inference = agent_client(tmp_path, monkeypatch, [answer("NV2.")])
    given_to_model, original = [], inference.agent_call

    async def agent_call(messages, **options):
        given_to_model.append(options)
        return await original(messages, **options)

    inference.agent_call = agent_call
    with client:
        held, owner = client.app.state.artifact_store, auth_settings["principals"][0]
        row = upload(held, owner, "nhan-vien.xlsx", staff_book())
        given = {"name": row["name"], "file_id": row["id"], "content": "A1: Mã"}
        response = turn(
            client,
            auth_settings,
            [{"role": "user", "content": "Ai lương cao nhất?"}],
            attachments=[given],
        )
    assert response.status_code == 200, response.text
    read = "".join(agent_loop.texts_in(given_to_model[0]))
    assert "lớn nhất 19 (NV2)" in read and "A1: Mã" in read


# --- what stands under an answer ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "status"),
    [
        (
            "Trong tệp đã sửa **“Kho - bản sửa.xlsx”**, lương NV005 là 15.000.000.",
            False,
        ),
        ("Theo file đã được chỉnh sửa “Kho - bản sửa.xlsx” thì có 8 máy.", False),
        ("Tôi đã sửa và lưu tệp “Kho moi.xlsx”.", True),
        ("Tôi đã cập nhật ô E6 trong “Kho - bản sửa.xlsx”.", True),
    ],
)
def test_an_answer_about_an_earlier_copy_gets_no_status_line(said, status):
    turn_facts = facts(known=("Kho - bản sửa.xlsx",), file_asked=False)
    shown = file_turn_answer.decide_guarded(said, turn_facts).text
    assert (file_turn_answer.NO_FILE_STATUS in shown) is status


def test_http_the_folder_of_the_sandbox_is_not_shown(
    auth_settings, tmp_path, monkeypatch
):
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Vẽ biểu đồ là gì?",
        [answer("Ảnh nằm ở `/work/out/bieu_do.png`, chạy trong /work/out.")],
    )
    assert "`bieu_do.png`, chạy trong /work/out." in seen.text


# --- the answer after an edit tells of the edit that ran ----------------------------------------------


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ("Đã thêm cột vào bảng `Kho.xlsx` (bản lưu là `Kho - bản sửa.xlsx`).", True),
        ("Đã thêm cột vào Kho.xlsx và lưu thành bản sao Kho - bản sửa.xlsx.", True),
        ("Đã sửa tệp gốc Kho.xlsx và lưu bản sao Kho - bản sửa.xlsx.", False),
        ("Kho - bản sửa.xlsx đã lưu, và đã sửa cả tệp gốc.", False),
    ],
)
def test_an_answer_that_tells_of_the_copy_is_kept(said, kept):
    name = "Kho - bản sửa.xlsx"
    edit = plan_run(files=[stored(name, name)])
    edit.display["source"] = "Kho.xlsx"
    guarded = file_turn_answer.decide_guarded(said, facts([edit]))
    assert (guarded.policy == "appended") is kept
    assert (said in guarded.text) is kept


def test_the_call_the_answer_reads_holds_the_users_words():
    registry = registry_for(FakeRunner(), None, uuid4(), (), file_code=False)
    args = {"source": "a.docx", "request": "Thêm dòng Loa JBL"}
    assert registry.heard_arguments("file.edit_plan", args) == args
    registry.file_user_texts = ("Thêm một dòng: Loa JBL", " Viết lại câu cuối. ", " ")
    heard = registry.heard_arguments("file.edit_plan", args)
    assert heard == {"source": "a.docx", "request": "Viết lại câu cuối."}


def test_the_result_holds_the_text_that_was_written():
    op = {
        "op": "set_text",
        "where": {"block": 3},
        "text": "Bên nhận vui lòng\nxem lại.",
    }
    assert "“Bên nhận vui lòng xem lại.”" in edit_plan_tool.done_text([op], False)
    long = {**op, "text": "x" * (edit_plan_tool.WRITTEN_CHARS + 1)}
    for ops in ([op, op], [long], [{"op": "delete_block", "at": 1}]):
        assert "Chữ mới" not in edit_plan_tool.done_text(ops, False)


PRICED = """ngay;san_pham;so_luong;don_gia
01/01/2026;Gạo;9;35500,50
02/01/2026;Cà phê;19;120000,50
03/01/2026;Gạo;1;35500,50
04/01/2026;Cà phê;2;120000,50
"""


def test_the_line_of_a_sales_file_tells_the_revenue_and_the_decimal_mark():
    """The program for it failed on "35500,50", and CORE worked the figures out in its head."""
    line = sums_line(PRICED)
    assert "so_luong 10, don_gia 35500.5 mỗi dòng, so_luong × don_gia 355005;" in line
    assert "so_luong × don_gia 2520010.5." in line
    assert "Tổng so_luong × don_gia của mọi dòng: 2875015.5." in line
    assert line.endswith("Phần lẻ của số trong tệp viết sau dấu phẩy.]")


@pytest.mark.parametrize(
    "header, rows, told",
    [
        ("Mã,Tên,Số lượng,Đơn giá (đ)", "A1,Bút,2,5000|A2,Vở,3,8000", "34000."),
        ("Mã,Tên,Số lượng,Giá bán", "A1,Bút,2,5000|A2,Vở,3,8000", "34000."),
        # The amounts stand there, a column is missing, twice there or has a gap.
        ("Mã,SL,Đơn giá,Thành tiền", "A1,2,5000,10000|A2,3,8000,24000", None),
        ("Mã,Tên,Số lượng,Giá vốn", "A1,Bút,2,5000|A2,Vở,3,8000", None),
        ("Mã,Giá,Số lượng,Giá bán", "A1,7,2,5000|A2,9,3,8000", None),
        ("Mã,Tên,Số lượng,Đơn giá", "A1,Bút,2,5000|A2,Vở,,8000|A3,Kéo,1,2000", None),
        ("Mã,Tên,Số lượng,Giảm giá", "A1,Bút,2,5%|A2,Vở,3,8%", None),
    ],
)
def test_quantity_times_price_is_told_only_when_it_is_sure(header, rows, told):
    line = sums_line("\n".join([header, *rows.split("|")]) + "\n")
    assert line
    assert ("×" in line) == bool(told)
    if told:
        assert f"của mọi dòng: {told}" in line


def test_a_code_is_told_with_the_name_beside_it():
    """Of "NV018" CORE said "Nguyễn Khôi 31", the name of another row."""
    text = "Mã,Họ tên,Lương\nNV1,Lê An,{}\nNV2,Võ Bình,15\nNV3,Lê Chi,9\n"
    assert "nhỏ nhất 9 (NV3 Lê Chi); lớn nhất 19 (NV1 Lê An)" in sums_line(
        text.format(19)
    )
    # A second column that repeats a few words is no name.
    few = "Mã,Phòng,Lương\nNV1,Kho,19\nNV2,Kho,15\nNV3,Kho,9\n"
    assert "lớn nhất 19 (NV1)" in sums_line(few)
    assert "Phần lẻ" not in sums_line(text.format("19"))
