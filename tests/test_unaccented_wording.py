"""Check files planned from an unaccented request, false committees and dates (ADR-203 §33)."""

import zipfile
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from src.application.services import (
    document_templates,
    plan_review,
    plan_wording,
    stated_details,
)
from tests.test_document_tools import needs_sandbox, template_answer
from tests.test_plan_review import ASK, Plans, create

TODAY = date(2026, 12, 26)
WATER = "tao file word thong bao cat nuoc khu pho 3 tu 8 gio den 11 gio chu nhat"

FEE = "Thông báo nộp phí chung cư trước 17 giờ ngày 5/1"


@pytest.mark.parametrize(
    "request_text,argument,wrong",
    [
        # Live 2026-12-26, four wordings of the same request.
        (ASK, "Thông báo hợp tác lúc 19 giờ thứ Bảy", True),
        (ASK, "THÔNG BÁO VỀ BUỔI HỌP TOÁN DAN PHỐ\nĐại diện các tổ dân phố", True),
        (ASK, "Tạo văn bản thông báo họp to dân phố", True),
        (ASK, "Thông báo họp tổng dân phố lúc 19 giờ thứ Bảy", True),
        (ASK, "Thông báo họp tổ dân phố lúc 19 giờ thứ Bảy", False),
        ("tao file word noi quy phong tap gym", "Quy định phong trào tập gym", True),
        # The hour became the number of the group.
        (ASK, "Thông báo họp tổ dân phố số 19 lúc 19 giờ thứ Bảy", True),
        (ASK, "Thông báo họp tổ dân phố 19 giờ thứ Bảy", False),
        (WATER, "Thông báo cắt nước khu phố 3 từ 8 giờ đến 11 giờ chủ nhật", False),
        (
            "lap bang excel chi phi dam cuoi gom 3 dong",
            "Bảng chi phí đám cưới 3 dòng",
            False,
        ),
        ("lap bang excel chi phi dam cuoi gom 3 dong", "Chi phí phát sinh", True),
        # A short follow-up, another language and an accented request keep the wording.
        ("tao file word di", "Nội quy chung cư", False),
        ("Create a Word file about green tea farms", "Trà xanh", False),
        ("Tạo file word thông báo họp tổ dân phố", "Thông báo hợp tác", False),
    ],
)
def test_a_wrong_wording_is_found(request_text, argument, wrong):
    assert plan_review.reworded_wrongly(request_text, argument) is wrong


def test_the_users_line_is_read_with_its_office_words():
    assert plan_review.read_words("Viet thong bao Hop to dan pho\ncho ong Nam") == (
        "Viet thông báo họp tổ dân phố\ncho ong Nam"
    )
    assert plan_review.read_words("tao file excel thu chi to dan pho 4 dong") == (
        "tao file excel thu chi tổ dân phố 4 dòng"
    )
    text = "Thông báo họp tổ dân phố\nlúc 19 giờ"
    assert plan_review.read_words(text) == text


@pytest.mark.parametrize(
    "request_text,text,right",
    [
        (ASK, "HỌP TOÁN DAN PHỐ, họp toàn dân phố", "HỌP TỔ DÂN PHỐ, họp tổ dân phố"),
        (ASK, "Hợp Tổ dân phố", "Họp Tổ dân phố"),
        (
            "soan thu moi hop phu huynh",
            "THƯ MỚI HỌP PHỤ HUYNH",
            "THƯ MỜI HỌP PHỤ HUYNH",
        ),
        ("soan thu moi hop phu huynh", "Thư mới họp", "Thư mời họp"),
        ("soan thu moi hop phu huynh", "Thu_moi_hop.docx", "Thu_moi_hop.docx"),
        ("Tạo thư về toàn dân phố", "toàn dân phố", "toàn dân phố"),
    ],
)
def test_office_words_get_their_accents(request_text, text, right):
    assert plan_review.right_accents(text, request_text) == right


