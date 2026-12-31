"""What a file says about the user's own affairs and nobody gave is told to the user (ADR-233)."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness import document_tools
from apps.harness.answer_denials import with_proposal_note
from src.application.services import (
    detail_check,
    document_templates,
    own_claims,
    plan_wording,
    writing_templates,
)
from src.application.services.file_claim_guard import fold
from src.application.services.own_claims import GENERAL, GIVEN, MADE_UP
from src.application.services.plan_review import (
    BORROWED,
    PROPOSED_DETAILS,
    proposed_in,
)

ASK = "làm slide giới thiệu quán cà phê Mộc ở Huế, 6 trang"
OWN = {own_claims.KIND: own_claims.ABOUT}
LINES = [
    "Giới thiệu quán cà phê Mộc",
    "Quán cà phê Mộc ở Huế",
    "Có chỗ đỗ xe không?: Có, khu vực đỗ xe rộng rãi.",
    "Hãy ghé thăm chúng tôi vào cuối tuần.",
    "• Có menu riêng dành cho trẻ em.",
    "Giờ mở cửa: ……",
]


def tools_answering(verdicts, details=()):
    """CORE that points at ``details`` first and then gives a verdict for every line."""
    asked = []

    async def plan(messages, *, schema, **_):
        asked.append(messages[0]["content"])
        if "items" in schema["properties"]:
            return json.dumps({"items": list(details)}), None
        if isinstance(verdicts, Exception):
            raise verdicts
        names = schema["required"]
        answer = {name: verdicts.get(name, GENERAL) for name in names}
        if own_claims.KIND in answer:
            answer[own_claims.KIND] = own_claims.ABOUT
        return json.dumps(answer), None

    state = SimpleNamespace(
        product_harness=SimpleNamespace(inference=SimpleNamespace(plan=plan))
    )
    clock = lambda: datetime(2026, 12, 30, 15)  # noqa: E731
    return SimpleNamespace(app=SimpleNamespace(state=state), clock=clock), asked


def call(ask=ASK, **changes):
    fields = dict(owner_text=ask, argument=ask, messages=[], evidence=())
    return SimpleNamespace(identifier="c1", **{**fields, **changes})


@pytest.mark.asyncio
async def test_a_claim_without_a_number_or_a_name_is_told():
    """A café the user had only named got a car park and a menu for children (2026-12-30)."""
    tools, asked = tools_answering({"2": GIVEN, "3": MADE_UP, "5": MADE_UP})
    (line,) = await document_tools.detail_notes(tools, call(), LINES)
    claims = proposed_in(line, PROPOSED_DETAILS)
    assert claims == [
        "Có chỗ đỗ xe không?: Có, khu vực đỗ xe rộng rãi",
        "Có menu riêng dành cho trẻ em",
    ]
    assert len(asked) == 2 and ASK in asked[1] and "Giờ mở cửa" not in asked[1]
    note = with_proposal_note("Đã tạo tệp.", [], details=claims)
    assert "“Có menu riêng dành cho trẻ em”" in note and "bạn chưa cho" in note


@pytest.mark.asyncio
async def test_a_failed_reading_costs_only_its_own_lines():
    details = [dict(line=3, quote="Tầng 14", kind="dia_diem")]
    lines = [*LINES[:2], "Quán nằm ở Tầng 14 của tòa nhà."]
    tools, _ = tools_answering(RuntimeError("down"), details)
    (line,) = await document_tools.detail_notes(tools, call(), lines)
    assert proposed_in(line, PROPOSED_DETAILS) == ["Tầng 14"]
    # A line whose detail is already named is not named a second time.
    tools, asked = tools_answering({"3": MADE_UP}, details)
    (line,) = await document_tools.detail_notes(tools, call(), lines)
    assert proposed_in(line, PROPOSED_DETAILS) == ["Tầng 14"]
    assert "Tầng 14" not in asked[1]


@pytest.mark.asyncio
async def test_a_report_tells_the_whole_story_and_the_lines():
    ask = "Viết báo cáo vệ sinh khu phố Đông"
    lines = [
        "Rác thải tồn đọng ở đầu ngõ, bốc mùi hôi.",
        "Người dân đã phản ánh nhiều lần với tổ.",
        "Cống thoát nước bị tắc sau mưa lớn.",
    ]
    items = [
        dict(line=n, quote=one, kind="ket_qua_tinh_trang")
        for n, one in enumerate(lines, 1)
    ]
    for verdicts, told in (
        ({}, [detail_check.STORY]),
        ({"1": MADE_UP}, [detail_check.STORY, lines[0]]),
    ):
        tools, _ = tools_answering(verdicts, items)
        (line,) = await document_tools.detail_notes(tools, call(ask), lines)
        assert proposed_in(line, PROPOSED_DETAILS) == [one.strip(".") for one in told]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [{"read": True}, {"owner_text": ""}, {"owner_text": "Viết truyện giả định"}],
)
async def test_turns_with_sources_or_a_story_are_not_asked(changes):
    tools, asked = tools_answering({"1": MADE_UP})
    assert await document_tools.detail_notes(tools, call(**changes), LINES) == []
    assert asked == []


def test_every_line_gets_one_closed_answer():
    again = "- Có menu riêng dành cho trẻ em."
    row = "| 2 | Kho bãi | Lưu trữ hàng lạnh |"
    lines = own_claims.claim_lines([*LINES[:5], again, "Mô tả", row])
    assert lines[4:] == [again[2:-1], "Kho bãi, Lưu trữ hàng lạnh"]
    schema = own_claims.claims_schema(len(lines))
    # What the file is comes first: the lines are judged after it.
    assert schema["required"] == [own_claims.KIND, *"123456"]
    assert schema["required"] == list(schema["properties"])
    assert schema["properties"]["1"] == {"enum": own_claims.VERDICTS}
    # Praise is no fact to check, so it takes no place in the note.
    praise = {**OWN, "1": own_claims.PRAISE}
    assert own_claims.made_up_claims(praise, ["Dịch vụ rất tận tâm"], ASK) == []
    assert len(own_claims.claim_lines(f"dòng số {n} của tệp" for n in range(99))) == 60


def test_the_words_of_the_user_are_never_called_made_up():
    answer = {**OWN, "1": MADE_UP, "2": MADE_UP}
    lines = ["Quán cà phê Mộc ở Huế.", "Quán có sân vườn."]
    assert own_claims.made_up_claims(answer, lines, ASK) == lines[1:]
    assert own_claims.made_up_claims(answer, lines, ASK, ["Quán có sân vườn."]) == []


def test_a_guide_or_a_plan_makes_nothing_up():
    """Rules on sorting waste and the goals of a plan were called made up (2026-12-30)."""
    line = ["Rác thủy tinh bỏ vào thùng màu vàng"]
    assert not own_claims.is_about({own_claims.KIND: own_claims.OTHER})
    assert own_claims.is_about(OWN) and own_claims.is_about({"1": MADE_UP})
    # The request itself says that a report is about real events: CORE is not asked again.
    schema = own_claims.claims_schema(1, about=True)
    assert schema["required"] == ["1"]
    assert own_claims.KIND not in own_claims.claims_task(ASK, line, about=True)
    assert own_claims.KIND in own_claims.claims_task(ASK, line)
    assert own_claims.made_up_claims({"1": MADE_UP}, line, ASK) == line


@pytest.mark.parametrize(
    "line",
    [
        "# Dịch vụ và năng lực của xưởng in",
        "Tại sao chọn quán cà phê Mộc?",
        "Thành phần tham dự cuộc họp:",
        "| THƯ KÝ / (Chữ ký) | CHỦ TỌA / (Chữ ký, dấu nếu có) |",
    ],
)
def test_a_line_that_states_nothing_is_not_read(line):
    assert own_claims.claim_lines([line]) == []


def test_a_long_list_says_how_much_it_leaves_out():
    found = [f"Câu thứ {number}" for number in range(13)]
    shown = own_claims.shown(found)
    assert shown == [*found[:10], "3 dòng khác cùng loại"]
    note = with_proposal_note("Đã tạo tệp.", [], details=shown)
    assert note.endswith("\n- “Câu thứ 9”\n- 3 dòng khác cùng loại")
    assert note.count("\n- ") == 11
    long = "Quán phục vụ " + "cà phê " * 40
    (short,) = own_claims.made_up_claims({**OWN, "1": MADE_UP}, [long], ASK)
    assert len(short) <= own_claims.QUOTE_CHARS + 1 and short.endswith("…")


@pytest.mark.asyncio
async def test_lines_are_read_ten_at_a_time_and_the_kind_only_once():
    """In one long run CORE called every line of a leak report general (2026-12-30)."""
    ask = "Viết thư ngỏ cho xưởng in"
    lines = [
        f"Xưởng có máy in khổ lớn loại số {word}" for word in "abcdefghijklmnopqrstu"
    ]
    tools, asked = tools_answering({"1": MADE_UP})
    (line,) = await document_tools.detail_notes(tools, call(ask), lines)
    told = proposed_in(line, PROPOSED_DETAILS)
    assert told == [lines[0], lines[10], lines[20]]
    assert len(asked) == 4
    assert [own_claims.KIND in task for task in asked[1:]] == [True, False, False]


@pytest.mark.asyncio
async def test_a_file_that_is_a_guide_ends_after_its_first_lines():
    lines = [f"Bỏ rác loại {word} vào đúng thùng" for word in "abcdefghijklmnopqrstu"]
    asked = []

    async def plan(messages, *, schema, **_):
        asked.append(schema)
        if "items" in schema["properties"]:
            return json.dumps({"items": []}), None
        answer = {name: MADE_UP for name in schema["required"]}
        return json.dumps({**answer, own_claims.KIND: own_claims.OTHER}), None

    tools, _ = tools_answering({})
    tools.app.state.product_harness.inference.plan = plan
    ask = "Viết hướng dẫn phân loại rác"
    assert await document_tools.detail_notes(tools, call(ask), lines) == []
    assert len(asked) == 2


@pytest.mark.parametrize(
    "ask, made_up",
    [
        ("làm slide giới thiệu quán cà phê Mộc, có ảnh minh họa", False),
        ("lam slide gioi thieu quan ca phe, co anh minh hoa", False),
        ("Viết báo cáo vệ sinh khu phố, kèm hình minh hoạ", False),
        ("Làm slide có minh họa bằng tranh", False),
        ("Viết kế hoạch truyền thông cho quán cà phê", False),
        ("ke hoach truyen thong thang 1", False),
        ("Viết bài tuyên truyền phòng cháy", False),
        ("bai tuyen truyen phong chay", False),
        ("Soạn hợp đồng gia sư lớp 5", False),
        ("Thông báo cho đơn vị dự thầu", False),
        ("Giới thiệu nghề gốm gia truyền", False),
        ("Viết truyện ngắn về Minh", True),
        ("viet truyen ngan ve bien", True),
        ("Viết biên bản họp minh họa", True),
        ("Tạo bảng lương với dữ liệu minh họa", True),
        ("Soạn đề thi toán có hình minh họa", True),
        ("cho ví dụ một biên bản", True),
    ],
)
def test_a_request_for_pictures_is_no_request_for_examples(ask, made_up):
    """Read without marks, "ảnh minh họa" and "truyền thông" turned every check off."""
    assert plan_wording.names_made_up_people(ask) is made_up


@pytest.mark.parametrize(
    "ask, work",
    [
        ("viết truyện ngắn", True),
        ("bài tuyên truyền phòng cháy", False),
        ("kế hoạch truyền thông", False),
    ],
)
def test_a_leaflet_is_no_story(ask, work):
    assert bool(writing_templates.WORKS.search(fold(ask))) is work


def test_a_notice_on_a_trip_is_still_a_notice():
    """ "Du lịch" is no timetable, and "lịch sử" is none either."""
    for ask in ("Thông báo chuyến du lịch hè", "Thông báo thi môn lịch sử"):
        assert plan_wording.is_notice(ask)
    assert not plan_wording.is_notice("Thông báo lịch cắt nước")


def test_titles_and_rows_that_wait_are_no_claims():
    """The headings of a report and "Số điện thoại liên hệ" were told as made up."""
    row = ["Số điện thoại liên hệ của quán", "……"]
    table = dict(type="table", header=["Nội dung của bảng", "Giá trị"], rows=[row])
    table["rows"].append(["Có khu vui chơi trẻ em", {"value": "Tầng trệt"}])
    heading = dict(type="heading", text="Thông tin chung về cửa hàng")
    found = own_claims.labels({"blocks": [heading, table]})
    assert {"Thông tin chung về cửa hàng", "Nội dung của bảng", row[0]} <= found
    assert "Có khu vui chơi trẻ em" not in found
    slide = dict(title="Vì sao chọn quán Mộc", heads=["Không gian"], table=None)
    assert own_claims.labels({"slides": [slide]}) >= {slide["title"], "Không gian"}


@pytest.mark.asyncio
async def test_a_label_is_read_but_never_told():
    tools, asked = tools_answering({"1": MADE_UP, "2": MADE_UP})
    label = "Thông tin chung về cửa hàng"
    texts = [label, "Quán có sân vườn rộng."]
    (line,) = await document_tools.detail_notes(tools, call(), texts, (), {label})
    assert proposed_in(line, PROPOSED_DETAILS) == ["Quán có sân vườn rộng"]
    assert any(label in task for task in asked)


def test_a_name_the_user_gave_is_not_made_up():
    lines = ["Đội ngũ nhân viên của Hoa Mai rất vui.", "Sửa chữa/Thay thế đường ống"]
    items = [
        dict(line=1, quote="Đội ngũ nhân viên của Hoa Mai", kind="ten"),
        dict(line=2, quote="Sửa chữa/Thay thế", kind="ten"),
    ]
    today = datetime(2026, 12, 30).date()
    ask = "Viết thư cảm ơn của cửa hàng hoa Mai"
    assert detail_check.unsupplied(items, lines, ask, today) == []
    items = [dict(line=1, quote="Đội ngũ nhân viên của Hoa Mai", kind="ten")]
    assert detail_check.unsupplied(items, lines, "Viết thư cảm ơn", today)


@pytest.mark.parametrize(
    "text",
    [
        "Lưu ý: Tất cả các con số cụ thể về doanh thu trong báo cáo này đều cần được điền "
        "chính xác từ sổ sách kế toán trước khi hoàn thiện văn bản.",
        "Lưu ý rằng các chi tiết cụ thể như ngân sách, địa chỉ cần được điền thêm.",
    ],
)
def test_a_note_to_the_author_leaves_the_file(text):
    ask = "Viết file word báo cáo bán hàng"
    assert plan_wording.without_doubts(text, ask) == ""
    assert (
        plan_wording.without_doubts(f"Doanh thu tăng. {text}", ask) == "Doanh thu tăng."
    )
    kept = "Thông tin khách hàng cần được cập nhật vào hệ thống mỗi ngày."
    assert plan_wording.without_doubts(kept, ask) == kept


def test_the_year_is_filled_or_left_as_dots():
    today = datetime(2026, 12, 30).date()
    for text, right in (
        ("Tổng kết [Năm Hiện Tại]", "Tổng kết năm 2026"),
        ("Tổng kết năm [năm nay]", "Tổng kết năm 2026"),
        ("Câu lạc bộ - Năm [Năm]", "Câu lạc bộ - Năm ……"),
        ("[Tên đơn vị], năm [..]", "[Tên đơn vị], năm [..]"),
    ):
        assert plan_wording.with_this_year(text, today) == right


def test_a_figure_after_a_comma_is_looked_for_by_itself():
    """A contract lost "2 buổi một tuần": "lớp 5." before point "2." looked like "5, 2"."""
    ask = "Soạn hợp đồng gia sư lớp 5, 2 buổi một tuần, 200 nghìn một buổi"
    page = "Dạy toán lớp 5.\n2. Nội dung giảng dạy.\nMỗi buổi 200.000 đồng"
    assert document_templates.unused_figures(ask, page) == ["2 buổi"]


def test_the_day_the_user_gave_is_not_made_up():
    """A notice for "ngày 5/1" told its own date as made up (2026-12-30)."""
    line = "Ngày: Thứ Ba, ngày 5 tháng 1 năm 2027."
    today = datetime(2026, 12, 30).date()
    said = dict(source="họp lúc 19h30 ngày 5/1", today=today)
    assert own_claims.made_up_claims({"1": MADE_UP}, [line], **said) == []
    said["source"] = "họp tổ dân phố"
    assert own_claims.made_up_claims({"1": MADE_UP}, [line], **said) == [line]


def test_the_headings_of_a_contract_are_labels():
    """The rent contract told "Quyền và nghĩa vụ Bên thuê" as made up (2026-12-30)."""
    heads = ["Quyền và nghĩa vụ Bên cho thuê", "Quyền và nghĩa vụ Bên thuê"]
    values = {
        "gia_tri": "2.500.000 đồng",
        "dieu_khoan": [dict(heading=one, paragraphs=["Trả tiền."]) for one in heads],
    }
    assert own_claims.labels_of_values(values) == set(heads)


@pytest.mark.asyncio
async def test_what_another_company_says_is_told_as_borrowed():
    """A deck on the user's tour named another company as the one that runs it."""
    ask = "làm slide giới thiệu tour Đà Lạt giá 2,9 triệu"
    line = "Đơn vị vận hành: Công ty Du Lịch Hoa Đà Lạt"
    own = "Xe đưa đón tận nhà cho khách"
    tools, _ = tools_answering({"1": MADE_UP, "2": MADE_UP})
    turn = call(owner_text=ask, argument=ask)
    turn.pages = (f"[S1] {line}, hoạt động từ 2015".encode(),)
    borrowed, made = await document_tools.detail_notes(tools, turn, [line, own])
    assert borrowed.startswith(BORROWED) and line in borrowed
    assert own in made and "Hoa Đà Lạt" not in made
    held = proposed_in(borrowed, BORROWED)
    note = with_proposal_note("Đã tạo tệp.", [], borrowed=held)
    assert f"“{line}”" in note and "nơi khác" in note
    assert with_proposal_note(f"Đã tạo tệp. {line}.", [], borrowed=held) is None


