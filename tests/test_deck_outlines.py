"""Outlines of slide decks and their charts: data, checks, drawing and the choice (ADR-242)."""

import copy
import io
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from pptx import Presentation

from apps.harness import deck_designs, document_tools
from apps.harness import deck_outlines as chooser
from apps.harness.document_tools import describe_plan
from src.application.services import (
    deck_design,
    deck_figures,
    deck_forms,
    deck_outlines,
    editions,
    plan_review,
    template_catalog,
)
from src.application.services.office_plan_contract import (
    OfficePlanError,
    content_texts,
    response_schema,
    validate_plan,
)
from src.application.services.plan_wording import invented_amounts
from src.infrastructure import deck_charts
from src.infrastructure.office_create_worker import create

LIBRARY = deck_outlines.library()
DESIGNS = deck_design.library()
SALES = "Doanh thu tháng 10 120 triệu, tháng 11 135,5 triệu, tháng 12 1,2 tỷ"


def rows(*pairs):
    return [dict(name=name, values=list(values)) for name, *values in pairs]


def chart_slide(
    kind="column", unit="triệu đồng", series=("Doanh thu",), body=None, **more
):
    body = body or rows(("Tháng 10", 120), ("Tháng 11", 135.5), ("Tháng 12", 1200))
    chart = dict(kind=kind, unit=unit, series=list(series), rows=body)
    return dict(layout="chart", title="Doanh thu quý 4", chart=chart, **more)


def plan_of(*slides, **more):
    return dict(title="Báo cáo", slides=copy.deepcopy(list(slides)), **more)


def test_the_library_covers_work_study_and_daily_life():
    assert len(LIBRARY) >= 40
    assert {item["group"] for item in LIBRARY.values()} == {
        "Công việc, kinh doanh",
        "Học tập, giảng dạy",
        "Đời sống, cộng đồng",
    }
    assert all(item["editions"] == ["ca_nhan"] for item in LIBRARY.values())
    assert editions.allowed(LIBRARY, "hanh_chinh") == {}
    names = [item["name"] for item in LIBRARY.values()]
    assert len(set(names)) == len(names)


@pytest.mark.parametrize("name", LIBRARY)
def test_the_planner_is_told_every_slide_and_who_knows_its_facts(name):
    outline = LIBRARY[name]
    note = deck_outlines.note(outline)
    for number, slide in enumerate(outline["slides"], 1):
        star = "* " if slide.get("own") else ""
        assert f"\n{number}. {star}{slide['title']}: {slide['say']} [" in note
    # A chart is always of figures only the user has.
    assert all(s.get("own") for s in outline["slides"] if s["form"] == "chart")
    assert "exactly" not in note
    assert "exactly 5 slides" in deck_outlines.note(outline, 5)


@pytest.mark.parametrize(
    "change",
    [
        dict(slides=[]),
        dict(editions=["khac"]),
        dict(use=" "),
        dict(extra=1),
        dict(slides=[dict(title="a", form="bullets", say="b")] * 6),
        dict(slides=[dict(title="a", form="title", say="b")] * 4 + [dict(title="a")]),
        dict(slides=[dict(title="a", form="video", say="b")] * 6),
        dict(slides=[dict(title="a", form="title", say="b", own=False)] * 6),
    ],
)
def test_a_wrong_outline_is_refused(change):
    outline = {**next(iter(LIBRARY.values())), **change}
    with pytest.raises(deck_outlines.OutlineError):
        deck_outlines.check_outline(outline)


def test_looks_and_outlines_share_one_kind_in_the_database():
    """The table of migration 0007 knows four kinds; an outline is stored as "deck"."""
    held = template_catalog.bundled("deck")
    assert set(held) == set(DESIGNS) | set(LIBRARY)
    assert not set(DESIGNS) & set(LIBRARY)
    assert set(template_catalog.usable("deck")) == set(DESIGNS)
    assert set(template_catalog.usable("outline")) == set(LIBRARY)
    for body in (next(iter(DESIGNS.values())), next(iter(LIBRARY.values()))):
        assert template_catalog.checked("deck", body) is body
    with pytest.raises(ValueError):
        template_catalog.checked("outline", next(iter(LIBRARY.values())))


def test_an_outline_of_the_owner_is_offered_beside_the_bundled_ones():
    own = {**next(iter(LIBRARY.values())), "id": "khung-rieng", "name": "Riêng"}
    try:
        assert template_catalog.install([("deck", own)]) == 0
        assert "khung-rieng" in template_catalog.usable("outline")
        assert "khung-rieng" not in template_catalog.usable("deck")
    finally:
        template_catalog.install([])