@pytest.mark.parametrize(
    "text,right",
    [
        # Live 2026-12-26.
        ("Ủy ban nhân dân tổ dân phố", "Tổ dân phố"),
        (
            "Căn cứ kế hoạch của Đảng ủy - Ủy ban nhân dân tổ dân phố, UBND tổ dân phố",
            "Căn cứ kế hoạch của Tổ dân phố, Tổ dân phố",
        ),
        ("ỦY BAN NHÂN DÂN KHU PHỐ 3", "KHU PHỐ 3"),
        ("Ủy ban nhân dân phường và tổ dân phố", None),
        ("UBND xã, thôn", None),
    ],
)
def test_a_group_without_a_committee_stands_for_itself(text, right):
    assert plan_wording.without_false_committee(text, ASK) == (right or text)
    own = "tao thong bao cua uy ban nhan dan to dan pho, UBND khu phố"
    assert plan_wording.without_false_committee(text, own) == text


def test_word_text_has_no_markdown_marks():
    clean = plan_wording.without_markdown
    assert (
        clean("**Thời gian:** 19 giờ, **Thứ Bảy**", ASK) == "Thời gian: 19 giờ, Thứ Bảy"
    )
    assert clean("Hạnh phúc\n\n---\n\nSố: 45", ASK) == "Hạnh phúc\n\nSố: 45"
    assert clean("2 ** 3 ** 4 và ***", ASK) == "2 ** 3 ** 4 và ***"
    assert clean("**in đậm**", "giải thích dấu ** trong Markdown") == "**in đậm**"


def document(*texts):
    """A decoded Word plan with these paragraphs."""
    return {
        "title": "Thông báo",
        "blocks": [{"type": "paragraph", "text": text} for text in texts],
    }


@pytest.mark.parametrize(
    "last,dropped",
    [
        # Live 2026-12-26: it speaks to the user, not to the residents.
        (
            "Lưu ý: Vui lòng kiểm tra lại ngày tháng và giờ nộp phí trên thông báo gốc để "
            "đảm bảo chính xác.",
            True,
        ),
        ("Vui lòng kiểm tra lại thông tin trước khi phát hành.", True),
        ("Vui lòng kiểm tra lại thông tin cá nhân trước khi nộp.", False),
        ("Vui lòng kiểm tra van nước trước khi ra khỏi nhà.", False),
        ("Trân trọng cảm ơn.", False),
    ],
)
def test_a_closing_request_to_check_the_file_is_dropped(last, dropped):
    kept = plan_review.without_remark(document("Thông báo", "Nộp phí", last))
    assert (kept is not None) is dropped


@pytest.mark.parametrize(
    "text,request_text,right",
    [
        # Live 2026-12-26: the 28th is a Monday.
        ("Chủ nhật, ngày 28/12/2026", WATER, "Chủ nhật, ngày 27/12/2026"),
        (
            "ngày 28 tháng 12 năm 2026 (Chủ nhật)",
            WATER,
            "ngày 27 tháng 12 năm 2026 (Chủ nhật)",
        ),
        ("Chủ nhật, ngày 01/01/2027", WATER, "Chủ nhật, ngày 03/01/2027"),
        ("Chủ nhật, ngày 26/12/2026", WATER, "Chủ nhật, ngày 27/12/2026"),
        ("Chủ nhật, ngày 27/12/2026", WATER, None),
        ("Thứ Hai, ngày 28/12/2026", WATER, None),
        # The user gave a date, or no day.
        ("Chủ nhật, ngày 28/12/2026", "thông báo chủ nhật 28/12", None),
        ("Chủ nhật, ngày 28/12/2026", "thông báo cắt nước", None),
    ],
)
def test_a_date_moves_to_the_day_the_user_named(text, request_text, right):
    moves = stated_details.moved_dates([text], request_text, TODAY)
    assert stated_details.move_dates(text, moves, TODAY) == (right or text)


