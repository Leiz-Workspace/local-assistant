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

from apps.harness import deck_designs, deck_shows
from src.application.services import deck_design, deck_icons, editions
from src.application.services.deck_forms import deck_forms, deck_tones
from src.application.services.office_plan_contract import OfficePlanError, validate_plan
from src.infrastructure import deck_render, office_create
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
    assert editions.allowed(LIBRARY, "hanh_chinh") == {}
    assert set(editions.allowed(LIBRARY)) == set(LIBRARY)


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


@pytest.mark.parametrize("design", [None, *sorted(LIBRARY)[:2]])
def test_each_side_of_two_columns_says_whose_it_is(design):
    """Two lists on the forces at Điện Biên Phủ did not say which army was which."""
    slide = dict(
        layout="two_column",
        title="So sánh lực lượng",
        heads=["Pháp", "Việt Nam"],
        left=["10.800 người", "10 xe tăng"],
        right=["53.800 người"],
    )
    plan = dict(
        title="Bài", slides=[slide], **({"design": LIBRARY[design]} if design else {})
    )
    plan = validate_plan("pptx", plan)
    data, _ = create("pptx", plan, {})
    lists = [
        [(p.text, bool(p.runs[0].font.bold)) for p in shape.text_frame.paragraphs]
        for shape in list(Presentation(io.BytesIO(data)).slides)[0].placeholders
        if shape.placeholder_format.idx in (1, 2)
    ]
    assert lists[0][:2] == [("Pháp", True), ("10.800 người", False)]
    assert lists[1] == [("Việt Nam", True), ("53.800 người", False)]
    same = dict(slide, heads=["Ý", "Ý"])
    assert (
        "heads"
        not in validate_plan("pptx", dict(title="B", slides=[same]))["slides"][0]
    )


# ---------------------------------------------------------------------------------------------
# Diagrams, icons, grounds and the cover (ADR-247).

STAGES = ["Bay hơi: Nắng làm nước bốc hơi", "Ngưng tụ: Hơi nước thành mây"]
STAGES += ["Mưa: Hạt nước rơi xuống", "Chảy về: Nước theo sông ra biển"]
NAMES = ["sun", "cloud", "cloud-rain", "waves"]


def bullets(title, points, **look):
    return dict(layout="bullets", title=title, bullets=points, **look)


RICH = [
    dict(
        layout="title", title="Nước", subtitle="Lớp 5", image=PICTURE, fill_image=True
    ),
    bullets("Vòng tuần hoàn", STAGES, show="cycle", icons=NAMES),
    bullets("Nguồn nước", STAGES, show="branches", icons=NAMES),
    bullets("Nguồn khác", STAGES, show="branches"),
    bullets("Thí nghiệm", STAGES, show="steps", icons=NAMES),
    bullets("Việc nên làm", STAGES, show="plain", icons=NAMES),
    bullets("Con số", ["Nước mặn: 97%", "Nước ngọt: 3%"]),
    bullets("Sáu ý", [f"Ý kiến {n}" for n in "abcdef"], icons=[*NAMES, "leaf", "star"]),
    bullets("Tổng kết", STAGES, show="plain", icons=NAMES),
]


@pytest.mark.parametrize("name", LIBRARY)
def test_diagrams_icons_and_a_picture_cover_stay_inside_every_design(name):
    drawn = deck(LIBRARY[name], RICH)
    for slide, item in zip(drawn.slides, RICH):
        text = words(slide.shapes)
        assert item["title"] in text
        for value in item.get("bullets", ()):
            assert all(part in text for part in value.split(": ")), (name, value)
        for shape in slide.shapes:
            assert shape.left >= 0 and shape.top >= 0
            assert shape.left + shape.width <= drawn.slide_width + 1
            assert shape.top + shape.height <= drawn.slide_height + 1
    icons = [s.name for s in drawn.slides[1].shapes if s.name.startswith("Icon ")]
    assert sorted(icons) == sorted(f"Icon {one}" for one in NAMES)
    assert any(shape.shape_type == 13 for shape in drawn.slides[0].shapes)


