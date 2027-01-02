"""One shared check names the details of a file that nobody gave (ADR-233)."""

import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from apps.harness import document_tools
from src.application.services import detail_check
from apps.harness.answer_denials import with_proposal_note
from src.application.services.detail_check import (
    STORY,
    check_task,
    file_lines,
    unsupplied,
)
from src.application.services.plan_review import (
    PROPOSED_DETAILS,
    detail_lines,
    proposed_in,
)

TODAY = date(2026, 12, 27)
LINES = [
    "Kính gửi toàn thể phụ huynh lớp 3B",
    "Buổi học lúc 08:00 ngày 28/12/2026 tại Nhà văn hóa khu dân cư",
    "Thiệt hại khoảng 15.000.000 VND, đã sửa xong trong 2 ngày",
    "Ban quản lý chịu trách nhiệm",
]
ASK = "Viết file word thông báo lịch học lớp 3B lúc 8 giờ ngày 28/12"


def item(line, quote, kind="khac"):
    return {"line": line, "quote": quote, "kind": kind}


def found(*items, source=ASK, told=()):
    return unsupplied(items, LINES, source, TODAY, told)


def test_only_details_in_the_file_and_in_no_source_are_kept():
    assert found(
        item(3, "15.000.000 VND", "so_lieu"),
        item(2, "Nhà văn hóa khu dân cư", "dia_diem"),
        # Given by the user, written another way.
        item(2, "08:00 ngày 28/12/2026", "ngay_gio"),
        item(1, "lớp 3B", "ten"),
        # Anybody's office, a quote the file does not have, a line it does not have.
        item(4, "Ban quản lý", "ten"),
        item(2, "Trường Tiểu học", "ten"),
        item(9, "2 ngày", "so_lieu"),
        # A time without a number says nothing to check.
        item(3, "đã sửa xong", "ngay_gio"),
    ) == ["Nhà văn hóa khu dân cư", "15.000.000 VND"]


def test_a_detail_is_named_once_and_not_after_another_rule_named_it():
    place = item(2, "Nhà văn hóa khu dân cư", "dia_diem")
    assert found(place, item(2, "Nhà văn hóa", "dia_diem")) == [
        "Nhà văn hóa khu dân cư"
    ]
    assert found(place, told=["Địa điểm: Nhà văn hóa khu dân cư. Hãy nói rõ"]) == []


@pytest.mark.parametrize(
    "line",
    [
        "ngày 27 tháng 12 năm 2026",
        "27/12/2026",
        "Cần tăng cường thu gom rác hữu cơ ở các ngõ nhỏ",
        "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM",
        "đèn đường bị hỏng nên không chiếu sáng, gây khó khăn cho việc đi lại của bà con",
    ],
)
def test_what_nobody_has_to_give_is_not_reported(line):
    assert unsupplied([item(1, line)], [line], "Viết file", TODAY) == []


def test_the_month_that_names_a_row_is_no_deadline():
    lines = ["Tháng 5 | …… | ……", "Khai trương | Tháng 5"]
    assert unsupplied([item(1, "Tháng 5")], lines, ASK, TODAY) == []
    assert unsupplied([item(2, "Tháng 5")], lines, ASK, TODAY) == ["Tháng 5"]


@pytest.mark.parametrize(
    "quote,told",
    [
        ("175", []),
        ("435", []),
        ("90%", []),
        ("100%", []),
        ("77", ["77"]),
        ("45%", ["45%"]),
    ],
)
def test_a_figure_that_follows_from_those_given_is_not_made_up(quote, told):
    source = (
        "Doanh thu 120 triệu, 135 triệu, 180 triệu, chi phí 260 triệu; "
        "60% rất hài lòng, 30% hài lòng, 10% không hài lòng"
    )
    lines = [f"Lợi nhuận | {quote}"]
    assert unsupplied([item(1, quote)], lines, source, TODAY) == told


def test_a_report_says_that_its_story_is_made_up():
    lines = ["Rác thải tồn đọng, có mùi hôi và nước đọng ở cống"]
    items = [item(1, text) for text in ("Rác thải tồn đọng", "mùi hôi", "nước đọng")]
    ask = "Viết báo cáo vệ sinh khu phố"
    assert unsupplied(items, lines, ask, TODAY, report=True) == [STORY]
    assert unsupplied(items, lines, ask, TODAY) == []


def test_dates_inside_the_users_span_are_given():
    lines = ["Ca đêm 31/12 và 01/01 do tổ 2 trực, tổ 3 trực 10/01"]
    items = [item(1, "31/12 và 01/01"), item(1, "10/01")]
    ask = "Viết lịch trực từ 28/12 đến 3/1"
    assert unsupplied(items, lines, ask, TODAY) == ["10/01"]


def test_open_places_are_not_read():
    assert file_lines(["Địa điểm: ……………\n\nThời gian: 8 giờ", "Ngày ...... tháng"]) == [
        "Thời gian: 8 giờ"
    ]
    task = check_task(ASK, ["a", "b"], TODAY)
    assert "1. a\n2. b" in task and "27/12/2026" in task and ASK in task


