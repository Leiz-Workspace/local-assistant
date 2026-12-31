"""What an edited Office copy keeps and counts, and what a run or an excerpt leaves out.

The copies are written by the real executor program of file.edit_plan and checked by the real
office worker (ADR-202 D13). Software checks only: no model runs here.
"""

import asyncio
import io
import re
import zipfile
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from docx import Document
from docx.oxml import parse_xml
from openpyxl import load_workbook
from pptx import Presentation

from apps.harness import document_tools, edit_plan_tool, office_text
from apps.harness.code_tool import host_outline
from src.application.services.agent_loop import compact_tool_result
from src.application.services.code_intent import file_code_inputs, fitting_inputs
from src.application.services.tool_registry import file_code_description
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.office_source_parts import formula_kept, lost_parts
from tests.test_agent_file_code import FakeRunner, done, kept_of, registry_for, upload
from tests.test_office_edit_keeps_parts import (
    DOC,
    add_link,
    kept,
    letter,
    library,
    package,
    pytestmark,  # noqa: F401
    reworded,
    written,
)
from tests.test_office_links_and_pictures import (
    MIB,
    READS,
    changed,
    deck,
    held,
    needs_office,
    noise_png,
    verdict,
)
from src.infrastructure.xlsx_processor import process_xlsx

MS = "http://schemas.microsoft.com/office/"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
X14 = MS + "spreadsheetml/2009/9/main"
X15 = MS + "spreadsheetml/2010/11/main"
THREAD = "{7C6C35A7-5C64-4B0D-9D4F-6E1D7A0B1C21}"
WEB = "https://aevra.test/luat"


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def copy_of(tmp_path, suffix, data, *ops):
    work = tmp_path / f"work-{uuid4()}"
    work.mkdir()
    return written(work, f"tai-lieu.{suffix}", data, ops)


def saved(document):
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def workbook(fill):
    """An Excel file whose parts ``fill`` writes with xlsxwriter."""
    import xlsxwriter

    output = io.BytesIO()
    book = xlsxwriter.Workbook(output, {"in_memory": True})
    fill(book)
    book.close()
    return output.getvalue()


# --- files too large to open together -----------------------------------------------------------


def three_files(store, owner):
    """This turn's 1 MiB workbook; earlier a 45 MiB report and a 10 MiB deck."""
    rows = [
        upload(store, owner, name, b"PK" + bytes(size * MIB - 2))
        for name, size in (("so.xlsx", 1), ("bao-cao.docx", 45), ("ho-so.pptx", 10))
    ]
    first, *earlier = [UUID(row["id"]) for row in rows]
    now = SimpleNamespace(name="so.xlsx", file_id=first, content=None)
    return file_code_inputs([now], earlier, kept_of(store, owner)).inputs


@pytest.mark.asyncio
async def test_one_large_earlier_file_does_not_stop_every_program(store):
    owner = uuid4()
    inputs = three_files(store, owner)
    assert [item.name for item in inputs] == ["so.xlsx", "bao-cao.docx", "ho-so.pptx"]
    runner = FakeRunner()
    registry = registry_for(runner, store, owner, inputs)
    result = await registry.execute("code.run", {"code": "print(1)"})
    # The large report does not keep the smaller deck out.
    assert [name for name, _ in runner.calls[0][1]] == ["so.xlsx", "ho-so.pptx"]
    note = f'"bao-cao.docx" ({45 * MIB} bytes)'
    assert "Not mounted" in result.text and note in result.text
    assert "Not mounted" in file_code_description(inputs)
    assert note in file_code_description(inputs)
    # The edit opens one file, so it still offers all three.
    edits = registry_for(runner, store, owner, inputs, file_edit=True)
    assert edits.file_inputs_now() == inputs


@pytest.mark.asyncio
async def test_the_outline_opens_what_fits_and_names_the_rest(store):
    owner = uuid4()
    runner = FakeRunner(done(b"=== so.xlsx\n"))
    outline = await host_outline(runner, store, owner, three_files(store, owner))
    assert [name for name, _ in runner.calls[0][1]] == ["so.xlsx", "ho-so.pptx"]
    assert "bao-cao.docx" in outline["text"] and "=== so.xlsx" in outline["text"]
    said = "Tóm tắt bao-cao.docx giúp mình"
    await host_outline(runner, store, owner, three_files(store, owner), said)
    assert [name for name, _ in runner.calls[1][1]] == ["so.xlsx", "bao-cao.docx"]


@pytest.mark.asyncio
@pytest.mark.parametrize("named", ["bao-cao.docx", "ho-so.pptx"])
async def test_a_program_opens_the_file_it_names(store, named):
    owner = uuid4()
    runner = FakeRunner()
    registry = registry_for(runner, store, owner, three_files(store, owner))
    result = await registry.execute("code.run", {"code": f"ao.inspect('{named}')"})
    assert [name for name, _ in runner.calls[0][1]] == ["so.xlsx", named]
    (other,) = {"bao-cao.docx", "ho-so.pptx"} - {named}
    assert "tell the user" in result.text and f'"{other}"' in result.text
    assert (
        f'[Aevra] Chưa đọc vì các tệp cộng lại quá lớn: "{other}"'
        in (result.display["stdout"])
    )


def test_files_that_fit_together_are_all_opened(store):
    owner = uuid4()
    row = upload(store, owner, "a.docx")
    inputs = file_code_inputs([], [UUID(row["id"])], kept_of(store, owner)).inputs
    assert fitting_inputs(inputs) == (inputs, ())
    assert "Not mounted" not in file_code_description(inputs)


