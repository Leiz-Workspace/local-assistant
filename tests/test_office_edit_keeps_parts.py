"""An edited copy of the user's Office file keeps its links and charts, and gains none (ADR-202 D13).

Every copy is written by the real executor program of file.edit_plan and passes the real
office worker; the last cases run it in the real code sandbox.
"""

import asyncio
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import zipfile
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from openpyxl import load_workbook
from pptx import Presentation

from apps.harness import code_tool, docx_edit_tool, edit_plan_tool
from src.application.services.docx_edit_contract import (
    check_rewrite,
    expand_edits,
    link_note,
    linked_targets,
)
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.file_turn_answer import (
    TurnFacts,
    lost_text,
    status_line,
)
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.code_sandbox import FILES_LAYOUT, CodePolicy, run_code
from src.infrastructure.docx_processor import process_docx
from src.infrastructure.office_create import OfficeWorker
from src.infrastructure.office_reading import link_target
from src.infrastructure.office_source_parts import source_parts
from tests.code_run_support import real_venv, requires_sandbox
from tests.test_doc_create_pdf_pptx import Planner, run_turn, tools_for
from tests.test_office_links_and_pictures import (
    big,
    changed,
    deck,
    held,
    noise_png,
    plain,
    related,
)

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = ROOT / "scripts" / "code_sandbox_lib"
DOC = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
LINKS = {
    "trang web": "https://aevra.test/a?b=1&c=2",
    "thư": "mailto:to-dan-pho@aevra.test",
    "gọi": "tel:0900000000",
    "phụ lục": "phu-luc/ban-2.docx",
    "thư mục chung": r"\\may-chu\chia-se\a.docx",
}
pytestmark = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)


# --- the user's files -------------------------------------------------------------------------


def add_link(paragraph, text, target):
    """Append a hyperlink run, as Word writes one."""
    link = OxmlElement("w:hyperlink")
    key = paragraph.part.relate_to(target, DOC + "hyperlink", is_external=True)
    link.set(qn("r:id"), key)
    run = OxmlElement("w:r")
    words = OxmlElement("w:t")
    words.text = text
    run.append(words)
    link.append(run)
    paragraph._p.append(link)


@cache
def letter():
    """A Word file: a paragraph per kind of link, a chart with its workbook, a header logo."""
    document = Document()
    document.add_paragraph("Kính gửi các hộ dân")
    for text, target in LINKS.items():
        add_link(document.add_paragraph("Mời xem "), text, target)
    document.sections[0].header.paragraphs[0].add_run().add_picture(
        io.BytesIO(noise_png(20, 7))
    )
    drawing = (
        '<w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
        f'xmlns:r="{DOC[:-1]}"><w:r><w:drawing><wp:inline><wp:extent cx="3000000" '
        'cy="2000000"/><wp:docPr id="9" name="Chart"/><a:graphic><a:graphicData uri="'
        'http://schemas.openxmlformats.org/drawingml/2006/chart"><c:chart r:id="rChart"/>'
        "</a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
    )
    document.element.body.insert(-1, parse_xml(drawing))
    document.add_paragraph("Trân trọng cảm ơn")
    output = io.BytesIO()
    document.save(output)
    with zipfile.ZipFile(io.BytesIO(deck())) as package:
        (chart,) = [n for n in package.namelist() if n.startswith("ppt/charts/chart")]
        (book,) = [n for n in package.namelist() if "embeddings/" in n]
        parts = {
            "word/charts/chart1.xml": package.read(chart),
            "word/embeddings/so-lieu.xlsx": package.read(book),
        }
    parts["word/charts/_rels/chart1.xml.rels"] = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        f'relationships"><Relationship Id="rId1" Type="{DOC}package" '
        'Target="../embeddings/so-lieu.xlsx"/></Relationships>'
    ).encode()
    chart_type = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
    sheet_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    types = (
        f'<Default Extension="xlsx" ContentType="{sheet_type}"/><Override '
        f'PartName="/word/charts/chart1.xml" ContentType="{chart_type}"/></Types>'
    )
    entry = (
        f'<Relationship Id="rChart" Type="{DOC}chart" Target="charts/chart1.xml"/>'
        "</Relationships>"
    )
    return changed(
        output.getvalue(),
        {
            **parts,
            "[Content_Types].xml": lambda b: b.replace(b"</Types>", types.encode()),
            "word/_rels/document.xml.rels": lambda b: b.replace(
                b"</Relationships>", entry.encode()
            ),
        },
    )