def test_a_moved_date_moves_everywhere_but_not_the_date_of_issue():
    moves = {date(2026, 12, 28): date(2026, 12, 27), TODAY: date(2026, 12, 27)}
    move = stated_details.move_dates
    assert move("Ngày 28/12/2026", moves, TODAY) == "Ngày 27/12/2026"
    assert move("Hà Nội, ngày 26/12/2026", moves, TODAY) == "Hà Nội, ngày 26/12/2026"


@pytest.mark.parametrize(
    "text,request_text,coming,right",
    [
        # Live 2026-12-26: "5/1" of a notice is next January.
        ("trước 17 giờ ngày 05/01/2026", FEE, True, "trước 17 giờ ngày 05/01/2027"),
        ("ngày 5 tháng 1 năm 2026", FEE, True, "ngày 5 tháng 1 năm 2027"),
        ("ngày 05/01/2027", FEE, True, None),
        ("Biên bản họp ngày 05/01/2026", FEE, False, None),
        ("ngày 05/01/2026", f"{FEE}/2026", True, None),
        ("Luật ngày 15/10/2020", FEE, True, None),
        # A founding day and a month just closed are facts.
        ("Thành lập ngày 15/01/2017", "Thư mời lễ kỷ niệm ngày 15/1", True, None),
        ("Lễ kỷ niệm 15/01/2026", "Thư mời ngày 15/1", True, "Lễ kỷ niệm 15/01/2027"),
        ("Thu từ 1/11/2026", "Thông báo kết quả thu quỹ từ 1/11", True, None),
        ("Mất điện 24/12/2026", "Thông báo xin lỗi mất điện 24/12", True, None),
        (
            "từ 20/12/2026 đến 05/01/2026",
            "Thông báo sửa đường từ 20/12 đến 5/1",
            True,
            "từ 20/12/2026 đến 05/01/2027",
        ),
        (
            "Lễ tổng kết 20/08/2026",
            "Viết thư mời dự lễ tổng kết trại hè 20/8",
            True,
            "Lễ tổng kết 20/08/2027",
        ),
        (
            "Họp tổng kết 5/1/2026",
            "Thông báo họp tổng kết 5/1",
            True,
            "Họp tổng kết 5/1/2027",
        ),
        (
            "Lễ cưới 18/07/2026",
            "Viết thiệp mời cưới ngày 18/7",
            True,
            "Lễ cưới 18/07/2027",
        ),
        (
            "Khai giảng 25/06/2026, bế giảng 05/07/2026",
            "Thông báo lớp hè, khai giảng 25/6, bế giảng 5/7",
            True,
            "Khai giảng 25/06/2027, bế giảng 05/07/2027",
        ),
    ],
)
def test_a_day_without_a_year_is_the_coming_one(text, request_text, coming, right):
    moves = stated_details.moved_dates([text], request_text, TODAY, coming)
    assert stated_details.move_dates(text, moves, TODAY) == (right or text)


def test_the_month_and_the_file_name_follow_a_moved_date():
    moves = {date(2026, 1, 5): date(2027, 1, 5)}
    move = stated_details.move_dates
    assert move("kỳ tháng 1/2026, tháng 2/2026", moves, TODAY) == (
        "kỳ tháng 1/2027, tháng 2/2026"
    )
    assert (
        move("Thong_bao_05_01_2026.docx", moves, TODAY) == "Thong_bao_05_01_2027.docx"
    )


RUBBISH = "tao file word thong bao thu tien rac thang 1 cua to dan pho 5"


