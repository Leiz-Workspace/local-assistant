"""Create PDF documents and PowerPoint decks as new artifacts: /pdf, /pptx and their plans (ADR-209 §8)."""

import asyncio
import io
import json
import logging
import os
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from test_chat_tools import FakeFetcher

from apps.harness import chat_tools, document_tools
from apps.harness.chat_tools import ChatTools, parse_command
from apps.harness import knowledge
from src.application.services.deck_outlines import readable
from src.application.services.office_plan_contract import (
    MAX_SLIDES,
    OfficePlanError,
    content_texts,
    map_content,
    parse_worker_payload,
    response_schema,
    validate_plan,
    worker_payload,
)
from src.application.services.plan_script import stray_scripts, without_east_asian
from src.infrastructure import office_create
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.office_create import OfficeWorker, OfficeWorkerError
from tests.office_builders import docx_bytes, pptx_bytes

needs_sandbox = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)
needs_office = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap") or not os.path.exists("/usr/bin/libreoffice"),
    reason="needs /usr/bin/bwrap and /usr/bin/libreoffice",
)
needs_pptx_sandbox = pytest.mark.skipif(
    not office_create.ready("pptx"),
    reason="python-pptx is not installed in the app venv (uv sync pending)",
)
SECRET = "PRIVATE-DECK-REQUEST-4410"
DOCUMENT_PLAN = {
    "title": "Báo cáo quý 3",
    "blocks": [
        {"type": "heading", "level": 1, "text": "Báo cáo quý 3"},
        {"type": "paragraph", "text": "Doanh thu tăng đều."},
        {"type": "table", "header": ["Tháng", "Doanh thu"], "rows": [["7", "10"]]},
    ],
}
DECK_PLAN = {
    "title": "Giới thiệu Aevra",
    "slides": [
        {"layout": "title", "title": "Aevra", "subtitle": "Trợ lý chạy cục bộ"},
        {
            "layout": "bullets",
            "title": "Tính năng",
            "bullets": ["Chạy mã trong sandbox", "Tạo tài liệu"],
            "notes": "Nói chậm ở slide này.",
        },
        {
            "layout": "two_column",
            "title": "Trước và sau",
            "left": ["Tính nhẩm"],
            "right": [],
        },
        {
            "layout": "table",
            "title": "Số liệu",
            "table": [["Năm", "Doanh thu"], ["2025", "10 tỷ"]],
        },
    ],
}


class Planner:
    """Answer the plan call like ProductInference.plan, recording each request."""

    def __init__(self, reply=None):
        """Bind a JSON-able reply."""
        self.reply = reply
        self.calls = []

    async def plan(self, messages, *, schema, evidence=(), now=None):
        """Record the request and answer."""
        self.calls.append(dict(messages=messages, schema=schema, evidence=evidence))
        return json.dumps(self.reply), {}


class FakeOffice:
    """Stand in for OfficeWorker: fixed create and convert bytes, an error, or a block."""

    def __init__(self, created=b"", converted=b"", error=None, block=None):
        """Bind the answers."""
        self.created, self.converted = created, converted
        self.error, self.block = error, block
        self.calls = []

    async def create(self, kind, plan, images=()):
        """Answer like OfficeWorker.create."""
        self.calls.append(
            ("create", kind, tuple(identifier for identifier, _ in images))
        )
        if self.error is not None and self.error[0] == "create":
            raise self.error[1]
        return self.created, {}

    async def convert(self, source, suffix, target):
        """Answer like OfficeWorker.convert, after reading the whole source."""
        self.calls.append(("convert", suffix, target, source.read()))
        if self.block is not None:
            await self.block.wait()
        if self.error is not None and self.error[0] == "convert":
            raise self.error[1]
        return self.converted, {"pages": 1}


def blank_pdf():
    """Return a valid one-page PDF."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.fixture
def store(tmp_path):
    """Open a private on-disk artifact store."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root)
    yield opened
    opened.close()


def tools_for(store, planner=None, office=None):
    """Build ChatTools over a minimal app state with the given planner and worker."""
    app = SimpleNamespace(
        state=SimpleNamespace(
            artifact_store=store,
            web_search_service=None,
            product_harness=SimpleNamespace(inference=planner),
        )
    )
    return ChatTools(app, fetcher=FakeFetcher(), office=office)


