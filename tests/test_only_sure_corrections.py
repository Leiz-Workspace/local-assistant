"""ADR-233: the host corrects a file only when it is sure; what may be right stays as it is.

Each case was found by a reading of the code on 2026-12-27: the first version of the rule
changed something right.
"""

import asyncio
import time
from datetime import date
from types import SimpleNamespace

import pytest

from apps.harness import file_pictures
from apps.harness.answer_denials import without_unheld_figures
from apps.harness.search_pages import newest_date
from apps.harness.tool_time import KEPT_SECONDS, seconds_left
from src.application.services import plan_review
from src.application.services.agent_loop import with_unmade
from src.application.services.author_words import (
    OPEN,
    table_cells,
    without_author_cells,
    without_author_words,
)
from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_days import (
    with_right_day_cells,
    without_wrong_totals,
)
from src.application.services.plan_formulas import (
    mended_formulas,
    unused_rates,
    with_counted_totals,
)
from src.application.services.plan_shape import is_prose, open_slots
from src.application.services.plan_wording import without_doubts
from src.application.services.read_figures import WORDED, without_unknown_figures
from src.application.services.vietnam_calendar import (
    calendar_note,
    looks_ahead,
    open_past_days,
    planned_moves,
    with_named_date,
)

TODAY = date(2026, 12, 27)
WORD, SHEET = "doc.create_docx", "sheet.create_xlsx"


def book(*rows, name="Bảng"):
    return {"title": "T", "sheets": [{"name": name, "rows": [list(r) for r in rows]}]}


def f(text, **style):
    return {"formula": text, **style}


def cell(plan, row, column):
    return mended_formulas(plan)["sheets"][0]["rows"][row][column]


@pytest.mark.parametrize(
    "rows",
    [
        [["Tiền ăn", 3000000], ["Tiền xăng", 1000000], ["Công tác phí", 5000000]],
        [["Số lớp", 3], ["Số học sinh", 120], ["Tổng kinh phí", 50000000]],
        [["Điện", 2], ["Nước", 3], ["Công nhân", 6]],
        [
            ["Số khách", 50],
            ["Giá mỗi suất", 200000],
            ["Tiền ăn", f("=B2*B3")],
            ["Tổng chi phí", 10000000],
        ],
        [["Số khách", 50], ["Đơn giá", 200000], ["Tổng chi phí", 200000]],
    ],
)
def test_a_number_that_is_no_sum_of_the_ones_above_stays(rows):
    plan = book(["Mục", "Số"], *rows)
    assert with_counted_totals(plan) == plan


@pytest.mark.parametrize(
    "rows",
    [
        [["Thu nhập", 20000000], ["Bảo hiểm", 2100000], ["Tổng thực nhận", 17900000]],
        [["Tạm tính", 5000000], ["Giảm giá", 500000], ["Tổng thanh toán", 4500000]],
        [["Doanh thu", 100], ["Chi phí", 10], ["Tổng cộng", 90]],
        [["Sĩ số", 40], ["Vắng", 2], ["Tổng cộng", 38]],
        [["Khoản A", 20000000], ["Khoản B", 2100000], ["Tổng cộng", 17900000]],
    ],
)
def test_a_total_after_a_deduction_stays(rows):
    plan = book(["Mục", "Số"], *rows)
    assert with_counted_totals(plan) == plan


def test_a_total_the_user_gave_stays_and_a_slip_is_counted():
    plan = book(["Mục", "Tiền"], ["A", 6000000], ["B", 10500000], ["Tổng", 17000000])
    assert with_counted_totals(plan, {17000000}) == plan
    assert with_counted_totals(plan)["sheets"][0]["rows"][3][1] == f("=SUM(B2:B3)")


def test_a_cell_still_to_be_filled_in_is_read_where_it_is():
    plan = book(
        ["Khoản", "Dự kiến", "Thực chi"],
        ["Điện", 500, None],
        ["Nước", 200, None],
        ["Chênh lệch điện", f("=B2-C2"), None],
        ["Đã chi điện", f("=C2*1"), None],
    )
    assert cell(plan, 3, 1)["formula"] == "=B2-C2"
    assert cell(plan, 4, 1)["formula"] == "=C2*1"


