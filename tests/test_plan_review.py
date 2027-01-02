"""Check the host review of valid plans: wrong formulas, lost details, open places (ADR-203 §30)."""

import json
from datetime import date
from uuid import uuid4

import pytest

from apps.harness import document_tools
from src.application.services import (
    document_templates,
    plan_review,
    stated_details,
)
from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_document_tools import (
    FakeOffice,
    Planner,
    conversation,
    needs_sandbox,
    tools_for,
)
from apps.harness.chat_tools import ToolCall

TITLES = ["STT", "Mục chi phí", "Đơn giá", "Số lượng", "Thành tiền"]
ASK = "viet file word thong bao hop to dan pho luc 19 gio thu bay"


def workbook(*formulas, titles=TITLES, total="=SUM(E2:E3)"):
    """A decoded workbook plan with one line total formula per row."""
    rows = [titles]
    for number, formula in enumerate(formulas, 1):
        rows.append([number, "Hoa tươi", None, None, formula])
    if total is not None:
        rows.append(["Tổng", None, None, None, total])
    return {
        "title": "Chi phí",
        "sheets": [{"name": "Chi", "header": True, "rows": rows}],
    }


def faults(plan):
    """The faults of a decoded workbook plan as (cell, reads, why)."""
    found = plan_review.formula_faults(validate_plan("xlsx", plan))
    return [(fault.cell, fault.reads, fault.why) for fault in found]


@pytest.mark.parametrize(
    "formula,expected",
    [
        # Live 2026-12-25: quantity times an empty column, wrapped so it always shows 0.
        ("=IFERROR(D2*F2, 0)", [("E2", "F2", "empty")]),
        ({"formula": "=D2*F2"}, [("E2", "F2", "empty")]),
        ("=B2*C2", [("E2", "B2", "text")]),
        ("=E2*C2", [("E2", "E2", "self")]),
        ("=A2*C2", [("E2", "A × C", "product")]),
        ("=C2*D2", []),
        ("=ROUND($D2*$C2, 0)", []),
        ('=IF(B2="", 0, C2*D2)', []),
        ("=Chi!C2*Chi!D2", []),
        (None, []),
        ("= ghi chú", []),
    ],
)
def test_a_formula_that_reads_the_wrong_cells_is_found(formula, expected):
    assert faults(workbook(formula, "=C3*D3")) == expected


def test_a_total_over_its_own_cell_or_an_empty_column_is_found():
    assert faults(workbook("=C2*D2", "=C3*D3", total="=SUM(E2:E4)")) == [
        ("E4", "E2:E4", "self")
    ]
    assert faults(workbook("=C2*D2", "=C3*D3", total="=SUM(G2:G3)")) == [
        ("E4", "G2:G3", "empty")
    ]


def test_a_formula_on_another_sheet_is_checked_against_that_sheet():
    plan = workbook("=C2*D2", "=C3*D3")
    plan["sheets"].append(
        {"name": "Tổng hợp", "rows": [["Tổng", "='Chi'!E4"], ["Khác", "=Chi!H2"]]}
    )
    assert faults(plan) == [("B2", "H2", "empty")]


def test_a_line_total_is_mended_and_keeps_its_style():
    decoded = workbook({"formula": "=D2*F2", "bold": True}, "=D3*F3")
    plan = validate_plan("xlsx", decoded)
    mended = plan_review.mend_products(decoded, plan, plan_review.formula_faults(plan))
    rows = mended["sheets"][0]["rows"]
    assert rows[1][4] == {"formula": "=C2*D2", "bold": True}
    assert rows[2][4] == {"formula": "=C3*D3"}
    assert rows[3][4] == "=SUM(E2:E3)" and faults(mended) == []
    assert decoded["sheets"][0]["rows"][1][4]["formula"] == "=D2*F2"


@pytest.mark.parametrize(
    "titles",
    [
        ["STT", "Mục", "Đơn giá", "Giảm giá", "Thành tiền"],
        ["STT", "Đơn giá nhập", "Đơn giá bán", "Số lượng", "Thành tiền"],
        ["STT", "Mục", "Đơn giá", "Số lượng", "Tỷ lệ"],
    ],
)
def test_an_unclear_table_is_not_mended(titles):
    decoded = workbook("=D2*F2", titles=titles)
    plan = validate_plan("xlsx", decoded)
    found = plan_review.formula_faults(plan)
    assert found and plan_review.mend_products(decoded, plan, found) is None