async def run_turn(tools, content, *, owner):
    """Parse the turn like the route and run its tool."""
    call = parse_command([{"role": "user", "content": content}])
    call.evidence = ()
    return await tools.run(owner, call, run_id=uuid4())


# --- /pdf ------------------------------------------------------------------------------------------


@needs_sandbox
@pytest.mark.asyncio
async def test_pdf_plans_a_word_document_converts_it_and_keeps_only_the_pdf(
    store, caplog
):
    """/pdf asks for a docx plan, renders the docx, converts it and stores one PDF artifact."""
    owner = uuid4()
    planner = Planner(DOCUMENT_PLAN)
    document = docx_bytes(["Báo cáo quý 3"])
    office = FakeOffice(created=document, converted=blank_pdf())
    with caplog.at_level(logging.DEBUG):
        outcome = await run_turn(
            tools_for(store, planner, office), f"/pdf báo cáo {SECRET}", owner=owner
        )
    assert outcome.state == "done", outcome.code
    (row,) = store.list(owner, "artifacts")
    assert row["name"] == "Báo cáo quý 3.pdf" and row["tool"] == "doc.create_pdf"
    assert row["media_type"] == "application/pdf"
    assert outcome.result["tool"] == "doc.create_pdf" and outcome.result["pages"] == 1
    assert outcome.result["tables"] == 1
    assert [call[:3] for call in office.calls] == [
        ("create", "docx", ()),
        ("convert", "docx", "pdf"),
    ]
    assert office.calls[1][3] == document
    # The writing library's question, then one plan call.
    question, call = planner.calls
    assert "template" in question["schema"]["properties"]
    assert call["schema"] == without_east_asian(
        response_schema("docx", allow_images=False), stray_scripts([])
    )
    assert call["messages"][-1]["content"].startswith(
        "Host task: write the plan of a Word document"
    )
    evidence = outcome.evidence.decode()
    assert "doc.create_pdf" in evidence and row["id"] in evidence
    assert SECRET not in caplog.text and "Doanh thu" not in caplog.text


@pytest.mark.asyncio
async def test_pdf_conversion_failures_are_finite_and_store_nothing(store):
    """A failed or timed-out conversion keeps its code; no DOCX or PDF is stored."""
    owner = uuid4()
    for code in ("convert_failed", "convert_timeout", "create_busy"):
        office = FakeOffice(
            created=docx_bytes(["x"]), error=("convert", OfficeWorkerError(code))
        )
        outcome = await run_turn(
            tools_for(store, Planner(DOCUMENT_PLAN), office), "/pdf x", owner=owner
        )
        assert (outcome.state, outcome.code) == ("failed", code)
        assert outcome.status == office_create.STATUS[code]
    office = FakeOffice(error=("create", OfficeWorkerError("plan_invalid")))
    outcome = await run_turn(
        tools_for(store, Planner(DOCUMENT_PLAN), office), "/pdf x", owner=owner
    )
    assert outcome.code == "plan_invalid" and len(office.calls) == 1
    assert store.list(owner, "artifacts") == []


@pytest.mark.asyncio
async def test_pdf_cancellation_during_conversion_stores_nothing(store):
    """A cancelled /pdf turn re-raises while converting and leaves the store empty."""
    owner = uuid4()
    block = asyncio.Event()
    office = FakeOffice(created=docx_bytes(["x"]), converted=blank_pdf(), block=block)
    task = asyncio.create_task(
        run_turn(
            tools_for(store, Planner(DOCUMENT_PLAN), office), "/pdf x", owner=owner
        )
    )
    while len(office.calls) < 2:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.list(owner, "artifacts") == []


@pytest.mark.asyncio
async def test_pdf_needs_the_store_the_planner_the_worker_and_libreoffice(
    store, monkeypatch
):
    """Without LibreOffice /pdf is unavailable and never plans; the readiness report agrees."""
    planner = Planner(DOCUMENT_PLAN)
    outcome = await run_turn(tools_for(None, planner), "/pdf x", owner=uuid4())
    assert outcome.code == "create_unavailable" and planner.calls == []
    monkeypatch.setattr(office_create, "LIBREOFFICE", "/nonexistent/libreoffice")
    tools = tools_for(store, planner)
    assert tools.creation_ready("pdf") is False
    assert tools.capabilities(True)["tools"]["pdf"] is False
    outcome = await run_turn(tools, "/pdf x", owner=uuid4())
    assert outcome.code == "create_unavailable" and planner.calls == []
    assert tools_for(store, None).creation_ready("pdf") is False