def test_a_column_filled_in_by_half_is_read_where_it_is():
    plan = book(
        ["Khoản", "Dự kiến", "Thực chi"], ["Điện", 500, 480], ["Nước", 200, None]
    )
    plan["sheets"].append(
        {"name": "Tóm tắt", "rows": [["Thực chi nước", f("=Bảng!C3")]]}
    )
    mended = mended_formulas(plan)["sheets"][1]["rows"][0][1]
    assert mended["formula"] == "=Bảng!C3"


def test_a_share_of_another_typed_column_is_right():
    plan = book(
        ["Lớp", "Học sinh", "Nữ", "Tỷ lệ nữ"],
        ["A", 40, 20, f("=C2/SUM(B2:B3)")],
        ["B", 60, 25, f("=C3/SUM(B2:B3)")],
    )
    assert cell(plan, 1, 3)["formula"] == "=C2/SUM(B2:B3)"


def test_a_sum_named_after_another_column_is_right():
    plan = book(
        ["Hàng", "Số lượng", "Đơn giá"],
        ["Bút", 10, 5000],
        ["Vở", 20, 9000],
        ["Tổng số lượng", None, f("=SUM(B2:B3)")],
    )
    assert cell(plan, 3, 2)["formula"] == "=SUM(B2:B3)"


def test_half_a_percentage_is_a_percentage():
    plan = book(
        ["Mục", "Lãi", "Một nửa", "Tiền lãi"],
        ["A", {"value": 0.1, "number_format": "0%"}, f("=B2*0.5", number_format="0%")],
        ["B", 9000000, f("=B3*5%", number_format="0%")],
        ["C", f("=1/4"), f("=B4*0.5", number_format="0%")],
    )
    assert cell(plan, 3, 2)["number_format"] == "0%"
    assert cell(plan, 1, 2)["number_format"] == "0%"
    assert cell(plan, 2, 2)["number_format"] == "#,##0"


def test_a_formula_over_an_empty_sheet_is_no_crash():
    plan = book(["Tổng", f("=SUM('Dữ liệu'!B2:B20)")])
    plan["sheets"].append({"name": "Dữ liệu", "header": True, "rows": []})
    checked = validate_plan("xlsx", plan)
    assert plan_review.mend_named_columns(plan, checked) is None


@pytest.mark.parametrize(
    "request_text, shown",
    [
        ("Viết báo cáo bán hàng từ 1/10 đến 15/11", "Từ 01/10/2026 đến 15/11/2026"),
        ("Viết bài về đợt bán hàng từ 1/10 đến 15/11", "Từ 01/10/2026 đến 15/11/2026"),
        ("Tổng kết trực tết từ 28/12 đến 3/1", "Ngày 01/01/2026 vắng khách"),
    ],
)
def test_days_that_are_past_stay_past(request_text, shown):
    ahead = looks_ahead(request_text)
    assert planned_moves([shown], request_text, TODAY, ahead) == {}


@pytest.mark.parametrize(
    "subject, ahead",
    [
        ("Thống kê khách hàng mới tháng 10", False),
        ("Danh sách khách hàng mới tháng 10", False),
        ("Tóm tắt kết quả chương trình khuyến mãi tháng 11", False),
        ("Bài giới thiệu du lịch tháng 10", False),
        ("Viết bài đăng fanpage về chương trình trung thu tháng 9", False),
        ("Danh sách khách đã đặt lịch tháng 11", False),
        ("Bài cảm nhận chương trình văn nghệ ngày 20/11", False),
        ("Lập lịch trực tết từ 28/12 đến 3/1", True),
        ("Giấy mời họp phụ huynh", True),
        ("giay moi hop phu huynh", True),
        ("Kế hoạch bán hàng tháng 1", True),
    ],
)
def test_which_files_are_about_days_to_come(subject, ahead):
    assert looks_ahead(subject) is ahead