@pytest.mark.parametrize(
    "request_text,missing",
    [
        (ASK, ["19 giờ", "thứ bảy"]),
        (
            "Thông báo họp lúc 19h30 thứ Bảy ngày 27/12, gọi 0912 345 678, phí 200.000 đồng",
            ["19 giờ 30", "thứ bảy", "ngày 27/12", "0912 345 678", "200.000"],
        ),
        ("Họp 7 giờ tối chủ nhật", ["7 giờ tối", "chủ nhật"]),
        ("Mở từ 7 rưỡi đến 17 giờ", ["7 giờ 30", "17 giờ"]),
        ("Mua 7 rưỡi triệu", []),
        ("Nghỉ từ 25/12/2026 đến ngày 3 tháng 1", ["ngày 25/12/2026", "ngày 3/1"]),
        ("hop luc 19 gio 25/12", ["19 giờ", "ngày 25/12"]),
        # Not details of the file: a year, a size, a length of time, a phrase, an order.
        ("bao cao doanh thu nam 2026 gom 3 dong", []),
        ("Báo cáo năm 2026 dài 2 trang", []),
        ("Nội quy: làm 8 giờ mỗi ngày, mở 24/7, nghỉ 1/2 ngày, lần thứ ba", []),
        ("Tóm tắt trong 2 giờ học", []),
        ("Biên bản số KH-73915 ở phòng 1204", []),
    ],
)
def test_details_the_file_lacks_are_named(request_text, missing):
    assert plan_review.missing_details(request_text, ["Bắt đầu lúc [Giờ]."]) == missing
    assert plan_review.missing_details(request_text, [request_text]) == []


@pytest.mark.parametrize(
    "ask,page",
    [
        ("họp 7 giờ tối", "Thời gian: 19:00"),
        ("họp 19h", "19 giờ 00 phút"),
        ("hop thu bay", "Thứ Bảy"),
        ("hop thu bay", "Thứ: Bảy tuần này"),
        ("nộp ngày 5/1", "ngày 05 tháng 01 năm 2027"),
        ("phí 2 triệu", "2.000.000 đồng"),
        ("gọi 0912345678", "ĐT: 0912.345.678"),
    ],
)
def test_the_same_detail_in_another_form_is_not_missing(ask, page):
    assert plan_review.missing_details(ask, [page]) == []


def test_a_time_in_the_other_half_of_the_day_is_missing():
    assert plan_review.missing_details("họp 7 giờ tối", ["7 giờ sáng"]) == ["7 giờ tối"]
    assert plan_review.missing_details("họp 7 giờ tối", ["lúc 7 giờ"]) == ["7 giờ tối"]
    assert plan_review.missing_details("họp 7 giờ", ["7 giờ sáng"]) == []
    assert plan_review.missing_details("họp 7 giờ sáng", ["lúc 07:00"]) == []
    assert plan_review.missing_details("họp 7 giờ", ["19 giờ"]) == []


MEETING = "soan file word thu moi hop phu huynh 7 gio 30 toi thu sau ngay 8/1"


@pytest.mark.parametrize(
    "value,rest",
    [
        ("7 giờ 30 phút tối, thứ Sáu, ngày 8/1/2027", ""),
        ("19 giờ 30, ngày 08 tháng 01 năm 2027", ""),
        ("19h30 thứ Sáu ngày 8/1 tại hội trường", "tai hoi truong"),
        ("7 giờ 30 sáng ngày 8/1/2027", None),
        ("19 giờ 45 ngày 8/1/2027", None),
        ("19 giờ 30 ngày 9/1/2027", None),
        ("19 giờ 30 ngày 8/1/2029", None),
        ("19 giờ 30 thứ Bảy ngày 8/1/2027", None),
        ("Hội trường A", None),
    ],
)
def test_a_moment_the_user_gave_is_known_in_another_form(value, rest):
    today = date(2026, 12, 25)
    assert stated_details.stated_moment(value, MEETING, today) == rest