class Answers:
    """Give the next answer to each question, and keep the questions."""

    def __init__(self, reply):
        self.reply, self.asked = reply, []

    async def plan(self, messages, **options):
        self.asked.append((messages, options))
        reply = self.reply
        if type(reply) is list:
            reply = reply[min(len(self.asked), len(reply)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return json.dumps(reply), {}


async def chosen(reply, request="Làm slide bảo vệ luận văn 9 slide"):
    inference = Answers(reply)
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=inference))
    tools = SimpleNamespace(app=SimpleNamespace(state=state), clock=datetime.now)
    call = SimpleNamespace(identifier="1")
    return await chooser.chosen_outline(tools, call, request), inference


def reply(outline, parts=(), sample=False):
    return dict(
        about="", outline=outline, user_parts=list(parts), sample_figures=sample
    )


@pytest.mark.asyncio
async def test_the_outline_the_model_picks_reaches_the_planner():
    choice, inference = await chosen(reply("khung-bao-ve-luan-van"))
    assert "Bảo vệ luận văn, đồ án" in choice.note
    assert "exactly 9 slides" in choice.note
    assert choice.sample is False and choice.outline["id"] == "khung-bao-ve-luan-van"
    messages, options = inference.asked[0]
    assert "Làm slide bảo vệ luận văn" in messages[0]["content"]
    listed = options["schema"]["properties"]["outline"]["enum"]
    assert listed == ["khong", *LIBRARY]


@pytest.mark.parametrize(
    "request_text,parts,count",
    [
        ("Slide 1 tên quán, slide 2 món chính", ["tên quán", "món chính"], 2),
        ("Slide về nước sạch", ["Slide 1: Bìa", "Lời kết"], 0),
        ("Doanh thu tháng 10 120 triệu, tháng 11 135 triệu", ["tháng 10 120 triệu"], 0),
        ("Slide về nước sạch", ["nước sạch", "nước sạch", ""], 1),
    ],
)
def test_only_parts_the_user_wrote_are_an_outline(request_text, parts, count):
    assert chooser.listed_parts(parts, request_text) == count


def test_a_deck_with_an_outline_has_fewer_points_on_a_slide():
    schema = response_schema("pptx")
    outline = LIBRARY["khung-goi-von"]
    short = deck_outlines.shorter(schema, outline)
    for layout in short["properties"]["slides"]["items"]["anyOf"]:
        assert layout["required"][0] == "part"
        assert layout["properties"]["part"]["maximum"] == len(outline["slides"])
    (points,) = [
        layout["properties"]["bullets"]
        for layout in short["properties"]["slides"]["items"]["anyOf"]
        if "bullets" in layout["properties"]
    ]
    assert points["maxItems"] == 6
    assert schema == response_schema("pptx")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        reply("khong"),
        reply("khung-bai-giang", ["bảo vệ", "Luận văn"]),
        TimeoutError(),
        dict(outline="khung-bai-giang"),
    ],
)
async def test_a_deck_without_an_outline_is_planned_as_before(answer):
    choice, _ = await chosen(answer)
    assert (choice.outline, choice.note, choice.sample) == (None, "", False)


SURVEY = LIBRARY["khung-ket-qua-khao-sat"]


def number_of(outline, title):
    return next(n for n, s in enumerate(outline["slides"], 1) if s["title"] == title)


@pytest.mark.asyncio
async def test_a_part_is_given_only_with_words_the_user_wrote():
    """The model names facts of its own too; the host looks for them in the request."""
    asked = "Slide khảo sát: 200 người trả lời, 60% rất hài lòng"
    own = deck_outlines.own_slides(SURVEY)
    first, second, *rest = own
    answers = {f"p{first}": "200 người trả lời", f"p{second}": "phần lớn là nữ"}
    choice, inference = await chosen(
        [reply(SURVEY["id"]), dict(whose="own_group"), answers], asked
    )
    assert choice.empty == {second, *rest}
    assert choice.note.count("(trống)") == len(choice.empty) + 1
    asked_parts = inference.asked[2][1]["schema"]["required"]
    assert asked_parts == [f"p{number}" for number in own] and "p1" not in asked_parts


@pytest.mark.asyncio
async def test_the_outline_stays_when_the_second_question_fails():
    choice, _ = await chosen(
        [reply(SURVEY["id"]), dict(whose="own_group"), TimeoutError()]
    )
    assert choice.outline is not None and choice.empty == frozenset()


@pytest.mark.asyncio
async def test_figures_the_user_allows_to_be_made_up_leave_nothing_open():
    choice, inference = await chosen(reply(SURVEY["id"], sample=True))
    assert choice.sample and not choice.empty and len(inference.asked) == 1


def opened(slide, given="200 người trả lời, 60% rất hài lòng", outline=SURVEY):
    """One slide after the host left open what the user did not give."""
    number = number_of(outline, slide.pop("of"))
    held = deck_figures.Given(given)
    known = lambda text: text in given or held.gives(text)  # noqa: E731
    plan = dict(slides=[{"part": number, **slide}])
    (left,) = deck_outlines.with_open_details(plan, outline, {number}, known)["slides"]
    assert "part" not in left
    return left