# --- a part name in another letter case ---------------------------------------------------------


def renamed(data, old, new, change=lambda body: body):
    """The package with one part under another name, its content passed through ``change``."""
    parts = package(data)
    body = change(parts.pop(old))
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for name, raw in {**parts, new: body}.items():
            target.writestr(name, raw)
    return output.getvalue()


@pytest.mark.parametrize("open_check", [True, False], ids=["plan", "program"])
@pytest.mark.parametrize("suffix", ["docx", "pptx"])
def test_a_new_link_does_not_hide_behind_a_part_name(store, suffix, open_check):
    if suffix == "docx":
        source, part = letter(), "word/_rels/document.xml.rels"
        copy = reworded(source)
        link = b"https://aevra.test/a?b=1&amp;c=2"
    else:
        source = copy = deck(link="https://aevra.test/a")
        part, link = "ppt/slides/_rels/slide1.xml.rels", b"https://aevra.test/a"
    assert link in package(copy)[part]
    bad = renamed(
        copy,
        part,
        part[:-4] + "RELS",
        lambda body: body.replace(link, b"https://xau.test/new"),
    )
    assert kept(store, bad, suffix, source, open_check=open_check)["state"] == (
        "rejected"
    )


def test_a_formula_does_not_hide_behind_a_part_name(store):
    data = workbook(
        lambda book: book.add_worksheet("So").write_formula(
            "A1", '=_xlfn.WEBSERVICE("https://xau.test/?"&B1)'
        )
    )
    assert kept(store, data, "xlsx")["state"] == "rejected"
    part = "xl/worksheets/sheet1.xml"
    upper = renamed(data, part, "xl/worksheets/sheet1.XML")
    point = {
        "xl/_rels/workbook.xml.rels": lambda b: b.replace(b"sheet1.xml", b"sheet1.XML"),
        "[Content_Types].xml": lambda b: b.replace(b"sheet1.xml", b"sheet1.XML"),
    }
    assert kept(store, changed(upper, point), "xlsx")["state"] == "rejected"
    # The same sheet in a folder of its own is still a sheet.
    moved = renamed(data, part, "khac/sheet1.xml")
    point = {
        "xl/_rels/workbook.xml.rels": lambda b: re.sub(
            rb'"[^"]*worksheets/sheet1.xml"', b'"/khac/sheet1.xml"', b
        ),
        "[Content_Types].xml": lambda b: b.replace(
            b"/xl/worksheets/sheet1.xml", b"/khac/sheet1.xml"
        ),
    }
    outcome = kept(store, changed(moved, point), "xlsx")
    assert (outcome["state"], outcome["reason"]) == ("rejected", "formula_refused")


# --- formulas of the user's workbook ------------------------------------------------------------


def budget(book):
    """A table with column names that end in a digit, beside a reference to another sheet."""
    sheet, rate = book.add_worksheet("Dự toán"), book.add_worksheet("TyGia")
    rate.write("B2", 2)
    for row, cells in enumerate([("Mục", "Quý 1"), ("Điện", 10), ("Nước", 20)]):
        sheet.write_row(row, 0, cells)
    names = [{"header": "Mục"}, {"header": "Quý 1"}]
    sheet.add_table("A1:B3", {"name": "DuToan", "columns": names})
    sheet.write_formula("D1", "=SUM(DuToan[Quý 1])*TyGia!B2")


@pytest.mark.parametrize(
    "op",
    [
        {"op": "set_cell", "sheet": "TyGia", "cell": "B2", "value": 3},
        {"op": "insert_row", "sheet": "Dự toán", "at": 3, "values": ["Rác", 5]},
    ],
    ids=["cell", "row"],
)
def test_a_table_column_beside_another_sheet_is_no_other_workbook(tmp_path, store, op):
    data = workbook(budget)
    outcome = kept(store, copy_of(tmp_path, "xlsx", data, op), "xlsx", data)
    assert outcome["state"] == "stored", outcome


@pytest.mark.parametrize(
    "formula", ["=[1]So!A1", "='[so-1.xlsx]So'!A1", "=SUM(DuToan[Quý 1])*[1]So!B2"]
)
def test_a_reference_to_another_workbook_is_still_refused(store, formula):
    def fill(book):
        budget(book)
        book.get_worksheet_by_name("TyGia").write_formula("C1", formula)

    data = workbook(fill)
    assert kept(store, data, "xlsx", data)["state"] == "rejected"


def test_a_row_is_added_above_a_whole_row_reference(tmp_path, store):
    def fill(book):
        sheet = book.add_worksheet("S")
        sheet.write_row("A3", ["Tên", "Tiền"])
        sheet.write_row("A4", ["Điện", 10])
        book.define_name("DS", "=S!$A$4:$B$4")
        sheet.write_formula("D10", '=INDEX(DS,MATCH("Tiền",$3:$3,0))')

    data = workbook(fill)
    op = {"op": "insert_row", "sheet": "S", "at": 3, "values": ["Mới"]}
    content = copy_of(tmp_path, "xlsx", data, op)
    assert "$4:$4" in load_workbook(io.BytesIO(content))["S"]["D11"].value
    assert kept(store, content, "xlsx", data)["state"] == "stored"


# --- Word fields --------------------------------------------------------------------------------


def run(body, linked=False):
    style = '<w:rPr><w:rStyle w:val="Hyperlink"/></w:rPr>' if linked else ""
    return f"<w:r>{style}{body}</w:r>"


def words(text, linked=False):
    return run(f'<w:t xml:space="preserve">{text}</w:t>', linked)