def test_a_template_keeps_the_given_time():
    """Live 2026-12-25: "Thời gian" of an invitation stayed dotted because of the year."""
    template = document_templates.choose_template(MEETING)
    raw = {"thoi_gian": "19 giờ 30 phút, thứ Sáu ngày 08/01/2027"}
    values, _, dropped = document_templates.clean_values(
        template, raw, MEETING, date(2026, 12, 25)
    )
    assert values["thoi_gian"] == raw["thoi_gian"] and dropped == []
    # Invented words around the moment, or another day: the host writes the user's own.
    for wrong in (
        "7 giờ 30 phút tối, thứ Bảy, ngày 8 tháng 1",
        "7 giờ 30 phút, thứ Sáu, ngày 8 tháng 1 năm 2027",
        "19 giờ 30 phút ngày 08/01/2027, phòng 204",
    ):
        raw = {"thoi_gian": wrong}
        values, _, dropped = document_templates.clean_values(
            template, raw, MEETING, date(2026, 12, 25)
        )
        assert values["thoi_gian"] == "7 giờ 30 tối, thứ sáu, ngày 8/1"
        assert dropped == []
    # Without one clear time in the request the line stays dotted.
    for asked in ("soạn giấy mời họp", "giấy mời họp 8 giờ hoặc 14 giờ ngày 8/1"):
        values, _, dropped = document_templates.clean_values(
            template, raw, asked, date(2026, 12, 25)
        )
        assert values["thoi_gian"] == "" and dropped


def test_misread_accents_are_mended_with_their_case():
    text = "THÔNG BÁO HỌP TO DÂN PHỐ. To dân phố 5, họp to dân phố; tổ dân phố"
    assert plan_review.right_accents(text) == (
        "THÔNG BÁO HỌP TỔ DÂN PHỐ. Tổ dân phố 5, họp tổ dân phố; tổ dân phố"
    )


@pytest.mark.parametrize(
    "text,right",
    [
        ("Ngày 28 tháng 12 năm 2026 (Thứ Bảy)", "Ngày 28 tháng 12 năm 2026 (Thứ Hai)"),
        ("Thứ bảy, ngày 28/12/2026", "Thứ hai, ngày 28/12/2026"),
        ("vào chủ nhật 28/12/2026.", "vào thứ hai 28/12/2026."),
        ("THỨ BẢY, NGÀY 27/12/2026", "CHỦ NHẬT, NGÀY 27/12/2026"),
        ("Thứ Hai, ngày 28/12/2026", "Thứ Hai, ngày 28/12/2026"),
        ("Thứ Bảy, ngày 28/12", "Thứ Bảy, ngày 28/12"),
        ("Thứ Bảy, ngày 31/02/2026", "Thứ Bảy, ngày 31/02/2026"),
    ],
)
def test_the_day_of_a_whole_date_is_right(text, right):
    assert stated_details.right_weekdays(text, "cắt điện ngày 28/12") == right
    # The user's own day is never changed.
    said = "họp thứ bảy, chủ nhật"
    assert "ứ bảy" not in text.lower() or (
        stated_details.right_weekdays(text, said) == text
    )


def test_the_planner_gets_what_the_models_wording_lost():
    note = plan_review.request_note(ASK, "Thông báo họp to dân phố")
    assert "19 giờ; thứ bảy" in note and ASK in note
    # Nothing was lost, so the measured planner task stays as it is.
    same = "Tạo file word thông báo họp lúc 19 giờ"
    assert plan_review.request_note(same, "Thông báo họp lúc 19 giờ") == ""
    assert plan_review.request_note("", "x") == ""
    assert plan_review.request_note("Write a word file about tea", "Tea") == ""


def test_only_a_closing_remark_about_open_places_is_dropped():
    remark = "Các thông tin về ngày, giờ cần được điền chính xác trước khi in ấn."

    def document(*texts):
        return {
            "title": "x",
            "blocks": [{"type": "paragraph", "text": text} for text in texts],
        }

    kept = plan_review.without_remark(document("Kính gửi", "Tại [Địa điểm]", remark))
    assert [block["text"] for block in kept["blocks"]] == ["Kính gửi", "Tại [Địa điểm]"]
    other = "Lưu ý: Vui lòng điền đầy đủ thông tin về địa điểm trước khi in hoặc gửi."
    assert plan_review.without_remark(document("a", "[Địa điểm]", other))
    guide = "Người nộp phải điền đủ thông tin trước khi đến quầy."
    assert plan_review.without_remark(document("a", "[Địa điểm]", guide)) is None
    assert plan_review.without_remark(document("Kính gửi", "Tại nhà", remark)) is None
    assert plan_review.without_remark(document("Tại [Địa điểm]", remark)) is None
    assert plan_review.without_remark(document("a", "[Địa điểm]", "Trân trọng")) is None