def test_a_deck_changes_its_forms_and_its_grounds():
    forms = [form for form, _ in deck_forms(RICH)]
    assert forms[1:4] == ["cycle", "branches", "cards"]
    assert all(one != two for one, two in zip(forms, forms[1:]))
    tones = deck_tones(RICH, deck_forms(RICH))
    assert tones[1] == "strong" and tones[-1] == "strong"
    assert ("strong", "strong") not in set(zip(tones, tones[1:]))
    layouts = {s.slide_layout.name for s in deck(LIBRARY["hoc-duong"], RICH).slides}
    assert {"Trang bìa có ảnh", "Trang nền đậm", "Chỉ tiêu đề"} <= layouts


def test_long_points_are_not_squeezed_into_a_diagram():
    long = bullets("Vòng đời", [LONG + ", " + LONG] * 4, show="cycle")
    assert deck_forms([long])[0][0] not in ("cycle", "branches", "steps")


@pytest.mark.parametrize(
    "look",
    [
        dict(show="spiral"),
        dict(icons=["sun"]),
        dict(icons=["sun", "cloud", "rain", "no-such"]),
        dict(icons="sun"),
        dict(icons=[1, 2, 3, 4]),
    ],
)
def test_an_unknown_diagram_or_icon_is_refused(look):
    slides = [bullets("Nước", STAGES, **look)]
    with pytest.raises(OfficePlanError):
        validate_plan("pptx", dict(title="Nước", slides=slides))


def ask_shows(answer, slides=None):
    core = Core(answer)
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=core))
    tools = SimpleNamespace(app=SimpleNamespace(state=state), clock=datetime.now)
    call = SimpleNamespace(identifier="a", owner_text="")
    plan = dict(title="Nước", slides=slides or [bullets("Nước", STAGES)])
    return asyncio.run(deck_shows.with_shows(tools, call, plan)), plan, core


def test_core_names_the_diagram_and_the_icons_of_each_slide():
    twice = [[name, "star"] for name in NAMES]
    said = dict(
        slide_1=dict(
            after_last="first_again", other_order="wrong", show="cycle", icons=twice
        )
    )
    richer, _, core = ask_shows(said)
    assert richer["slides"][0]["show"] == "cycle"
    assert richer["slides"][0]["icons"] == NAMES
    assert "Bay hơi" in core.asked[0][0][0]["content"]
    validate_plan("pptx", richer)


def test_one_icon_again_and_again_gives_way_to_numbers():
    said = dict(
        slide_1=dict(
            after_last="ends",
            other_order="still_right",
            show="plain",
            icons=[["sun", "sun"]] * 4,
        )
    )
    assert "icons" not in ask_shows(said)[0]["slides"][0]
    said = dict(
        slide_1=dict(
            after_last="ends",
            show="plain",
            icons=[[n, "leaf"] for n in "sun sun".split()],
        )
    )
    said["slide_1"]["icons"] += [["waves", "sun"], ["sun", "cloud"]]
    richer = ask_shows(said)[0]["slides"][0]
    assert richer["icons"] == ["sun", "leaf", "waves", "cloud"]


def test_dates_that_come_again_are_no_line_of_time():
    causes = ["Quý 3: Mưa nhiều", "Quý 3: Thiếu người", "Quý 1: Ít quảng cáo"]
    assert deck_forms([bullets("Nguyên nhân", causes)])[0][0] in ("cards", "rows")
    plan = ["Quý 1: Quảng cáo", "Quý 2: Mở thêm chỗ", "Quý 3: Tuyển người"]
    assert deck_forms([bullets("Kế hoạch", plan)])[0][0] == "steps"


@pytest.mark.parametrize("failure", [RuntimeError("down"), TimeoutError(), {}])
def test_a_deck_is_drawn_as_before_when_core_does_not_answer(failure):
    richer, plan, _ = ask_shows(failure)
    assert richer == plan


def test_slides_with_a_picture_a_table_or_one_point_are_not_asked_about():
    slides = [RICH[0], SLIDES[5], SLIDES[7], bullets("Một ý", ["Nước quý"])]
    richer, plan, core = ask_shows({}, slides)
    assert richer == plan and core.asked == []


