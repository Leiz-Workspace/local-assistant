"""ADR-233: new decks and Word files get drawn pictures, and a failed picture costs no file."""

import asyncio
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from apps.harness.gpu_turn import in_turn
from apps.harness import file_pictures, image_tool
from src.application.services.media_prompt import quoted_segments
from src.application.services.office_plan_contract import OfficePlanError, validate_plan
from src.application.services import deck_design
from src.infrastructure.office_create_worker import build_pptx, create

READY = SimpleNamespace(readiness=lambda: SimpleNamespace(ready=True))
DECK = {
    "title": "Đà Lạt",
    "slides": [
        {"layout": "title", "title": "Đà Lạt"},
        {
            "layout": "bullets",
            "title": "Hồ Xuân Hương",
            "bullets": ["Đi dạo", "Đạp vịt"],
        },
        {"layout": "bullets", "title": "Chợ đêm", "bullets": ["Ăn tối"]},
    ],
}
PAPER = {
    "title": "Cây xanh",
    "blocks": [
        {"type": "heading", "level": 1, "text": "Cây xanh"},
        {"type": "paragraph", "text": "Mở đầu."},
        {"type": "heading", "level": 2, "text": "Lợi ích"},
        {"type": "paragraph", "text": "Bóng mát."},
        {"type": "paragraph", "text": "Không khí."},
    ],
}


def png():
    output = io.BytesIO()
    Image.new("RGB", (64, 64), (20, 120, 60)).save(output, format="PNG")
    return output.getvalue()


def tools_with(backend=READY, choice=None):
    """Chat tools whose model chooses ``choice``, a list of (part, description)."""

    async def plan(messages, *, schema, now=None):
        if choice is None:
            raise ValueError("no choice")
        asked, scenes = schema["properties"], dict(choice)
        answer = {}
        if "cover" in asked:
            scene = scenes.pop(1, "a calm lake with lotus")
            answer["cover"] = dict(description=scene, style="drawing")
        if "pictures" in asked:
            answer["pictures"] = [
                dict(part=str(p), description=d, style="photo")
                for p, d in scenes.items()
            ]
        return json.dumps(answer), {}

    inference = SimpleNamespace(plan=plan)
    harness = SimpleNamespace(inference=inference)
    state = SimpleNamespace(image_backend=backend, product_harness=harness)
    return SimpleNamespace(app=SimpleNamespace(state=state), clock=lambda: None)


CALL = SimpleNamespace(identifier="call")


@pytest.fixture
def painter(monkeypatch):
    """Draws a PNG for every description but those that say "fail"."""
    seen = []

    async def drawn(tools, prompt):
        seen.append(prompt)
        if "fail" in prompt:
            raise image_tool.CreationFailure("image_timeout")
        return SimpleNamespace(content=png()), prompt

    monkeypatch.setattr(image_tool, "drawn_media", drawn)
    return seen


@pytest.mark.parametrize(
    "words, kind, asked, attached, wanted",
    [
        ("Tạo slide về Đà Lạt", "pptx", False, (), 4),
        ("Tạo slide về Đà Lạt, không cần ảnh", "pptx", False, (), 0),
        ("tao slide khong co hinh minh hoa", "pptx", True, (), 0),
        ("Viết file word về cây xanh", "docx", False, (), 0),
        ("Viết file word có ảnh minh họa", "docx", True, (), 2),
        ("Tạo slide dùng ảnh này", "pptx", True, ("a.PNG",), 0),
        ("Tạo slide có ảnh vừa vẽ", "pptx", True, (), 0),
        ("Tạo bảng tính", "xlsx", True, (), 0),
    ],
)
def test_who_gets_pictures(words, kind, asked, attached, wanted):
    tools = tools_with()
    assert file_pictures.pictures_wanted(tools, words, kind, asked, attached) == wanted


def test_no_pictures_without_a_ready_image_model():
    assert (
        file_pictures.pictures_wanted(tools_with(None), "Tạo slide", "pptx", True) == 0
    )