def test_open_places_are_listed_once_and_citations_are_not():
    texts = ["Ngày [Ngày], tại [Tên phố]", "[Ngày] theo [1], [x] và [mục](https://a.b)"]
    assert plan_review.placeholders(texts) == ["[Ngày]", "[Tên phố]"]


@pytest.mark.parametrize(
    "text,source,shown",
    [
        # Live 2026-12-26: the model numbered a notice the user gave no number for.
        ("Số: 123/TB-TĐP", ASK, "Số: ……/TB-TĐP"),
        ("Số: 01/2026/HĐLĐ", "lập hợp đồng ngày 1/12/2026", "Số: ……/2026/HĐLĐ"),
        ("**Số: 05/GM-THCS**", "họp ngày 5/1", "**Số: ……/GM-THCS**"),
        ("Số: 19/TB-TĐP", ASK, "Số: ……/TB-TĐP"),
        ("Số: 12/TB-TĐP", "thông báo số 123/TB", "Số: ……/TB-TĐP"),
        ("Tổ dân phố 5\nSố: 7/TB-TDP", ASK, "Tổ dân phố 5\nSố: ……/TB-TDP"),
        ("Số: /2026/CV-TDP", ASK, "Số: ……/2026/CV-TDP"),
        # The user, an attachment or an earlier turn gave it.
        ("Số: 45/TB-TĐP", "viet thong bao so 45 ve hop to dan pho", None),
        ("Số: 05/TB-TĐP", "số văn bản là 5", None),
        ("Số: 45/TB-TĐP", "Theo 045/TB-TĐP đã gửi", None),
        ("Số: 45/2026/HĐ", "hợp đồng 45/2026/HĐ", None),
        # Not the document's own number.
        ("Số: 30/2020/NĐ-CP", ASK, None),
        ("Căn cứ Quyết định số 12/QĐ-UBND", ASK, None),
        ("Số: 12 đường Láng", ASK, None),
        ("Số: 8/1/2027", ASK, None),
        ("Số: ……/TB-TĐP", ASK, None),
    ],
)
def test_a_document_number_nobody_gave_becomes_dots(text, source, shown):
    assert plan_review.without_invented_number(text, source) == (shown or text)


def test_an_open_document_number_is_an_open_place():
    texts = ["**Số: ……/TB-TĐP**", "Họp tại [Địa điểm]", "Số: 45/TB-TĐP", "Số: ……"]
    assert plan_review.placeholders(texts) == ["Số: ……/TB-TĐP", "[Địa điểm]"]


class Plans(Planner):
    """Answer each plan call with the next reply; an exception is raised.

    The question of the writing library (ADR-238) is answered "no template" and not recorded.
    """

    def __init__(self, *replies):
        super().__init__()
        self.replies = list(replies)

    async def plan(self, messages, **options):
        if set(options["schema"]["properties"]) == {"words", "template", "question"}:
            return json.dumps(dict(words="new", template="khac", question=False)), {}
        self.reply = self.replies.pop(0)
        self.error = self.reply if isinstance(self.reply, Exception) else None
        return await super().plan(messages, **options)


def notice(time):
    """A decoded notice with this text as its time."""
    return {
        "title": "Thông báo họp",
        "blocks": [{"type": "paragraph", "text": f"Bắt đầu lúc {time}."}],
    }


async def create(tmp_path, planner, kind, ask, argument, now=None):
    """Run one agent creation step and return its outcome; ``now`` is the time of the tools."""
    store = ArtifactStore(tmp_path)
    call = ToolCall(
        kind,
        argument,
        messages=tuple(conversation("")),
        owner_text=ask,
    )
    tools = tools_for(store, planner)
    if now is not None:
        tools.clock = lambda: now
    return await tools.run(uuid4(), call, run_id=uuid4())


