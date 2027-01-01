"""ADR-233: the host works out days, weeks and holidays; the model copies them."""

from datetime import date, datetime, timedelta, timezone

import pytest

from src.application.services import stated_details
from src.application.services import vietnam_calendar as calendar
from src.application.services.context_composer import compose_context
from src.application.services.vietnam_calendar import (
    calendar_note,
    from_lunar,
    to_lunar,
    without_countdown,
)

TODAY = date(2026, 12, 27)
IN_THE_FILE = "nếu tệp có ngày 18/4"


@pytest.mark.parametrize(
    "year, day, month",
    [
        (1985, 21, 1),
        (2007, 17, 2),
        (2023, 22, 1),
        (2024, 10, 2),
        (2025, 29, 1),
        (2026, 17, 2),
        (2027, 6, 2),
        (2028, 26, 1),
        (2030, 2, 2),
        (2034, 19, 2),
    ],
)
def test_lunar_new_year_is_the_vietnamese_one(year, day, month):
    """1985, 2007 and 2030 differ from the Chinese calendar."""
    assert from_lunar(1, 1, year) == date(year, month, day)


def test_every_ordinary_lunar_day_comes_back_to_its_solar_date():
    day = date(2000, 1, 1)
    while day < date(2045, 1, 1):
        lunar_day, month, year, leap = to_lunar(day)
        assert leap or from_lunar(lunar_day, month, year) == day
        day += timedelta(days=1)


def test_a_leap_month_is_named():
    assert to_lunar(date(2025, 8, 1)) == (8, 6, 2025, True)


@pytest.mark.parametrize(
    "text", ["Thứ sáu tuần sau là ngày bao nhiêu?", "thu sau tuan sau la ngay may"]
)
def test_next_friday_seen_from_a_sunday(text):
    """The model said 11/1/2027, a Monday."""
    note = calendar_note(text, TODAY)
    assert "Tuần sau: T2 28/12/2026" in note and "T6 1/1/2027" in note


def test_the_lunar_new_year_and_the_days_left():
    """The model said 27/1/2027."""
    note = calendar_note("Tết Nguyên Đán 2027 là ngày nào?", TODAY)
    assert "thứ Bảy 6/2/2027 (còn 41 ngày nữa)" in note


def test_a_date_without_a_year_is_the_next_one():
    assert "thứ Ba 5/1/2027" in calendar_note("họp ngày 5/1", TODAY)
    assert "thứ Ba 5/1/2027" in calendar_note("họp ngày 5 tháng 1", TODAY)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Giải thích lạm phát là gì",
        "mua 1/2 kg thịt",
        "trực 24/7",
        "Viết bài thơ về mùa xuân",
        "chi tiết hợp đồng",
        "ngày 31/2 không có thật",
    ],
)
def test_a_message_about_no_day_gets_nothing(text):
    assert calendar_note(text, TODAY) == ""


def moved(text, request, coming=True):
    moves = calendar.planned_moves([text], request, date(2026, 12, 27), coming)
    return stated_details.move_dates(text, moves, date(2026, 12, 27))


@pytest.mark.parametrize(
    "text, request_text, right",
    [
        (
            "từ thứ Hai tuần tới, ngày 05/01/2027; áp dụng từ 05/01/2027",
            "Thông báo đổi giờ làm việc từ thứ hai tuần sau",
            "từ thứ Hai tuần tới, ngày 28/12/2026; áp dụng từ 28/12/2026",
        ),
        (
            "28/12/2026, 01/01/2026, 03/01/2026",
            "Lịch trực tết từ 28/12 đến 3/1",
            "28/12/2026, 01/01/2027, 03/01/2027",
        ),
        ("ngày 02/01/2026", "Báo cáo từ 1/1/2026 đến 5/1/2026", "ngày 02/01/2026"),
        ("thứ Ba, ngày 29/12/2026", "họp thứ hai", "thứ Ba, ngày 29/12/2026"),
    ],
)
def test_dates_move_to_the_days_the_user_meant(text, request_text, right):
    assert moved(text, request_text) == right