async def illustrate(kind, decoded, choice, most=3):
    plan = validate_plan(kind, decoded)
    return await file_pictures.with_pictures(
        tools_with(choice=choice), CALL, kind, decoded, plan, most
    )


@pytest.mark.asyncio
async def test_a_deck_holds_its_drawn_pictures(painter):
    decoded, plan, blobs, lines = await illustrate(
        "pptx", DECK, [(2, "a lake"), (3, "a night market")]
    )
    assert [("image" in slide) for slide in plan["slides"]] == [False, True, True]
    assert "slide 2, 3" in lines[0] and len(blobs) == 2
    from pptx import Presentation

    content = build_pptx(plan, dict(blobs))
    deck = Presentation(io.BytesIO(content))
    for slide in list(deck.slides)[1:]:
        (picture,) = [shape for shape in slide.shapes if shape.shape_type == 13]
        body = slide.placeholders[1]
        assert body.left + body.width <= picture.left
        assert picture.left + picture.width <= deck.slide_width


@pytest.mark.asyncio
async def test_a_word_file_gets_its_picture_below_the_first_paragraph(painter):
    _, plan, blobs, lines = await illustrate("docx", PAPER, [(4, "a tree")], most=2)
    assert [block["type"] for block in plan["blocks"]][3:5] == ["paragraph", "image"]
    assert "“Lợi ích”" in lines[0] and len(blobs) == 1


@pytest.mark.asyncio
async def test_one_failed_picture_leaves_the_others(painter):
    _, plan, blobs, lines = await illustrate(
        "pptx", DECK, [(2, "fail"), (3, "a market")]
    )
    assert len(blobs) == 1 and "image" not in plan["slides"][1]
    assert "không kịp hoặc không được" in lines[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [None, [(2, "fail")]])
async def test_without_any_picture_the_file_stays_and_the_answer_is_told(
    painter, choice
):
    decoded, plan, blobs, lines = await illustrate("pptx", DECK, choice)
    assert decoded == DECK and not blobs
    assert plan == validate_plan("pptx", DECK) and "chưa có ảnh" in lines[0]


def test_a_picture_beside_points_is_refused_where_pictures_are_not_allowed():
    slides = [dict(DECK["slides"][1], image="6f0b6f5e-8f3b-4b57-9d5c-0f3a1d2c4b5a")]
    with pytest.raises(OfficePlanError):
        validate_plan("pptx", dict(title="A", slides=slides))
    validate_plan("pptx", dict(title="A", slides=slides), allow_images=True)
    slides[0]["image"] = "not-an-id"
    with pytest.raises(OfficePlanError):
        validate_plan("pptx", dict(title="A", slides=slides), allow_images=True)


def test_a_picture_does_not_part_a_list_from_its_lead_in():
    blocks = [
        dict(type="heading", level=1, text="Văn hóa"),
        dict(type="paragraph", text="Du khách có thể trải nghiệm:"),
        dict(type="list", ordered=False, items=["Đi xuồng"]),
    ]
    decoded = file_pictures.placed(
        "docx", dict(title="Chợ nổi", blocks=blocks), [(1, "x", b"")]
    )
    kinds = [block["type"] for block in decoded["blocks"]]
    assert kinds == ["heading", "paragraph", "list", "image"]


def two_columns(title, *points):
    half = len(points) // 2
    left, right = list(points[:half]), list(points[half:])
    return {"layout": "two_column", "title": title, "left": left, "right": right}