def test_what_the_model_says_customers_said_is_left_open():
    """Measured 2026-12-29: six made-up opinions stood in the deck as real ones."""
    title = next(s["title"] for s in SURVEY["slides"] if "kiến" in s["title"])
    slide = opened(
        dict(
            of=title,
            layout="bullets",
            title="Ý kiến",
            bullets=["Khách A: 'Rất tốt'", "Khách B: 'Giao chậm'", "Ai cũng vui"],
            notes="Đọc to",
        )
    )
    assert slide["bullets"] == ["Khách A: ……", "Khách B: ……"] and "notes" not in slide


def test_a_table_nobody_gave_keeps_its_titles_and_what_is_known():
    title = SURVEY["slides"][number_of(SURVEY, "Kết quả chính") - 1]["title"]
    table = [["Mức", "Tỷ lệ"], ["Rất hài lòng", "60%"], ["Hài lòng", "35%"]]
    slide = opened(dict(of=title, layout="table", title="T", table=table))
    assert slide["table"][1:] == [["Rất hài lòng", "60%"], ["Hài lòng", "……"]]
    people = [
        ["Họ và tên", "Vai trò"],
        *([f"Người {n}", "Trưởng nhóm"] for n in "abcd"),
    ]
    slide = opened(dict(of=title, layout="table", title="T", table=people))
    assert slide["table"] == [people[0], *[["……", "……"]] * 3]


def test_a_slide_without_labels_gets_those_of_the_outline():
    outline = LIBRARY["khung-goi-von"]
    slide = opened(
        dict(of="Đội ngũ", layout="bullets", title="T", bullets=["Đội rất giỏi"]),
        outline=outline,
    )
    assert slide["bullets"] == ["Tên: ……", "Vai trò: ……", "Kinh nghiệm: ……"]


def test_a_slide_the_user_gave_facts_for_is_left_as_it_is():
    slide = dict(part=3, layout="bullets", title="T", bullets=["Tuổi: 20"])
    plan = deck_outlines.with_open_details(
        dict(slides=[slide]), SURVEY, {4}, lambda text: False
    )
    assert plan["slides"][0]["bullets"] == ["Tuổi: 20"] and "part" in slide
    for broken in (None, dict(slides=3), dict(slides=[3])):
        assert deck_outlines.with_open_details(broken, SURVEY, {4}, bool) == broken


def test_the_answer_names_the_slides_left_open():
    table = [["Mục", "Số"], ["Tháng 1", "……"]]
    plan = plan_of(
        dict(layout="title", title="Bìa", subtitle=""),
        dict(layout="table", title="Doanh thu", table=table),
        dict(layout="bullets", title="Cách làm", bullets=["Hỏi khách", "Ghi lại"]),
        dict(layout="bullets", title="Liên hệ", bullets=["Email: ……", "Tại Huế"]),
    )
    assert deck_outlines.open_slides(plan) == ["Doanh thu", "Liên hệ"]


@pytest.mark.parametrize(
    "text,given",
    [
        ("435 triệu", False),
        ("120 triệu", True),
        ("1.250 người", True),
        ("2,5%", True),
        ("25%", False),
        ("10 năm trong lĩnh vực công nghệ", False),
        ("chưa rõ", False),
    ],
)
def test_a_short_text_is_given_with_its_figure(text, given):
    source = "Tháng 10 bán 120 triệu cho 1250 người, tăng 2,5%"
    assert deck_figures.Given(source).gives(text) is given


def test_a_chart_of_zeros_is_a_chart_without_figures():
    """Measured 2026-12-29: revenue nobody gave was drawn as 0 for four months."""
    body = rows(("Tháng 1", 0), ("Tháng 2", 0), ("Tháng 3", 0))
    plan, _ = deck_figures.with_given_figures(plan_of(chart_slide(body=body)), SALES)
    (slide,) = plan["slides"]
    assert slide["layout"] == "table"
    assert {cell for row in slide["table"][1:] for cell in row[1:]} == {"……"}


def test_a_chart_that_only_counts_its_rows_is_a_list():
    """Measured 2026-12-30: the stages of a butterfly were drawn as columns of 1, 2, 3 and 4."""
    names = ["Trứng", "Ấu trùng", "Nhộng", "Bướm"]
    plan = plan_of(chart_slide(body=rows(*zip(names, (1, 2, 3, 4)))))
    told = "làm đúng 8 slide về vòng đời của bướm cho lớp 4"
    for page in ("", "gồm 1, 2, 3 rồi 4 giai đoạn"):
        kept, lines = deck_figures.with_given_figures(plan, told, read=page)
        slide = kept["slides"][0]
        assert (slide["layout"], slide["bullets"], lines) == ("bullets", names, [])
        assert "chart" not in slide
    # Figures of the user stay a chart.
    told = "số đơn mỗi tuần (triệu đồng): 1, 2, 3, 4"
    kept, _ = deck_figures.with_given_figures(plan, told)
    assert "chart" in kept["slides"][0]