def test_every_icon_has_a_use_and_an_outline_inside_its_field():
    assert len(deck_icons.icons()) >= 120
    assert all(deck_icons.outline(name) for name in deck_icons.icons())


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["hoc-duong", "dem"])
async def test_a_rich_deck_is_drawn_inside_the_sandbox(name):
    """The worker sees the code and little else: the icons were missing there (2026-12-29)."""
    if not office_create.ready("pptx"):
        pytest.skip("the office worker is not available here")
    plan = dict(title="Nước", slides=copy.deepcopy(RICH), design=LIBRARY[name])
    worker = office_create.OfficeWorker()
    data, checks = await worker.create("pptx", plan, [(PICTURE, picture())])
    assert checks["slides"] == len(RICH)
    first = Presentation(io.BytesIO(data)).slides[1]
    assert sum(shape.name.startswith("Icon ") for shape in first.shapes) == 4


def test_what_does_not_come_again_is_no_ring():
    said = dict(
        after_last="ends",
        other_order="still_right",
        show="cycle",
        icons=[[n, "star"] for n in NAMES],
    )
    assert ask_shows(dict(slide_1=said))[0]["slides"][0]["show"] == "plain"
    said["show"] = "steps"
    assert ask_shows(dict(slide_1=said))[0]["slides"][0]["show"] == "plain"
    said["other_order"] = "wrong"
    assert ask_shows(dict(slide_1=said))[0]["slides"][0]["show"] == "steps"
    # Facts about a cycle are not its stages, though the cycle does come again.
    said |= dict(show="cycle", after_last="first_again", other_order="still_right")
    assert ask_shows(dict(slide_1=said))[0]["slides"][0]["show"] == "plain"


@pytest.mark.parametrize("found", [None, 2])
def test_a_deck_has_one_ring(found):
    """In the running app (2026-12-30) six of eight slides were rings."""
    slides = [
        dict(layout="bullets", title=f"Giai đoạn {n}", bullets=["Một", "Hai", "Ba"])
        for n in range(4)
    ]
    if found is not None:
        slides[found]["show"] = "cycle"
    said = dict(
        after_last="first_again",
        other_order="wrong",
        show="cycle",
        icons=[["leaf", "sun"]] * 3,
    )
    plan = dict(title="Bướm", slides=slides)
    answer = {f"slide_{n + 1}": said for n in range(4)}
    richer = deck_shows.shown(plan, dict(enumerate(slides)), answer)
    shows = [slide["show"] for slide in richer["slides"]]
    kept = found or 0
    assert shows == ["cycle" if n == kept else "plain" for n in range(4)]


def test_a_slide_with_icons_is_no_bare_list_and_six_parts_are_no_branches():
    plain_points = ["Khóa vòi khi đánh răng", "Tắm nhanh", "Tưới cây", "Báo ống rò"]
    rows = [bullets(f"Trang {n}", plain_points, icons=NAMES) for n in range(5)]
    assert "list" not in {form for form, _ in deck_forms(rows)}
    six = bullets("Các hang", [f"Hang {n}: đẹp" for n in "abcdef"], show="branches")
    assert deck_forms([six])[0][0] == "cards"


def test_questions_stand_on_no_line_of_time():
    asked = [f"Vì sao có {n}?" for n in ("mưa", "mây", "gió")]
    assert deck_forms([bullets("Khởi động", asked, show="steps")])[0][0] == "tiles"


def test_a_title_with_quy_trinh_does_not_outvote_what_core_read():
    uses = ["Áp dụng khi nghỉ có lương", "Áp dụng khi nghỉ ốm", "Dành cho nhân viên"]
    title = "Khi nào dùng quy trình này"
    assert deck_forms([bullets(title, uses, show="plain")])[0][0] != "steps"
    # Nobody read them: the title is all there is.
    assert deck_forms([bullets(title, uses)])[0][0] == "steps"


def test_exercises_and_their_answers_stand_on_no_line_of_time():
    """Live 2026-12-29: five tasks about butterflies and their five answers did."""
    tasks = ["Hãy sắp xếp lại 4 giai đoạn.", "Bướm ăn gì?", "Trứng đẻ ở đâu?"]
    told = ["Thứ tự: trứng, sâu, nhộng", "Bướm hút mật hoa.", "Trên lá cây."]
    pages = [
        bullets("Luyện tập", tasks, show="steps"),
        bullets("Kết quả", told, show="steps"),
    ]
    assert all(form != "steps" for form, _ in deck_forms(pages))
    alone = bullets("Đáp án", told, show="steps")
    assert deck_forms([alone])[0][0] != "steps"
    assert deck_forms([bullets("Cách làm", told, show="steps")])[0][0] == "steps"