@pytest.mark.asyncio
async def test_a_deck_of_two_column_slides_gets_its_pictures(painter):
    """2026-12-27: five slides on the food of Huế, asked for "có hình minh họa", had none."""
    deck = {
        "title": "Ẩm thực Huế",
        "slides": [
            {"layout": "title", "title": "Ẩm thực Huế"},
            two_columns("Bún bò Huế", "Nước dùng đỏ", "Sả", "Giò heo", "Rau thơm"),
            two_columns("Bánh bèo", "Mềm", "Tôm cháy"),
            two_columns("Nên làm và không nên làm", "Ăn nóng", "Để nguội"),
        ],
    }
    richer, plan, blobs, lines = await illustrate(
        "pptx", deck, [(2, "a bowl of noodles"), (3, "small rice cakes")]
    )
    assert len(blobs) == 2 and "slide 2, 3" in lines[0]
    assert richer["slides"][1]["layout"] == "bullets"
    assert plan["slides"][1]["bullets"] == [
        "Nước dùng đỏ",
        "Sả",
        "Giò heo",
        "Rau thơm",
    ]
    assert plan["slides"][3]["layout"] == "two_column"
    assert deck["slides"][1]["layout"] == "two_column"
    assert build_pptx(plan, dict(blobs))[0]


def test_two_columns_stay_when_other_slides_can_hold_the_pictures():
    slides = [*DECK["slides"], two_columns("Dinh Bảo Đại", "Vườn", "Phòng")]
    plan = validate_plan("pptx", {**DECK, "slides": slides})
    assert list(file_pictures.places("pptx", plan, 2)) == [1, 2]
    assert list(file_pictures.places("pptx", plan, 3)) == [1, 2, 3]


@pytest.mark.asyncio
async def test_the_answer_is_told_when_no_slide_can_hold_a_picture(painter):
    deck = {
        "title": "A",
        "slides": [
            {"layout": "table", "title": "A", "table": [["a", "b"], ["1", "2"]]}
        ],
    }
    plan = validate_plan("pptx", deck)
    for words, told in (
        ("Làm slide có hình minh họa", 1),
        ("Làm slide về tình hình du lịch", 0),
    ):
        call = SimpleNamespace(identifier="call", owner_text=words)
        *_, blobs, lines = await file_pictures.with_pictures(
            tools_with(choice=[]), call, "pptx", deck, plan, 3
        )
        assert blobs == [] and len(lines) == told


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choice, most, pictured",
    [
        ([(1, "a lake at dawn"), (3, "a market")], 3, [0, 2]),
        # The cover is asked for by itself, and the last page gives way to it.
        ([(2, "a lake"), (3, "a market")], 2, [0, 1]),
        ([(2, "a lake")], 3, [0, 1]),
    ],
)
async def test_the_cover_of_a_designed_deck_always_gets_a_picture(
    painter, choice, most, pictured
):
    design = deck_design.library()["hoc-duong"]
    _, plan, blobs, lines = await illustrate(
        "pptx", {**DECK, "design": design}, choice, most
    )
    assert [n for n, s in enumerate(plan["slides"]) if "image" in s] == pictured
    assert "slide 1," in lines[0]
    from pptx import Presentation

    cover = Presentation(io.BytesIO(create("pptx", plan, dict(blobs))[0])).slides[0]
    (picture,) = [shape for shape in cover.shapes if shape.shape_type == 13]
    assert cover.shapes.title.text == plan["slides"][0]["title"]
    title = cover.shapes.title
    beside = title.left + title.width <= picture.left
    assert beside or picture.left + picture.width <= title.left


@pytest.mark.parametrize(
    "said, left",
    [
        ("A coffee shop named 'Mộc' in Hanoi.", "A coffee shop in Hanoi."),
        ('A gate that says "Chào mừng", at dawn.', "A gate, at dawn."),
        (
            "A woman using a laptop in a Hue cafe, with a sign indicating free wifi, soft "
            "light on the table. No text or signs. Realistic photograph.",
            "A woman using a laptop in a Hue cafe, soft light on the table. "
            "Realistic photograph.",
        ),
        (
            "A quiet street in Hue at dusk, with a poster on the wall. Realistic photograph.",
            "A quiet street in Hue at dusk. Realistic photograph.",
        ),
        # Never the whole scene, and nothing that only sounds alike.
        ("A shop sign above a door.",) * 2,
        ("A girl holds a letter, its texture in the light of the morning sun.",) * 2,
        ("A butterfly's wings and a child's hand.",) * 2,
        ("The farmers' field and the boys' boat.",) * 2,
    ],
)
def test_a_name_in_quotes_leaves_the_description(said, left):
    """A shop "named 'Mộc'" got a sign that read "MÁC" (2026-12-30)."""
    assert file_pictures.without_words(said) == left