def field(code, shown):
    marks = [
        run(f'<w:fldChar w:fldCharType="{k}"/>') for k in ("begin", "separate", "end")
    ]
    code = run(f'<w:instrText xml:space="preserve"> {code} </w:instrText>')
    return marks[0] + code + marks[1] + words(shown, True) + marks[2]


def fielded(body):
    """A Word file whose first paragraph is ``body``, then one plain line."""
    document = Document()
    document.add_paragraph("x")
    for text in ("Dòng sau", "Dòng ba", "Dòng tư"):
        document.add_paragraph(text)
    old = document.paragraphs[0]._p
    old.getparent().replace(old, parse_xml(f'<w:p xmlns:w="{W}">{body}</w:p>'))
    return saved(document)


FIELDS = {
    "link": (words("Xem ") + field(f'HYPERLINK "{WEB}"', "luật"), "Xem luật mới"),
    "reference": (words("Theo ") + field("REF muc1", "Điều 1"), "Theo Điều 1 của luật"),
    "simple": (
        words("Theo ")
        + f'<w:fldSimple w:instr=" REF muc1 ">{words("Điều 1")}</w:fldSimple>',
        "Theo Điều 1 của luật",
    ),
}


@pytest.mark.parametrize("name", FIELDS)
def test_new_words_beside_a_field_keep_the_field(tmp_path, store, name):
    body, text = FIELDS[name]
    data = fielded(body)
    op = {"op": "set_text", "where": {"block": 0}, "text": text}
    content = copy_of(tmp_path, "docx", data, op)
    xml = package(content)["word/document.xml"].decode()
    assert ("HYPERLINK" if name == "link" else "REF muc1") in xml
    if name != "simple":
        kinds = re.findall(r'fldCharType="(\w+)"', xml)
        assert kinds == ["begin", "separate", "end"]
        # The new words come after the field, not in its shown text.
        assert xml.index('"end"') < xml.index(text.rsplit(" ", 1)[-1])
    shown = "".join(
        re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", xml.split("</w:p>")[0])
    )
    assert shown == text
    outcome = kept(store, content, "docx", data)
    assert outcome["state"] == "stored" and "lost" not in outcome


def test_a_link_field_written_over_is_counted(tmp_path, store):
    data = fielded(FIELDS["link"][0])
    op = {"op": "set_text", "where": {"block": 0}, "text": "Bỏ hết đi"}
    content = copy_of(tmp_path, "docx", data, op)
    assert "HYPERLINK" not in package(content)["word/document.xml"].decode()
    assert kept(store, content, "docx", data)["lost"] == {"links": 1}


# --- what a copy lost ---------------------------------------------------------------------------


def test_a_link_no_paragraph_shows_is_not_counted_as_lost(tmp_path, store):
    document = Document()
    add_link(document.add_paragraph("Xem "), "luật", WEB)
    document.add_paragraph("Dòng sau")
    # python-docx keeps the relationship of the link it drops here.
    document.paragraphs[0].text = "Không còn liên kết"
    data = saved(document)
    op = {"op": "set_text", "where": {"block": 1}, "text": "Dòng mới"}
    assert "lost" not in kept(store, copy_of(tmp_path, "docx", data, op), "docx", data)


def test_one_of_two_links_to_an_address_is_counted(tmp_path, store):
    document = Document()
    for text in ("Trước ", "Sau "):
        add_link(document.add_paragraph(text), "luật", WEB)
    data = saved(document)
    op = {"op": "delete_block", "start": 1, "end": 1}
    outcome = kept(store, copy_of(tmp_path, "docx", data, op), "docx", data)
    assert outcome["lost"] == {"links": 1}


def test_a_picture_and_a_chart_gone_from_word_are_counted():
    document = Document()
    picture = document.add_paragraph("Ảnh ")
    picture.add_run().add_picture(io.BytesIO(noise_png(20, 3)))
    before = saved(document)
    picture.text = "Ảnh"
    assert lost_parts(saved(document), before, "docx") == {"lost_pictures": 1}
    document = Document(io.BytesIO(letter()))
    for paragraph in document.paragraphs:
        if paragraph._p.xpath(".//w:drawing"):
            paragraph._p.getparent().remove(paragraph._p)
    assert lost_parts(saved(document), letter(), "docx") == {"lost_charts": 1}


def test_a_picture_and_a_chart_gone_from_a_slide_are_counted():
    before = deck(pictures=1)
    show = Presentation(io.BytesIO(before))
    for shape in list(show.slides[0].shapes):
        if shape.has_chart or shape.shape_type == 13:
            shape._element.getparent().remove(shape._element)
    lost = lost_parts(saved(show), before, "pptx")
    assert lost == {"lost_charts": 1, "lost_pictures": 1}


@pytest.mark.parametrize("others", [True, False], ids=["all-lines", "two-lines"])
def test_a_rewritten_short_letter_still_counts_its_link(tmp_path, store, others):
    document = Document()
    document.add_paragraph("Kính gửi các hộ dân")
    add_link(document.add_paragraph("Mời xem "), "trang web", WEB)
    if others:
        document.add_paragraph("Trân trọng")
    data = saved(document)
    lines = ["Dear residents", "Please visit our site", "Thank you"][: 2 + others]
    ops = [
        {"op": "set_text", "where": {"block": number}, "text": text}
        for number, text in enumerate(lines)
    ]
    content = copy_of(tmp_path, "docx", data, *ops)
    outcome = kept(store, content, "docx", data, open_check="copy")
    assert outcome["lost"] == {"links": 1}
    # A program may also have written a new file; that one lost nothing.
    assert "lost" not in kept(store, content, "docx", data)
    # Unless it still has the design of the user's file.
    own = {"word/theme/theme1.xml": lambda body: body.replace(b"Office", b"Aevra")}
    data, content = changed(data, own), changed(content, own)
    assert kept(store, content, "docx", data)["lost"] == {"links": 1}