def day_row(when, name, today=TODAY, ahead=False, request=""):
    table = {"type": "table", "rows": [[when, name]]}
    ((fixed),) = with_right_day_cells([table], today, ahead, request)
    return fixed["rows"][0][1]


def test_a_weekday_is_only_changed_when_the_year_is_clear():
    assert day_row("28/12", "Chủ Nhật", ahead=True) == "Thứ Hai"
    assert day_row("28/12", "Thứ Hai", date(2027, 1, 5), True) == "Thứ Hai"
    assert day_row("15/3", "Thứ Ba", ahead=True) == "Thứ Hai"
    assert day_row("28/12/2026", "Chủ Nhật") == "Thứ Hai"
    # 2026 in a report: next year has another weekday on these days.
    for when, name in (("15/10", "Thứ Năm"), ("15/2", "Chủ Nhật"), ("5/1", "Thứ Hai")):
        assert day_row(when, name) == name


def test_a_roster_of_this_month_or_a_school_year_keeps_its_weekdays():
    for when, name in (("1/12", "Thứ Ba"), ("2/12", "Thứ Tư"), ("7/9", "Thứ Hai")):
        assert day_row(when, name, ahead=True) == name
    assert day_row("1/12", "Thứ Sáu", ahead=True) == "Thứ Ba"
    said = "Lập lịch trực tháng 12/2026"
    assert day_row("1/12", "Thứ Tư", ahead=True, request=said) == "Thứ Ba"
    said = "Lập lịch học năm học 2026-2027"
    assert day_row("7/9", "Thứ Hai", ahead=True, request=said) == "Thứ Hai"


def test_a_cited_or_past_day_does_not_move():
    said = "Soạn kế hoạch trực tết từ 28/12 đến 3/1"
    texts = [
        "Căn cứ Thông báo số 15/TB-UBND ngày 30/12/2025 của phường.",
        "Năm trước, ngày 01/01/2026 đã trực tốt.",
        "Ngày 02/01/2026: tổ 3 trực.",
    ]
    assert planned_moves(texts, said, TODAY, True) == {
        date(2026, 1, 2): date(2027, 1, 2)
    }


@pytest.mark.parametrize(
    ("text", "said", "right"),
    [
        (
            "8 giờ sáng, chủ nhật",
            "Viết giấy mời họp phụ huynh lúc 8 giờ sáng chủ nhật tuần sau",
            "8 giờ sáng, chủ nhật, ngày 03/01/2027",
        ),
        (
            "Thời gian: 14h thứ Năm tuần tới",
            "Viết thông báo họp 14h thứ năm tuần tới",
            "Thời gian: 14h thứ Năm, ngày 31/12/2026",
        ),
        ("8 giờ, chủ nhật ngày 03/01/2027", "Họp 8 giờ chủ nhật tuần sau", None),
        ("8 giờ sáng thứ Bảy", "Họp 8 giờ sáng chủ nhật tuần sau", None),
        ("Dọn lúc 7 giờ chủ nhật", "Thông báo dọn vệ sinh chủ nhật hàng tuần", None),
        ("Chúc chủ nhật vui vẻ", "Họp 8 giờ chủ nhật tuần sau", None),
        ("8 giờ chủ nhật", "Họp chủ nhật 10/1", None),
        ("Họp 8 giờ thứ Sáu", "Viết thông báo họp nhân viên thứ sáu tuần này", None),
        (
            "Thứ Bảy: 8 giờ - 11 giờ",
            "Soạn thông báo giờ mở cửa thư viện, thứ bảy đóng cửa lúc 11 giờ",
            None,
        ),
    ],
)
def test_the_one_day_the_user_named_gets_its_date(text, said, right):
    assert with_named_date(text, said, TODAY) == (right or text)


def test_new_years_eve_is_the_day_before():
    note = calendar_note("Còn bao nhiêu ngày nữa tới giao thừa Tết Đinh Mùi?", TODAY)
    assert "giao thừa (đêm): thứ Sáu 5/2/2027 (còn 40 ngày nữa)" in note
    assert "giao thừa" not in calendar_note("Mấy ngày nữa tới Tết?", TODAY)