@needs_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies,calls,said",
    [
        ([notice("19 giờ thứ Bảy")], 1, None),
        ([notice("[Giờ]"), notice("19 giờ thứ Bảy")], 2, None),
        # The second plan is no better, broken, or never comes: the first file stays.
        ([notice("[Giờ]"), notice("[Giờ]")], 2, "19 giờ; thứ bảy"),
        ([notice("[Giờ]"), "not json"], 2, "19 giờ; thứ bảy"),
        ([notice("[Giờ]"), TimeoutError()], 2, "19 giờ; thứ bảy"),
    ],
)
async def test_a_notice_without_the_given_time_is_planned_again(
    tmp_path, replies, calls, said
):
    planner = Plans(*replies)
    outcome = await create(tmp_path, planner, "docx", ASK, "Thông báo họp")
    assert outcome.state == "done" and len(planner.calls) == calls
    evidence = outcome.evidence.decode()
    if said:
        assert f"tệp chưa có: {said}." in evidence
        # The file shows dots, not the planner's "[Giờ]" (ADR-233).
        assert "Chỗ còn để trống trong tệp: " in evidence and "[Giờ]" not in evidence
        assert "……" in evidence
    else:
        assert "tệp chưa có" not in evidence and "để trống" not in evidence
    if calls == 2:
        assert "19 giờ; thứ bảy" in planner.calls[1]["messages"][-1]["content"]


@needs_sandbox
@pytest.mark.asyncio
@pytest.mark.parametrize("given", [False, True])
async def test_an_invented_document_number_is_left_open_and_told(tmp_path, given):
    plan = notice("19 giờ thứ Bảy")
    plan["blocks"].insert(0, {"type": "paragraph", "text": "Số: 123/TB-TĐP"})
    ask = f"{ASK}, so 123" if given else ASK
    planner = Plans(plan)
    outcome = await create(tmp_path, planner, "docx", ask, "Thông báo họp, số 123")
    assert outcome.state == "done" and len(planner.calls) == 1
    evidence = outcome.evidence.decode()
    told = "Chỗ còn để trống trong tệp: Số: ……/TB-TĐP." in evidence
    assert told is not given


async def no_cost_list(tools, call):
    """The answer of the cost list step for any other kind of sheet."""
    return None


@needs_sandbox
@pytest.mark.asyncio
async def test_a_wrong_line_total_is_mended_without_a_second_plan(
    tmp_path, monkeypatch
):
    # Another kind of sheet than a cost list: planned cell by cell (ADR-233 §2.5).
    monkeypatch.setattr(document_tools, "cost_plan", no_cost_list)
    monkeypatch.setattr("apps.harness.sheet_files.templated_sheet", no_cost_list)
    planner = Plans(workbook("=IFERROR(D2*F2, 0)", "=D3*F3"))
    outcome = await create(tmp_path, planner, "xlsx", "", "bảng chi phí")
    evidence = outcome.evidence.decode()
    assert outcome.state == "done" and len(planner.calls) == 1
    assert "=C2*D2" in evidence or "CẢNH BÁO" not in evidence


@needs_sandbox
@pytest.mark.asyncio
async def test_a_formula_the_host_cannot_mend_is_planned_again_or_told(
    tmp_path, monkeypatch
):
    # Another kind of sheet than a cost list: planned cell by cell (ADR-233 §2.5).
    monkeypatch.setattr(document_tools, "cost_plan", no_cost_list)
    monkeypatch.setattr("apps.harness.sheet_files.templated_sheet", no_cost_list)
    titles = ["STT", "Mục", "Thu", "Chi", "Còn lại"]
    bad = workbook("=C2-F2", titles=titles, total=None)
    good = workbook("=C2-D2", titles=titles, total=None)
    planner = Plans(bad, good)
    outcome = await create(tmp_path, planner, "xlsx", "", "bảng thu chi")
    assert outcome.state == "done" and len(planner.calls) == 2
    assert "Chi!E2 = =C2-F2" in planner.calls[1]["messages"][-1]["content"]
    assert "CẢNH BÁO" not in outcome.evidence.decode()
    second = tmp_path / "second"
    second.mkdir(mode=0o700)
    outcome = await create(second, Plans(bad, bad), "xlsx", "", "bảng thu chi")
    assert outcome.state == "done"
    assert "Chi!E2 (F2 đọc cột trống)" in outcome.evidence.decode()