def test_no_white_block_shows_on_a_tinted_ground():
    """The rainbow is cut by a white shape, which stood out on a pale blue page."""

    def tinted(name):
        grounds = [slide._element.cSld.bg for slide in deck(LIBRARY[name], RICH).slides]
        return any(ground is not None for ground in grounds)

    hides = [n for n in LIBRARY if deck_render.hides_with_ground(LIBRARY[n]["page"])]
    assert hides == ["thieu-nhi"]
    assert not tinted("thieu-nhi") and tinted("hoc-duong")


@pytest.mark.parametrize(
    "second, show",
    [
        (json.dumps(dict(slide_1="still_right")), "plain"),
        (json.dumps(dict(slide_1="wrong")), "steps"),
        ("no json", "steps"),
        (TimeoutError(), "steps"),
    ],
)
def test_a_line_of_time_is_asked_about_by_itself(second, show):
    """The causes of an accident stood on a line of time (2026-12-30)."""
    said = dict(after_last="ends", other_order="wrong", show="steps")
    said["icons"] = [[name, "star"] for name in NAMES]
    asked = []

    class Twice:
        async def plan(self, messages, **options):
            asked.append(messages[0]["content"])
            if len(asked) == 1:
                return json.dumps(dict(slide_1=said)), None
            if isinstance(second, Exception):
                raise second
            return second, None

    state = SimpleNamespace(product_harness=SimpleNamespace(inference=Twice()))
    tools = SimpleNamespace(app=SimpleNamespace(state=state), clock=datetime.now)
    call = SimpleNamespace(identifier="a", owner_text="")
    plan = dict(title="Nước", slides=[bullets("Nước", STAGES)])
    slide = asyncio.run(deck_shows.with_shows(tools, call, plan))["slides"][0]
    assert slide["show"] == show and slide["icons"] == NAMES
    assert len(asked) == 2 and "Icons:" not in asked[1]


@pytest.mark.parametrize("name", LIBRARY)
def test_low_bands_use_their_room_for_readable_text(name):
    """Six steps were written in 15 points beside a heading field that was half empty."""
    points = [
        f"Bước {n}: Dùng giẻ ướt thấm nước xà phòng thoa lên dây dẫn và chỗ nối để kiểm "
        "tra vị trí xì gas (có bong bóng)."
        for n in range(1, 7)
    ]
    data = deck(LIBRARY[name], [bullets("Các bước xử lý", points, show="steps")])
    sizes = {
        run.font.size.pt
        for shape in data.slides[0].shapes
        if shape.has_text_frame and "giẻ ướt" in shape.text_frame.text
        for paragraph in shape.text_frame.paragraphs
        for run in paragraph.runs
    }
    assert min(sizes) >= 16


def test_a_text_measured_for_a_rounded_card_stays_in_it():
    """The corners take room too: "các vùng phụ cận." ran under its card (2026-12-30)."""
    for name, design in LIBRARY.items():
        if design["card"]["shape"] != "roundRect":
            continue
        points = [
            "Gần 6.000 tiểu thương và khoảng 1.500 sạp hàng.",
            "Bán đa dạng: quần áo, vải sợi, giày dép, thời trang.",
            "Hàng thủ công mỹ nghệ và quà lưu niệm đặc sắc.",
            "Thực phẩm tươi sống, trái cây và hoa tươi.",
            "Nơi tập trung hàng hóa của người dân Sài Gòn và các vùng phụ cận.",
        ]
        icons = [*NAMES, "leaf", "star"][:5]
        page = bullets("Mua sắm", points, show="plain", icons=icons)
        slide = deck(design, [RICH[0], page]).slides[1]
        cards = [
            shape
            for shape in slide.shapes
            if shape.has_text_frame and shape.text_frame.text in points
        ]
        assert cards, name
        for shape in cards:
            sides = shape.text_frame._txBody.bodyPr
            corner = min(shape.width, shape.height) * deck_render.ROUND_INSET
            if 'prst="roundRect"' not in shape._element.xml:
                corner = 0
            assert int(sides.get("rIns")) + corner == pytest.approx(
                deck_render.PAD, abs=2
            ), name