@needs_office
@pytest.mark.asyncio
async def test_pdf_end_to_end_in_the_sandbox_is_a_clean_pdf(store):
    """The real worker renders the plan and LibreOffice converts it to a verified PDF."""
    owner = uuid4()
    outcome = await run_turn(
        tools_for(store, Planner(DOCUMENT_PLAN), OfficeWorker()),
        "/pdf báo cáo quý 3",
        owner=owner,
    )
    assert outcome.state == "done", outcome.code
    (row,) = store.list(owner, "artifacts")
    _, stream = store.open(owner, UUID(row["id"]))
    with stream:
        reader = PdfReader(io.BytesIO(stream.read()))
    assert len(reader.pages) == outcome.result["pages"] >= 1
    assert "BÁO CÁO QUÝ 3" in reader.pages[0].extract_text()


# --- /pptx -----------------------------------------------------------------------------------------


@needs_sandbox
@pytest.mark.asyncio
async def test_pptx_plans_a_deck_and_stores_a_verified_artifact(store, caplog):
    """/pptx asks for a deck plan and stores one verified PPTX with the slide outline."""
    owner = uuid4()
    planner = Planner(DECK_PLAN)
    office = FakeOffice(created=pptx_bytes([["Aevra"], ["Tính năng"]]))
    with caplog.at_level(logging.DEBUG), pytest.MonkeyPatch.context() as patch:
        patch.setattr(office_create, "ready", lambda kind: True)
        outcome = await run_turn(
            tools_for(store, planner, office), f"/pptx {SECRET}", owner=owner
        )
    assert outcome.state == "done", outcome.code
    (row,) = store.list(owner, "artifacts")
    assert row["name"] == "Giới thiệu Aevra.pptx" and row["tool"] == "deck.create_pptx"
    assert row["media_type"].endswith("presentationml.presentation")
    assert outcome.result["slides"] == 4 and outcome.result["tables"] == 1
    assert outcome.result["notes"] == 1 and outcome.result["tool"] == "deck.create_pptx"
    assert office.calls == [("create", "pptx", ())]
    # The first question picks the outline (ADR-242), the last one the look (ADR-236).
    outline, call, look = planner.calls
    assert set(outline["schema"]["properties"]) == {
        "about",
        "outline",
        "user_parts",
        "sample_figures",
    }
    assert set(look["schema"]["properties"]) == {
        "designs",
        "look_asked",
        "color_words",
        "color",
    }
    assert call["schema"] == without_east_asian(
        readable(response_schema("pptx", allow_images=False), ""), stray_scripts([])
    )
    task = call["messages"][-1]["content"]
    assert task.startswith("Host task: write the plan of a PowerPoint slide deck")
    assert "do not use image slides" in task
    evidence = outcome.evidence.decode()
    assert "- 1. Aevra" in evidence and "- 4. Số liệu" in evidence
    assert "Nội dung: 4 slide" in evidence
    assert SECRET not in caplog.text and "Tính năng" not in caplog.text


@pytest.mark.asyncio
async def test_pptx_is_unavailable_without_python_pptx(store, monkeypatch):
    """Without python-pptx the tool reports pptx_unavailable (503) and is not ready."""
    monkeypatch.setattr(
        office_create, "ready", lambda kind: kind != "pptx" and kind is not None
    )
    planner = Planner(DECK_PLAN)
    tools = tools_for(store, planner)
    assert tools.creation_ready("pptx") is False
    assert tools.capabilities(True)["tools"]["pptx"] is False
    outcome = await run_turn(tools, "/pptx x", owner=uuid4())
    assert (outcome.code, outcome.status) == ("pptx_unavailable", 503)
    assert planner.calls == []


