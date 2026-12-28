"""Slide decks in the designs of the library: data, forms, drawing and the choice (ADR-236)."""

import asyncio
import copy
import io
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from PIL import Image
from pptx import Presentation

from apps.harness import deck_designs
from src.application.services import deck_design
from src.application.services.deck_forms import deck_forms
from src.application.services.office_plan_contract import validate_plan
from src.infrastructure.office_create_worker import create

PICTURE = "11111111-1111-4111-8111-111111111111"
LIBRARY = deck_design.library()
LONG = "Phối hợp với chính quyền địa phương giải quyết khó khăn của từng hộ gia đình"
SLIDES = [
    dict(
        layout="title", title="Trà sen Tây Hồ", subtitle="Câu lạc bộ\nTháng 12 năm 2026"
    ),
    dict(layout="bullets", title="Hương vị", bullets=["Mùi: thơm nhẹ", "Vị: chát dịu"]),
    dict(
        layout="bullets",
        title="Các bước",
        bullets=["Bước 1: Hái sen", "Bước 2: Ủ trà", "Bước 3: Sấy"],
    ),
    dict(
        layout="bullets",
        title="Con số",
        bullets=["Bông sen: 1.000", "Số ngày: 21 ngày"],
    ),
    dict(layout="bullets", title="Tiêu chí", bullets=[LONG] * 8),
    dict(
        layout="bullets",
        title="Hồ Tây",
        bullets=["Sen nở từ tháng 5", "Người dân hái sớm"],
        image=PICTURE,
        fill_image=True,
    ),
    dict(layout="two_column", title="So sánh", left=[LONG] * 5, right=["Giá vừa"]),
    dict(layout="table", title="Lịch", table=[["Giờ", "Việc"], ["05:30", "Hái sen"]]),
]


def picture():
    data = io.BytesIO()
    Image.new("RGB", (640, 640), "green").save(data, "PNG")
    return data.getvalue()


def deck(design, slides=SLIDES):
    plan = dict(title="Trà sen", slides=copy.deepcopy(slides), design=design)
    plan = validate_plan("pptx", plan, allow_images=True)
    data, _ = create("pptx", plan, {PICTURE: picture()})
    return Presentation(io.BytesIO(data))


def words(shapes):
    text = [shape.text_frame.text for shape in shapes if shape.has_text_frame]
    text += [
        cell.text
        for shape in shapes
        if shape.has_table
        for row in shape.table.rows
        for cell in row.cells
    ]
    return " ".join(" ".join(text).split())


def test_the_library_holds_designs_of_the_personal_edition_only():
    assert len(LIBRARY) >= 30
    assert all(item["editions"] == ["ca_nhan"] for item in LIBRARY.values())
    assert deck_design.of_edition(LIBRARY, "hanh_chinh") == {}
    assert set(deck_design.of_edition(LIBRARY)) == set(LIBRARY)


@pytest.mark.parametrize("name", LIBRARY)
def test_text_can_be_read_in_every_design_and_every_color(name):
    for tint in (None, *deck_design.TINTS):
        design = (
            LIBRARY[name] if tint is None else deck_design.tinted(LIBRARY[name], tint)
        )
        colors = design["colors"]
        assert deck_design.contrast(colors["dk1"], colors["lt1"]) >= 7, (name, tint)
        assert deck_design.contrast(colors["dk1"], colors["lt2"]) >= 4.5, (name, tint)
        assert deck_design.contrast(colors["dk2"], colors["lt1"]) >= 4.5, (name, tint)


@pytest.mark.parametrize("name", LIBRARY)
def test_every_design_draws_every_form_inside_the_slide(name):
    drawn = deck(LIBRARY[name])
    assert len(drawn.slides) == len(SLIDES)
    for slide, item in zip(drawn.slides, SLIDES):
        text = words(slide.shapes)
        assert item["title"] in text
        for shape in slide.shapes:
            assert shape.left >= 0 and shape.top >= 0
            assert shape.left + shape.width <= drawn.slide_width + 1
            assert shape.top + shape.height <= drawn.slide_height + 1
        for value in item.get("bullets", ()):
            for part in value.split(": "):
                assert part in text, (name, value)
    fonts = {
        run.font.name
        for slide in drawn.slides
        for shape in slide.shapes
        if shape.has_text_frame
        for paragraph in shape.text_frame.paragraphs
        for run in paragraph.runs
    }
    assert fonts <= {None, "Times New Roman"}