def test_a_contents_table_taken_out_is_no_lost_link(tmp_path, store):
    lines = "".join(
        f'<w:p><w:hyperlink w:anchor="_Toc{n}"><w:r><w:t>Mục {n}</w:t></w:r>'
        "</w:hyperlink></w:p>"
        for n in (1, 2)
    )
    document = Document()
    document.add_paragraph("Nội quy")
    document.element.body.insert(
        1,
        parse_xml(f'<w:sdt xmlns:w="{W}"><w:sdtContent>{lines}</w:sdtContent></w:sdt>'),
    )
    document.add_paragraph("Điều 1. Giữ vệ sinh")
    data = saved(document)
    op = {"op": "delete_block", "start": 1, "end": 1}
    content = copy_of(tmp_path, "docx", data, op)
    assert "_Toc1" not in package(content)["word/document.xml"].decode()
    outcome = kept(store, content, "docx", data, open_check="copy")
    assert outcome["state"] == "stored" and "lost" not in outcome


@pytest.mark.parametrize("added", [0, 1], ids=["shorter", "longer"])
def test_a_slide_line_keeps_its_link_when_lines_come_and_go(tmp_path, store, added):
    show = Presentation()
    slide = show.slides.add_slide(show.slide_layouts[1])
    slide.shapes.title.text = "Quy định"
    frame = slide.placeholders[1].text_frame
    frame.text = "Dòng một"
    line = frame.add_paragraph()
    line.add_run().text = "Xem "
    link = line.add_run()
    link.text = "luật"
    link.hyperlink.address = WEB
    frame.add_paragraph().text = "Dòng ba"
    data = saved(show)
    lines = ["Dòng một", "Xem luật mới", "Dòng ba", "Dòng bốn"]
    lines = lines if added else lines[1:3]
    op = {"op": "set_slide_text", "slide": 0, "lines": lines}
    content = copy_of(tmp_path, "pptx", data, op)
    assert "lost" not in kept(store, content, "pptx", data, open_check="copy")
    body = Presentation(io.BytesIO(content)).slides[0].placeholders[1].text_frame
    assert [paragraph.text for paragraph in body.paragraphs] == lines
    linked = [
        run.text for p in body.paragraphs for run in p.runs if run.hyperlink.address
    ]
    assert linked == ["luật"]


# --- parts, workbooks and charts named another way ----------------------------------------------


def with_part_as_dat(data, part, change=lambda body: body):
    """The package with an XML part stored under a .dat name that everything follows."""
    name = part.rsplit("/", 1)[-1]
    moved = renamed(data, part, part[:-3] + "dat", change)
    follow = {
        key: lambda body: body.replace(name.encode(), name[:-3].encode() + b"dat")
        for key in package(moved)
        if key.endswith(".rels") or key == "[Content_Types].xml"
    }
    rels = f"{part.rsplit('/', 1)[0]}/_rels/{name}.rels"
    if rels in package(moved):
        moved = renamed(moved, rels, rels.replace(".xml.rels", ".dat.rels"))
        follow.pop(rels)
    return changed(moved, follow)


@pytest.mark.parametrize("open_check", ["copy", False], ids=["plan", "program"])
@pytest.mark.parametrize("suffix", ["docx", "pptx"])
def test_content_does_not_hide_behind_another_ending(store, suffix, open_check):
    if suffix == "docx":
        document = Document()
        document.add_paragraph("Nội dung")
        document.sections[0].header.paragraphs[0].text = "Đầu trang"
        source, part = saved(document), "word/header1.xml"
        assert part in package(source)
        active = f'<w:fldSimple xmlns:w="{W}" w:instr="INCLUDETEXT x"/></w:p>'.encode()
        bad = with_part_as_dat(
            source, part, lambda body: body.replace(b"</w:p>", active, 1)
        )
    else:
        source, part = deck(link=WEB), "ppt/slides/slide1.xml"
        bad = with_part_as_dat(
            source,
            part,
            lambda body: body.replace(
                b"<a:hlinkClick ", b'<a:hlinkClick action="ppaction://program" '
            ),
        )
        assert b"ppaction://program" in package(bad)[part[:-3] + "dat"]
    assert (
        kept(store, bad, suffix, source, open_check=open_check)["state"] == "rejected"
    )


def test_the_file_properties_of_a_net_program_are_kept(store):
    place = "package/services/metadata/core-properties/1a2b.psmdcp"
    source = renamed(letter(), "docProps/core.xml", place)
    source = changed(
        source,
        {
            name: lambda body: body.replace(b"docProps/core.xml", place.encode())
            for name in ("[Content_Types].xml", "_rels/.rels")
        },
    )
    copy = reworded(source)
    assert place in package(copy)
    assert kept(store, copy, "docx", source)["state"] == "stored"


def test_a_picture_written_in_xml_is_kept(store):
    source = changed(
        letter(),
        {
            "word/media/hinh.svg": b'<svg xmlns="http://www.w3.org/2000/svg"/>',
            "[Content_Types].xml": lambda body: body.replace(
                b"</Types>",
                b'<Default Extension="svg" ContentType="image/svg+xml"/></Types>',
            ),
        },
    )
    assert kept(store, reworded(source), "docx", source)["state"] == "stored"