def test_a_zero_nobody_said_is_not_a_figure():
    """Measured 2026-12-29: one month was given and the line fell to 0 for the others."""
    body = rows(("Tháng 11", 210), ("Tháng 10", 0), ("Tháng 9", 0))
    plan = plan_of(chart_slide(body=body))
    told = "doanh thu tháng 11 là 210"
    slide = deck_figures.with_given_figures(plan, told)[0]["slides"][0]
    assert [row[1] for row in slide["table"][1:]] == ["210", "……", "……"]
    told += ", tháng 10 và tháng 9 đóng cửa không bán"
    kept, lines = deck_figures.with_given_figures(plan, told)
    assert kept == plan and lines == []


def test_choices_that_are_all_the_same_are_a_fault():
    """Measured 2026-12-29: "Cá heo" stood for A, B, C and D."""
    good = dict(title="Câu 1", bullets=["Con nào biết bay?", "A. Chim", "B. Cá"])
    bad = dict(title="Câu 2", bullets=["Con nào bơi giỏi?", "A. Cá heo", "B. Cá heo"])
    assert plan_review.repeated_points(dict(slides=[good, bad, {"title": "x"}])) == [
        "Câu 2"
    ]


def test_a_chart_is_one_more_closed_layout():
    plan = validate_plan("pptx", plan_of(chart_slide(points=["Tăng đều"])))
    (slide,) = plan["slides"]
    assert slide["chart"]["rows"][1] == dict(name="Tháng 11", values=[135.5])
    assert slide["points"] == ["Tăng đều"] and slide["notes"] == ""
    texts = content_texts("pptx", plan)
    assert "Tháng 12" in texts and "Tăng đều" in texts


@pytest.mark.parametrize(
    "slide",
    [
        chart_slide(kind="radar"),
        chart_slide(series=()),
        chart_slide(series=("a", "b")),
        chart_slide(body=rows(("a", 1))),
        chart_slide(body=rows(*[(str(n), n) for n in range(13)])),
        chart_slide(body=rows(("a", "1"), ("b", 2))),
        chart_slide(body=rows(("a", True), ("b", 2))),
        chart_slide(body=rows(("a", float("nan")), ("b", 2))),
        chart_slide(body=rows(("a", float("inf")), ("b", 2))),
        chart_slide(body=rows(("", 1), ("b", 2))),
        chart_slide(kind="pie", body=rows(("a", -1), ("b", 2))),
        chart_slide(kind="pie", body=rows(("a", 0), ("b", 0))),
        chart_slide(points=["a"] * 4),
        dict(chart_slide(), bullets=["a"]),
    ],
)
def test_a_chart_that_can_not_be_drawn_is_refused(slide):
    with pytest.raises(OfficePlanError):
        validate_plan("pptx", plan_of(slide))


def mended(slide):
    plan = deck_figures.squared(plan_of(slide))
    validate_plan("pptx", plan)
    return plan["slides"][0]


def test_the_host_squares_the_chart_the_model_wrote():
    short = rows(("Tháng 1", 1, 2), ("Tháng 2", 3), ("Tháng 3", 5, 6, 7))
    chart = mended(chart_slide(series=("a", "b"), body=short))["chart"]
    assert [row["values"] for row in chart["rows"]] == [[1, 2], [5, 6]]
    # One slice alone is no chart; what is there stays in a table.
    table = mended(chart_slide(series=("a", "b"), body=rows(("x", 1, 2), ("y", 3))))
    assert table["layout"] == "table"
    assert table["table"][1:] == [["x", "1", "2"], ["y", "3", "……"]]
    # A series for every row, with one figure each, is one series.
    chart = mended(chart_slide(series=("Tháng 10", "Tháng 11", "Tháng 12")))["chart"]
    assert chart["series"] == ["Doanh thu quý 4"] and len(chart["rows"]) == 3
    assert mended(chart_slide(series=("",)))["chart"]["series"] == ["Doanh thu quý 4"]


@pytest.mark.parametrize(
    "kind,series,body,drawn",
    [
        ("pie", ("a", "b"), rows(("x", 1, 2), ("y", 3, 4)), "column"),
        ("pie", ("a",), rows(*[(f"m{n}", n) for n in range(1, 9)]), "column"),
        ("pie", ("a",), rows(("x", 5), ("y", -1)), "column"),
        ("pie", ("a",), rows(("x", 5), ("y", 1)), "pie"),
        ("column", ("a",), rows(("Thuê mặt bằng cửa hàng", 5), ("y", 1)), "bar"),
        ("line", ("a",), rows(("Thuê mặt bằng cửa hàng", 5), ("y", 1)), "line"),
    ],
)
def test_the_kind_of_chart_suits_its_figures(kind, series, body, drawn):
    assert mended(chart_slide(kind, series=series, body=body))["chart"]["kind"] == drawn