def test_past_days_of_a_notice_are_left_open_unless_given_or_cited():
    today = date(2026, 12, 27)
    text = "Đăng ký từ ngày 20 tháng 12 đến ngày 25 tháng 12 năm 2026."
    assert calendar.open_past_days(text, "khám sáng thứ bảy", today) == (
        "Đăng ký từ ngày ……/…… đến ngày …… tháng …… năm 2026."
    )
    assert calendar.open_past_days(text, "hạn 25/12", today) == text
    cited = "Căn cứ Quyết định số 5 ngày 20/12/2026."
    assert calendar.open_past_days(cited, "", today) == cited


def test_a_file_does_not_count_the_days_from_today():
    text = "Mùng 1 Tết là ngày 6/2/2027 (còn 41 ngày nữa từ thời điểm hiện tại)."
    assert (
        without_countdown(text, "thông báo nghỉ tết") == "Mùng 1 Tết là ngày 6/2/2027."
    )
    assert without_countdown(text, "ghi rõ còn bao nhiêu ngày") == text


def test_the_words_of_the_host_calendar_stay_out_of_a_file():
    text = (
        "Mùng 1 Tết rơi vào ngày 6/2/2027, tức là còn 41 ngày nữa từ thời điểm hiện tại. "
        "Lưu ý rằng tuần bắt đầu từ Thứ Hai theo quy ước của văn phòng."
    )
    shown = "Mùng 1 Tết rơi vào ngày 6/2/2027."
    assert without_countdown(text, "Viết lịch trực tết") == shown


def test_tet_around_the_first_of_january_is_the_solar_new_year():
    """Measured 2026-12-27: this roster was headed "TẾT NGUYÊN ĐÁN 2027"."""
    note = calendar.calendar_note(
        "Viết lịch trực tết từ 28/12 đến 3/1", date(2026, 12, 27)
    )
    assert "1/1/2027: Tết Dương lịch" in note and "Nguyên Đán" not in note
    lunar = calendar.calendar_note("Viết thông báo nghỉ tết", date(2026, 12, 27))
    assert "Nguyên Đán" in lunar


@pytest.mark.parametrize(
    "text,lines",
    [
        (
            "Viết lịch trực từ 30/12 đến 5/1",
            ["thứ Tư 30/12/2026", "thứ Ba 5/1/2027"],
        ),
        (
            "Kế hoạch du lịch 3 ngày từ 8/1",
            ["3 ngày: từ thứ Sáu 8/1/2027 đến hết Chủ nhật 10/1/2027"],
        ),
        ("Trộn từ 1/2 đến 3/4 cốc bột", []),
        ("Giảm từ 1/2 số lượng", []),
    ],
)
def test_a_span_of_dates_is_worked_out(text, lines):
    """Measured 2026-12-27: the host's calendar did not see the dates of a span."""
    note = calendar.calendar_note(text, date(2026, 12, 27))
    assert all(line in note for line in lines)
    assert bool(note) is bool(lines)


@pytest.mark.parametrize(
    "text, right",
    [
        ("họp phụ huynh ngày 28/12", date(2026, 12, 28)),
        ("biên bản họp ngày 16/11", date(2026, 11, 16)),
        ("họp ngày 5/1", date(2027, 1, 5)),
        ("khai giảng ngày 5/9", date(2027, 9, 5)),
        ("họp ngày 28/12/2027", date(2027, 12, 28)),
    ],
)
def test_a_day_just_gone_is_not_next_year(text, right):
    assert calendar.stated_dates(calendar.fold(text), date(2026, 12, 30)) == [right]
    january = calendar.stated_dates(calendar.fold("họp ngày 28/12"), date(2027, 1, 3))
    assert january == [date(2026, 12, 28)]


def test_a_mended_weekday_keeps_its_capital():
    from src.application.services.stated_details import right_weekdays

    wrong = "thứ Hai, ngày 09 tháng 02 năm 2027"
    assert right_weekdays(wrong, "thông báo nghỉ Tết").startswith("thứ Ba, ngày 09")