@pytest.mark.parametrize(
    "formula",
    [
        "'C:\\x\\a.xlsx'!Ten",
        "a.xlsx!Ten",
        "[a.xlsx]Bang1[Tien]",
        "'http://xau.test/a.xlsx'!Ten",
        "'\\\\may\\so\\[a.xlsx]S'!A1",
    ],
)
def test_no_way_of_naming_another_workbook_passes(store, formula):
    assert not formula_kept(formula)
    source = workbook(lambda book: book.add_worksheet("So").write("A1", 1))
    part = "xl/worksheets/sheet1.xml"
    cell = f"<f>{formula}</f><v>1</v>".encode()
    bad = changed(source, {part: lambda b: b.replace(b"<v>1</v>", cell)})
    assert cell in package(bad)[part]
    assert kept(store, bad, "xlsx", bad, open_check=False)["state"] == "rejected"


@pytest.mark.parametrize(
    "formula",
    [
        "'so lieu.xlsx'!A1+'so.xlsx'!$B$2",
        "SUM('Th 1:Th 3'!B2)",
        "'Thu - Chi'!A1/'Quý 1'!B1",
        "SUM(DuToan[[#Totals],[2025]])+TyGia!B2",
        "SUM(DuToan[Tiền])/Khac[Tiền]",
    ],
)
def test_a_reference_inside_the_workbook_is_no_other_workbook(formula):
    assert formula_kept(formula)


@pytest.mark.parametrize("known", [False, True], ids=["new", "the-user-has-it"])
def test_a_chart_names_another_workbook_only_as_the_source_does(
    store, chart_sheet, known
):
    outside = "'\\\\xau\\s\\[a.xlsx]So'!$A$1:$A$3".encode()
    (part,) = [n for n in package(chart_sheet) if n.startswith("xl/charts/chart")]
    bad = changed(chart_sheet, {part: lambda b: b.replace(b"Thu!$B$1:$B$5", outside)})
    assert outside in package(bad)[part]
    copy = changed(
        bad, {"xl/worksheets/sheet1.xml": lambda b: b.replace(b"<v>3</v>", b"<v>4</v>")}
    )
    source = bad if known else chart_sheet
    state = kept(store, copy, "xlsx", source)["state"]
    assert state == ("stored" if known else "rejected")
    assert kept(store, copy, "xlsx", open_check=False)["state"] == "rejected"


# --- a chart on its own sheet -------------------------------------------------------------------


@pytest.fixture(scope="module")
def chart_sheet():
    def fill(book):
        sheet = book.add_worksheet("Thu")
        for row in range(5):
            sheet.write_row(row, 0, [f"Tháng {row + 1}", row * 3])
        chart = book.add_chart({"type": "pie"})
        chart.add_series({"values": "=Thu!$B$1:$B$5"})
        book.add_chartsheet("Biểu đồ").set_chart(chart)
        book.add_worksheet("Sau").write(0, 0, "Cuối")

    return workbook(fill)


def test_a_workbook_with_a_chart_sheet_is_read(chart_sheet):
    assert verdict(chart_sheet, "xlsx").endswith("spreadsheetml.sheet")
    with held(chart_sheet) as source:
        view = process_xlsx(source, "display", **READS)
    assert [sheet["name"] for sheet in view["sheets"]] == ["Thu", "Biểu đồ", "Sau"]
    sections = office_text.xlsx_sections(view)
    assert sections[1][1:] == ("Biểu đồ", [office_text.CHART_SHEET_LINE])
    assert sections[2][2] == ["A1: Cuối"]


def test_an_edit_keeps_the_chart_sheet(tmp_path, store, chart_sheet):
    op = {"op": "insert_row", "sheet": "Thu", "at": 3, "values": ["Mới", 1]}
    content = copy_of(tmp_path, "xlsx", chart_sheet, op)
    outcome = kept(store, content, "xlsx", chart_sheet)
    assert outcome["state"] == "stored" and "lost" not in outcome
    charts = [v for k, v in package(content).items() if k.startswith("xl/charts/chart")]
    assert len(charts) == 1 and b"Thu!$B$1:$B$6" in charts[0]
    book = load_workbook(io.BytesIO(chart_sheet))
    del book["Biểu đồ"]
    assert lost_parts(saved(book), chart_sheet, "xlsx") == {"lost_charts": 1}


def test_a_renamed_sheet_is_the_same_sheet(tmp_path, monkeypatch, store, chart_sheet):
    edit_plan_tool.use_library()
    import aevra_office

    monkeypatch.chdir(tmp_path)
    (tmp_path / "thu.xlsx").write_bytes(chart_sheet)
    book = aevra_office.load("thu.xlsx")
    book["Biểu đồ"].title = "BĐ"
    copy = (tmp_path / aevra_office.save(book)).read_bytes()
    assert lost_parts(copy, chart_sheet, "xlsx") == {}
    # Its other sheet loses a drawing under a new name: that is still a loss.
    data = workbook(
        lambda new: new.add_worksheet("Thu").insert_textbox("B2", "Khung chữ")
    )
    book = load_workbook(io.BytesIO(data))
    book["Thu"].title = "Thu 2026"
    assert lost_parts(saved(book), data, "xlsx") == {"lost_shapes": 1}
    # One sheet deleted and none added: that was asked for.
    book = load_workbook(io.BytesIO(panel()))
    del book["Thu"]
    assert lost_parts(saved(book), panel(), "xlsx") == {}


# --- controls, slicers and comment replies -------------------------------------------------------