@pytest.mark.parametrize(
    "value", [None, 1, "x", {}, {"slides": 1}, {"slides": [1, {}]}]
)
def test_a_plan_that_is_no_deck_is_left_to_the_validator(value):
    assert deck_figures.squared(value) == value


@pytest.mark.parametrize(
    "value,unit,text,known",
    [
        (120, "triệu đồng", SALES, True),
        (120_000_000, "đồng", SALES, True),
        (135.5, "triệu đồng", SALES, True),
        (1200, "triệu đồng", SALES, True),
        (1.2, "tỷ đồng", SALES, True),
        (150, "triệu đồng", SALES, False),
        (0, "triệu đồng", SALES, True),
        (-120, "triệu đồng", SALES, True),
        (1250, "người", "có 1.250 người", True),
        (1.25, "", "có 1.250 người", True),
        (12.5, "%", "đạt 12,5%", True),
        (120_000_000, "đồng", "Doanh thu (triệu đồng): 120; 135", True),
        (20, "triệu đồng", "lãi hai mươi triệu", True),
    ],
)
def test_a_figure_of_a_chart_is_looked_up_in_the_users_words(value, unit, text, known):
    assert deck_figures.Given(text).holds(value, unit) is known


def test_a_chart_shows_only_figures_the_user_gave():
    body = rows(("Tháng 10", 120), ("Tháng 11", 135.5), ("Tháng 12", 999))
    plan = plan_of(chart_slide(body=body))
    kept, lines = deck_figures.with_given_figures(plan, SALES)
    assert [row["name"] for row in kept["slides"][0]["chart"]["rows"]] == [
        "Tháng 10",
        "Tháng 11",
    ]
    assert len(lines) == 1 and "Tháng 12" in lines[0]
    assert plan["slides"][0]["chart"]["rows"] == body
    # Nothing given: a table to fill in, no invented bars.
    kept, lines = deck_figures.with_given_figures(plan, "Làm slide gọi vốn")
    slide = kept["slides"][0]
    assert slide["layout"] == "table"
    assert [row[1] for row in slide["table"][1:]] == ["……"] * 3
    assert lines == [] and deck_outlines.open_slides(kept) == [slide["title"]]
    validate_plan("pptx", kept)
    # Made up on request: they stay, and the answer says so.
    kept, lines = deck_figures.with_given_figures(plan, "số giả định", sample=True)
    assert kept == plan and "minh họa" in lines[0]


def test_the_rest_of_a_hundred_per_cent_is_no_invention():
    body = rows(("Bán lẻ", 55), ("Bán sỉ", 30), ("Còn lại", 15))
    plan = plan_of(chart_slide("pie", "%", body=body))
    kept, lines = deck_figures.with_given_figures(plan, "bán lẻ 55%, bán sỉ 30%")
    assert kept == plan and lines == []


@pytest.mark.parametrize("design", [None, *DESIGNS])
def test_every_design_draws_a_native_chart_without_a_workbook_inside(design):
    slides = [
        chart_slide(points=["Tháng 12 cao nhất"]),
        chart_slide("line"),
        chart_slide(
            "bar", series=("Dự kiến", "Thực tế"), body=rows(("a", 1, 2), ("b", 3, 4))
        ),
        chart_slide("pie", "%", body=rows(("a", 55), ("b", 45))),
    ]
    more = {"design": DESIGNS[design]} if design else {}
    data, _ = create("pptx", validate_plan("pptx", plan_of(*slides, **more)), {})
    assert b"embeddings/" not in data
    deck = Presentation(io.BytesIO(data))
    for slide, item in zip(deck.slides, slides):
        (shape,) = [shape for shape in slide.shapes if shape.has_chart]
        plot = shape.chart.plots[0]
        assert list(plot.categories) == [row["name"] for row in item["chart"]["rows"]]
        assert [series.name for series in plot.series] == item["chart"]["series"]
        assert 0 <= shape.left and shape.left + shape.width <= deck.slide_width
        assert 0 <= shape.top and shape.top + shape.height <= deck.slide_height
        assert not shape.chart._chartSpace.xpath("c:externalData")
        assert shape.chart._chartSpace.xpath("c:chart/c:plotArea")


def test_a_total_of_the_users_figures_is_not_called_made_up():
    source = "tháng 10 120 triệu, tháng 11 135 triệu, tháng 12 180 triệu, chi 260 triệu"
    texts = ["Tổng doanh thu 435 triệu", "Còn lại 175 triệu", "Thưởng 77 triệu"]
    assert len(invented_amounts(texts, source)) == 1
    assert len(invented_amounts(texts, "chi 260 triệu")) == 3