@pytest.mark.parametrize(
    "text,request_text,right",
    [
        # Live 2026-12-26: written in December, the month is next year's.
        ("thu tiền rác tháng 1 năm 2026", RUBBISH, "thu tiền rác tháng 1 năm 2027"),
        ("Thong_bao_thang_1_2026.docx", RUBBISH, "Thong_bao_thang_1_2027.docx"),
        ("Từ ngày 01/01/2026", RUBBISH, "Từ ngày 01/01/2027"),
        ("tháng 1/2027, tháng 2/2026, tháng 1/2015", RUBBISH, None),
        ("tháng 1 năm 2026", f"{RUBBISH} nam 2026", None),
        ("tháng 12/2026", "thông báo thu phí tháng 12", None),
        ("tháng 11/2026", "thông báo kết quả thu quỹ tháng 11", None),
        ("tháng 11/2026", "thông báo hộ chưa đóng quỹ tháng 11", None),
        (
            "từ tháng 5/2026 đến tháng 7/2026",
            "thông báo lớp hè từ tháng 5 đến tháng 7",
            "từ tháng 5/2027 đến tháng 7/2027",
        ),
        ("ngày 05/01/2026", FEE, None),
    ],
)
def test_a_month_without_a_year_is_the_coming_one(text, request_text, right):
    assert stated_details.coming_months(text, request_text, TODAY) == (right or text)


@pytest.mark.parametrize(
    "text,source,right",
    [
        # Live 2026-12-26: people would have paid into it.
        (
            "Số tài khoản 123456789012 của Ban quản lý",
            RUBBISH,
            "Số tài khoản ……………… của Ban quản lý",
        ),
        ("Hotline: 0905.123.456", RUBBISH, "Hotline: ………………"),
        ("SĐT 0905 123 456", "liên hệ 0905123456", None),
        ("STK: 1903 4567 8901", "chuyển vào 190345678901", None),
        ("Điện thoại: 114", RUBBISH, None),
        ("Mã số 123456789012", RUBBISH, None),
    ],
)
def test_an_account_or_phone_number_nobody_gave_is_open(text, source, right):
    shown = plan_wording.without_invented_contact(text, source)
    assert shown == (right or text)
    assert bool(plan_wording.open_labels(shown)) is bool(right)


def test_amounts_nobody_gave_are_named():
    texts = ["Hộ 1-2 người: 15.000đ/hộ", "Phí 200.000 đồng", "Năm 2026, mã 45000"]
    found = plan_wording.invented_amounts(texts, "thu phí 200 nghìn")
    assert found == ["15.000"]


@pytest.mark.parametrize(
    "text,right",
    [
        # Live 2026-12-26, in the middle of the notice.
        (
            "Lưu ý: Họp lúc 19 giờ thứ Bảy. Tuy nhiên, ngày tháng cụ thể của tháng 12 năm "
            "2026 cần được kiểm tra lại để đảm bảo chính xác trước khi gửi thông báo.",
            "Lưu ý: Họp lúc 19 giờ thứ Bảy.",
        ),
        ("Ngày họp cần được xác nhận lại trước khi phát hành.", ""),
        ("Cần kiểm tra số điện thoại cụ thể của Ban Quản lý", "………………"),
        ("Hàng hóa cần được kiểm tra lại trước khi gửi cho khách.", None),
        ("Mọi thông tin cần được bảo mật. Xin cảm ơn.", None),
        ("Cần kiểm tra van nước", None),
    ],
)
def test_a_doubt_of_the_planner_is_dropped(text, right):
    expected = text if right is None else right
    assert plan_wording.without_doubts(text, ASK) == expected
    asked = f"{ASK}, ngay hop can kiem tra lai"
    assert plan_wording.without_doubts(text, asked) == text


@pytest.mark.parametrize(
    "text,right",
    [
        ("Ngày: Thứ Bảy (cụ thể ngày tháng cần xác nhận lại).", "Ngày: Thứ Bảy ……."),
        ("Thứ Bảy (cụ thể ngày: cần kiểm tra lịch chính xác)", "Thứ Bảy ……"),
        (
            "Địa điểm: Nhà văn hóa (hoặc địa điểm cụ thể cần điền).",
            "Địa điểm: Nhà văn hóa …….",
        ),
        ("Giờ học (giờ cần xác nhận với giáo viên)", None),
        ("Thư viện (thời gian mở cửa: 8 giờ)", None),
    ],
)
def test_a_bracketed_doubt_is_an_open_place(text, right):
    assert plan_wording.without_asides(text, ASK) == (right or text)