def corner(prefix, row):
    """A shape over E6:G7, as a drawing (``xdr:``) or a control writes its corners."""
    cells = "<xdr:col>{}</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{}</xdr:row><xdr:rowOff>0</xdr:rowOff>"
    return (
        f"<{prefix}from>{cells.format(4, row)}</{prefix}from>"
        f"<{prefix}to>{cells.format(6, row + 1)}</{prefix}to>"
    )


def drawn_choice(needs, address, shape):
    return (
        f'<mc:AlternateContent xmlns:mc="{MC}"><mc:Choice xmlns:{needs}="{address}" '
        f'Requires="{needs}"><xdr:twoCellAnchor editAs="oneCell">{corner("xdr:", 5)}{shape}'
        "<xdr:clientData/></xdr:twoCellAnchor></mc:Choice><mc:Fallback/>"
        "</mc:AlternateContent>"
    )


def panel(table=True):
    """An Excel file with a drop-down list, a table slicer and a comment that has a reply."""

    def fill(book):
        sheet = book.add_worksheet("Thu")
        book.add_worksheet("Khác").write(0, 0, "x")
        rows = [("Loại", "Tiền"), ("Điện", 10), ("Nước", 20), ("Rác", 30)]
        for number, row in enumerate(rows):
            sheet.write_row(number, 0, row)
        names = [{"header": "Loại"}, {"header": "Tiền"}]
        sheet.add_table("A1:B4", {"name": "ThuChi", "columns": names})
        note = "[Threaded comment]\n\nComment:\n    Kiểm lại\nReply:\n    Đã xem"
        sheet.write_comment("B3", note, {"author": f"tc={THREAD}"})
        sheet.write("D8", 1)
        sheet.insert_textbox("J2", "Khung chữ")
        book.define_name("Slicer_Loại", "=#N/A")

    data = workbook(fill)

    def rels(*items):
        entries = "".join(
            f'<Relationship Id="{key}" Type="{kind}" Target="{target}"/>'
            for key, kind, target in items
        )
        end = b"</Relationships>"
        return lambda body: body.replace(end, entries.encode() + end)

    def before_end(tag, text):
        return lambda body: body.replace(tag.encode(), text.encode() + tag.encode())

    def sheet_part(body):
        control = (
            f'<mc:AlternateContent xmlns:mc="{MC}"><mc:Choice Requires="x14"><controls>'
            '<mc:AlternateContent><mc:Choice Requires="x14"><control shapeId="1026" '
            'r:id="rIdC" name="Drop Down 2"><controlPr defaultSize="0" macro="[0]!Chay">'
            f'<anchor moveWithCells="1">{corner("", 5)}</anchor></controlPr></control>'
            "</mc:Choice></mc:AlternateContent></controls></mc:Choice></mc:AlternateContent>"
        )
        slicers = (
            f'<extLst><ext uri="{{3A4CF648-6AED-40f4-86FF-DC5316D8AED3}}" xmlns:x15="{X15}">'
            f'<x14:slicerList><x14:slicer r:id="rIdS"/></x14:slicerList></ext></extLst>'
        )
        text = body.decode().replace(
            "<worksheet ", f'<worksheet xmlns:xdr="{XDR}" xmlns:x14="{X14}" ', 1
        )
        text = re.sub(r"(<legacyDrawing [^>]*/>)", lambda m: m[1] + control, text)
        return text.replace("</worksheet>", slicers + "</worksheet>").encode()

    old_shape = (
        '<v:shapetype id="_x0000_t201" coordsize="21600,21600" o:spt="201" '
        'path="m,l,21600r21600,l21600,xe"/><v:shape id="Drop" o:spid="_x0000_s1026" '
        'type="#_x0000_t201" style="position:absolute"><x:ClientData ObjectType="Drop">'
        "<x:SizeWithCells/><x:Anchor>4, 0, 5, 0, 6, 0, 6, 0</x:Anchor>"
        "<x:FmlaMacro>[0]!Chay</x:FmlaMacro><x:FmlaRange>$A$2:$A$4</x:FmlaRange>"
        "<x:FmlaLink>$D$8</x:FmlaLink></x:ClientData></v:shape>"
    )
    list_shape = drawn_choice(
        "a14",
        MS + "drawing/2010/main",
        '<xdr:sp macro="" textlink=""><xdr:nvSpPr><xdr:cNvPr id="1026" name="Drop Down 2" '
        'hidden="1"><a:extLst><a:ext uri="{63B3BB69-23CF-44E3-9099-C40C66FF867C}">'
        '<a14:compatExt spid="_x0000_s1026"/></a:ext></a:extLst></xdr:cNvPr><xdr:cNvSpPr/>'
        '</xdr:nvSpPr><xdr:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr>'
        "</xdr:sp>",
    )
    slicer_shape = drawn_choice(
        "sle15",
        MS + "drawing/2012/slicer",
        '<xdr:graphicFrame macro=""><xdr:nvGraphicFramePr><xdr:cNvPr id="9" name="Loại"/>'
        '<xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr><xdr:xfrm><a:off x="0" y="0"/>'
        '<a:ext cx="0" cy="0"/></xdr:xfrm><a:graphic><a:graphicData '
        f'uri="{MS}drawing/2010/slicer"><sle:slicer xmlns:sle="{MS}drawing/2010/slicer" '
        'name="Loại"/></a:graphicData></a:graphic></xdr:graphicFrame>',
    )
    caches = (
        f'<extLst><ext uri="{{46BE6895-7355-4a93-B00E-2C351335B9C9}}" xmlns:x15="{X15}">'
        f'<x15:slicerCaches xmlns:x14="{X14}"><x14:slicerCache r:id="rIdK"/>'
        "</x15:slicerCaches></ext></extLst>"
    )
    own = f'<x15:tableSlicerCache tableId="{1 if table else 7}" column="1"/>'
    threads = MS + "spreadsheetml/2018/threadedcomments"
    comment = (
        '<threadedComment ref="B3" dT="2026-12-01T08:00:00.00" personId="{{A1}}" {}>'
    )
    parts = {
        "xl/ctrlProps/ctrlProp1.xml": (
            "controlproperties",
            f'<formControlPr xmlns="{X14}" objectType="Drop" fmlaLink="$D$8" '
            'fmlaRange="$A$2:$A$4"/>',
        ),
        "xl/slicers/slicer1.xml": (
            "slicer",
            f'<slicers xmlns="{X14}"><slicer name="Loại" cache="Slicer_Loại" '
            'caption="Loại" rowHeight="241300"/></slicers>',
        ),
        "xl/slicerCaches/slicerCache1.xml": (
            "slicerCache",
            f'<slicerCacheDefinition xmlns="{X14}" xmlns:x="{S}" name="Slicer_Loại" '
            'sourceName="Loại"><extLst><x:ext uri="{2F2917AC-EB37-4324-AD4E-5DD8C200BD13}" '
            f'xmlns:x15="{X15}">{own}</x:ext></extLst></slicerCacheDefinition>',
        ),
        "xl/threadedComments/threadedComment1.xml": (
            "threadedcomments",
            f'<ThreadedComments xmlns="{threads}">'
            + comment.format(f'id="{THREAD}"')
            + "<text>Kiểm lại</text></threadedComment>"
            + comment.format(f'id="{{B2}}" parentId="{THREAD}"')
            + "<text>Đã xem</text></threadedComment></ThreadedComments>",
        ),
        "xl/persons/person.xml": (
            "person",
            f'<personList xmlns="{threads}"><person displayName="Lan" id="{{A1}}" '
            'userId="lan" providerId="None"/></personList>',
        ),
    }
    types = "".join(
        f'<Override PartName="/{name}" ContentType="application/vnd.ms-excel.{kind}+xml"/>'
        for name, (kind, _) in parts.items()
    )
    return changed(
        data,
        {
            "[Content_Types].xml": before_end("</Types>", types),
            "xl/workbook.xml": before_end("</workbook>", caches),
            "xl/_rels/workbook.xml.rels": rels(
                (
                    "rIdK",
                    MS + "2007/relationships/slicerCache",
                    "slicerCaches/slicerCache1.xml",
                ),
                ("rIdP", MS + "2017/10/relationships/person", "persons/person.xml"),
            ),
            "xl/worksheets/sheet1.xml": sheet_part,
            "xl/worksheets/_rels/sheet1.xml.rels": rels(
                ("rIdC", DOC + "ctrlProp", "../ctrlProps/ctrlProp1.xml"),
                ("rIdS", MS + "2007/relationships/slicer", "../slicers/slicer1.xml"),
                (
                    "rIdT",
                    MS + "2017/10/relationships/threadedComment",
                    "../threadedComments/threadedComment1.xml",
                ),
            ),
            "xl/drawings/vmlDrawing1.vml": before_end("</xml>", old_shape),
            "xl/drawings/drawing1.xml": before_end(
                "</xdr:wsDr>", list_shape + slicer_shape
            ),
            **{name: body.encode() for name, (_, body) in parts.items()},
        },
    )