def test_the_form_follows_what_the_points_say():
    forms = [form for form, _ in deck_forms(SLIDES)]
    assert forms[2] == "steps" and forms[3] == "numbers"
    assert forms[5].startswith("picture")
    assert forms[6:] == ["two_column", "table"]


def test_a_picture_of_the_user_is_not_cut():
    slide = dict(SLIDES[5])
    slide.pop("fill_image")
    kept = deck(LIBRARY["dem"], [SLIDES[0], slide]).slides[1]
    shown = next(shape for shape in kept.shapes if shape.shape_type == 13)
    assert (
        shown.crop_left == shown.crop_right == shown.crop_top == shown.crop_bottom == 0
    )
    assert abs(shown.width - shown.height) < 20000


def test_a_deck_without_a_design_keeps_the_classic_look_and_a_two_line_subtitle():
    plan = validate_plan(
        "pptx", dict(title="Trà sen", slides=copy.deepcopy(SLIDES[:2]))
    )
    data, _ = create("pptx", plan, {})
    cover = Presentation(io.BytesIO(data)).slides[0]
    assert "Tháng 12 năm 2026" in words(cover.shapes)


@pytest.mark.parametrize(
    "change",
    [
        {"colors": {"dk1": "red"}},
        {"cover": {}},
        {"extra": 1},
        {"editions": ["khac"]},
    ],
)
def test_a_broken_design_is_refused(change):
    with pytest.raises(deck_design.DesignError):
        deck_design.check_design({**LIBRARY["dem"], **change})


class Core:
    """Answers the closed question with a fixed object, or fails."""

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def plan(self, messages, *, schema, now):
        self.asked.append((messages, schema))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return json.dumps(self.answer), None


def choose(answer, identifier="a"):
    core = Core(answer)
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=core))
    tools = SimpleNamespace(app=SimpleNamespace(state=state), clock=datetime.now)
    call = SimpleNamespace(
        identifier=identifier, owner_text="slide về trà màu đỏ", argument=""
    )
    return asyncio.run(
        deck_designs.chosen_design(tools, call, dict(slides=SLIDES))
    ), core


def answer(*designs, asked=False, color="khong"):
    words = "" if color == "khong" else "Màu  ĐỎ"
    return dict(designs=list(designs), look_asked=asked, color_words=words, color=color)


def test_the_look_asked_for_is_used_in_the_color_asked_for():
    (design, line), core = choose(
        answer("dem", "pastel", "le-hoi", asked=True, color="do")
    )
    assert design["id"] == "dem"
    assert design["colors"] == deck_design.tinted(LIBRARY["dem"], "do")["colors"]
    assert "Nền tối" in line and "Pastel" in line
    assert "slide về trà" in core.asked[0][0][0]["content"]


def test_decks_on_one_topic_take_turns_between_the_two_best_looks():
    looks = {
        choose(answer("dem", "pastel", "le-hoi"), str(number))[0][0]["id"]
        for number in range(30)
    }
    assert looks == {"dem", "pastel"}


def test_the_classic_look_gives_way_to_a_color_asked_for():
    classic = answer("co-dien", "dem", "pastel", asked=True)
    assert choose(classic)[0] == (None, "")
    assert (
        choose({**classic, "color_words": "màu đỏ", "color": "do"})[0][0]["id"] == "dem"
    )


@pytest.mark.parametrize(
    "failure", [RuntimeError("down"), TimeoutError(), {"designs": []}]
)
def test_a_deck_is_still_made_when_the_look_cannot_be_chosen(failure):
    assert choose(failure)[0] == (None, "")


def test_a_cancelled_turn_stays_cancelled():
    with pytest.raises(asyncio.CancelledError):
        choose(asyncio.CancelledError())


def test_an_edition_without_designs_keeps_the_classic_look_and_asks_nothing(
    monkeypatch,
):
    monkeypatch.setattr(deck_design, "library", dict)
    chosen, core = choose(answer("dem", "pastel", "le-hoi"))
    assert chosen == (None, "") and core.asked == []


@pytest.mark.parametrize("words", ["", "màu cam", "nền xanh"])
def test_a_color_the_user_did_not_name_is_ignored(words):
    invented = {**answer("dem", "pastel", "le-hoi", asked=True), "color": "cam"}
    (design, _), _ = choose({**invented, "color_words": words})
    assert design["colors"] == LIBRARY["dem"]["colors"]