def test_the_answer_says_which_details_were_made_up():
    told = "\n".join(detail_lines(["Tầng 1", "30cm; 2 ngày"]))
    details = proposed_in(told, PROPOSED_DETAILS)
    assert details == ["Tầng 1", "30cm, 2 ngày"]
    note = with_proposal_note("Đã tạo tệp.", [], details=details)
    assert "“Tầng 1”" in note and "bạn chưa cho" in note
    said = "Đã tạo tệp. Tôi tự đề xuất Tầng 1 và 30cm, 2 ngày."
    assert with_proposal_note(said, [], details=details) is None


def tools_answering(reply):
    asked = []

    async def plan(messages, **_):
        asked.append(messages)
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply), None

    inference = SimpleNamespace(plan=plan)
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=inference))
    tools = SimpleNamespace(
        app=SimpleNamespace(state=state), clock=lambda: datetime(2026, 12, 27, 15)
    )
    return tools, asked


def call(**changes):
    fields = dict(
        owner_text=ASK, argument=ASK, messages=[], evidence=(), identifier="c1"
    )
    return SimpleNamespace(**{**fields, **changes})


@pytest.mark.asyncio
async def test_the_check_costs_two_readings_and_never_the_file():
    reply = {"items": [item(3, "15.000.000 VND", "so_lieu")]}
    tools, asked = tools_answering(reply)
    (line,) = await document_tools.detail_notes(tools, call(), LINES)
    assert proposed_in(line, PROPOSED_DETAILS) == ["15.000.000 VND"] and len(asked) == 2
    for broken in (RuntimeError("down"), {"nothing": []}):
        tools, _ = tools_answering(broken)
        assert await document_tools.detail_notes(tools, call(), LINES) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"owner_text": ""},
        {"read": True},
        {"owner_text": "Viết file word một câu chuyện giả định về lớp 3B"},
    ],
)
async def test_turns_with_sources_or_a_story_are_not_checked(changes):
    tools, asked = tools_answering({"items": []})
    assert await document_tools.detail_notes(tools, call(**changes), LINES) == []
    assert asked == []


def test_a_record_is_read_for_what_nobody_told():
    task = detail_check.check_task("Tạo biên bản sự cố", ["Dòng"], date(2026, 12, 27))
    assert detail_check.RECORD_NOTE in task and task.index("Tệp:\n1. Dòng")
    other = detail_check.check_task("Tạo nội quy", ["Dòng"], date(2026, 12, 27))
    assert detail_check.RECORD_NOTE not in other


def test_empty_places_of_a_report_are_no_story():
    lines = ["Công việc ưu tiên", "Sự cố kỹ thuật", "Đề xuất cải tiến"]
    items = [item(number, line) for number, line in enumerate(lines, 1)]
    assert unsupplied(items, lines, "Viết báo cáo tuần", TODAY, report=True) == []


FEAST = "Viết file Word tờ trình xin kinh phí hội thi nấu ăn chào năm mới của công đoàn"


@pytest.mark.parametrize(
    ("line", "said"),
    (
        ("Thời gian dự kiến: Tháng 12/2026.", ["Tháng 12/2026"]),
        ("2. Thời gian thực hiện: tháng 1 năm 2027", ["tháng 1 năm 2027"]),
        (
            "Thời gian: từ 8 giờ ngày 30/12/2026 đến hết ngày 05/01/2027",
            ["30/12/2026", "05/01/2027"],
        ),
        # Where the file is dated, and lengths of time.
        ("Hà Nội, ngày 27 tháng 12 năm 2026", []),
        ("Thời gian: 01 ngày", []),
        ("Thời hạn bảo hành: 12 tháng", []),
        ("Căn cứ kế hoạch hoạt động năm 2027", []),
    ),
)
def test_a_time_nobody_gave_is_reported_without_the_model(line, said):
    assert unsupplied([], [line], FEAST, TODAY) == said
    # Paper about what happened carries the month it is written in.
    assert unsupplied([], [line], FEAST, TODAY, report=True) == []


@pytest.mark.parametrize(
    "ask",
    (
        "Viết kế hoạch tập huấn tháng 12",
        "Viết kế hoạch tập huấn tháng này",
        "Viết giấy mời họp tổ dân phố thứ bảy tuần này",
        "Viết báo cáo công tác quý 4",
        "Viết kế hoạch cuối năm",
        "Viết thông báo họp ngày 28/12",
        "Viết thông báo cắt nước sáng mai",
    ),
)
def test_a_time_the_user_told_is_no_invented_detail(ask):
    line = "Thời gian dự kiến: Tháng 12/2026"
    assert unsupplied([], [line], ask, TODAY) == []


def test_a_time_is_reported_once_when_another_rule_or_the_model_names_it():
    line = "Thời gian dự kiến: Tháng 12/2026"
    model = item(1, "Tháng 12/2026", "ngay_gio")
    assert unsupplied([model], [line], FEAST, TODAY) == ["Tháng 12/2026"]
    assert unsupplied([], [line], FEAST, TODAY, told=["tháng 12/2026"]) == []