ROW = {"op": "insert_row", "sheet": "Thu", "at": 3, "values": ["Mới", 5]}


def one(parts, folder):
    """The only part of the copy in ``folder``, as text."""
    (body,) = [v.decode() for k, v in parts.items() if k.startswith(f"xl/{folder}/")]
    return body


def test_a_copy_keeps_controls_slicers_and_replies(tmp_path, store):
    data = panel()
    content = copy_of(tmp_path, "xlsx", data, ROW)
    outcome = kept(store, content, "xlsx", data)
    assert outcome["state"] == "stored" and "lost" not in outcome, outcome
    parts = package(content)
    # Each part follows the row added above its cells.
    control = one(parts, "ctrlProps")
    assert 'fmlaLink="$D$9"' in control and 'fmlaRange="$A$2:$A$5"' in control
    (old,) = [v.decode() for k, v in parts.items() if k.endswith(".vml")]
    assert "4, 0, 6, 0, 6, 0, 7, 0" in old and "$D$9" in old
    threads = one(parts, "threadedComments")
    assert threads.count('ref="B4"') == 2 and "Đã xem" in threads
    assert "Lan" in one(parts, "persons") and THREAD in one(parts, "comments")
    assert 'tableId="1"' in one(parts, "slicerCaches")
    assert "slicerCache" in parts["xl/workbook.xml"].decode()
    drawing = parts["xl/drawings/drawing1.xml"].decode()
    assert "compatExt" in drawing and "sle:slicer" in drawing and "Khung chữ" in drawing
    # The comments and the control share the old drawing under numbers of their own.
    numbers = re.findall(r'"_x0000_s(\d+)"', old)
    assert len(numbers) == len(set(numbers)) == 2
    assert not any(b"Chay" in body for body in parts.values())
    book = load_workbook(io.BytesIO(content))
    assert book["Thu"]["B4"].comment.text.startswith("[Threaded comment]")


def test_a_slicer_without_its_table_is_dropped_and_counted(tmp_path, store):
    """A slicer of a pivot table finds it by a number the copy does not keep."""
    data = panel(table=False)
    content = copy_of(tmp_path, "xlsx", data, ROW)
    outcome = kept(store, content, "xlsx", data)
    assert outcome["state"] == "stored" and outcome["lost"] == {"controls": 1}
    parts = package(content)
    assert not any("slicer" in name.lower() for name in parts)
    assert b"sle:slicer" not in parts["xl/drawings/drawing1.xml"]
    assert "fmlaLink" in one(parts, "ctrlProps")