def test_the_classic_look_has_no_room_on_its_cover():
    assert 0 not in file_pictures.places("pptx", validate_plan("pptx", DECK), 4)


@pytest.mark.asyncio
async def test_no_words_are_painted_into_a_picture(painter):
    """Quoted words are drawn as letters: a cover read "Vông Đìn Cà Buím" (2026-12-30)."""
    design = deck_design.library()["hoc-duong"]
    choice = [(2, "a lake with a “Tây Hồ” sign"), (3, 'a "market"')]
    await illustrate("pptx", {**DECK, "design": design}, choice, 3)
    assert len(painter) == 3
    assert not any(quoted_segments(prompt) for prompt in painter)
    # Nor does a prompt hold the title: CORE describes the cover like any other page.
    assert not any(DECK["title"] in prompt for prompt in painter)
    assert any("lotus" in prompt for prompt in painter)
    # The look is one of ours; no prompt says what the picture is for.
    looks = tuple(file_pictures.STYLES.values())
    assert all(prompt.endswith(looks) for prompt in painter)
    assert "never says what the picture is for" in file_pictures.TASK
    # An example of a thing in the task was drawn into the deck of a café.
    assert not any(word in file_pictures.TASK for word in ("egg", "insect", "banner"))
    # Nor a rule for one kind of picture: the cars of a car park were drawn as "small dots".
    assert "dots" not in file_pictures.TASK
    assert "not only its surroundings" in file_pictures.COVER_TASK


@pytest.mark.parametrize(
    "said, wanted",
    [
        ("làm slide về Huế, dùng nhiều ảnh", 4),
        ("slide giới thiệu quán, sử dụng ảnh minh họa", 4),
        ("làm slide có bộ ảnh đẹp về biển", 4),
        ("lam slide dung nhieu anh ve bien", 4),
        ("làm slide có ảnh trên mỗi trang", 4),
        ("làm slide giới thiệu bãi đá, có ảnh đá", 4),
        ("làm slide có hình đồ ăn Huế", 4),
        ("làm slide cho anh Nam", 4),
        ("slide không cần ảnh", 0),
        ("đừng chèn ảnh nhé", 0),
        ("làm lại slide, bỏ ảnh đi", 0),
        ("slide khong can hinh", 0),
        ("lam slide, dung chen anh", 0),
        ("slide dùng ảnh tôi gửi", 0),
        ("làm slide với ảnh này", 0),
        ("làm slide với các ảnh trên", 0),
    ],
)
def test_a_request_for_pictures_is_read_with_its_marks(monkeypatch, said, wanted):
    """ "Dùng nhiều ảnh" was read as "đừng ... ảnh", and the deck had none (2026-12-30)."""
    monkeypatch.setattr(file_pictures.image_tool, "backend_ready", lambda _: True)
    tools = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    asked = file_pictures.ASKED.search(said)
    assert file_pictures.pictures_wanted(tools, said, "pptx", asked) == wanted


@pytest.mark.asyncio
async def test_a_wait_for_another_drawing_costs_no_time(monkeypatch):
    """The time bound is for the drawing, not for the turn of another one before it."""
    lock = asyncio.Lock()
    await lock.acquire()
    asyncio.get_running_loop().call_later(0.1, lock.release)

    async def drawn(tools, prompt):
        async with in_turn(lock, 5):
            return SimpleNamespace(content=png()), prompt

    monkeypatch.setattr(image_tool, "drawn_media", drawn)
    monkeypatch.setitem(file_pictures.DRAW_SECONDS, "pptx", 0.05)
    _, _, blobs, _ = await illustrate("pptx", DECK, [(2, "a lake")], 1)
    assert len(blobs) == 1