def test_the_age_of_a_page_reads_english_dates():
    texts = ["Python 3.15.3 Dec. 8, 2026", "3.16 first released 2026-10-09", "May 2026"]
    assert newest_date(texts, "https://www.python.org/", TODAY) == date(2026, 12, 8)
    assert newest_date(["8 December 2026"], "", TODAY) == date(2026, 12, 8)
    assert newest_date(["Marching 12, 2026"], "", TODAY) is None


def test_a_term_of_days_is_no_wrong_total():
    kept = "Tất cả nhân viên bàn giao công việc trước 2 ngày. Chúc mừng năm mới."
    assert without_wrong_totals(kept, 7) == kept
    wrong = "Tưới đều. Tổng cộng 28 lần (14 ngày nhân với 2 lần mỗi ngày)."
    assert without_wrong_totals(wrong, 7) == "Tưới đều."
    parts = "Chia đều trong tuần. Tổng cộng 4 ngày tập và 3 ngày nghỉ."
    assert without_wrong_totals(parts, 7) == parts
    own = "Tổng cộng 10 người chỉ ở 3 ngày."
    assert without_wrong_totals(own, 7, "40 người, 10 người chỉ ở 3 ngày") == own


def test_amounts_in_words_are_the_users():
    said = (
        "khách sạn 2 triệu, ăn uống 3 triệu, đi lại 1 triệu, dự phòng 500 nghìn, "
        "ngân sách 10 triệu"
    )
    text = "Khách sạn 2.000.000, ăn 3.000.000, đi lại 1.000.000, dự phòng 500.000, tổng 10.000.000"
    assert without_unknown_figures(text, [said]) == text
    assert "……" in without_unknown_figures(text, ["Giá xăng 20.000 đồng"])


@pytest.mark.parametrize(
    "words, spelled",
    [
        ("khách sạn hai mươi triệu, ăn ba mươi triệu", True),
        ("ve nam trieu", True),
        ("lãi suất năm ngân hàng, vay 20 triệu", False),
        ("làm file so sánh giá năm nay", False),
    ],
)
def test_amounts_in_words_are_noticed(words, spelled):
    assert bool(WORDED.search(words)) is spelled


@pytest.mark.parametrize(
    "text",
    [
        "Đặt POSTGRES_PASSWORD rồi chạy lại khi gặp ERR_TIMEOUT.",
        "Kiểm tra HEALTH_CHECK và CHECK_IN hằng ngày.",
        "Theo [Hoài Thanh, 1942] thì thơ mới ra đời.",
        "[Điệp khúc]\nMùa xuân về trên phố",
        "[Lời 1]\nMẹ là dòng sông",
        "Xem [3, tr. 45], [WHO] và [Trần, 2020; Lê, 2021].",
        "Theo [Nguyễn Văn Năm, 1998] và [Điều 12 Luật Đất đai 2024].",
        "Chuẩn [ISO 9001:2015], biến arr[index].",
        "[Ánh sáng mờ dần]",
        "[Anh Nam chạy ra] Dừng lại!",
        "[Năm học sinh đứng thành vòng tròn]",
        "[Lớp học ồn ào]",
        "Bấm [Thêm sản phẩm] để thêm hàng, rồi nhập cột [Tên hàng].",
        "[Thông tin người nộp thuế]",
    ],
)
def test_content_is_not_taken_for_a_note_to_the_author(text):
    assert without_author_words(text, "Viết file Word") == text
    assert open_slots(text) == text


@pytest.mark.parametrize(
    "place",
    ["[Họ và tên]", "[Tên quán cà phê]", "[Chức vụ, cần kiểm tra]", "[Địa điểm]"]
    + ["[Số tiền]", "[Ngày/tháng/năm]", "[Cần điền số quyết định]", "[Your name]"],
)
def test_a_place_to_fill_in_still_opens(place):
    assert "[" not in open_slots(f"Kính gửi {place} và quý vị")