def test_a_copied_sheet_does_not_share_the_controls(tmp_path, monkeypatch, store):
    monkeypatch.chdir(tmp_path)
    ao = library()
    (tmp_path / "so.xlsx").write_bytes(panel())
    book = ao.load("so.xlsx")
    ao.add_sheet_like(book, "Thu", "Thu tháng sau")
    content = (tmp_path / ao.save(book, "ban-sua.xlsx")).read_bytes()
    outcome = kept(store, content, "xlsx", panel())
    assert outcome["state"] == "stored" and "lost" not in outcome
    names = list(package(content))
    assert sum("ctrlProp" in name for name in names) == 1
    assert sum("threadedComment" in name for name in names) == 1


# --- links in a converted PDF -------------------------------------------------------------------


def pdf_links(data, suffix):
    from pypdf import PdfReader

    from src.infrastructure.office_create import OfficeWorker

    with held(data) as source:
        content, _ = asyncio.run(OfficeWorker().convert(source, suffix, "pdf"))
    return [
        action.get("/URI")
        for page in PdfReader(io.BytesIO(content)).pages
        for note in page.get("/Annots", ())
        if (action := note.get_object().get("/A"))
    ]


@needs_office
def test_a_link_far_above_the_file_leaves_no_sandbox_path():
    document = Document()
    for target in ("../../chung/a.docx", r"\\may-chu\chia-se\a.docx", WEB):
        add_link(document.add_paragraph("Xem "), "đây", target)
    assert sorted(pdf_links(saved(document), "docx")) == [
        "../../chung/a.docx",
        "file://may-chu/chia-se/a.docx",
        WEB,
    ]


@needs_office
def test_a_link_to_a_place_in_the_same_workbook_names_no_file():
    from openpyxl import Workbook

    book = Workbook()
    book.create_sheet("Khác")["A1"] = "Ở đây"
    sheet = book.active
    sheet["A1"], sheet["A2"] = "Sang trang", "Xem web"
    sheet["A1"].hyperlink = "#'Khác'!A1"
    sheet["A2"].hyperlink = WEB
    assert pdf_links(saved(book), "xlsx") == [WEB]


# --- what the answer is shown of a finished file -------------------------------------------------


@pytest.mark.parametrize("shown", [True, False], ids=["small-sheet", "word"])
def test_an_edit_that_shows_no_text_says_the_copy_is_whole(monkeypatch, shown):
    async def stored(store, owner, run_id, name, content, office, **kwargs):
        return {"state": "stored", "name": name, "row": {"id": "1"}}

    monkeypatch.setattr(edit_plan_tool, "keep_output", stored)
    suffix = "xlsx" if shown else "docx"
    content = workbook(budget) if shown else letter()
    op = (
        {"op": "set_cell", "sheet": "TyGia", "cell": "B2", "value": 2}
        if shown
        else {"op": "set_text", "where": {"block": 0}, "text": "A"}
    )
    source = {"name": f"a.{suffix}", "bytes": b"", "suffix": suffix}
    result = asyncio.run(
        edit_plan_tool.keep(
            None, "o", "r", content, source["name"], source, None, (), (), (), [op]
        )
    )
    assert ("Toàn bộ sheet" in result.text) is shown
    assert (edit_plan_tool.WHOLE_COPY in result.text) is not shown


def told(kind, plan):
    row = {
        "id": "00000000-0000-0000-0000-000000000002",
        "name": f"bao-cao.{kind}",
        "media_type": "m",
        "size": 1,
        "sha256": "0" * 64,
    }
    return document_tools.creation_text(kind, row, {"title": "A", **plan})[0]


def chapters(count, size):
    return [
        block
        for number in range(1, count + 1)
        for block in (
            {"type": "heading", "level": 1, "text": f"Mục số {number}"},
            {"type": "paragraph", "text": f"Ý {number} " + "nội dung " * size},
        )
    ]


@pytest.mark.parametrize("count,size", [(30, 20), (30, 1), (200, 5)])
def test_a_long_file_is_told_as_whole_with_every_heading(count, size):
    text = told("docx", {"blocks": chapters(count, size)})
    assert text.count(document_tools.WHOLE_FILE) == (
        0 if (count, size) == (30, 1) else 1
    )
    assert "được lược" not in text and not compact_tool_result(text)[1]
    if count == 200:
        assert "Mục số 199" in text or "(trích đoạn các đề mục dừng ở đây)" in text
    else:
        assert all(f"- Mục số {n}\n" in text for n in range(1, count + 1))


def test_a_file_that_fits_has_no_new_note():
    text = told("docx", {"blocks": chapters(3, 5)})
    assert "trích đoạn" not in text


def test_a_long_filled_form_names_its_headings():
    form = {
        "page": "\n".join(f"Dòng {n} " + "chữ " * 30 for n in range(80)),
        "headings": ["Chương 1. Mở đầu", "Chương 2. Kết luận"],
    }
    lines = document_tools.form_lines(form, document_tools.TEXT_BYTES)
    assert lines[-1] == document_tools.WHOLE_FILE
    assert "- Chương 2. Kết luận" in lines
    assert sum(len(x.encode()) + 1 for x in lines) < document_tools.TEXT_BYTES + 200
    short = document_tools.form_lines({**form, "page": "Một dòng"}, 3072)
    assert short == [document_tools.FORM_WORDS, "  - Một dòng"]