def test_a_figure_in_a_chart_is_in_the_file():
    assert deck_figures.chart_texts(plan_of(chart_slide()))[:2] == [
        "120 triệu đồng",
        "135,5 triệu đồng",
    ]


def test_the_answer_reads_what_the_chart_shows():
    plan = validate_plan("pptx", plan_of(chart_slide(points=["Tháng 12 cao nhất"])))
    lines, stats = describe_plan("pptx", plan)
    text = "\n".join(lines)
    assert "1 slide biểu đồ" in text and stats["charts"] == 1
    assert "biểu đồ cột Doanh thu (triệu đồng): Tháng 10: 120; Tháng 11: 135,5" in text
    assert "Tháng 12: 1.200" in text and "Tháng 12 cao nhất" in text


def test_a_slide_follows_the_line_its_title_names():
    """Measured 2026-12-29: the numbers slipped by one after a slide of contents."""
    outline = LIBRARY["khung-bao-ve-luan-van"]
    titles = [
        "Khóa luận về mạng xã hội",
        "Phương pháp nghiên cứu",
        "Kết luận và cảm ơn",
    ]
    slides = [dict(title=title, part=5) for title in titles]
    held = [0, number_of(outline, "Phương pháp nghiên cứu")]
    found = deck_outlines.lines_of(slides, outline)
    assert found[1] == held[1]
    assert found[0] in (0, 5) and "own" not in outline["slides"][found[2] - 1]


def test_rows_nobody_can_fill_are_shown_three_times_at_most():
    table = [["Việc", "Người làm"], ["Dọn kho", "……"], *[["……", "……"]] * 8]
    shown = deck_outlines.opened_table(table, lambda text: False)
    assert shown == [table[0], ["Dọn kho", "……"], *[["……", "……"]] * 2]


@pytest.mark.parametrize(
    "say,count",
    [
        ("tên, vai trò, kinh nghiệm", ["Tên: ……", "Vai trò: ……", "Kinh nghiệm: ……"]),
        ("vài ý kiến được trích lại", ["……"] * 3),
        ("tên và vai trò", ["Tên: ……", "Vai trò: ……"]),
    ],
)
def test_the_labels_of_an_open_slide(say, count):
    assert deck_outlines.labels(say) == count


def test_rows_of_zeros_nobody_gave_do_not_pad_a_table():
    """Measured 2026-12-29: a survey of three answers got a "Không rõ 0%"."""
    table = [
        ["Lựa chọn", "Tỷ lệ"],
        ["Hài lòng", "90%"],
        ["Không rõ", "0%"],
        ["Khác", "0"],
    ]
    assert deck_outlines.without_padding(table, lambda text: text == "0") == table[:2]
    said = deck_outlines.without_padding(table, lambda text: text == "Khác")
    assert said == [*table[:2], table[3]]
    zeros = [table[0], ["Khác", "0"]]
    assert deck_outlines.without_padding(zeros, lambda text: False) == zeros


@pytest.mark.parametrize(
    "ranked, looks",
    [
        (["khoi-mau", "co-dien", "toi-gian"], {"khoi-mau", "toi-gian"}),
        (["toi-gian", "bao-giay", "co-dien"], {"toi-gian", "bao-giay"}),
        (["co-dien", "toi-gian", "bao-giay"], {"co-dien"}),
        (["co-dien", "co-dien", "co-dien"], {"co-dien"}),
    ],
)
def test_the_plain_look_is_used_only_when_it_suits_best(ranked, looks):
    """Measured 2026-12-29: a shop report came out white, for the plain look was second."""
    answer = dict(designs=ranked, look_asked=False, color="khong")
    assert {deck_designs.picked(answer, seed) for seed in range(40)} == looks


def test_a_joined_slide_holds_its_open_line_too():
    """Measured 2026-12-29: a thesis without results got a conclusion the model made up."""
    outline = template_catalog.usable("outline")["khung-bao-ve-luan-van"]
    empty = set(deck_outlines.own_slides(outline))
    names = {
        number: slide["title"] for number, slide in enumerate(outline["slides"], 1)
    }
    titles = ["Kết luận và cảm ơn", "Mục tiêu và câu hỏi nghiên cứu", "Cảm ơn"]
    slides = [dict(title=title) for title in titles]
    found = deck_outlines.lines_of(slides, outline, empty)
    assert [names[number] for number in found] == [
        "Kết luận và hướng phát triển",
        "Mục tiêu và câu hỏi nghiên cứu",
        "Cảm ơn",
    ]
    slides[0] |= dict(layout="bullets", bullets=["Mạng xã hội làm giảm điểm số."])
    plan = dict(title="Khóa luận", slides=slides)
    opened = deck_outlines.with_open_details(plan, outline, empty, lambda text: False)
    assert "giảm điểm" not in str(opened)