@needs_sandbox
@pytest.mark.asyncio
async def test_a_paragraph_of_doubt_leaves_the_file(tmp_path):
    doubt = "Ngày họp cần được xác nhận lại trước khi phát hành."
    planner = Plans(document("Họp lúc 19 giờ thứ Bảy.", doubt, "Trân trọng."))
    outcome = await create(tmp_path, planner, "docx", ASK, "Thông báo họp tổ dân phố")
    assert outcome.state == "done"
    (path,) = [path for path in tmp_path.rglob("*") if zipfile.is_zipfile(path)]
    with zipfile.ZipFile(path) as saved:
        page = saved.read("word/document.xml").decode()
    assert "19 giờ thứ Bảy" in page and "Trân trọng" in page
    assert "xác nhận lại" not in page


def test_a_remark_to_fill_in_is_dropped_on_any_line():
    remark = (
        "*Lưu ý: Vui lòng điền chính xác ngày và giờ vào các chỗ trống trên trước khi phát "
        "hành văn bản.*"
    )
    kept = plan_review.without_remark(document("I. Thời gian", remark, "II. Địa điểm"))
    assert [b["text"] for b in kept["blocks"]] == ["I. Thời gian", "II. Địa điểm"]


def test_a_template_gets_the_same_mends():
    template = document_templates.library()["thong-bao"]
    raw = {
        "title": "Thông báo",
        "trich_yeu": "Về việc cắt nước",
        "mo_dau": ["Ủy ban nhân dân khu phố 3 thông báo."],
        "noi_dung": [
            {"heading": "", "paragraphs": ["Từ 8 giờ, Chủ nhật, ngày 28/12/2026."]}
        ],
    }
    values, _, _ = document_templates.clean_values(template, raw, WATER, TODAY)
    page = "\n".join(plan_wording.all_texts(values))
    assert "Khu phố 3 thông báo" in page and "27/12/2026" in page


@needs_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ask,argument,own,misread",
    [
        (ASK, "Thông báo hợp tác lúc 19 giờ thứ Bảy", True, True),
        (ASK, "Thông báo họp tổ dân phố lúc 19 giờ thứ Bảy", True, False),
        # Two files in one message: the wording of one leaves out the other.
        (f"{ASK} va file excel chi phi lien hoan", "Chi phí liên hoan", False, False),
    ],
)
async def test_the_file_is_planned_from_the_users_own_line(
    tmp_path, ask, argument, own, misread
):
    planner = Plans(
        document("Họp lúc 19 giờ thứ Bảy."), document("Họp lúc 19 giờ thứ Bảy.")
    )
    outcome = await create(tmp_path, planner, "docx", ask, argument)
    assert outcome.state == "done"
    said = "soạn đúng theo câu của người dùng" in outcome.evidence.decode()
    assert said is misread
    task = planner.calls[0]["messages"][-1]["content"]
    request = task.split("User request:\n", 1)[1].split("\n\n", 1)[0]
    assert (
        ("họp tổ dân phố" in request and "hợp tác" not in task)
        if own
        else (request == argument)
    )