@pytest.mark.asyncio
async def test_the_second_plan_never_passes_the_time_bound(tmp_path, monkeypatch):
    """The review shares PLAN_SECONDS with the first plan and keeps a valid file."""
    monkeypatch.setattr(document_tools, "PLAN_SECONDS", 0.3)
    planner = Planner(notice("[Giờ]"), delay=0.2)
    call = ToolCall("docx", "Thông báo", messages=(), owner_text=ASK)
    decoded, _ = await document_tools.write_plan(
        tools_for(ArtifactStore(tmp_path), planner, FakeOffice(b"x")),
        uuid4(),
        call,
        "docx",
        [],
    )
    assert decoded == notice("………………")
    assert len(planner.calls) == 2


def test_a_wish_for_pictures_typed_without_accents_is_no_name():
    asked = "lam powerpoint gioi thieu quan ca phe co anh minh hoa"
    assert "cà phê co ảnh minh họa" in plan_review.read_words(asked)


@pytest.mark.parametrize(
    "title,wordings,shown",
    [
        (
            "Duy_an_tiet_tat_nien_2026",
            ["Dự toán tiệc tất niên công ty 2026 - 20 người.\nCột A: STT"],
            "Dự toán tiệc tất niên công ty 2026",
        ),
        (
            "So_sanh_lai_suat",
            ["", "Tạo file Excel so sánh lãi suất tiết kiệm của 5 ngân hàng"],
            "So sánh lãi suất tiết kiệm của 5 ngân hàng",
        ),
        ("Sales_2026", ["Create an Excel file of sales"], "Sales 2026"),
        ("Dự toán", ["Tạo file Excel thu chi"], "Dự toán"),
        ("Budget", ["Tạo file Excel thu chi"], "Budget"),
    ],
)
def test_a_workbook_title_is_words_not_a_file_name(title, wordings, shown):
    assert plan_review.readable_title(title, *wordings) == shown


@pytest.mark.parametrize(
    "label,formula,expected",
    [
        # Measured 2026-12-27 on a comparison of savings rates.
        (
            "Lãi suất trung bình kỳ hạn 12 tháng",
            "=AVERAGE('Lãi suất'!B2:B3)",
            "=AVERAGE('Lãi suất'!C2:C3)",
        ),
        (
            "Ngân hàng có lãi suất kỳ hạn 24 tháng cao nhất",
            "=INDEX('Lãi suất'!A2:A3, MATCH(MAX('Lãi suất'!$C$2:$C$3), 'Lãi suất'!C2:C3, 0))",
            "=INDEX('Lãi suất'!A2:A3, MATCH(MAX('Lãi suất'!$D$2:$D$3), 'Lãi suất'!D2:D3, 0))",
        ),
        ("Trung bình kỳ hạn 3 tháng", "=AVERAGE('Lãi suất'!B2:B3)", None),
        ("Trung bình các kỳ hạn", "=AVERAGE('Lãi suất'!B2:B3)", None),
        ("Kỳ hạn 3 tháng và kỳ hạn 12 tháng", "=MAX('Lãi suất'!D2:D3)", None),
        ("Lũy kế kỳ hạn 24 tháng", "=SUM('Lãi suất'!B2:D3)", None),
        (
            "Chênh lệch kỳ hạn 24 tháng",
            "=MAX('Lãi suất'!D2:D3)-MAX('Lãi suất'!B2:B3)",
            None,
        ),
        ("Kỳ hạn 24 tháng so với trước", "=MAX('Lãi suất'!C2:C3)", None),
        ("Kỳ hạn 36 tháng", "=MAX('Lãi suất'!C2:C3)", None),
    ],
)
def test_a_formula_reads_the_column_its_label_names(label, formula, expected):
    titles = ["Ngân hàng", "Kỳ hạn 3 tháng", "Kỳ hạn 12 tháng", "Kỳ hạn 24 tháng"]
    rates = [titles, ["Một", 2.9, 5.4, 6.5], ["Hai", 2.9, 5.7, 5.7]]
    decoded = {
        "title": "Lãi suất",
        "sheets": [
            {"name": "Lãi suất", "header": True, "rows": rates},
            {
                "name": "Phân tích",
                "header": True,
                "rows": [["Chỉ tiêu", "Kết quả"], [label, formula]],
            },
        ],
    }
    mended = plan_review.mend_named_columns(decoded, validate_plan("xlsx", decoded))
    if expected is None:
        assert mended is None
    else:
        assert mended["sheets"][1]["rows"][1][1] == {"formula": expected}
        validate_plan("xlsx", mended)