@pytest.mark.parametrize("asked, size", [(10, (10, 10)), (None, None), (99, None)])
def test_the_schema_holds_the_number_of_slides_asked_for(asked, size):
    schema = response_schema("pptx")
    slides = schema["properties"]["slides"]
    made = document_tools.with_slide_count(schema, asked)["properties"]["slides"]
    assert (made["minItems"], made["maxItems"]) == (
        size or (slides["minItems"], slides["maxItems"])
    )


def test_the_answers_of_a_question_get_no_numbers():
    points = ["Con nào kêu meo meo?", "A. Chó", "B. Mèo", "C. Gà", "D. Vịt"]
    form, pairs = deck_forms.points_form("Câu hỏi 1", points, 0)
    assert form == "list" and [text for _, text in pairs] == points


def test_the_slices_of_a_pie_never_share_a_color():
    """Seen 2026-12-29: one design has the same red twice, so two shares looked like one."""
    for design in template_catalog.usable("deck").values():
        colors = design["colors"]
        accents = deck_charts.told_apart(colors)
        shown = [colors[f"accent{deck_charts.ACCENTS.index(a) + 1}"] for a in accents]
        assert len(set(shown)) == len(shown) >= 3, design["id"]
        assert colors["lt1"] not in shown
    assert deck_charts.told_apart(None) == deck_charts.ACCENTS


def test_lines_left_open_are_no_repetition():
    """Measured 2026-12-29: a survey deck was planned twice for its three open lines."""
    slide = dict(title="Ý kiến tiêu biểu", bullets=["……"] * 3)
    assert not plan_review.repeated_points(dict(slides=[slide]))
    slide["bullets"] += ["Phục vụ nhanh", "Phục vụ nhanh"]
    assert plan_review.repeated_points(dict(slides=[slide])) == ["Ý kiến tiêu biểu"]


def test_a_chart_keeps_the_figures_of_a_page_of_this_turn():
    """The losses at Điện Biên Phủ were read on the web and then emptied."""
    body = [dict(name="Tử trận", values=[2293]), dict(name="Mất tích", values=[1729])]
    plan = plan_of(chart_slide(body=body))
    page = "2.293 tử trận, 1.729 mất tích, viện trợ ba tỷ đồng"
    kept, lines = deck_figures.with_given_figures(plan, "làm slide", read=page)
    assert kept["slides"][0]["chart"]["rows"] == body and lines == []
    body[1]["values"] = [1800]
    plan = plan_of(chart_slide(body=body))
    kept, _ = deck_figures.with_given_figures(plan, "làm slide", read=page)
    assert kept["slides"][0]["table"][1:] == [["Tử trận", "2.293"], ["Mất tích", "……"]]


def figures(*entries):
    """The chart as the planner writes it: every figure with both its names."""
    keys = ("name", "series", "value")
    slide = chart_slide()
    slide["chart"] = dict(
        kind="column",
        unit="triệu đồng",
        figures=[dict(zip(keys, entry, strict=True)) for entry in entries],
    )
    return slide


@pytest.mark.parametrize(
    "entries,series,drawn",
    [
        (
            [("Q1", "Thu", 120), ("Q2", "Thu", 150), ("Tổng", "Thu", 270)],
            ["Thu"],
            [("Q1", [120]), ("Q2", [150])],
        ),
        # The names stand in the place of what is measured.
        (
            [("Doanh thu", "Q1", 120), ("Doanh thu", "Q2", 150)],
            ["Doanh thu"],
            [("Q1", [120]), ("Q2", [150])],
        ),
        (
            [("Q1", "Thu quý 1", 120), ("Q2", "Thu quý 2", 150)],
            ["Doanh thu quý 4"],
            [("Q1", [120]), ("Q2", [150])],
        ),
        (
            [("Q1", "Thu", 9), ("Q1", "Chi", 5), ("Q2", "Chi", 6), ("Q2", "Thu", 8)],
            ["Thu", "Chi"],
            [("Q1", [9, 5]), ("Q2", [8, 6])],
        ),
        # A total alone with one part is all there is.
        (
            [("Q4", "Thu", 190), ("Tổng", "Thu", 595)],
            ["Thu"],
            [("Q4", [190]), ("Tổng", [595])],
        ),
    ],
)
def test_figures_that_carry_both_names_become_series_and_rows(entries, series, drawn):
    """Measured 2026-12-29: the deck of a café showed one of the four quarters it was given."""
    chart = mended(figures(*entries))["chart"]
    assert chart["series"] == series
    assert [(row["name"], row["values"]) for row in chart["rows"]] == drawn


def test_a_figure_that_is_missing_leaves_its_row_out():
    entries = [("Q1", "Thu", 9), ("Q1", "Chi", 5), ("Q2", "Thu", 8), ("Q2", "Chi", 6)]
    chart = mended(figures(*entries, ("Q3", "Thu", 7)))["chart"]
    assert [row["name"] for row in chart["rows"]] == ["Q1", "Q2"]