def test_the_total_of_the_costs_given_is_not_made_up():
    """Measured 2026-12-29: "153 triệu" is what three given costs come to."""
    source = (
        "doanh thu 210 triệu, nhập hàng 95 triệu, mặt bằng 20 triệu, lương 38 triệu"
    )
    lines = ["Tổng chi phí: 153 triệu", "Mục tiêu: 250 triệu"]
    items = [item(1, "153 triệu"), item(2, "250 triệu")]
    assert unsupplied(items, lines, source, TODAY) == ["250 triệu"]


@pytest.mark.parametrize(
    "quote,follows",
    [
        ("Quý 2 tăng trưởng tốt (+25% so với quý 1)", True),
        ("Quý 3 giảm nhẹ (-10% so với quý 2)", True),
        ("Quý 4 chiếm 32% doanh thu", True),
        ("Quý 2 tăng 60% so với quý 1", False),
        ("Đạt 750 triệu (tăng 26% so với 2026)", False),
        ("Khách hài lòng 25%", False),
    ],
)
def test_a_change_between_given_amounts_is_no_invention(quote, follows):
    source = (
        "năm 2026: quý 1 120 triệu, quý 2 150 triệu, quý 3 135 triệu, quý 4 190 triệu"
    )
    assert detail_check._is_change(quote, source) is follows


@pytest.mark.parametrize(
    ("ask", "quote", "told"),
    [
        ("nghỉ từ 12/01/2027 đến 14/01/2027", "03 ngày", []),
        ("nghỉ từ ngày 12/01 đến hết ngày 14/01", "(03 ngày)", []),
        ("nghỉ 28/12 - 02/01", "6 ngày", []),
        ("nghỉ từ 12/01/2027 đến 14/01/2027", "05 ngày", ["05 ngày"]),
        ("nghỉ từ 12/01/2027 đến 14/01/2027", "02 ngày", ["02 ngày"]),
        ("thuê phòng 2 đêm từ 12/01/2027 đến 14/01/2027", "02 ngày", []),
        ("nghỉ từ 12/01/2027", "03 ngày", ["03 ngày"]),
        ("nghỉ từ 32/01/2027 đến 14/01/2027", "03 ngày", ["03 ngày"]),
    ],
)
def test_the_length_of_a_given_leave_is_not_made_up(ask, quote, told):
    line = f"Tôi xin nghỉ phép {quote}"
    asked = f"Viết đơn xin nghỉ phép, {ask}"
    assert unsupplied([item(1, quote)], [line], asked, TODAY) == told


@pytest.mark.parametrize(
    ("asked", "told"),
    [
        ("ngày 10/01/2027, giảm 20% trong 3 ngày đầu", []),
        ("ngày 10/01/2027, mở cửa 3 ngày liền", []),
        ("ngày 10/01/2027, giảm 20% trong 2 ngày", ["10/01/2027 - 12/01/2027"]),
        ("ngày 10/01/2027, giảm 20%", ["10/01/2027 - 12/01/2027"]),
        ("ngày 10/01/2027, khuyến mãi trong 3 ngày", []),
        # A term of payment gives no day inside it.
        ("ngày 10/01/2027, trả tiền trong 30 ngày", ["10/01/2027 - 12/01/2027"]),
    ],
)
def test_the_last_of_the_first_days_is_not_made_up(asked, told):
    quote = "10/01/2027 - 12/01/2027"
    source = f"Làm tờ quảng cáo khai trương {asked}"
    assert unsupplied([item(1, quote)], [f"Áp dụng {quote}"], source, TODAY) == told


def test_the_leave_that_is_left_is_another_number():
    asked = "Viết đơn xin nghỉ phép từ 12/01/2027 đến 14/01/2027"
    line = "Số ngày phép còn lại: 03 ngày"
    assert unsupplied([item(1, "03 ngày")], [line], asked, TODAY) == ["03 ngày"]


@pytest.mark.parametrize(
    ("asked", "line", "quote"),
    [
        (
            "Viết thông báo khuyến mãi giảm 20% từ 11/01/2027 đến 17/01/2027",
            "Khách được đổi trả hàng trong vòng 7 ngày kể từ ngày mua.",
            "7 ngày",
        ),
        (
            "Viết đơn nghỉ phép từ 12/01/2027 đến 14/01/2027",
            "Số ngày phép năm còn: 3 ngày",
            "3 ngày",
        ),
        (
            "Viết thông báo khai trương ngày 10/01/2027, giảm 20% trong 3 ngày đầu",
            "Lễ bốc thăm trúng thưởng diễn ra ngày 12/01/2027.",
            "12/01/2027",
        ),
    ],
)
def test_another_term_of_the_same_length_is_still_told(asked, line, quote):
    assert unsupplied([item(1, quote)], [line], asked, TODAY) == [quote]
