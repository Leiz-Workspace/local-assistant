"""A picture inside a file is drawn again when the user finds fault with it (ADR-253)."""

import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from apps.harness.gpu_turn import in_turn
from apps.harness import edit_plan_tool, file_pictures, image_tool, picture_redraw

W, H = 9144000, 5143500


def picture(color, size=(64, 64)):
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def deck():
    """A cover and a second slide, each with a red picture, and a third without one."""
    from pptx import Presentation

    made = Presentation()
    for number, title in enumerate(("Thuyết tương đối hẹp", "Đồng thời", "Tổng kết")):
        slide = made.slides.add_slide(made.slide_layouts[5])
        slide.shapes.title.text = title
        if number < 2:
            red = io.BytesIO(picture((255, number, 0)))
            slide.shapes.add_picture(red, 0, 0, W // 2, H)
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


def letter():
    from docx import Document

    made = Document()
    made.add_paragraph("Hội chợ xuân")
    made.add_picture(io.BytesIO(picture("red")), width=914400)
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


def blobs(content, suffix="pptx"):
    """Every picture part kept in a file."""
    import zipfile

    folder = "ppt/media/" if suffix == "pptx" else "word/media/"
    with zipfile.ZipFile(io.BytesIO(content)) as held:
        return [held.read(n) for n in held.namelist() if n.startswith(folder)]


class Core:
    def __init__(self, **answer):
        self.answer = {
            "adds": False,
            "about": "pictures",
            "pictures": ["1"],
            "remove": False,
            "show": "",
            **answer,
        }
        self.asked = []

    async def plan(self, messages, schema=None, **_):
        self.asked.append(messages[0]["content"])
        return json.dumps(self.answer), {}


def tools_of(core, ready=True):
    backend = SimpleNamespace(readiness=lambda: SimpleNamespace(ready=ready))
    state = SimpleNamespace(
        product_harness=SimpleNamespace(inference=core), image_backend=backend
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


@pytest.fixture
def drawer(monkeypatch):
    """Draws a wide blue picture and keeps the descriptions."""
    asked = []

    async def choose(tools, plan, options, most, seconds=0):
        asked.append((plan, options))
        return [(next(iter(options)), 'A wide scene of space with the text "HẸP"')]

    async def drawn(tools, prompt, call=None):
        asked.append(prompt)
        return SimpleNamespace(content=picture("blue", (128, 64))), prompt

    monkeypatch.setattr(file_pictures, "choose", choose)
    monkeypatch.setattr(image_tool, "drawn_media", drawn)
    return asked


def resolved(content, suffix="pptx"):
    return {"name": f"a.{suffix}", "bytes": content, "suffix": suffix}


@pytest.mark.asyncio
async def test_the_cover_is_drawn_again_in_its_place(drawer):
    from pptx import Presentation

    source, core = deck(), Core()
    wish, content, done = await picture_redraw.with_pictures(
        tools_of(core),
        resolved(source),
        "sửa lại đúng chữ đi",
        ("Thểit tông gái hẹp",),
    )
    assert "Thểit tông gái hẹp" in core.asked[0]
    assert "slide 1, beside the text: Thuyết tương đối hẹp" in core.asked[0]
    assert not wish.text_too and len(done) == 1
    # The host lets no words into the picture, whatever the model asked for.
    assert "HẸP" not in drawer[1]
    before, after = (Presentation(io.BytesIO(one)) for one in (source, content))
    old, new = before.slides[0].shapes[1], after.slides[0].shapes[1]
    assert new.image.size == (128, 64)
    assert (new.left, new.top, new.width, new.height) == (0, 0, W // 2, H)
    # A wide picture in a tall frame is cut at the sides, never stretched.
    shown = new.image.size[0] * (1 - new.crop_left - new.crop_right)
    assert shown / new.image.size[1] == pytest.approx(new.width / new.height, 0.01)
    # The other slide keeps its picture; the faulty one leaves the file.
    assert after.slides[1].shapes[1].image.blob == before.slides[1].shapes[1].image.blob
    assert old.image.blob not in blobs(content) and len(blobs(content)) == 2


@pytest.mark.asyncio
async def test_a_picture_of_a_word_file_keeps_its_width(drawer):
    from docx import Document

    source = letter()
    _, content, _ = await picture_redraw.with_pictures(
        tools_of(Core()), resolved(source, "docx"), "đổi ảnh khác"
    )
    shape = Document(io.BytesIO(content)).inline_shapes[0]
    assert (shape.width, shape.height) == (914400, 457200)
    assert len(blobs(content, "docx")) == 1


@pytest.mark.asyncio
async def test_a_picture_can_be_taken_out_without_a_drawing(drawer):
    from pptx import Presentation

    wish, content, _ = await picture_redraw.with_pictures(
        tools_of(Core(remove=True), ready=False), resolved(deck()), "bỏ ảnh bìa đi"
    )
    slides = Presentation(io.BytesIO(content)).slides
    assert [len(slide.shapes) for slide in slides] == [1, 2, 1]
    assert drawer == [] and "đã được bỏ" in picture_redraw.note(wish, wish.places)


@pytest.mark.asyncio
async def test_a_change_of_the_text_draws_nothing(drawer):
    core = Core(about="text", pictures=[])
    found = await picture_redraw.with_pictures(
        tools_of(core), resolved(deck()), "đổi tiêu đề slide 2"
    )
    assert found == (None, None, ()) and drawer == []


@pytest.mark.asyncio
async def test_a_file_without_pictures_is_not_asked_about(drawer):
    from docx import Document

    out, core = io.BytesIO(), Core()
    Document().save(out)
    for content, suffix, text in (
        (out.getvalue(), "docx", "sửa chữ ở dòng đầu"),
        (b"broken", "pptx", "sửa ảnh"),
        (b"", "xlsx", "sửa ảnh"),
    ):
        found = await picture_redraw.with_pictures(
            tools_of(core), resolved(content, suffix), text
        )
        assert found == (None, None, ())
    assert core.asked == []


@pytest.mark.asyncio
async def test_a_new_name_is_no_fault_of_the_cover(drawer):
    # The cover was drawn again and the name stayed (measured 2026-12-30).
    core = Core()
    found = await picture_redraw.with_pictures(
        tools_of(core), resolved(deck()), "tên tiệm là Hoa Ban chứ không phải Hoa Mai"
    )
    assert found == (None, None, ()) and core.asked == []


@pytest.mark.asyncio
async def test_a_picture_wanted_where_there_is_none_is_said(monkeypatch, drawer):
    core = Core(about="new", pictures=[])
    result, kept, ran = await edited(monkeypatch, core, said="thêm ảnh vào slide 3")
    assert kept == [] and ran == [] and drawer == []
    assert result.display["question"] == picture_redraw.NO_PLACE


async def edited(
    monkeypatch, core, *, ready=True, text_fails=False, said="sửa lại chữ trên ảnh đi"
):
    """Run the edit tool on the deck; (result, what was stored, the operations run)."""
    kept, ran = [], []

    async def resolve(store, owner, chosen):
        return resolved(deck())

    async def keep(store, owner, run_id, content, program, source, *rest, note="", **_):
        kept.append((content, program, source, note))
        return "stored"

    async def edited_text(tools, runner, task, source, user_texts):
        ran.append(task)
        if text_fails:
            raise edit_plan_tool.EditPlanError("plan_target_mismatch")
        return b"with text", "p.pptx", [{"op": "set_slide_text"}], False

    monkeypatch.setattr(edit_plan_tool, "resolve_source", resolve)
    monkeypatch.setattr(edit_plan_tool, "keep", keep)
    monkeypatch.setattr(edit_plan_tool, "edited_text", edited_text)
    monkeypatch.setattr(edit_plan_tool, "sandbox_ready", lambda: True)
    result = await edit_plan_tool.run_edit_plan(
        tools_of(core, ready),
        "runner",
        "store",
        "owner",
        "run",
        {"source": "a.pptx", "request": "sửa chữ trên ảnh bìa"},
        office=None,
        inputs=[SimpleNamespace(name="a.pptx", file_id="f0")],
        user_texts=(said,),
        known=(),
        outputs=[],
    )
    return result, kept, ran


@pytest.mark.asyncio
async def test_a_fault_in_a_picture_needs_no_plan_of_the_text(monkeypatch, drawer):
    result, kept, ran = await edited(monkeypatch, Core())
    ((content, program, source, note),) = kept
    assert result == "stored" and ran == []
    assert program.endswith(".pptx") and source["bytes"] != content
    assert "vẽ lại" in note and "slide 1" in note


@pytest.mark.asyncio
async def test_picture_and_text_change_together(monkeypatch, drawer):
    _, kept, ran = await edited(monkeypatch, Core(about="both"))
    assert kept[0][0] == b"with text" and picture_redraw.DONE_NOTE in ran[0]


@pytest.mark.asyncio
async def test_the_new_picture_stays_when_the_text_can_not_be_changed(
    monkeypatch, drawer
):
    _, kept, _ = await edited(monkeypatch, Core(about="both"), text_fails=True)
    assert len(kept) == 1 and "CHƯA sửa được" in kept[0][3]


@pytest.mark.asyncio
async def test_no_drawing_is_said_and_no_file_is_stored(monkeypatch, drawer):
    result, kept, ran = await edited(monkeypatch, Core(), ready=False)
    assert kept == [] and ran == []
    assert result.artifacts == ()
    assert result.display["question"] == picture_redraw.NOT_DRAWN


@pytest.mark.asyncio
async def test_a_wait_for_another_drawing_costs_no_time(monkeypatch, drawer):
    """The time bound is for the drawing, not for the turn of another one before it."""
    lock = asyncio.Lock()
    await lock.acquire()
    asyncio.get_running_loop().call_later(0.1, lock.release)

    async def drawn(tools, prompt):
        async with in_turn(lock, 5):
            return SimpleNamespace(content=picture("blue", (128, 64))), prompt

    monkeypatch.setattr(image_tool, "drawn_media", drawn)
    monkeypatch.setattr(picture_redraw, "REDRAW_SECONDS", 0.05)
    source = deck()
    _, content, _ = await picture_redraw.with_pictures(
        tools_of(Core()),
        resolved(source),
        "sửa lại đúng chữ đi",
        ("Thểit tông gái hẹp",),
    )
    assert content != source and set(blobs(content)) != set(blobs(source))