def test_the_nearest_title_beats_the_number_of_the_model():
    """ "Kế hoạch năm 2027" was numbered as the plan for the year that is over, and emptied."""
    outline = LIBRARY["khung-bao-cao-kinh-doanh"]
    number = {item["title"]: n for n, item in enumerate(outline["slides"], 1)}
    over, ahead = number["Thực hiện so với kế hoạch"], number["Kế hoạch kỳ tới"]
    slides = [
        dict(title="Kế hoạch năm 2027", part=over, bullets=["Quý 1: thêm món mới"]),
        dict(title="Bức tranh chung", part=over, bullets=["Đạt: 80%"]),
    ]
    assert deck_outlines.lines_of(slides, outline, {over}) == [ahead, over]
    plan = deck_outlines.with_open_details(
        dict(slides=slides), outline, {over}, lambda text: False
    )
    assert plan["slides"][0]["bullets"] == ["Quý 1: thêm món mới"]
    assert plan["slides"][1]["bullets"] == ["Đạt: ……"]


def test_a_table_says_nothing_twice():
    """A hot line stood in five rows of a slide, three of them without a number."""
    head = ["Tên dịch vụ", "Số điện thoại"]
    child = "Tổng đài Bảo vệ Trẻ em"
    rows = [["Trạm y tế", "……"], ["Trạm y tế", "……"], ["Cấp cứu", "115"]]
    rows += [[child, "111"], [child, "……"], [child, "……"]]
    plan = {
        "slides": [{"title": "Số cần nhớ", "table": [head, *rows]}, {"title": "Hết"}]
    }
    kept = deck_outlines.without_repeats(plan)["slides"]
    assert kept[0]["table"] == [head, rows[0], rows[2], rows[3]] and kept[1] == {
        "title": "Hết"
    }
    # Two sales of one thing are two rows, and a row without a name is left to its writer.
    sales = [["Hàng", "Tiền"], ["Sữa", "10"], ["Sữa", "20"], ["", ""], ["", "5"]]
    plan = {"slides": [{"title": "Bán", "table": sales}]}
    assert deck_outlines.without_repeats(plan)["slides"][0]["table"] == sales


def test_a_slide_has_few_enough_points_to_be_read():
    """Sixteen points stood on each of four slides for children (measured 2026-12-29)."""

    def most(request):
        schema = deck_outlines.readable(response_schema("pptx"), request)
        return {
            key: layout["properties"][key]["maxItems"]
            for layout in schema["properties"]["slides"]["items"]["anyOf"]
            for key in ("bullets", "left", "right")
            if key in layout["properties"]
        }

    lean, room = dict(bullets=6, left=5, right=5), dict(bullets=8, left=8, right=8)
    assert most("slide về vòng tuần hoàn của nước cho lớp 5") == lean
    assert most("làm slide nội quy gồm 8 điểm") == room
    assert most("Đưa văn bản này lên slide. " + "Nội dung. " * 80) == room


def test_one_open_point_gets_the_others_of_its_slide():
    """Four made up products went and "Đồ ăn nhẹ: ……" stood alone (2026-12-30)."""
    points = ["Cà phê phin và cà phê sữa đá.", "Đồ ăn nhẹ: bánh ngọt, bánh mì"]
    say = "mô tả ngắn, dành cho ai"
    opened = deck_outlines.opened_points(points, say, lambda text: False)
    assert opened == ["Đồ ăn nhẹ: ……", "Mô tả ngắn: ……", "Dành cho ai: ……"]
    known = deck_outlines.opened_points(["Có bán bánh mì"], say, lambda text: True)
    assert known == ["Có bán bánh mì"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "whose, outline, questions",
    [
        ("public", "khung-quoc-gia-dia-danh", 3),
        ("own_group", "khung-gioi-thieu-ban-than", 3),
    ],
)
async def test_a_public_subject_does_not_ask_for_facts_of_the_user(
    whose, outline, questions
):
    """The old town of Hội An had "Quê quán: ……" on a slide (2026-12-30)."""
    again = reply("khung-quoc-gia-dia-danh") if whose == "public" else {}
    replies = [reply("khung-gioi-thieu-ban-than"), dict(whose=whose), again]
    choice, inference = await chosen(replies, "làm slide giới thiệu Phố cổ Hội An")
    assert choice.outline["id"] == outline
    assert len(inference.asked) == questions
    if whose == "public":
        offered = inference.asked[2][1]["schema"]["properties"]["outline"]["enum"]
        assert "khung-gioi-thieu-ban-than" not in offered


@pytest.mark.asyncio
async def test_the_first_outline_stays_when_the_subject_is_not_answered():
    replies = [reply("khung-gioi-thieu-ban-than"), RuntimeError("busy"), {}]
    choice, _ = await chosen(replies, "làm slide giới thiệu Phố cổ Hội An")
    assert choice.outline["id"] == "khung-gioi-thieu-ban-than"