@cache
def ledger():
    """An Excel file holding every kind of part openpyxl drops or re-writes."""
    import xlsxwriter

    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {"in_memory": True})
    sheet, other = book.add_worksheet("Thu"), book.add_worksheet("Danh mục")
    sheet.write_row(0, 0, ["Tháng", "Số tiền", "Trang"])
    for row in range(1, 6):
        sheet.write_row(row, 0, [f"Tháng {row}", row * 10])
    sheet.write("A7", "Tổng")
    sheet.write_formula("B7", "=SUM(B2:B6)")
    sheet.write_url("C2", LINKS["trang web"], string="Xem")
    sheet.write_url("C3", "internal:'Danh mục'!A1", string="Nội bộ")
    sheet.write_url("C4", "external:khac/b.docx", string="Tệp")
    sheet.write_rich_string(
        "A9", "Ghi ", book.add_format({"bold": True}), "chú quan trọng", " nhé"
    )
    chart = book.add_chart({"type": "column"})
    chart.add_series(
        {
            "categories": "=Thu!$A$2:$A$6",
            "values": "=Thu!$B$2:$B$6",
            "gradient": {"colors": ["#FF0000", "#00FF00"]},
        }
    )
    sheet.insert_chart("E9", chart)
    sheet.insert_image("E30", "a.png", {"image_data": io.BytesIO(noise_png(20, 1))})
    sheet.insert_textbox("J2", "Khung chữ")
    sheet.add_sparkline("D2", {"range": "Thu!B2:B6"})
    sheet.set_header(
        "&L&G", {"image_left": "l.png", "image_data_left": io.BytesIO(noise_png(20, 2))}
    )
    other.write_column(0, 0, ["Một", "Hai"])
    pie = book.add_chart({"type": "pie"})
    pie.add_series({"values": "=Thu!$B$2:$B$6"})
    other.insert_chart("C2", pie)
    book.close()
    return output.getvalue()


# --- the copy ---------------------------------------------------------------------------------