@pytest.mark.asyncio
async def test_pptx_places_only_offered_images(store, monkeypatch):
    """An image slide may name only an offered stored image; the worker gets its bytes."""
    monkeypatch.setattr(office_create, "ready", lambda kind: True)
    owner = uuid4()
    picture = io.BytesIO()
    Image.new("RGB", (40, 20), (0, 90, 200)).save(picture, format="PNG")
    image = store.put(owner, picture.getvalue(), name="logo.png", tool="test.tool")
    plan = {
        "title": "Có ảnh",
        "slides": [{"layout": "image", "title": "Logo", "image": image["id"]}],
    }
    planner = Planner(plan)
    office = FakeOffice(error=("create", OfficeWorkerError("create_failed")))
    outcome = await run_turn(
        tools_for(store, planner, office), "/pptx slide có ảnh logo", owner=owner
    )
    assert outcome.code == "create_failed"
    assert office.calls == [("create", "pptx", (image["id"],))]
    # The first question settles the picture word (ADR-243), the second one the outline.
    schema = planner.calls[2]["schema"]
    assert schema == without_east_asian(
        readable(
            response_schema("pptx", allow_images=True, image_ids=(image["id"],)), ""
        ),
        stray_scripts([]),
    )
    foreign = dict(plan, slides=[dict(plan["slides"][0], image=str(uuid4()))])
    outcome = await run_turn(
        tools_for(store, Planner(foreign), FakeOffice()),
        "/pptx slide có ảnh logo",
        owner=owner,
    )
    assert outcome.code == "create_image_not_found"


@needs_pptx_sandbox
@needs_sandbox
@pytest.mark.asyncio
async def test_pptx_end_to_end_in_the_sandbox(store):
    """The real worker builds the deck with python-pptx; it reopens with every slide title."""
    from pptx import Presentation

    owner = uuid4()
    outcome = await run_turn(
        tools_for(store, Planner(DECK_PLAN), OfficeWorker()), "/pptx x", owner=owner
    )
    assert outcome.state == "done", outcome.code
    _, stream = store.open(owner, UUID(outcome.result["artifact_id"]))
    with stream:
        deck = Presentation(io.BytesIO(stream.read()))
    assert [slide.shapes.title.text for slide in deck.slides] == [
        slide["title"] for slide in DECK_PLAN["slides"]
    ]


@needs_pptx_sandbox
@needs_office
@pytest.mark.asyncio
async def test_created_deck_converts_to_a_clean_pdf():
    """A created deck is a valid presentation: LibreOffice converts it to a verified PDF."""
    worker = OfficeWorker()
    content, _ = await worker.create("pptx", validate_plan("pptx", DECK_PLAN))
    stream = io.BytesIO(content)
    import tempfile

    with tempfile.TemporaryFile() as source:
        source.write(stream.getvalue())
        source.seek(0)
        pdf, checks = await worker.convert(source, "pptx", "pdf")
    assert pdf.startswith(b"%PDF-") and checks["pages"] == len(DECK_PLAN["slides"])


def test_pptx_build_in_process_matches_the_plan_and_passes_the_checks():
    """python-pptx builds a 16:9 deck whose titles, text, table and notes follow the plan."""
    pptx = pytest.importorskip("pptx")
    from src.infrastructure.deck_style import SLIDE_WIDTH
    from src.infrastructure.office_create_worker import create

    picture = io.BytesIO()
    Image.new("RGB", (60, 30), (200, 10, 10)).save(picture, format="PNG")
    identifier = str(uuid4())
    plan = dict(
        DECK_PLAN,
        slides=[
            *DECK_PLAN["slides"],
            {"layout": "image", "title": "Ảnh", "image": identifier},
        ],
    )
    clean = validate_plan("pptx", plan, allow_images=True)
    data, checks = create("pptx", clean, {identifier: picture.getvalue()})
    assert checks["slides"] == 5
    deck = pptx.Presentation(io.BytesIO(data))
    assert deck.slide_width == SLIDE_WIDTH
    slides = list(deck.slides)
    assert slides[1].notes_slide.notes_text_frame.text == "Nói chậm ở slide này."
    assert not slides[0].has_notes_slide
    tables = [shape for shape in slides[3].shapes if shape.has_table]
    assert tables[0].table.cell(1, 1).text == "10 tỷ"
    pictures = [shape for shape in slides[4].shapes if shape.shape_type == 13]
    assert len(pictures) == 1
    assert deck.core_properties.title == "Giới thiệu Aevra"
    assert deck.core_properties.author == ""


def test_pptx_reopen_check_refuses_a_deck_that_lost_text():
    """verify_pptx compares the reopened deck with the plan; a missing slide is refused."""
    pytest.importorskip("pptx")
    from src.infrastructure.office_create_worker import build_pptx, verify_pptx
    from src.infrastructure.office_output_checks import OutputRejected

    clean = validate_plan("pptx", DECK_PLAN)
    data = build_pptx(clean, {})
    assert verify_pptx(data, clean)["slides"] == 4
    longer = dict(clean, slides=[*clean["slides"], clean["slides"][1]])
    with pytest.raises(OutputRejected):
        verify_pptx(data, longer)
    renamed = dict(
        clean, slides=[dict(clean["slides"][0], title="Khác")] + clean["slides"][1:]
    )
    with pytest.raises(OutputRejected):
        verify_pptx(data, renamed)