def test_notes_to_the_author_still_open():
    assert without_author_words("Tên hàng: NEEDS_CHECK", "Viết") == f"Tên hàng: {OPEN}"
    assert OPEN in without_author_words("Kính gửi [Tên đơn vị] và quý vị", "Viết thư")
    table = {
        "type": "table",
        "header": ["Biến", "Giá trị"],
        "rows": [["DATABASE_URL", "TO_BE_FILLED"]],
    }
    (fixed,) = without_author_cells([table], "Viết")
    assert fixed["rows"] == [["DATABASE_URL", OPEN]]


def test_what_the_user_does_not_know_yet_is_a_fact():
    said = "Viết báo cáo sự cố mất điện tại xưởng, chưa xác định nguyên nhân"
    line = "Nguyên nhân: Chưa xác định"
    assert without_author_words(line, said) == line
    table = {"type": "table", "header": ["Mục", "Tình hình"]}
    table["rows"] = [["Nguyên nhân", "Chưa xác định nguyên nhân"]]
    assert without_author_cells([table], said) == [table]
    assert without_author_words(line, "Viết báo cáo sự cố") == f"Nguyên nhân: {OPEN}"


def test_a_settings_file_stays_a_code_block():
    text = "services:\n  web:\n    image: nginx\n    ports:\n      - 80:80"
    assert not is_prose({"type": "code", "text": text})
    assert is_prose({"type": "code", "text": "Kính gửi: Ban giám đốc\nTôi tên là An"})


@pytest.mark.parametrize(
    "line",
    [
        "Chưa xác định rõ chi phí cố định",
        "Chưa cập nhật giá nguyên liệu",
        "Chi phí chưa được kiểm tra thường xuyên",
        "Cần xác định mục tiêu cụ thể",
        "Cần kiểm tra chi phí hằng tuần",
        "Hãy cập nhật giá bán mỗi quý",
    ],
)
def test_findings_and_advice_stay(line):
    said = "Làm slide về kỹ năng quản lý chi phí cho doanh nghiệp nhỏ"
    assert without_author_words(line, said) == line
    table = {"type": "table", "header": ["Hạn chế", "Giải pháp"], "rows": [["A", line]]}
    assert without_author_cells([table], said) == [table]


@pytest.mark.parametrize(
    ("said", "title", "state"),
    [
        ("Lập danh sách khách mời hội nghị", "Tình trạng", "Chưa xác nhận"),
        ("Lập bảng theo dõi hồ sơ nhân viên", "Trạng thái", "Cần bổ sung"),
        ("Viết báo cáo tiến độ công việc tuần này", "Tiến độ", "Chưa cập nhật"),
        ("Viết biên bản kiểm kê tài sản", "Hiện trạng", "Chưa kiểm tra"),
        ("Viết báo cáo thanh toán", "Thanh toán", "Chưa xác nhận"),
        ("Viết báo cáo tiến độ", "Mức độ hoàn thành", "Chưa cập nhật"),
        ("Lập bảng theo dõi tham gia", "Xác nhận", "Chưa xác nhận"),
        ("Lập bảng tiến độ thi công nhà", "Ghi chú", "Cần kiểm tra lại"),
        ("Viết quy trình", "Bước", "Chưa xác minh thông tin thì gọi lại khách"),
    ],
)
def test_a_state_in_a_table_stays(said, title, state):
    table = {"type": "table", "header": ["Tên", title], "rows": [["An", state]]}
    assert without_author_cells([table], said) == [table]
    assert without_author_words(state, said, table_cells([table])) == state


@pytest.mark.parametrize(
    ("title", "note"),
    [("Địa điểm", "Chưa xác định"), ("Khách", "Cần điền"), ("Số", "Cần kiểm tra")],
)
def test_a_gap_in_a_table_opens(title, note):
    table = {"type": "table", "header": ["Tên", title], "rows": [["An", note]]}
    (fixed,) = without_author_cells([table], "Viết kế hoạch")
    assert fixed["rows"] == [["An", OPEN]]