def written(folder, name, data, ops):
    """The copy the executor program writes, run by the host's own Python."""
    (folder / "plan.json").write_text(json.dumps({"ops": ops}), encoding="utf-8")
    (folder / name).write_bytes(data)
    program = edit_plan_tool.EXECUTOR_TEMPLATE % ("plan.json", name)
    run = subprocess.run(
        [sys.executable, "-c", program.replace("/work/out/", f"{folder}/")],
        cwd=folder,
        env={**os.environ, "PYTHONPATH": str(LIBRARY)},
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr[-800:]
    (copy,) = [p for p in folder.iterdir() if p.name not in (name, "plan.json")]
    return copy.read_bytes()


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def kept(store, content, suffix, *sources, open_check=True):
    """What the host answers for the copy: the row of file.edit_plan and code.run."""
    inputs = [(f"nguon-{n}.{suffix}", data) for n, data in enumerate(sources)]
    return asyncio.run(
        code_tool.keep_output(
            store,
            uuid4(),
            uuid4(),
            f"ban-sua.{suffix}",
            content,
            OfficeWorker(),
            open_check=open_check,
            inputs=inputs,
        )
    )


def package(data):
    with zipfile.ZipFile(io.BytesIO(data)) as opened:
        return {name: opened.read(name) for name in opened.namelist()}


def edit(tmp_path, store, suffix, data, *ops):
    """Edit, keep and open the copy; nothing of the user's file may be lost."""
    work = tmp_path / "work"
    work.mkdir()
    content = written(work, f"tai-lieu.{suffix}", data, ops)
    outcome = kept(store, content, suffix, data)
    assert outcome["state"] == "stored", outcome
    assert "lost" not in outcome
    return content


def block(text):
    """The number of the Word block holding ``text``."""
    paragraphs = Document(io.BytesIO(letter())).paragraphs
    return next(n for n, p in enumerate(paragraphs) if text in p.text)


def targets(content):
    """{text: address} of the links of a Word file."""
    document = Document(io.BytesIO(content))
    return {
        link.text: link.address for p in document.paragraphs for link in p.hyperlinks
    }


@pytest.mark.parametrize(
    "op",
    [
        {"op": "set_text", "where": {"block": 0}, "text": "Kính gửi toàn thể cư dân"},
        {"op": "find_replace", "find": "Mời xem", "replace": "Xin mời xem"},
        {
            "op": "set_text",
            "where": {"block": 1},
            "text": "Kính mời bà con xem trang web nhé",
        },
        {
            "op": "add_paragraph_like",
            "src": {"block": 1},
            "text": "Một đoạn mới",
        },
    ],
    ids=["other-text", "beside-the-links", "around-a-link", "new-paragraph"],
)
def test_a_word_copy_keeps_every_link_and_the_chart(tmp_path, store, op):
    content = edit(tmp_path, store, "docx", letter(), op)
    assert targets(content) == LINKS
    if "text" in op:
        said = [p.text for p in Document(io.BytesIO(content)).paragraphs]
        assert said.count(op["text"]) == 1
    before, after = package(letter()), package(content)
    (book,) = [name for name in after if "embeddings/" in name]
    assert after[book] == before["word/embeddings/so-lieu.xlsx"]
    assert sum(name.startswith("word/charts/chart") for name in after) == 1


def test_a_removed_word_paragraph_takes_its_link_with_it(tmp_path, store):
    """Fewer links than the source is fine, and the answer says how many are gone."""
    ops = [{"op": "delete_block", "start": block("gọi"), "end": block("gọi")}]
    work = tmp_path / "work"
    work.mkdir()
    content = written(work, "a.docx", letter(), ops)
    assert set(targets(content)) == LINKS.keys() - {"gọi"}
    assert kept(store, content, "docx", letter())["lost"] == {"links": 1}


@pytest.mark.parametrize(
    "op",
    [
        {
            "op": "set_shape_text",
            "slide": 0,
            "shape": "ph0",
            "text": "Doanh thu quý 2",
        },
        {"op": "duplicate_slide", "from": 0},
        {"op": "find_replace", "find": "quý 1", "replace": "quý 3"},
        {
            "op": "set_shape_text",
            "slide": 0,
            "shape": "ph0",
            "text": "Báo cáo Doanh thu quý 1 của tổ",
        },
    ],
    ids=["title", "duplicate", "replace", "around-the-link"],
)
def test_a_slide_copy_keeps_its_link_and_chart(tmp_path, store, op):
    source = deck(link=LINKS["trang web"])
    content = edit(tmp_path, store, "pptx", source, op)
    slides = Presentation(io.BytesIO(content)).slides
    assert len(slides) == 1 + (op["op"] == "duplicate_slide")
    workbooks = {
        data for name, data in package(source).items() if "embeddings/" in name
    }
    for slide in slides:
        title = slide.shapes.title.text_frame
        if "text" in op:
            assert title.text == op["text"]
        (linked,) = [r for r in title.paragraphs[0].runs if r.hyperlink.address]
        assert linked.hyperlink.address == LINKS["trang web"]
        assert linked.text.startswith("Doanh thu quý") and len(linked.text) == 15
        (chart,) = [shape.chart for shape in slide.shapes if shape.has_chart]
        assert chart.part.chart_workbook.xlsx_part.blob in workbooks


def test_an_excel_copy_keeps_what_openpyxl_would_drop(tmp_path, store):
    """A row added above moves the chart data, the links and the sparkline with it."""
    content = edit(
        tmp_path,
        store,
        "xlsx",
        ledger(),
        {"op": "insert_row", "sheet": "Thu", "at": 4, "values": ["Tháng 2b", "25"]},
    )
    book = load_workbook(io.BytesIO(content))
    sheet = book["Thu"]
    assert sheet["A4"].value == "Tháng 2b" and sheet["B8"].value == "=SUM(B2:B7)"
    assert sheet["C2"].hyperlink.target == LINKS["trang web"]
    assert sheet["C5"].hyperlink.target == "khac\\b.docx"  # As XlsxWriter wrote it.
    parts = package(content)
    charts = b"".join(parts[n] for n in parts if n.startswith("xl/charts/chart"))
    assert charts.count(b"$B$2:$B$7") == 2 and b"gradFill" in charts
    drawings = b"".join(parts[n] for n in parts if n.startswith("xl/drawings/drawing"))
    assert "Khung chữ".encode() in drawings and drawings.count(b"<xdr:pic>") == 1
    sheets = b"".join(parts[n] for n in parts if n.startswith("xl/worksheets/sheet"))
    assert b"sparkline" in sheets and b"legacyDrawingHF" in sheets
    rich = load_workbook(io.BytesIO(content), rich_text=True)["Thu"]["A10"].value
    assert [str(piece) for piece in rich] == ["Ghi ", "chú quan trọng", " nhé"]


def charted(book):
    """A bar chart of the amounts, made by a program with openpyxl."""
    from openpyxl.chart import BarChart, Reference

    chart = BarChart()
    chart.add_data(Reference(book["Thu"], min_col=2, min_row=2, max_row=6))
    return chart


def add_a_chart(book):
    book["Thu"].add_chart(charted(book), "L40")


def drop_the_chart(book):
    book["Thu"]._charts = []


def restyle_the_chart(book):
    book["Thu"]._charts[0].title = "Tiền thu"


def rename_the_sheet(book):
    book["Thu"].title = "Thu 2026"


def copy_the_sheet(book):
    library().add_sheet_like(book, "Thu", "Thu tháng sau")


def copy_and_add_a_row(book):
    """Both sheets start from one drawing of the user's file; each moves once."""
    ao = library()
    ao.insert_row_like(book["Thu"], 3, at=4)
    copy = ao.add_sheet_like(book, "Thu", "Thu tháng sau")
    assert copy.max_row == book["Thu"].max_row


def library():
    """aevra_office as the sandbox imports it."""
    edit_plan_tool.use_library()
    import aevra_office

    return aevra_office


@pytest.mark.parametrize(
    "change,charts,reference",
    [
        (add_a_chart, 3, "Thu!$B$2:$B$6"),
        (drop_the_chart, 1, "Thu!$B$2:$B$6"),
        (restyle_the_chart, 2, "Thu!$B$2:$B$6"),
        (rename_the_sheet, 2, "'Thu 2026'!$B$2:$B$6"),
        (copy_the_sheet, 3, "'Thu tháng sau'!$B$2:$B$6"),
        (copy_and_add_a_row, 3, "'Thu tháng sau'!$B$2:$B$7"),
    ],
    ids=["added", "dropped", "restyled", "renamed", "copied", "copied-and-moved"],
)
def test_a_program_that_changes_charts_gets_what_it_wrote(
    tmp_path, monkeypatch, store, change, charts, reference
):
    monkeypatch.chdir(tmp_path)
    ao = library()
    (tmp_path / "so.xlsx").write_bytes(ledger())
    book = ao.load("so.xlsx")
    change(book)
    content = (tmp_path / ao.save(book, "ban-sua.xlsx")).read_bytes()
    assert kept(store, content, "xlsx", ledger())["state"] == "stored"
    parts = package(content)
    found = [parts[n].decode() for n in parts if n.startswith("xl/charts/chart")]
    assert len(found) == charts
    assert any(reference in chart.replace("&apos;", "'") for chart in found)
    assert sum(len(s._charts) for s in load_workbook(io.BytesIO(content))) == charts
    drawings = [parts[n] for n in parts if n.startswith("xl/drawings/drawing")]
    boxes = [body for body in drawings if "Khung chữ".encode() in body]
    assert len(boxes) == 1 + (change in (copy_the_sheet, copy_and_add_a_row))
    if change is copy_and_add_a_row:
        # The chart began in row 9 (8 from zero) and moved by the one row added above it.
        rows = [re.findall(rb"<xdr:row>([0-9]+)<", body) for body in boxes]
        assert rows[0] == rows[1] and rows[0][:4] == [b"30", b"31", b"9", b"23"]


@pytest.mark.parametrize(
    "formula,state",
    [
        ('INDIRECT("B"&2)', "stored"),
        ('INDIRECT("R[-1]C",FALSE)', "stored"),
        ("INDIRECT(\"'[so.xlsx]Thu'!A1\")", "rejected"),
        ("INDIRECT(\"'file:///tmp/so.xlsx'#$Thu.A1\")", "rejected"),
        ('WEBSERVICE("https://aevra.test/")', "rejected"),
        ("[1]Sheet1!$A$1", "rejected"),
    ],
    ids=[
        "own-function",
        "own-relative",
        "book-by-name",
        "book-by-address",
        "web-call",
        "other-book",
    ],
)
def test_a_formula_the_app_would_not_write_may_stay_when_it_stays_inside(
    store, formula, state
):
    """A user's own formula is no reason to refuse the edit, one that reaches out is."""
    from openpyxl import Workbook

    files = []
    for text in ("Trước", "Sau"):
        book, output = Workbook(), io.BytesIO()
        book.active["A1"], book.active["B1"] = text, "=" + formula
        book.save(output)
        files.append(output.getvalue())
    source, copy = files
    assert kept(store, copy, "xlsx", source)["state"] == state
    assert kept(store, copy, "xlsx", plain("xlsx"))["state"] == "rejected"


# --- nothing the source did not have ----------------------------------------------------------


def reworded(data):
    """The Word file with another text and everything else as it was."""
    words = "trang web".encode(), "trang mới".encode()
    return changed(data, {"word/document.xml": lambda b: b.replace(*words)})


@pytest.mark.parametrize("open_check", [True, False], ids=["plan", "program"])
def test_a_copy_may_not_gain_a_link_or_chart_data(store, open_check):
    linked = related("docx", "https://aevra.test/ho-so")
    other = related("docx", "https://khac.test/")
    renamed = reworded(linked)
    for content, suffix, sources, state in (
        (renamed, "docx", [linked], "stored"),
        (renamed, "docx", [plain("docx"), linked], "stored"),
        (linked, "docx", [plain("docx")], "rejected"),
        (linked, "docx", [other], "rejected"),
        (linked, "docx", [], "rejected"),
        (deck(), "pptx", [plain("pptx")], "rejected"),
        (deck(), "pptx", [], "rejected"),
    ):
        outcome = kept(store, content, suffix, *sources, open_check=open_check)
        assert outcome["state"] == state, outcome
        if state == "rejected":
            assert outcome["reason"] == "active_content"


def test_changed_chart_data_is_refused(store):
    """The workbook behind a chart must be the user's own, byte for byte."""
    (book,) = [name for name in package(deck()) if "embeddings/" in name]
    swapped = changed(deck(), {book: plain("xlsx")})
    assert kept(store, swapped, "pptx", deck())["state"] == "rejected"


@pytest.mark.parametrize(
    "kind", ["attachedTemplate", "image", "oleObject", "frame", "subDocument"]
)
def test_an_outside_part_is_refused_even_when_the_source_has_it(store, kind):
    source = related("docx", "https://aevra.test/x", kind=DOC + kind)
    copy = reworded(source)
    assert source_parts([source]).links == frozenset()
    outcome = kept(store, copy, "docx", source)
    assert (outcome["state"], outcome["reason"]) == ("rejected", "active_content")


@pytest.mark.parametrize(
    "field,state",
    [
        (r'TOC \o "1-3" \h \z \u', "stored"),
        (r'HYPERLINK "https://aevra.test/" \o "Xem"', "stored"),
        (r'HYPERLINK "javascript:alert(1)"', "rejected"),
        (r'INCLUDEPICTURE "https://aevra.test/a.png"', "rejected"),
        ("DDEAUTO excel a b", "rejected"),
    ],
    ids=["contents", "link", "script", "outside-picture", "program"],
)
def test_a_word_field_of_the_source_stays_when_it_runs_nothing(store, field, state):
    def told(text):
        document = Document()
        paragraph = document.add_paragraph(text)
        for kind, body in (("begin", None), (None, field), ("end", None)):
            run = paragraph.add_run()
            node = OxmlElement("w:fldChar" if kind else "w:instrText")
            if kind:
                node.set(qn("w:fldCharType"), kind)
            else:
                node.text = body
            run._r.append(node)
        output = io.BytesIO()
        document.save(output)
        return output.getvalue()

    assert kept(store, told("Sau"), "docx", told("Trước"))["state"] == state


def test_a_script_link_is_never_allowed_by_a_source(store):
    source = related("docx", "javascript:alert(1)")
    assert source_parts([source]).links == frozenset()
    assert not link_target("javascript:alert(1)")
    assert kept(store, source, "docx", source)["state"] == "rejected"


# --- what a copy lost -------------------------------------------------------------------------


def test_a_copy_without_the_chart_says_so(store):
    """A program of its own that saves with bare openpyxl loses parts; the answer names them."""
    book = load_workbook(io.BytesIO(ledger()))
    book["Thu"]["A2"] = "Tháng Một"
    book["Thu"]._charts = []
    output = io.BytesIO()
    book.save(output)
    lost = kept(store, output.getvalue(), "xlsx", ledger())["lost"]
    assert lost["charts"] == 1 and lost["shapes"] == 1 and lost["sparklines"] == 1
    text = lost_text(lost)
    assert "1 biểu đồ" in text and "tệp gốc vẫn đủ" in text
    facts = TurnFacts(stored=("a.xlsx",), lost=text)
    assert text in status_line(facts)


# --- /edit-docx -------------------------------------------------------------------------------


def listed(data):
    """A store holding one Word file."""
    return SimpleNamespace(open=lambda owner, key, kind: (None, held(data)))


def test_edit_docx_rewrites_a_file_with_links_and_a_chart():
    row = {"id": str(uuid4()), "name": "a.docx"}
    view = docx_edit_tool.read_source(listed(letter()), None, "files", row)
    number = next(
        item["paragraph_id"]
        for item in view["paragraphs"]
        if item["text"].startswith("Kính gửi")
    )
    payload = {
        "source_sha256": hashlib.sha256(letter()).hexdigest(),
        "edits": [
            {"paragraph_id": number, "run_index": 1, "text": "Kính gửi bà con"},
        ],
    }
    content, _ = docx_edit_tool.rewrite_source(
        listed(letter()), None, "files", row, payload
    )
    assert targets(content) == LINKS
    before, after = package(letter()), package(content)
    assert before.keys() == after.keys()
    assert [n for n in before if before[n] != after[n]] == ["word/document.xml"]


@pytest.mark.parametrize(
    "text,expected,note",
    [
        ("Hãy xem trang web nhé", ["Hãy xem ", "trang web", " nhé"], ""),
        ("Mời xem trang mới ngay", ["Mời xem ", "trang mới", " ngay"], "đổi chữ"),
        ("Mời xem ngay", ["Mời xem ", "", "ngay"], "không còn chữ"),
        ("Bà con xem", ["Bà con xem", "", ""], "không còn chữ"),
        ("", ["", "", ""], "không còn chữ"),
    ],
    ids=["both-sides", "inside", "removed", "shorter", "empty"],
)
def test_new_words_of_a_paragraph_stay_out_of_its_link(text, expected, note):
    runs = [
        {"run_index": 1, "text": "Mời xem "},
        {"run_index": 2, "text": "trang web", "link": True},
        {"run_index": 3, "text": " ngay"},
    ]
    found = linked_targets(runs, text)
    assert [piece for _, piece in found] == expected
    # file.edit_plan and a program follow the same rule.
    same = [SimpleNamespace(text=run["text"]) for run in runs]
    library()._rewrite_runs(same, [bool(run.get("link")) for run in runs], text)
    assert [run.text for run in same] == expected
    edits = [
        {"paragraph_id": 1, "run_index": index, "text": piece}
        for (index, piece), run in zip(found, runs)
        if piece != run["text"]
    ]
    said = link_note({"paragraphs": [{"runs": runs}]}, {"edits": edits})
    assert (note in said) if note else said == ""


@pytest.mark.parametrize(
    "text,said",
    [
        ("Đọc trang web", ["Đọc ", "trang web"]),
        ("trang web nhé", ["trang web", " nhé"]),
        ("Đọc trang web nhé", ["Đọc ", "trang web", " nhé"]),
        ("trang mới", ["trang mới"]),
    ],
    ids=["before", "after", "both", "inside"],
)
@pytest.mark.parametrize("tracked", [False, True], ids=["plain", "tracked"])
def test_new_words_beside_a_link_at_the_paragraph_end_stay_out_of_it(
    text, said, tracked
):
    """The link is the whole paragraph: words added there get a plain run of their own."""
    document, output = Document(), io.BytesIO()
    paragraph = document.add_paragraph()
    add_link(paragraph, "trang web", LINKS["trang web"])
    run = paragraph._p.find(f"{qn('w:hyperlink')}/{qn('w:r')}")
    style = OxmlElement("w:rStyle")
    style.set(qn("w:val"), "Hyperlink")
    run.insert(0, OxmlElement("w:rPr"))
    run[0].append(style)
    document.save(output)
    data, row = output.getvalue(), {"id": str(uuid4()), "name": "a.docx"}
    view = docx_edit_tool.read_source(listed(data), None, "files", row)
    decoded = {"edits": [{"paragraph_id": 1, "text": text}]}
    payload, changes = expand_edits(
        decoded, {1: view["paragraphs"][0]}, hashlib.sha256(data).hexdigest()
    )
    assert changes == [(1, "trang web", text)]
    payload["tracked_changes"] = tracked
    content, after = docx_edit_tool.rewrite_source(
        listed(data), None, "files", row, payload
    )
    runs = after["paragraphs"][0]["runs"]
    assert [item["text"] for item in runs] == said
    if tracked and len(said) == 1:
        return
    check_rewrite(view, after, payload)
    for item in runs:
        linked = item["text"].startswith("trang")
        assert bool(item.get("link")) == linked
        assert item["style_id"] == ("Hyperlink" if linked else None)
    if not tracked:
        assert Document(io.BytesIO(content)).paragraphs[0].text == text
    # No other place may gain a run.
    payload["edits"] = [{"paragraph_id": 1, "run_index": 3, "text": "x"}]
    with pytest.raises(StoragePolicyError, match="docx_edit_not_found"):
        docx_edit_tool.rewrite_source(listed(data), None, "files", row, payload)


@pytest.mark.asyncio
async def test_the_edit_docx_turn_stores_a_copy_with_its_links(store):
    """The whole tool: listing, plan, rewrite, the check of the copy and its new artifact."""
    owner = uuid4()
    row = store.put(owner, letter(), name="thư.docx", kind="files", source="upload")
    planner = Planner(
        {"edits": [{"paragraph_id": 2, "text": "Mời bà con xem trang web"}]}
    )
    outcome = await run_turn(
        tools_for(store, planner), f"/edit-docx {row['id']} đổi lời mời", owner=owner
    )
    assert outcome.state == "done", outcome.code
    (made,) = store.list(owner, "artifacts")
    with store.open(owner, UUID(made["id"]), "artifacts")[1] as stream:
        assert targets(stream.read()) == LINKS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    ["/read {}", "/convert {} pdf", "/edit-docx {} sửa tiêu đề"],
    ids=["read", "convert", "edit-docx"],
)
@pytest.mark.parametrize(
    "code,members",
    [
        ("office_macro", {"word/vbaProject.bin": b"x"}),
        ("office_embedded_object", {"word/embeddings/oleObject1.bin": b"x"}),
        ("office_external_link", None),
    ],
    ids=["macro", "object", "template"],
)
async def test_a_refused_file_is_named_with_its_reason(store, command, code, members):
    """The tool card shows what the attachment route shows, not only that it failed."""
    data = (
        changed(plain("docx"), members)
        if members
        else related("docx", "https://aevra.test/t.dotm", kind=DOC + "attachedTemplate")
    )
    owner = uuid4()
    row = store.put(owner, data, name="a.docx", kind="files", source="upload")
    tools = tools_for(store, Planner({"edits": []}), OfficeWorker())
    outcome = await run_turn(tools, command.format(row["id"]), owner=owner)
    assert (outcome.state, outcome.code) == ("failed", code)
    assert store.list(owner, "artifacts") == []