# --- the pptx plan contract ------------------------------------------------------------------------


def test_deck_plan_is_normalized():
    """Optional fields get their defaults; the layout decides which content is kept."""
    clean = validate_plan("pptx", DECK_PLAN)
    assert clean["title"] == "Giới thiệu Aevra" and len(clean["slides"]) == 4
    assert clean["slides"][0] == dict(
        layout="title", title="Aevra", notes="", subtitle="Trợ lý chạy cục bộ"
    )
    assert clean["slides"][2]["right"] == []


@pytest.mark.parametrize(
    "slide",
    [
        {"layout": "chart", "title": "x"},
        {"layout": "bullets", "title": "x"},
        {"layout": "bullets", "title": "x", "bullets": []},
        {"layout": "bullets", "title": "x", "bullets": ["a"] * 9},
        {"layout": "bullets", "title": "x", "bullets": ["a" * 301]},
        {"layout": "bullets", "title": "x", "bullets": ["a\nb"]},
        {"layout": "bullets", "title": "", "bullets": ["a"]},
        {"layout": "bullets", "title": "x" * 121, "bullets": ["a"]},
        {"layout": "bullets", "title": "x", "bullets": ["a"], "subtitle": "s"},
        {"layout": "bullets", "title": "x", "bullets": ["a"], "macro": "y"},
        {"layout": "title", "title": "x", "subtitle": "s" * 301},
        {"layout": "title", "title": "x", "notes": "n" * 2001},
        {"layout": "two_column", "title": "x", "left": [], "right": []},
        {"layout": "two_column", "title": "x", "left": ["a"]},
        {"layout": "table", "title": "x", "table": []},
        {"layout": "table", "title": "x", "table": [["a"]] * 11},
        {"layout": "table", "title": "x", "table": [["a"] * 9]},
        {"layout": "table", "title": "x", "table": [["a" * 201]]},
        {"layout": "table", "title": "x", "table": [[1]]},
        {
            "layout": "image",
            "title": "x",
            "image": "00000000-0000-0000-0000-000000000001",
        },
        {"layout": "title", "title": "x\u0000"},
        "slide",
    ],
    ids=lambda value: json.dumps(value, ensure_ascii=True)[:60],
)
def test_bad_slides_are_refused(slide):
    """Unknown layouts, missing or extra keys, oversized text and images without offer fail."""
    with pytest.raises(OfficePlanError):
        validate_plan("pptx", {"title": "Deck", "slides": [slide]})


def test_deck_size_bounds():
    """A deck has 1-30 slides; 31 is too large, none is invalid."""
    slide = {"layout": "bullets", "title": "x", "bullets": ["a"]}
    assert (
        len(
            validate_plan("pptx", {"title": "D", "slides": [slide] * MAX_SLIDES})[
                "slides"
            ]
        )
        == MAX_SLIDES
    )
    for slides, code in (
        ([slide] * (MAX_SLIDES + 1), "plan_too_large"),
        ([], "plan_invalid"),
    ):
        with pytest.raises(OfficePlanError) as error:
            validate_plan("pptx", {"title": "D", "slides": slides})
        assert error.value.code == code
    with pytest.raises(OfficePlanError):
        validate_plan("pptx", {"title": "D", "slides": [slide], "theme": "dark"})


def test_deck_schema_is_closed_per_layout():
    """The response schema offers one closed object per layout; image only when offered."""
    schema = response_schema("pptx")
    variants = schema["properties"]["slides"]["items"]["anyOf"]
    assert [item["properties"]["layout"]["const"] for item in variants] == [
        "title",
        "bullets",
        "two_column",
        "table",
        "chart",
    ]
    assert all(item["additionalProperties"] is False for item in variants)
    assert schema["properties"]["slides"]["maxItems"] == MAX_SLIDES
    identifier = "00000000-0000-0000-0000-00000000000a"
    image = response_schema("pptx", allow_images=True, image_ids=(identifier,))
    last = image["properties"]["slides"]["items"]["anyOf"][-1]
    assert last["properties"]["image"] == {"enum": [identifier]}