def test_a_name_ranged_to_itself_in_a_row_is_its_own_cell():
    """Measured 2026-12-27: a table of depreciation showed "#VALUE!" from its third row."""
    price, years = "[@Nguyên giá (VND)]", "[@Số năm]"
    plan = book(
        ["Tên", "Nguyên giá (VND)", "Số năm", "Khấu hao"],
        *[
            [name, 15000000, 5, {"formula": f"={price}:{price}/{years}"}]
            for name in "ABCD"
        ],
        ["Tổng cộng", {"formula": f"=SUM({price}:{price})"}, "", ""],
    )
    rows = mended_formulas(plan)["sheets"][0]["rows"]
    assert [row[3]["formula"] for row in rows[1:5]] == [
        "=B2/C2",
        "=B3/C3",
        "=B4/C4",
        "=B5/C5",
    ]
    assert rows[5][1]["formula"] == "=SUM(B2:B5)"


@pytest.mark.parametrize(
    ("cell", "missing"),
    [
        ({"formula": "=A2+B2"}, ["0,4%"]),
        ({"formula": "=A2*0.4%"}, []),
        ({"formula": "=A2*0.004"}, []),
        ({"formula": "=A2*(1+0.004)"}, []),
        ({"formula": "=A2*1.004"}, []),
        (0.004, []),
        ("Lãi 0,4%", []),
    ],
)
def test_a_rate_the_user_gave_is_used(cell, missing):
    plan = book(["Gửi", "Dư", "Lãi"], [5000000, 5000000, cell])
    said = "Làm file Excel tiết kiệm mỗi tháng 5 triệu, lãi 0,4% một tháng, cộng dồn"
    assert unused_rates(validate_plan("xlsx", plan), said) == missing
    assert unused_rates(validate_plan("xlsx", plan), "Làm file Excel tiết kiệm") == []


def test_the_name_of_a_row_counts_only_in_a_list_of_facts():
    row = ["Sổ sách kế toán", "Lan", "Chưa cập nhật"]
    table = {"type": "table", "header": ["Việc", "Phụ trách", "Hiện trạng"]}
    table["rows"] = [row]
    assert without_author_cells([table], "Lập bảng theo dõi") == [table]
    facts = {"type": "table", "header": ["Mục", "Chi tiết"]}
    facts["rows"] = [["Địa điểm", "Chưa xác định"]]
    (fixed,) = without_author_cells([facts], "Viết kế hoạch")
    assert fixed["rows"] == [["Địa điểm", OPEN]]


def test_a_label_with_a_state_stays_and_a_gap_opens():
    said = "Làm slide báo cáo tiến độ"
    assert without_author_words("Trang chủ: Chưa cập nhật", said) == (
        "Trang chủ: Chưa cập nhật"
    )
    assert without_author_words("Giáo viên: Cần điền", said) == f"Giáo viên: {OPEN}"
    assert without_author_words("Địa điểm: Chưa xác định", said) == f"Địa điểm: {OPEN}"


def test_a_date_format_that_is_explained_stays():
    line = "Định dạng ngày là 2026-01-31."
    assert without_author_words(line, "Viết hướng dẫn SQL") == line
    assert without_author_words("Họp ngày 2026-01-31.", "Viết thông báo") == (
        "Họp ngày 31/1/2026."
    )


def test_a_notice_does_not_move_to_a_day_that_is_over():
    said = "Viết thông báo họp nhân viên thứ sáu tuần này"
    texts = ["Họp vào thứ Sáu, ngày 01/01/2027."]
    assert planned_moves(texts, said, TODAY, True) == {}
    wednesday = date(2026, 12, 23)
    assert planned_moves(texts, said, wednesday, True) == {
        date(2027, 1, 1): date(2026, 12, 25)
    }


def test_a_guide_keeps_what_it_tells_its_reader():
    line = "Người dùng cần điền đầy đủ thông tin vào các ô trống rồi nhấn Lưu."
    assert without_doubts(line, "Viết hướng dẫn sử dụng phần mềm chấm công") == line
    assert without_doubts(line, "Viết kế hoạch dã ngoại") == ""
    line = "Điền [Họ tên] và [Ngày sinh]."
    assert open_slots(line, "Viết hướng dẫn chấm công") == line
    assert open_slots("[Ngày hội kết thúc]", "Viết kịch bản") == "[Ngày hội kết thúc]"
    assert "[" not in open_slots("Tôi là [Họ và tên]", "Viết đơn")