# --- the real sandbox -------------------------------------------------------------------------


def sandboxed_copy(name, data, *ops):
    """The copy written inside the real code sandbox under the production limits."""
    plan = json.dumps({"ops": ops}, ensure_ascii=False).encode()
    run = run_code(
        CodePolicy(),
        real_venv(),
        edit_plan_tool.EXECUTOR_TEMPLATE % (edit_plan_tool.PLAN_MOUNT, name),
        [(edit_plan_tool.PLAN_MOUNT, plan), (name, data)],
        threading.Event(),
        layout=FILES_LAYOUT,
    )
    assert (run.status, run.exit_code) == ("completed", 0), run.stderr[-600:]
    (copy,) = [
        content
        for found, content in run.files
        if found not in (name, edit_plan_tool.PLAN_MOUNT)
    ]
    return copy


SANDBOX_OPS = {
    "docx": {"op": "set_text", "where": {"block": 0}, "text": "Ảnh hiện trường mới"},
    "pptx": {
        "op": "set_shape_text",
        "slide": 0,
        "shape": "ph0",
        "text": "Ảnh hiện trường mới",
    },
    "xlsx": {"op": "append_row", "sheet": "Thu", "values": ["Tháng 6", 60]},
}


@requires_sandbox
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_the_real_sandbox_keeps_links_and_charts(store, suffix):
    source = {"docx": letter, "xlsx": ledger}.get(
        suffix, lambda: deck(link=LINKS["thư"])
    )()
    copy = sandboxed_copy(f"Tệp gốc.{suffix}", source, SANDBOX_OPS[suffix])
    outcome = kept(store, copy, suffix, source)
    assert outcome["state"] == "stored" and "lost" not in outcome, outcome
    before, after = source_parts([source]), source_parts([copy])
    assert after.links == before.links and after.links
    assert after.workbooks == before.workbooks


@requires_sandbox
@pytest.mark.parametrize("suffix", ["docx", "pptx"])
def test_a_45_mib_file_is_edited_within_the_limits(store, suffix):
    copy = sandboxed_copy(f"lon.{suffix}", big(suffix), SANDBOX_OPS[suffix])
    assert len(copy) > 44 * 1024 * 1024
    assert kept(store, copy, suffix, big(suffix))["state"] == "stored"


def test_edit_docx_takes_a_45_mib_file():
    row = {"id": str(uuid4()), "name": "a.docx"}
    view = docx_edit_tool.read_source(listed(big("docx")), None, "files", row)
    payload = {
        "source_sha256": hashlib.sha256(big("docx")).hexdigest(),
        "edits": [{"paragraph_id": 1, "run_index": 1, "text": "Ảnh mới"}],
    }
    assert view["paragraphs"][0]["text"] == "Ảnh hiện trường"
    content, after = docx_edit_tool.rewrite_source(
        listed(big("docx")), None, "files", row, payload
    )
    assert after["paragraphs"][0]["text"] == "Ảnh mới"
    with held(content) as copy:
        assert process_docx(copy, **docx_edit_tool.RULES)