def test_worker_payload_round_trips_and_binds_images():
    """The sandbox payload validates the deck again and needs exactly the placed images."""
    identifier = "00000000-0000-0000-0000-00000000000b"
    plan = {
        "title": "D",
        "slides": [{"layout": "image", "title": "x", "image": identifier}],
    }
    raw = worker_payload("pptx", plan, [(identifier, b"\x89PNG")])
    kind, clean, images = parse_worker_payload(raw)
    assert kind == "pptx" and clean["slides"][0]["image"] == identifier
    assert images == {identifier: b"\x89PNG"}
    with pytest.raises(OfficePlanError) as error:
        parse_worker_payload(worker_payload("pptx", plan, []))
    assert error.value.code == "plan_image_invalid"


def test_slide_text_is_content_for_the_source_check():
    """Subtitles, bullets, columns and table cells are content text; titles and notes are not."""
    texts = content_texts("pptx", DECK_PLAN)
    assert texts == [
        "Trợ lý chạy cục bộ",
        "Chạy mã trong sandbox",
        "Tạo tài liệu",
        "Tính nhẩm",
        "Năm",
        "Doanh thu",
        "2025",
        "10 tỷ",
    ]
    marked = map_content("pptx", DECK_PLAN, lambda text: text + "!")
    assert marked["slides"][1]["bullets"] == ["Chạy mã trong sandbox!", "Tạo tài liệu!"]
    assert DECK_PLAN["slides"][1]["bullets"][0] == "Chạy mã trong sandbox"


def test_tool_names_specs_and_parsing():
    """/pdf and /pptx are class A commands that need a request, named like the registry."""
    # A PDF may hold a story of several chapters, written one at a time (ADR-238).
    for name, registry, seconds in (
        ("pdf", "doc.create_pdf", 960),
        ("pptx", "deck.create_pptx", 480),
    ):
        assert chat_tools.TOOLS[name].effect == "A"
        assert chat_tools.TOOLS[name].seconds == seconds
        assert document_tools.TOOL_NAMES[name] == registry
        call = parse_command([{"role": "user", "content": f"/{name} báo cáo"}])
        assert call.name == name and call.argument == "báo cáo"
        with pytest.raises(chat_tools.ToolFailure):
            parse_command([{"role": "user", "content": f"/{name}"}])


@needs_sandbox
@pytest.mark.asyncio
async def test_create_timeout_and_cancellation_join_the_namespace(caplog):
    """A pptx creation over its bound or cancelled is stopped and joined, freeing the slot."""

    def sleeper(arguments):
        return [
            "/usr/bin/bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--symlink",
            "usr/bin",
            "/bin",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "/usr/bin/sleep",
            "30",
        ]

    worker = OfficeWorker(command=sleeper)
    clean = validate_plan("pptx", DECK_PLAN)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(office_create, "CREATE_SECONDS", 0.5)
        started = time.monotonic()
        with pytest.raises(OfficeWorkerError) as error:
            await worker.create("pptx", clean)
    assert error.value.code == "create_timeout"
    assert time.monotonic() - started < 6 and not worker.slot.locked()
    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(worker.create("pptx", clean))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "office_worker_cancelled_joined" in caplog.text
    assert not worker.slot.locked()


@pytest.mark.asyncio
async def test_the_check_of_facts_brings_no_phone_number_back(store, monkeypatch):
    """A hospital's number came back from the page as a correction (measured 2026-12-29)."""
    line = DECK_PLAN["slides"][1]["bullets"][0]
    drawn = []

    async def gathered(*_):
        return knowledge.Found(text="Trang", sources=[dict(title="T", url="https://t")])

    async def checked(*_):
        return [(line, f"{line} gọi số 0947978115")]

    class Office(FakeOffice):
        async def create(self, kind, plan, images):
            drawn.append(plan)
            return await super().create(kind, plan, images)

    monkeypatch.setattr(knowledge, "gathered", gathered)
    monkeypatch.setattr(knowledge, "checked", checked)
    monkeypatch.setattr(office_create, "ready", lambda kind: True)
    office = Office(created=pptx_bytes([["Aevra"], ["Tính năng"]]))
    outcome = await run_turn(
        tools_for(store, Planner(DECK_PLAN), office),
        "/pptx giới thiệu Aevra",
        owner=uuid4(),
    )
    assert outcome.state == "done", outcome.code
    said = json.dumps(drawn, ensure_ascii=False, default=str)
    assert "gọi số ……" in said and "0947978115" not in said