@needs_sandbox
@pytest.mark.asyncio
async def test_a_workbook_keeps_the_columns_of_the_wording(tmp_path, monkeypatch):
    async def no_cost_list(tools, call):
        """Another kind of sheet than a cost list (ADR-233 §2.5)."""

    monkeypatch.setattr("apps.harness.document_tools.cost_plan", no_cost_list)
    monkeypatch.setattr("apps.harness.sheet_files.templated_sheet", no_cost_list)
    plan = {
        "title": "Thu chi",
        "sheets": [{"name": "Chi", "header": True, "rows": [["Ngày"], ["1"]]}],
    }
    planner = Plans(plan)
    ask = "tao file excel theo doi thu chi to dan pho 4 dong"
    wording = "Thu chi của một gia đình, cột: Ngày"
    outcome = await create(tmp_path, planner, "xlsx", ask, wording)
    assert outcome.state == "done"
    task = planner.calls[0]["messages"][-1]["content"]
    assert f"User request:\n{wording}" in task
    assert "theo dõi thu chi tổ dân phố 4 dòng" in task.split("misread this line")[1]
    assert "soạn đúng theo câu của người dùng" in outcome.evidence.decode()


@pytest.mark.parametrize(
    "request_text,note",
    [
        (ASK, " (thứ bảy, ngày 26/12/2026)"),
        (WATER, " (chủ nhật, ngày 27/12/2026)"),
        (f"{ASK} tuan sau", ""),
        (f"{ASK} 2/1", ""),
        ("thong bao hop tu thu hai den thu sau", ""),
        ("thong bao hop to dan pho", ""),
    ],
)
def test_the_planner_gets_the_date_of_the_day(request_text, note):
    assert stated_details.day_note(request_text, TODAY).lower() == note


def test_a_table_of_things_left_to_do_is_dropped():
    heading = {"type": "heading", "level": 2, "text": "Danh mục cần kiểm tra"}
    todo = {
        "type": "table",
        "header": ["STT", "Nội dung cần kiểm tra", "Trạng thái"],
        "rows": [
            ["1", "Ngày họp", "Cần xác nhận lại"],
            ["2", "Địa điểm", "Cần điền vào"],
        ],
    }
    normal = {
        "type": "table",
        "header": ["STT", "Hộ", "Ghi chú"],
        "rows": [["1", "A", "Đã nộp"], ["2", "B", "Cần bổ sung"]],
    }
    text = {"type": "paragraph", "text": "Trân trọng."}
    drop = plan_wording.without_author_blocks
    assert drop([text, heading, todo], ASK) == [text]
    assert drop([heading, normal, text], ASK) == [heading, normal, text]
    assert drop([heading, todo], "tao bang kiem tra ho so") == [heading, todo]


@needs_sandbox
@pytest.mark.asyncio
async def test_a_template_answer_names_the_users_line(tmp_path):
    ask = "viet file word quyet dinh thanh lap to tu quan khu pho 3"
    # Live 2026-12-26: the wording named another group, and so did the answer.
    wording = "Quyết định thành lập Tổ công tác Quận Phú Nhuận"
    # The empty form lost the group's name, so it is asked for once more (ADR-233).
    planner = Plans(template_answer("quyet-dinh"), template_answer("quyet-dinh"))
    outcome = await create(tmp_path, planner, "docx", ask, wording)
    assert outcome.state == "done"
    evidence = outcome.evidence.decode()
    assert "kho mẫu văn bản" in evidence
    assert (
        "soạn đúng theo câu của người dùng" in evidence and "Phú Nhuận" not in evidence
    )
    assert "Phú Nhuận" not in planner.calls[0]["messages"][-1]["content"]


@needs_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize("month,told", [("1/2026", True), ("1/2027", False)])
async def test_the_answer_is_told_about_a_mended_date(tmp_path, month, told):
    wording = f"Thông báo thu tiền rác tháng {month} của tổ dân phố 5"
    planner = Plans(document(f"Thu tiền rác tháng {month}."))
    now = datetime.combine(TODAY, time(9), ZoneInfo("Asia/Ho_Chi_Minh"))
    outcome = await create(tmp_path, planner, "docx", RUBBISH, wording, now)
    assert outcome.state == "done"
    evidence = outcome.evidence.decode()
    assert ("không khớp lời người dùng nên host đã sửa" in evidence) is told
    assert "tháng 1/2026" not in evidence and "tháng 1/2027" in evidence