@pytest.mark.parametrize(
    "line",
    [
        "Đợt khuyến mãi ngày 20/10/2026 tăng doanh thu 15%.",
        "Lần bảo trì gần nhất: 15/10/2026",
        "Cuộc thi nhận ảnh từ ngày 10/11/2026 đến ngày 20/12/2026.",
        "Cuộc họp trước, ngày 10/12/2026, đã thống nhất mức thu.",
    ],
)
def test_a_day_that_has_been_stays(line):
    assert open_past_days(line, "Viết giấy mời họp lúc 19h30 ngày 5/1", TODAY) == line


def test_a_term_that_is_over_is_opened():
    line = "Đăng ký tham gia trước ngày 20/11/2026."
    assert "20/11" not in open_past_days(line, "Soạn thông báo hội thao", TODAY)


def test_long_odd_text_takes_no_time():
    started = time.monotonic()
    without_author_words("Ghi chú: Cần kiểm tra" + " lại" * 400 + " nhé", "Viết")
    calendar_note("28/12 ca sáng An\n" * 8000, TODAY)
    calendar_note("Làm slide 10 ngày kể từ 31/12/9999", TODAY)
    assert time.monotonic() - started < 2


def test_one_file_of_two_that_failed_is_named():
    steps = [{"tool": WORD, "state": "completed"}, {"tool": SHEET, "state": "failed"}]
    told = with_unmade("Đã tạo cả Word và Excel.", steps, [WORD, SHEET])
    assert "chưa tạo được tệp Excel" in told
    honest = "Word đã xong, Excel chưa tạo được."
    assert with_unmade(honest, steps, [WORD, SHEET]) == honest
    plain = "Word đã xong, tôi chưa thể tạo tệp Excel."
    assert with_unmade(plain, steps, [WORD, SHEET]) == plain
    assert with_unmade("Xong.", steps, [WORD, SHEET], alternatives=True) == "Xong."


def test_a_day_of_the_file_with_its_year_is_held():
    answer = "Tệp đã xong:\n- Ngày họp: 28/12/2026"
    assert without_unheld_figures(answer, "Họp ngày 28/12 tại trường", TODAY) is None
    assert without_unheld_figures(answer, "Họp ngày 28/12/2025", TODAY)


def test_names_typed_without_accents_ask_for_a_second_plan():
    rows = [["Ten_thiet_bi", "Nguyen_gia", "So_nam"], ["May_in", 8000000, 4]]
    plan = validate_plan("xlsx", book(*rows))
    assert plan_review.bare_titles(plan, "Lập bảng khấu hao")[:1] == ["Ten_thiet_bi"]
    assert plan_review.bare_titles(plan, "lap bang khau hao thiet bi")
    assert plan_review.bare_titles(plan, "Make a sheet of assets") == []
    assert plan_review.bare_titles(plan, "Bảng có cột ten_thiet_bi") == []


@pytest.mark.asyncio
async def test_pictures_never_outlive_the_tool(monkeypatch):
    """Four steps with bounds of their own added up to 410 s of a tool that has 300 s."""
    now = asyncio.get_running_loop().time()
    call = SimpleNamespace(identifier="c", ends=now + KEPT_SECONDS + 5)
    assert seconds_left(call, 40) <= 5 and seconds_left(SimpleNamespace(), 40) == 40
    call.ends = now
    assert seconds_left(call, 40) == 0
    deck = {
        "title": "T",
        "slides": [
            {"layout": "title", "title": "T", "bullets": []},
            {"layout": "bullets", "title": "A", "bullets": ["b"]},
        ],
    }
    plan = {"title": "T", "slides": deck["slides"]}
    kept = await file_pictures.with_pictures(None, call, "pptx", deck, plan, 3)
    assert kept[0] is deck and "chưa vẽ được ảnh" in kept[3][0]