@pytest.mark.parametrize(
    ("title", "said", "right"),
    [
        (
            "Bao cao khau hao thi bi",
            "Lập file Excel tính khấu hao 4 thiết bị văn phòng, có nguyên giá",
            "Tính khấu hao 4 thiết bị văn phòng",
        ),
        (
            "BaoCaoKhauHaoThietBiVanPhong",
            "Lập file Excel tính khấu hao 4 thiết bị văn phòng, có nguyên giá",
            "Tính khấu hao 4 thiết bị văn phòng",
        ),
        ("Theo doi cong no", "Chào bạn, mình cần theo dõi công nợ khách hàng", None),
        (
            "Bao cao doanh thu 6 thang",
            "Tạo file Excel so sánh doanh thu 6 tháng, có cột tăng trưởng",
            "So sánh doanh thu 6 tháng",
        ),
        (
            "Doanh thu 6 tháng với các cột sau",
            "Lập bảng doanh thu",
            "Doanh thu 6 tháng",
        ),
        ("Bảng lương gồm các mục sau:", "Lập bảng lương", "Bảng lương"),
        ("Chăm sóc trước và sau", "Lập bảng chăm sóc", None),
        ("Thu chi tháng sau", "Lập bảng thu chi", None),
        ("Kiểm tra thông tin sau", "Lập bảng kiểm tra", None),
        ("Marketing Plan 2027", "Lập file Excel kế hoạch marketing năm 2027", None),
        ("Bang Luong Cong Ty", "Tạo file Excel tên Bang Luong Cong Ty, có lương", None),
        ("Bang luong thang 12", "Lap bang luong thang 12", None),
        (
            "Tong tien thue xe tung hang",
            "Làm tệp Excel từ kết quả đó kèm biểu đồ cột tổng tiền từng hãng",
            None,
        ),
    ],
)
def test_a_title_that_lost_its_accents_is_taken_from_the_request(title, said, right):
    assert plan_review.readable_title(title, said) == (right or title)


def test_a_title_that_only_leads_to_the_columns_is_taken_from_the_request():
    said = "Lập bảng Excel tất cả hợp đồng trong tệp, có cột số hợp đồng, đối tác."
    shown = plan_review.readable_title("Với các cột", said)
    assert shown == "Bảng Excel tất cả hợp đồng trong tệp"
    assert plan_review.readable_title("Các mục tiêu", said) == "Các mục tiêu"


LETTER = [{"value": "TỜ TRÌNH", "bold": True}, "Kính gửi: Ban Chấp hành", "Trân trọng!"]
COSTS = {"name": "Dự toán", "rows": [["Khoản", "Tiền"], ["Hoa", 200000]]}


@pytest.mark.parametrize(
    ("rows", "others", "left"),
    [
        ([LETTER], [COSTS], ["Dự toán"]),
        ([[cell] for cell in LETTER], [COSTS], ["Dự toán"]),
        # Notes about the table, a table with a greeting, and the only sheet stay.
        ([["Đơn giá theo báo giá"], ["Chưa gồm thuế"], ["Xem cột D"]], [COSTS], None),
        ([["Tên", "Lời mời"], ["An", "Kính mời"], ["Bình", "Kính mời"]], [COSTS], None),
        ([LETTER], [], None),
        ([LETTER], [{"name": "B", "rows": [[{"formula": "='Thư'!A1"}, 2]]}], None),
    ],
)
def test_a_sheet_that_repeats_the_letter_goes(rows, others, left):
    plan = {"title": "Dự toán", "sheets": [{"name": "Thư", "rows": rows}, *others]}
    names = [sheet["name"] for sheet in plan["sheets"]]
    shown = plan_review.without_letter_sheets(plan)["sheets"]
    assert [sheet["name"] for sheet in shown] == (left or names)


def test_the_list_of_sheets_is_no_title():
    """Live 2027-01-02: a file was saved as "Với các trang tính sau"."""
    wording = "Tạo tệp Excel với các trang tính sau: Doanh thu, Chi phí"
    title = plan_review.readable_title(
        "Doanh_thu_6_thang", wording, "Doanh thu sáu tháng"
    )
    assert title == "Doanh thu sáu tháng"