def test_a_title_does_not_count_more_points_than_it_has():
    right = plan_wording.with_right_count
    assert right("8 Tác hại chính cần biết", ["a"] * 6) == "Tác hại chính cần biết"
    assert right("6 tác hại", ["a"] * 6) == "6 tác hại"
    assert right("3 ngày 2 đêm ở Đà Lạt", ["a"] * 5) == "3 ngày 2 đêm ở Đà Lạt"
    assert right("5 bước", []) == "5 bước"


def test_live_figures_are_no_note_of_a_guide():
    text = (
        "Lưu ý: Các thông tin về giá cả, tỷ giá hối đoái cần được cập nhật từ nguồn dữ liệu "
        "chính thức tại thời điểm thực hiện quy trình."
    )
    ask = "viết file word quy trình tiếp nhận hàng hóa vào kho"
    assert plan_wording.without_doubts(text, ask) == ""
    kept = "Lưu ý: Số lượng cần được cập nhật vào sổ kho ngay trong ngày."
    assert plan_wording.without_doubts(kept, ask) == kept


def test_a_file_does_not_say_what_was_left_out():
    text = (
        "Vì yêu cầu bảo mật, các chi tiết như địa chỉ cụ thể, số điện thoại của quán ăn Bà "
        "Tư không được đưa vào văn bản này."
    )
    assert plan_wording.without_doubts(text, "viết cam kết của quán ăn Bà Tư") == ""