def test_days_around_tet_are_read_in_the_lunar_calendar():
    """ "Nghỉ Tết từ 28 đến mùng 5" became 28/2 to 5/3 in a notice (measured 2026-12-31)."""
    from src.application.services.vietnam_calendar import lunar_days

    today = date(2026, 12, 31)
    wanted = [date(2027, 2, 4), date(2027, 2, 10)]
    for said in ("tiem nghi tet tu 28 den mung 5", "nghi tu 28 tet den mung 5 tet"):
        assert [day for _, day in lunar_days(said, today)] == wanted
    text = calendar_note("nghỉ Tết từ 28 đến mùng 5", today)
    assert "4/2/2027" in text and "ngày ngay sau mùng 5 Tết = thứ Năm 11/2/2027" in text
    # During the holiday "mùng 5" is still that of this year.
    assert lunar_days("nghi tet den mung 5", date(2027, 2, 8))[0][1] == wanted[1]
    assert lunar_days("gio ong 15/3 am lich", today)[0][1] == date(2027, 4, 21)
    for other in ("mong 2 thang 9", "tong 28 cai banh truoc tet", "hop ngay 28 den 30"):
        assert lunar_days(other, today) == []
    # The last month of the year before 2025 had 29 days.
    assert lunar_days("nghi tu 30 tet", date(2024, 12, 1)) == []


@pytest.mark.parametrize(
    "text",
    [
        "đêm thứ sáu 17 ai trực kho",
        "thứ sáu, ngày 17 ai trực",
        "dem thu sau 17 ai truc",
    ],
)
def test_a_weekday_and_a_number_that_do_not_meet_are_looked_for_in_the_file(text):
    """The host said 18/12/2026, and the answer was that the April roster lacks it."""
    note = calendar_note(text, date(2026, 12, 14), True)
    assert "ngày 17 vào thứ Sáu" in note and "2026" not in note


def test_a_weekday_with_its_day_of_the_month_is_that_day():
    today = date(2026, 12, 14)
    assert "= thứ Sáu 11/12/2026" in calendar_note("thứ sáu ngày 11 ai trực", today)
    assert "= thứ Sáu 1/1/2027" in calendar_note("thứ sáu, ngày 1", today)
    assert "= thứ" not in calendar_note("thứ sáu ngày 17", today)
    note = calendar_note("thứ sáu ngày 11 ai trực", today, True)
    assert "lấy theo tệp; tệp không có thì là thứ Sáu 11/12/2026" in note
    # Without a file, a bare number may count something.
    assert "= thứ Sáu 18/12/2026" in calendar_note("thứ sáu 3 lớp đi tham quan", today)


@pytest.mark.parametrize(
    "text",
    ["họp thứ sáu 17h", "họp thứ sáu 17 giờ", "họp thứ sáu 18", "họp thứ sáu 9:30"],
)
def test_an_hour_or_the_right_number_keeps_the_day(text):
    assert "= thứ Sáu 18/12/2026" in calendar_note(text, date(2026, 12, 14))


def test_a_turn_with_files_lets_the_file_say_the_year():
    asked, today = "đêm 18/4 ai trực", date(2026, 12, 14)
    assert IN_THE_FILE not in calendar_note(asked, today)
    assert IN_THE_FILE in calendar_note(asked, today, True)
    assert IN_THE_FILE not in calendar_note("đêm 18/4/2026 ai trực", today, True)
    assert calendar_note("tóm tắt tệp này", today, True) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, said", [("file.read_range", True), ("doc.create_docx", False)]
)
async def test_only_a_file_read_before_the_first_step_says_so(tool, said):
    """A later step may not change the user's message: the server would read it all again."""

    async def count(messages):
        return sum(len(str(item)) for item in messages) // 4

    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": tool, "arguments": "{}"},
    }
    rows = [
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "content": "18/04/2026", "tool_call_id": "c1"},
    ]
    result = await compose_context(
        [{"role": "user", "content": "đêm 18/4 ai trực"}, *rows],
        count_tokens=count,
        preset="fast",
        now=datetime(2026, 12, 14, 3, tzinfo=timezone.utc),
        turn_rows=1 + len(rows),
    )
    sent = next(m["content"] for m in result[0] if m["role"] == "user")
    assert "18/4/2027" in sent and (IN_THE_FILE in sent) == said


def test_a_spelled_date_keeps_the_year_it_gives():
    """ "ngày 05 tháng 3 năm 2026" became 5/3/2027, the next one (seen 2026-12-31)."""
    today = date(2026, 12, 31)
    for said in ("ngày 05 tháng 3 năm 2026", "ngày 5 tháng 3/2026"):
        assert calendar.stated_dates(calendar.fold(said), today) == [date(2026, 3, 5)]
    other = calendar.stated_dates(calendar.fold("ngày 5 tháng 3 năm 20261"), today)
    assert other == [date(2027, 3, 5)]
