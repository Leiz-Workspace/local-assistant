"""ADR-222 §10: the aevra_office helper library, function by function, on the real libraries.

The host venv pins the same python-docx 1.2.0, openpyxl 3.1.5 and python-pptx 1.0.2 as the
code venv; the last cases run the library inside the real sandbox with the code venv. Every
saved output is re-opened, and the office outputs pass the host's verify_generated_output.
Fixtures are synthetic and built here (no owner data, no r1 corpus case).
"""

import asyncio
import copy
import importlib.util
import io
import os
import re
import warnings
import zipfile
from uuid import UUID, uuid4

import pytest
from docx import Document
from docx.shared import Pt, RGBColor
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.table import Table
from openpyxl.workbook.defined_name import DefinedName
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGB
from pptx.util import Inches

from src.infrastructure.code_sandbox import OFFICE_LIB
from src.infrastructure.generated_output import (
    GeneratedOutputError,
    verify_generated_output,
)

SPEC = importlib.util.spec_from_file_location("aevra_office", OFFICE_LIB)
ao = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ao)

needs_sandbox = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)
RED = RGBColor(0xC0, 0x00, 0x00)
TEAL = RGBColor(0x0F, 0x76, 0x6E)


@pytest.fixture(autouse=True)
def in_work_dir(tmp_path, monkeypatch):
    """ADR-222 §12.8 H3: ao.save takes bare names in the working directory, as in the sandbox."""
    monkeypatch.chdir(tmp_path)


def png(color=(200, 30, 30)):
    output = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(output, format="PNG")
    return output.getvalue()


# --- synthetic fixtures ----------------------------------------------------------------------


def minutes_doc():
    """A meeting note: a heading, a split-run paragraph, a team table and a picture block."""
    doc = Document()
    doc.add_heading("Biên bản họp nhóm dự án", level=1)
    place = doc.add_paragraph()
    label = place.add_run("Địa điểm: ")
    label.bold = True
    first = place.add_run("Hà ")
    first.font.color.rgb = RED
    second = place.add_run("Nội")
    second.font.color.rgb = RED
    team = doc.add_table(rows=3, cols=2)
    for row, (name, role) in enumerate(
        (("Họ tên", "Vai trò"), ("An", "Trưởng nhóm"), ("Bình", "Thư ký"))
    ):
        for column, text in enumerate((name, role)):
            run = team.cell(row, column).paragraphs[0].add_run(text)
            run.font.size = Pt(11)
            run.font.color.rgb = TEAL
            run.bold = row == 0
    doc.add_paragraph("Ảnh minh họa:")
    doc.add_paragraph().add_run().add_picture(io.BytesIO(png()), width=Inches(0.5))
    doc.add_paragraph("Ghi chú cuối.")
    return doc


def stock_book():
    """A styled stock sheet: header, rows with formulas and number formats, a total, a merge."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Kho"
    sheet.append(["Mã", "Tên", "SL", "Giá", "Thành tiền"])
    thin = Side(style="thin", color="000000")
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.border = Border(bottom=thin)
    for row, (code, name, qty, price) in enumerate(
        (("A1", "Bút", 10, 5000), ("A2", "Vở", 20, 12000), ("A3", "Thước", 5, 8000)),
        start=2,
    ):
        sheet.append([code, name, qty, price, f"=C{row}*D{row}"])
        for cell in sheet[row]:
            cell.border = Border(left=thin, right=thin)
        sheet.cell(row, 4).number_format = "#,##0"
        sheet.cell(row, 5).number_format = "#,##0"
        sheet.cell(row, 2).alignment = Alignment(horizontal="center")
        sheet.row_dimensions[row].height = 21
    sheet.append(["", "Tổng", "=SUM(C2:C4)", "", "=SUM(E2:E4)"])
    sheet["B5"].font = Font(bold=True)
    sheet.merge_cells("A6:B6")
    sheet["A6"] = "Ghi chú"
    summary = book.create_sheet("Tóm tắt")
    summary["A1"] = "Tổng tiền"
    summary["B1"] = "='Kho'!E5"
    summary["B2"] = "=SUM(Kho!E2:E4)"
    validation = DataValidation(type="whole", operator="greaterThan", formula1="0")
    validation.add("C2:C4")
    sheet.add_data_validation(validation)
    book.defined_names["Hang"] = DefinedName("Hang", attr_text="Kho!$A$2:$E$4")
    return book


def deck_with_picture():
    """Three slides; slide 1 has a picture and a styled table."""
    deck = Presentation()
    for number in range(1, 4):
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = f"Phần {number}"
    slide = deck.slides[1]
    slide.shapes.add_picture(io.BytesIO(png((10, 90, 200))), Inches(1), Inches(2))
    table = slide.shapes.add_table(
        2, 2, Inches(4), Inches(2), Inches(3), Inches(1)
    ).table
    for row in range(2):
        for column in range(2):
            frame = table.cell(row, column).text_frame
            run = frame.paragraphs[0].add_run()
            run.text = f"ô {row}{column}"
            run.font.bold = True
    return deck


def reopen_docx(path):
    return Document(path)


def verify(path, open_check=False, inputs=()):
    """Run the host verifier with the real office worker on one saved file."""
    from src.infrastructure.office_create import OfficeWorker

    with open(path, "rb") as stream:
        content = stream.read()
    return asyncio.run(
        verify_generated_output(
            content,
            str(path).rsplit(".", 1)[1],
            office=OfficeWorker(),
            open_check=open_check,
            inputs=inputs,
        )
    )


# --- inspect, load, save ----------------------------------------------------------------------


def test_inspect_prints_an_indexed_outline_of_each_type(tmp_path, capsys):
    minutes_doc().save(tmp_path / "bien ban.docx")
    stock_book().save(tmp_path / "kho.xlsx")
    deck_with_picture().save(tmp_path / "trinh bay.pptx")
    ao.inspect(str(tmp_path / "bien ban.docx"))
    word = capsys.readouterr().out.splitlines()
    assert word[0].startswith("docx: 6 blocks") and "1 tables" in word[0]
    assert word[1] == "[0] P style='Heading 1' runs=1 'Biên bản họp nhóm dự án'"
    assert word[2] == "[1] P style='Normal' runs=3 'Địa điểm: Hà Nội'"
    assert word[3] == "[2] T 3x2 'Họ tên | Vai trò'"
    ao.inspect(str(tmp_path / "kho.xlsx"))
    sheet = capsys.readouterr().out
    assert "sheet 'Kho' A1:E6 rows=6 cols=5 merged=1" in sheet
    assert "row 1: ['Mã', 'Tên', 'SL', 'Giá', 'Thành tiền'] bold" in sheet
    assert "fmt={'D': '#,##0', 'E': '#,##0'}" in sheet and "'=C2*D2'" in sheet
    ao.inspect(str(tmp_path / "trinh bay.pptx"))
    deck = capsys.readouterr().out.splitlines()
    assert deck[0] == "pptx: 3 slides"
    assert deck[2].startswith("[1] layout='Title Only' shapes: ph0:'Phần 2'; picture")
    assert "table:'table 2x2'" in deck[2]


def test_inspect_pages_long_outlines_and_takes_loaded_objects(capsys):
    doc = Document()
    for number in range(30):
        doc.add_paragraph(f"dòng {number}")
    ao.inspect(doc, limit=10)
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 13 and out[-2] == "... 20 more lines (ao.inspect(..., start=10))"
    assert out[-1] == ao.INSPECT_HINTS["docx"]
    ao.inspect(doc, start=25)
    assert (
        capsys.readouterr().out.splitlines()[1]
        == "[25] P style='Normal' runs=1 'dòng 25'"
    )
    with pytest.raises(ValueError, match="unsupported"):
        ao.load("notes.txt")
    with pytest.raises(ValueError, match="docx, xlsx or pptx"):
        ao.inspect(object())


def test_save_writes_a_new_checked_file_and_refuses_a_read_only_input(tmp_path, capsys):
    doc = minutes_doc()
    target = tmp_path / "bien ban moi.docx"
    assert ao.save(doc, "bien ban moi.docx") == "bien ban moi.docx"
    # ADR-222 §12.2: the line names no file and never says "saved".
    out = capsys.readouterr().out
    assert out.startswith("ao: wrote the edited copy (") and "Not kept yet" in out
    assert "bien ban" not in out and "saved" not in out
    assert reopen_docx(target).paragraphs[0].text == "Biên bản họp nhóm dự án"
    original = tmp_path / "goc.docx"
    doc.save(original)
    os.chmod(original, 0o444)
    try:
        if not os.access(original, os.W_OK):
            with pytest.raises(FileExistsError, match="read-only input"):
                ao.save(doc, "goc.docx")
    finally:
        os.chmod(original, 0o644)
    with pytest.raises(ValueError, match="docx object under a .docx name"):
        ao.save(doc, "sai.xlsx")


def test_check_package_names_duplicates_and_macro_parts(tmp_path):
    clean = tmp_path / "clean.docx"
    minutes_doc().save(clean)
    ao.check_package(str(clean))
    duplicate = tmp_path / "dup.docx"
    with zipfile.ZipFile(clean) as source, zipfile.ZipFile(duplicate, "w") as target:
        for item in source.infolist():
            target.writestr(item, source.read(item))
        with pytest.warns(UserWarning, match="Duplicate name"):
            target.writestr("word/document.xml", source.read("word/document.xml"))
    with pytest.raises(ValueError, match="duplicate part names"):
        ao.check_package(str(duplicate))
    macro = tmp_path / "macro.docx"
    with zipfile.ZipFile(clean) as source, zipfile.ZipFile(macro, "w") as target:
        for item in source.infolist():
            target.writestr(item, source.read(item))
        target.writestr("word/vbaProject.bin", b"\x00")
    with pytest.raises(ValueError, match="macro or active parts"):
        ao.check_package(str(macro))


def test_check_package_refuses_every_member_the_host_refuses():
    from src.infrastructure.office_output_checks import FORBIDDEN_MEMBERS

    assert set(FORBIDDEN_MEMBERS) <= set(ao.ACTIVE_MEMBERS)


# --- Word -------------------------------------------------------------------------------------


def test_blocks_paragraphs_and_find_use_body_indexes():
    doc = minutes_doc()
    kinds = [type(item).__name__ for item in ao.blocks(doc)]
    assert kinds == ["Paragraph", "Paragraph", "Table"] + ["Paragraph"] * 3
    assert [index for index, _ in ao.paragraphs(doc)] == [0, 1, 3, 4, 5]
    assert ao.find(doc, "thư ký") == [2]
    assert ao.find(doc, "Thư ký", case=True) == [2]
    assert ao.find(doc, "thư ký", case=True) == []
    assert ao.find(doc, "không có") == []


def test_replace_text_keeps_the_format_of_the_run_where_a_match_starts():
    doc = minutes_doc()
    place = doc.paragraphs[1]
    assert ao.replace_text(place, "Hà Nội", "Đà Nẵng") == 1
    runs = place.runs
    assert place.text == "Địa điểm: Đà Nẵng"
    assert [run.text for run in runs] == ["Địa điểm: ", "Đà Nẵng", ""]
    assert runs[0].bold is True and runs[1].font.color.rgb == RED
    # Several matches, a cap, a whole document and a table.
    assert ao.replace_text(doc, "a", "A", count=2) == 2
    table = doc.tables[0]
    assert ao.replace_text(table, "Thư ký", "Thủ quỹ") == 1
    cell_run = table.cell(2, 1).paragraphs[0].runs[0]
    assert cell_run.text == "Thủ quỹ" and cell_run.font.color.rgb == TEAL
    assert ao.replace_text(doc, "không có", "x", missing_ok=True) == 0
    with pytest.raises(ValueError, match="must not be empty"):
        ao.replace_text(place, "", "x")


def test_replace_text_keeps_an_inline_picture_in_the_same_run(tmp_path):
    """Second review: Run.text dropped a w:drawing that shared the run with the match."""
    doc = Document()
    run = doc.add_paragraph().add_run("Logo công ty: ")
    run.add_picture(io.BytesIO(png()), width=Inches(0.5))
    body = doc.element.body
    assert len(body.xpath(".//w:drawing")) == 1
    assert ao.replace_text(doc, "công ty", "doanh nghiệp") == 1
    assert doc.paragraphs[0].text == "Logo doanh nghiệp: "
    assert len(body.xpath(".//w:drawing")) == 1
    path = tmp_path / "logo.docx"
    ao.save(doc, path.name)
    assert len(Document(path).inline_shapes) == 1


def test_replace_text_refuses_a_run_with_several_text_pieces_and_a_picture():
    from docx.oxml import OxmlElement

    doc = Document()
    run = doc.add_paragraph().add_run("Trước ")
    run.add_picture(io.BytesIO(png()), width=Inches(0.5))
    tail = OxmlElement("w:t")
    tail.text = "sau ảnh"
    run._r.append(tail)
    before = doc.paragraphs[0].text
    with pytest.raises(ValueError, match="picture"):
        ao.replace_text(doc, "Trước", "Đầu")
    assert doc.paragraphs[0].text == before
    assert len(doc.element.body.xpath(".//w:drawing")) == 1


def test_replace_text_spans_three_runs_and_reaches_headers():
    doc = Document()
    paragraph = doc.add_paragraph()
    for text in ("ngày 0", "1/1", "2/2026 nhé"):
        paragraph.add_run(text).italic = True
    doc.sections[0].header.paragraphs[0].text = "ngày 01/12/2026"
    assert ao.replace_text(doc, "ngày 01/12/2026", "ngày 15/01/2027") == 2
    assert paragraph.text == "ngày 15/01/2027 nhé"
    assert [run.text for run in paragraph.runs] == ["ngày 15/01/2027", "", " nhé"]
    assert doc.sections[0].header.paragraphs[0].text == "ngày 15/01/2027"


def test_copy_block_deep_copies_tables_and_paragraphs_before_the_section(tmp_path):
    doc = minutes_doc()
    new = ao.copy_block(doc, 1, end=2)
    assert new == [6, 7]
    body = doc.element.body
    assert body[-1].tag.endswith("sectPr")
    assert len(doc.tables) == 2
    copied = doc.paragraphs[-1]
    assert copied.text == "Địa điểm: Hà Nội" and copied.runs[1].font.color.rgb == RED
    assert doc.tables[-1].cell(1, 1).paragraphs[0].runs[0].font.color.rgb == TEAL
    # The copies are independent of their source.
    ao.set_cell_text(doc.tables[-1].cell(1, 0), "Cường")
    assert doc.tables[0].cell(1, 0).text == "An"
    # after= places the copies right after that block.
    assert ao.copy_block(doc, 0, after=0) == [1]
    assert ao.blocks(doc)[1].text == "Biên bản họp nhóm dự án"
    ao.save(doc, "copy.docx")
    again = reopen_docx(tmp_path / "copy.docx")
    assert len(again.tables) == 2 and again.tables[1].cell(1, 0).text == "Cường"


def test_copy_block_renumbers_drawings_and_drops_bookmarks(tmp_path):
    doc = minutes_doc()
    picture = ao.find(doc, "Ảnh minh họa")[0] + 1
    ao.copy_block(doc, picture)
    ids = doc.element.body.xpath(".//wp:docPr/@id")
    assert len(ids) == 2 and len(set(ids)) == 2
    first = doc.paragraphs[1]._p
    start = first.makeelement("{%s}bookmarkStart" % ao.W_NS, {})
    first.insert(0, start)
    ao.copy_block(doc, 1)
    assert not doc.paragraphs[-1]._p.xpath(".//w:bookmarkStart")
    ao.save(doc, "pictures.docx")
    assert len(reopen_docx(tmp_path / "pictures.docx").inline_shapes) == 2


def test_copy_and_delete_block_refuse_bad_ranges():
    doc = minutes_doc()
    with pytest.raises(IndexError, match="start out of range"):
        ao.copy_block(doc, 6)
    with pytest.raises(ValueError, match="end must not be before start"):
        ao.copy_block(doc, 3, end=1)
    with pytest.raises(TypeError, match="start must be an int"):
        ao.delete_block(doc, "1")
    assert ao.copy_block(doc, -1) == [6]


def test_delete_block_keeps_the_section_and_one_paragraph():
    doc = minutes_doc()
    assert ao.delete_block(doc, 2) == 1
    assert len(doc.tables) == 0 and ao.find(doc, "Thư ký") == []
    assert ao.delete_block(doc, 0, end=-1) == 5
    body = doc.element.body
    assert [child.tag.rsplit("}", 1)[1] for child in body] == ["p", "sectPr"]


def test_insert_table_row_like_copies_the_row_format_with_empty_text(tmp_path):
    doc = minutes_doc()
    table = doc.tables[0]
    row = ao.insert_table_row_like(table, 2)
    assert len(table.rows) == 4 and [cell.text for cell in row.cells] == ["", ""]
    ao.set_cell_text(row.cells[0], "Chi")
    ao.set_cell_text(row.cells[1], "Thành viên")
    run = table.cell(3, 0).paragraphs[0].runs[0]
    assert run.text == "Chi" and run.font.color.rgb == TEAL and run.font.size == Pt(11)
    top = ao.insert_table_row_like(table, 1, at=1, clear=False)
    assert [cell.text for cell in top.cells] == ["An", "Trưởng nhóm"]
    assert [table.cell(i, 0).text for i in range(5)] == [
        "Họ tên",
        "An",
        "An",
        "Bình",
        "Chi",
    ]
    last = ao.insert_table_row_like(table, 0, at=-1)
    assert table.rows[-1]._tr is last._tr
    with pytest.raises(IndexError, match="at out of range"):
        ao.insert_table_row_like(table, 0, at=9)
    ao.save(doc, "rows.docx")
    assert len(reopen_docx(tmp_path / "rows.docx").tables[0].rows) == 6


def test_set_cell_text_keeps_one_formatted_run_and_uses_the_paragraph_mark():
    doc = minutes_doc()
    cell = doc.tables[0].cell(1, 1)
    cell.add_paragraph("dòng thêm")
    ao.set_cell_text(cell, "Phó nhóm")
    assert cell.text == "Phó nhóm" and len(cell.paragraphs) == 1
    assert len(cell.paragraphs[0].runs) == 1
    empty = doc.add_table(rows=1, cols=1).cell(0, 0)
    mark = empty.paragraphs[0]._p.get_or_add_pPr()
    rpr = mark.makeelement("{%s}rPr" % ao.W_NS, {})
    rpr.append(rpr.makeelement("{%s}b" % ao.W_NS, {}))
    mark.append(rpr)
    ao.set_cell_text(empty, "Mới")
    assert empty.paragraphs[0].runs[0].bold is True
    with pytest.raises(TypeError, match="needs the loaded object"):
        ao.set_cell_text("text", "x")


# --- Excel ------------------------------------------------------------------------------------


def test_insert_row_like_shifts_formulas_merges_heights_and_copies_styles(tmp_path):
    book = stock_book()
    sheet = book["Kho"]
    assert ao.insert_row_like(sheet, 4, extend=False) == 5
    assert sheet["A6"].value == "" and sheet["B6"].value == "Tổng"
    # extend=False keeps Excel's own insert: ranges ending above the new row stay.
    assert sheet["C6"].value == "=SUM(C2:C4)" and sheet["E6"].value == "=SUM(E2:E4)"
    assert sheet["E5"].value == "=C5*D5" and sheet["A5"].value is None
    assert (
        sheet["D5"].number_format == "#,##0"
        and sheet["B5"].alignment.horizontal == "center"
    )
    assert sheet["A5"].border.left.style == "thin"
    assert sheet.row_dimensions[5].height == 21
    assert [str(item) for item in sheet.merged_cells.ranges] == ["A7:B7"]
    summary = book["Tóm tắt"]
    assert (
        summary["B1"].value == "='Kho'!E6" and summary["B2"].value == "=SUM(Kho!E2:E4)"
    )
    # Inside the data the ranges grow.
    assert ao.insert_row_like(sheet, 2, at=3, extend=False) == 3
    assert sheet["E7"].value == "=SUM(E2:E5)" and sheet["E4"].value == "=C4*D4"
    assert sheet["E3"].value == "=C3*D3"
    assert book["Tóm tắt"]["B2"].value == "=SUM(Kho!E2:E5)"
    assert str(sheet.data_validations.dataValidation[0].sqref) == "C2:C5"
    assert book.defined_names["Hang"].attr_text == "Kho!$A$2:$E$5"
    assert sheet.row_dimensions[4].height == 21
    ao.save(book, "kho moi.xlsx")
    again = load_workbook(tmp_path / "kho moi.xlsx")
    assert again["Kho"]["E7"].value == "=SUM(E2:E5)" and again["Kho"].max_row == 8


def test_a_row_added_below_the_last_row_joins_totals_tables_and_names(tmp_path):
    """The default insert right below the last data row grows every range ending there."""
    book = stock_book()
    sheet = book["Kho"]
    sheet.add_table(Table(displayName="Hang_hoa", ref="A1:E4"))
    sheet["G2"] = "=SUM(C$2:C2)"
    sheet["G3"] = "=SUM(C$2:C3)"
    sheet["G4"] = "=SUM(C$2:C4)"
    sheet["H4"] = "=C4*2"
    sheet["H1"] = "=SUM(C3:C4)"
    assert ao.insert_row_like(sheet, 4) == 5
    for column in "CDE":
        sheet[f"{column}5"].value = sheet[f"{column}5"].value or 1
    assert sheet["C6"].value == "=SUM(C2:C5)" and sheet["E6"].value == "=SUM(E2:E5)"
    assert book["Tóm tắt"]["B2"].value == "=SUM(Kho!E2:E5)"
    assert book["Tóm tắt"]["B1"].value == "='Kho'!E6"
    assert sheet.tables["Hang_hoa"].ref == "A1:E5"
    assert str(sheet.data_validations.dataValidation[0].sqref) == "C2:C5"
    assert book.defined_names["Hang"].attr_text == "Kho!$A$2:$E$5"
    # A running total in its own range stays; the new row gets the next one.
    assert sheet["G4"].value == "=SUM(C$2:C4)" and sheet["G5"].value == "=SUM(C$2:C5)"
    # Single cells and ranges that do not end at the source row only shift.
    assert sheet["H5"].value == "=C5*2" and sheet["H1"].value == "=SUM(C3:C5)"
    # A merge never grows.
    assert [str(item) for item in sheet.merged_cells.ranges] == ["A7:B7"]
    path = tmp_path / "kho them dong.xlsx"
    ao.save(book, path.name)
    again = load_workbook(path)
    assert again["Kho"]["E6"].value == "=SUM(E2:E5)"
    assert again["Kho"].tables["Hang_hoa"].ref == "A1:E5"


def test_insert_inside_the_data_and_extend_false_keep_excel_semantics():
    book = stock_book()
    sheet = book["Kho"]
    # at != src_row + 1: no range grows, the rows at/after ``at`` shift.
    assert ao.insert_row_like(sheet, 4, at=4) == 4
    assert sheet["E6"].value == "=SUM(E2:E5)"
    book = stock_book()
    sheet = book["Kho"]
    ao.insert_row_like(sheet, 3, at=4)
    assert sheet["E6"].value == "=SUM(E2:E5)"
    book = stock_book()
    sheet = book["Kho"]
    ao.insert_row_like(sheet, 4, extend=False)
    assert sheet["E6"].value == "=SUM(E2:E4)"
    assert str(sheet.data_validations.dataValidation[0].sqref) == "C2:C4"
    # A one-row range on the source row never grows into a two-row one.
    book = Workbook()
    sheet = book.active
    sheet.append([1, 2, "=SUM(A1:B1)"])
    sheet.append([3, 4, "=SUM(A2:B2)"])
    sheet["A4"] = "=SUM(A1:B2)"
    ao.insert_row_like(sheet, 2)
    assert sheet["C3"].value == "=SUM(A3:B3)" and sheet["C2"].value == "=SUM(A2:B2)"
    assert sheet["A5"].value == "=SUM(A1:B3)"


def test_insert_row_like_shifts_list_sources_rule_formulas_and_the_print_area(tmp_path):
    """Second review: validation formulas, conditional-format rules and the print area
    follow the insert like cell formulas."""
    from openpyxl.formatting.rule import FormulaRule

    book = Workbook()
    ws = book.active
    ws.title = "Kho"
    for row, unit in zip(range(10, 13), ("Cái", "Hộp", "Thùng")):
        ws[f"H{row}"] = unit
    units = DataValidation(type="list", formula1="=$H$10:$H$12")
    units.add("B2:B5")
    ws.add_data_validation(units)
    other = book.create_sheet("Khac")
    remote = DataValidation(type="list", formula1="Kho!$H$10:$H$12")
    remote.add("A1")
    other.add_data_validation(remote)
    ws.conditional_formatting.add("C2:C5", FormulaRule(formula=["$C2>$C$6"]))
    for row in range(2, 6):
        ws[f"C{row}"] = row
    ws["C6"] = "=MAX(C2:C5)"
    ws.print_area = "A1:E6"
    ws.print_title_rows = "1:1"
    titles = ws.print_title_rows
    ao.insert_row_like(ws, 5)
    assert ws["C7"].value == "=MAX(C2:C6)"
    assert units.formula1 == "=$H$11:$H$13"
    assert remote.formula1 == "Kho!$H$11:$H$13"
    (formatting,) = list(ws.conditional_formatting)
    assert [rule.formula for rule in formatting.rules] == [["$C2>$C$7"]]
    assert ws.print_area == "'Kho'!$A$1:$E$7"
    assert ws.print_title_rows == titles
    path = tmp_path / "kho moi.xlsx"
    ao.save(book, path.name)
    again = load_workbook(path)
    stored = again["Kho"].data_validations.dataValidation[0].formula1
    assert stored.lstrip("=") == "$H$11:$H$13"
    assert [cell.value for cell in again["Kho"]["H"][10:13]] == ["Cái", "Hộp", "Thùng"]


def test_insert_row_like_follows_tables_and_refuses_bad_rows():
    book = Workbook()
    sheet = book.active
    for row in (["a", "b"], [1, 2], [3, 4]):
        sheet.append(row)
    sheet.add_table(Table(displayName="Bang1", ref="A1:B3"))
    sheet.auto_filter.ref = "A1:B3"
    ao.insert_row_like(sheet, 2)
    assert sheet.tables["Bang1"].ref == "A1:B4" and sheet.auto_filter.ref == "A1:B4"
    with pytest.raises(ValueError, match="1-based"):
        ao.insert_row_like(sheet, 0)
    with pytest.raises(ValueError, match="1-based"):
        ao.insert_row_like(sheet, 2, at=0)


def test_copy_row_style_and_append_row_like():
    book = stock_book()
    sheet = book["Kho"]
    ao.copy_row_style(sheet, 1, 10)
    assert sheet["A10"].font.b is True and sheet["A10"].fill.fgColor.rgb.endswith(
        "1F4E78"
    )
    sheet.delete_rows(10)
    book = stock_book()
    sheet = book["Kho"]
    sheet.delete_rows(5, 2)
    row = ao.append_row_like(sheet, values=["A4", "Tẩy", 7, 3000])
    assert row == 5
    assert [sheet.cell(5, c).value for c in range(1, 6)] == [
        "A4",
        "Tẩy",
        7,
        3000,
        "=C5*D5",
    ]
    assert sheet["D5"].number_format == "#,##0" and sheet.row_dimensions[5].height == 21
    plain = ao.append_row_like(sheet, 2, ["A5", "Kéo", 1, 9000, None], formulas=False)
    assert sheet.cell(plain, 5).value is None


def test_add_sheet_like_copies_next_to_its_source_and_checks_the_name(tmp_path):
    book = stock_book()
    copy_sheet = ao.add_sheet_like(book, "Kho", "Kho tháng 2")
    assert book.sheetnames == ["Kho", "Kho tháng 2", "Tóm tắt"]
    assert copy_sheet["A1"].font.b is True and copy_sheet["E2"].value == "=C2*D2"
    empty = ao.add_sheet_like(book, "Kho", "Mẫu trống", values=False)
    assert empty["A1"].value is None and empty["A1"].font.b is True
    assert book.sheetnames.index("Mẫu trống") == 1
    for name in ("Kho", "kho", "a" * 32, "x/y", ""):
        with pytest.raises(ValueError):
            ao.add_sheet_like(book, "Kho", name)
    with pytest.raises(KeyError, match="no sheet"):
        ao.add_sheet_like(book, "Thiếu", "Mới")
    ao.save(book, "them sheet.xlsx")
    assert load_workbook(tmp_path / "them sheet.xlsx").sheetnames[1] == "Mẫu trống"


def test_replace_text_and_find_in_a_workbook_leave_formulas_alone():
    book = stock_book()
    assert ao.find(book, "tổng") == [("Kho", "B5"), ("Tóm tắt", "A1")]
    assert ao.replace_text(book, "Tổng", "Cộng") == 2
    assert book["Kho"]["B5"].value == "Cộng" and book["Kho"]["B5"].font.b is True
    assert book["Kho"]["C5"].value == "=SUM(C2:C4)"
    assert ao.replace_text(book["Kho"], "Kho", "x", missing_ok=True) == 0
    ao.set_cell_text(book["Kho"]["B2"], "Bút bi")
    assert book["Kho"]["B2"].alignment.horizontal == "center"


# --- PowerPoint -------------------------------------------------------------------------------


def slide_titles(deck):
    return [slide.shapes.title.text for slide in deck.slides]


def test_duplicate_slide_copies_shapes_pictures_and_tables(tmp_path):
    deck = deck_with_picture()
    slide = ao.duplicate_slide(deck, 1)
    assert slide_titles(deck) == ["Phần 1", "Phần 2", "Phần 2", "Phần 3"]
    pictures = [shape for shape in slide.shapes if shape.shape_type == 13]
    assert len(pictures) == 1 and pictures[0].image.blob == png((10, 90, 200))
    (frame,) = [shape for shape in slide.shapes if shape.has_table]
    run = frame.table.cell(1, 1).text_frame.paragraphs[0].runs[0]
    assert run.text == "ô 11" and run.font.bold is True
    assert ao.replace_text(slide, "ô 11", "ô mới") == 1
    original = [s for s in deck.slides[1].shapes if s.has_table][0].table
    assert original.cell(1, 1).text == "ô 11"
    assert ao.duplicate_slide(deck, 0, at=4) is deck.slides[4]
    path = tmp_path / "nhan ban.pptx"
    ao.save(deck, path.name)
    with zipfile.ZipFile(path) as package:
        names = package.namelist()
    assert len(names) == len(set(names))
    again = Presentation(path)
    assert slide_titles(again) == ["Phần 1", "Phần 2", "Phần 2", "Phần 3", "Phần 1"]
    assert [s for s in again.slides[2].shapes if s.has_table][0].table.cell(
        1, 1
    ).text == "ô mới"


def test_move_and_delete_slide_keep_a_valid_order(tmp_path):
    deck = deck_with_picture()
    ao.move_slide(deck, 0, 2)
    assert slide_titles(deck) == ["Phần 2", "Phần 3", "Phần 1"]
    ao.move_slide(deck, -1, 0)
    assert slide_titles(deck) == ["Phần 1", "Phần 2", "Phần 3"]
    assert ao.delete_slide(deck, 1) == 2
    assert slide_titles(deck) == ["Phần 1", "Phần 3"]
    with pytest.raises(IndexError, match="index out of range"):
        ao.delete_slide(deck, 5)
    with pytest.raises(IndexError, match="old out of range"):
        ao.move_slide(deck, 4, 0)
    path = tmp_path / "sap xep.pptx"
    ao.save(deck, path.name)
    again = Presentation(path)
    assert slide_titles(again) == ["Phần 1", "Phần 3"]
    with zipfile.ZipFile(path) as package:
        slides = [
            name for name in package.namelist() if name.startswith("ppt/slides/slide")
        ]
    assert len(slides) == 2


def test_a_slide_added_after_a_delete_never_reuses_a_kept_part_name(tmp_path):
    """delete_slide renumbers the kept slides; duplicate/add_slide then take a free name."""
    source = deck_with_picture()
    for number, slide in enumerate(source.slides, start=1):
        slide.notes_slide.notes_text_frame.text = f"ghi chú {number}"
    deck_path = tmp_path / "bo slide.pptx"
    source.save(deck_path)
    plans = {
        "xoa dau nhan ban": lambda d: (ao.delete_slide(d, 0), ao.duplicate_slide(d, 0)),
        "xoa giua nhan ban cuoi": lambda d: (
            ao.delete_slide(d, 1),
            ao.duplicate_slide(d, -1),
        ),
        "xoa roi them": lambda d: (
            ao.delete_slide(d, 0),
            d.slides.add_slide(d.slide_layouts[5]),
        ),
        "xoa hai lan": lambda d: (
            ao.delete_slide(d, 0),
            ao.delete_slide(d, 0),
            ao.duplicate_slide(d, 0),
            ao.duplicate_slide(d, 0, at=0),
        ),
    }
    for name, plan in plans.items():
        deck = ao.load(str(deck_path))
        plan(deck)
        names = [
            str(part.partname)
            for part in deck.part.package.iter_parts()
            if str(part.partname).startswith("/ppt/slides/slide")
        ]
        assert len(names) == len(set(names)) == len(deck.slides), name
        path = tmp_path / f"{name}.pptx"
        ao.save(deck, path.name)
        ao.check_package(str(path))
    again = Presentation(tmp_path / "xoa dau nhan ban.pptx")
    assert slide_titles(again) == ["Phần 2", "Phần 2", "Phần 3"]
    assert again.slides[0].notes_slide.notes_text_frame.text == "ghi chú 2"
    again = Presentation(tmp_path / "xoa giua nhan ban cuoi.pptx")
    assert slide_titles(again) == ["Phần 1", "Phần 3", "Phần 3"]


def test_duplicate_slide_renames_its_part_after_a_raw_list_removal():
    """A program that removed a slide id by hand (no drop_rel) still gets a unique name."""
    deck = deck_with_picture()
    order = deck.slides._sldIdLst
    first = list(order)[0]
    order.remove(first)
    deck.part.drop_rel(first.rId)
    ao.duplicate_slide(deck, 0)
    names = [
        str(part.partname)
        for part in deck.part.package.iter_parts()
        if str(part.partname).startswith("/ppt/slides/slide")
    ]
    assert len(names) == len(set(names)) == 3


def slide_part_names(deck):
    return [
        str(part.partname)
        for part in deck.part.package.iter_parts()
        if str(part.partname).startswith("/ppt/slides/slide")
    ]


@needs_sandbox
def test_deleting_a_slide_another_slide_links_to_keeps_part_names_unique(tmp_path):
    """Second review: a jump link to the deleted slide kept its part reachable, and the
    renumbering then gave a kept slide the same name (duplicate_part_name)."""
    deck = deck_with_picture()
    link = deck.slides[0].shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    link.text = "Đi tới phần 2"
    link.click_action.target_slide = deck.slides[1]
    assert ao.delete_slide(deck, 1) == 2
    names = slide_part_names(deck)
    assert len(names) == len(set(names)) == 2
    # The link to the deleted slide is gone; its text stays.
    first = deck.slides[0]
    assert first.shapes[-1].text_frame.text == "Đi tới phần 2"
    assert first.shapes[-1].click_action.target_slide is None
    path = tmp_path / "bo slide - bot slide.pptx"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ao.save(deck, path.name)
    ao.check_package(str(path))
    again = Presentation(path)
    assert slide_titles(again) == ["Phần 1", "Phần 3"]
    media, _ = verify(str(path))
    assert media.endswith("presentationml.presentation")


def test_deleting_a_slide_keeps_links_between_kept_slides():
    deck = deck_with_picture()
    away = deck.slides[0].shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    away.click_action.target_slide = deck.slides[1]
    back = deck.slides[2].shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    back.text = "Về phần 1"
    back.click_action.target_slide = deck.slides[0]
    ao.delete_slide(deck, 1)
    names = slide_part_names(deck)
    assert len(names) == len(set(names)) == 2
    first, last = deck.slides[0], deck.slides[1]
    assert last.shapes[-1].click_action.target_slide.slide_id == first.slide_id


def test_deleting_a_slide_still_held_by_another_part_renames_only_that_part():
    """A removed slide another part still reaches keeps the numbering, with a unique name."""
    from pptx.opc.constants import RELATIONSHIP_TYPE as RT

    deck = deck_with_picture()
    held = deck.slides[1].part
    # A notes part of slide 0 that points at slide 1 (not a link inside a kept slide).
    notes = deck.slides[0].notes_slide.part
    notes.relate_to(held, RT.SLIDE)
    ao.delete_slide(deck, 1)
    names = slide_part_names(deck)
    assert len(names) == len(set(names)) == 3


def test_replace_text_and_find_in_a_presentation_keep_run_format():
    deck = deck_with_picture()
    assert ao.find(deck, "phần 3") == [2]
    title = deck.slides[0].shapes.title.text_frame.paragraphs[0].runs[0]
    title.font.bold = True
    assert ao.replace_text(deck, "Phần", "Mục") == 3
    assert title.text == "Mục 1" and title.font.bold is True
    shape = deck.slides[2].shapes.title
    ao.set_cell_text(shape, "Kết luận")
    assert shape.text_frame.text == "Kết luận"


# --- every helper output passes the host verifier (real office worker) ----------------------


def naive_duplicate(deck, index):
    """The r1-style copy: a second slide part under the SAME part name (no fresh name)."""
    from pptx.opc.constants import RELATIONSHIP_TYPE as RT
    from pptx.parts.slide import SlidePart

    source = deck.slides[index]
    part = SlidePart(
        source.part.partname,
        source.part.content_type,
        deck.part.package,
        copy.deepcopy(source._element),
    )
    part.relate_to(source.slide_layout.part, RT.SLIDE_LAYOUT)
    rId = deck.part.relate_to(part, RT.SLIDE)
    deck.slides._sldIdLst.add_sldId(rId)


@needs_sandbox
def test_every_helper_output_passes_the_host_verifier(tmp_path):
    doc = minutes_doc()
    ao.copy_block(doc, 1, end=2)
    ao.set_cell_text(ao.insert_table_row_like(doc.tables[0], 2).cells[0], "Chi")
    ao.delete_block(doc, ao.find(doc, "Ghi chú cuối")[0])
    ao.replace_text(doc, "Hà Nội", "Huế")
    book = stock_book()
    ao.insert_row_like(book["Kho"], 4)
    ao.append_row_like(book["Kho"], 3, ["Z", "Mới", 1, 1])
    ao.add_sheet_like(book, "Kho", "Bản sao")
    deck = deck_with_picture()
    ao.duplicate_slide(deck, 1)
    ao.move_slide(deck, 0, 3)
    ao.delete_slide(deck, 2)
    ao.duplicate_slide(deck, 0)
    ao.replace_text(deck, "Phần", "Mục")
    for obj, name in ((doc, "ra.docx"), (book, "ra.xlsx"), (deck, "ra.pptx")):
        ao.save(obj, name)
        media, _ = verify(tmp_path / name)
        assert media.startswith("application/vnd.openxmlformats-officedocument")


@needs_sandbox
def test_the_naive_slide_copy_fails_with_a_named_reason(tmp_path):
    deck = deck_with_picture()
    naive_duplicate(deck, 1)
    path = tmp_path / "naive.pptx"
    with pytest.warns(UserWarning, match="Duplicate name"):
        deck.save(path)
    with pytest.raises(ValueError, match="duplicate part names"):
        ao.check_package(str(path))
    with pytest.raises(GeneratedOutputError) as refused:
        verify(path)
    assert refused.value.code == "output_rejected"
    assert refused.value.reason == "duplicate_part_name"
    # The helper on the same deck gives a package the verifier keeps.
    deck = deck_with_picture()
    ao.duplicate_slide(deck, 1)
    ao.save(deck, "helper.pptx")
    verify(tmp_path / "helper.pptx")


# --- the library inside the real sandbox with the code venv -----------------------------------


@pytest.fixture(scope="module")
def code_venv():
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    venv = os.environ.get("ASSISTANT_CODE_VENV") or str(DEFAULT_VENV)
    ready, reason = readiness(venv)
    if not ready:
        pytest.skip(f"real code venv not ready ({reason})")
    return venv


SANDBOX_PROGRAM = """
import aevra_office as ao
ao.inspect('bien ban.docx', limit=3)
d = ao.load('bien ban.docx')
new = ao.copy_block(d, 1, end=2)
ao.replace_text(d.paragraphs[-1], 'Hà Nội', 'Cần Thơ')
ao.save(d, 'bien ban - them.docx')
wb = ao.load('kho.xlsx')
ao.insert_row_like(wb['Kho'], 4)
ao.save(wb, 'kho - them.xlsx')
p = ao.load('trinh bay.pptx')
ao.duplicate_slide(p, 1)
ao.move_slide(p, 2, 0)
ao.delete_slide(p, 0)
ao.duplicate_slide(p, 0)
ao.save(p, 'trinh bay - them.pptx')
print('blocks', new, len(ao.load('bien ban - them.docx').tables))
print('E6', ao.load('kho - them.xlsx')['Kho']['E6'].value)
print('slides', len(ao.load('trinh bay - them.pptx').slides))
"""


@needs_sandbox
@pytest.mark.asyncio
async def test_the_library_runs_in_the_code_venv_and_its_outputs_are_kept(
    code_venv, tmp_path
):
    from src.application.services.code_intent import file_code_inputs
    from src.application.services.tool_registry import ToolRegistry
    from src.infrastructure.artifact_store import ArtifactStore
    from src.infrastructure.code_sandbox import CodeRunner
    from src.infrastructure.office_create import OfficeWorker
    from tests.test_agent_create_tools import ReadyTools, Retrieval

    class OfficeTools(ReadyTools):
        def __init__(self):
            super().__init__()
            self.office = OfficeWorker()

    store = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    try:
        owner = uuid4()
        uploads = []
        for name, obj in (
            ("bien ban.docx", minutes_doc()),
            ("kho.xlsx", stock_book()),
            ("trinh bay.pptx", deck_with_picture()),
        ):
            output = io.BytesIO()
            obj.save(output)
            uploads.append(
                store.put(
                    owner, output.getvalue(), name=name, kind="files", source="upload"
                )
            )

        def kept(file_id):
            row = store.get(owner, file_id, "files")
            return row["name"], row["size"]

        inputs = file_code_inputs(
            [], [UUID(row["id"]) for row in reversed(uploads)], kept
        ).inputs
        runner = CodeRunner(code_venv)
        assert await runner.probe(), runner.reason
        registry = ToolRegistry(
            OfficeTools(),
            owner,
            retrieval=Retrieval(),
            store=store,
            code_runner=runner,
            code_inputs=inputs,
            file_code=True,
            # ADR-222 §12.2: the user typed the three output names, so they are kept.
            file_user_texts=(
                "Lưu thành bien ban - them.docx, kho - them.xlsx và "
                "trinh bay - them.pptx",
            ),
        )
        result = await registry.execute("code.run", {"code": SANDBOX_PROGRAM})
        assert result.display["status"] == "completed", result.display["stderr"]
        out = result.display["stdout"]
        assert out.startswith("docx: 6 blocks")
        assert (
            "blocks [6, 7] 2" in out and "E6 =SUM(E2:E5)" in out and "slides 4" in out
        )
        assert sorted(row["name"] for row in result.artifacts) == [
            "bien ban - them.docx",
            "kho - them.xlsx",
            "trinh bay - them.pptx",
        ]
        assert all(item["state"] == "stored" for item in result.display["files"])
    finally:
        store.close()


# --- ADR-222 §12.8 (r3): facade, honest save, helper contracts, hints, setters ---------------

NAVY = PptxRGB(0x1F, 0x2A, 0x44)


def saved(obj, name):
    """Write a fixture with the plain library into the working directory; return its name."""
    obj.save(name)
    return name


def loaded_minutes():
    return ao.load(saved(minutes_doc(), "bien ban.docx"))


def stock_without_note():
    """The stock sheet whose last row is its totals row (the note row removed)."""
    book = stock_book()
    sheet = book["Kho"]
    sheet.unmerge_cells("A6:B6")
    sheet.delete_rows(6)
    return book


def test_d_index_matches_inspect(capsys):
    d = loaded_minutes()
    text = ao.inspect(d)
    assert capsys.readouterr().out == text + "\n"
    numbered = [line for line in text.splitlines() if line.startswith("[")]
    assert len(d) == len(numbered) == 6
    for line, block in zip(numbered, d):
        assert isinstance(block, ao.Block)
        assert block == int(line[1 : line.index("]")])
        assert block.kind == line.split()[1]
    assert d[2].kind == "T" and len(d[2].rows) == 3
    assert d[-1] == 5 and d[-1].text == "Ghi chú cuối."
    assert d.blocks == list(range(6)) and d[1:3] == [1, 2]
    found = ao.find(d, "Thư ký")
    assert found == [2] and isinstance(found[0], ao.Block)
    assert found[0].rows[2].cells[1].text == "Thư ký"
    assert repr(d[2]) == "2" and str(d[2]) == "2" and d[2] + 1 == 3
    with pytest.raises(TypeError, match="ao.find"):
        d["Thư ký"]
    with pytest.raises(IndexError, match="block out of range"):
        d[6]
    assert text.splitlines()[-1] == ao.INSPECT_HINTS["docx"]


def test_block_text_setter_routes_to_set_text():
    d = loaded_minutes()
    block = d[1]
    block.text = "Nơi họp: Huế"
    paragraph = d.paragraphs[1]
    assert paragraph.text == "Nơi họp: Huế"
    # The first run (bold "Địa điểm: ") keeps its format; the other runs are gone.
    assert len(paragraph.runs) == 1 and paragraph.runs[0].bold is True
    block.style = "Heading 2"
    assert d.paragraphs[1].style.name == "Heading 2"
    # FL-01: an attribute the paragraph does not have is refused, never set silently.
    with pytest.raises(AttributeError, match="no settable 'colour'"):
        block.colour = "red"
    with pytest.raises(TypeError, match="table"):
        d[2].text = "x"
    with pytest.raises(AttributeError, match=r"block 2 \(a table\) has no attribute"):
        d[2].runs
    hit = ao.find(d, "Ghi chú cuối")[0]
    hit.text = "Kết thúc."
    assert d[5].text == "Kết thúc."


def test_paragraphs_block_mapping():
    d = loaded_minutes()
    # Block 3 is the third body paragraph; python-docx's paragraphs[3] is the picture one.
    assert d.paragraphs[d[3]].text == "Ảnh minh họa:"
    assert d.paragraphs[3].text == "" and len(d.paragraphs) == 5
    with pytest.raises(TypeError, match="block 2 is a table, not a paragraph"):
        d.paragraphs[d[2]]
    assert d.tables[d[2]].cell(2, 1).text == "Thư ký"
    assert d.tables[0].cell(0, 0).text == "Họ tên"
    with pytest.raises(TypeError, match="block 0 is a paragraph, not a table"):
        d.tables[d[0]]
    assert [index for index, _ in ao.paragraphs(d)] == [0, 1, 3, 4, 5]


def test_deleted_block_raises():
    d = loaded_minutes()
    note, table = ao.find(d, "Ghi chú cuối")[0], d[2]
    ao.delete_block(d, 0)
    # A Block keeps meaning its element: the helpers resolve it where it is now.
    assert note.index == 4 and table.index == 1 and int(note) == 5
    assert d[note] == 4 and d[note].text == "Ghi chú cuối."
    assert ao.copy_block(d, table, after=note) == [5]
    assert d[-1].kind == "T"
    ao.delete_block(d, note)
    with pytest.raises(LookupError, match="block 5 was deleted"):
        note.text
    with pytest.raises(LookupError, match="not in the document body"):
        ao.copy_block(d, note)
    other = ao.load("bien ban.docx")
    with pytest.raises(LookupError):
        ao.delete_block(d, other[0])


def test_copy_and_delete_block_take_end_and_after_by_name():
    d = loaded_minutes()
    with pytest.raises(
        TypeError, match=r"name them: end=..., after=... \(end is inclusive"
    ):
        ao.copy_block(d, 1, 2)
    with pytest.raises(TypeError, match=r"name them: end=... \(end is inclusive"):
        ao.delete_block(d, 1, 2)
    assert ao.copy_block(d, d[1], end=d[2], after=d[0]) == [1, 2]
    assert d[1].text == "Địa điểm: Hà Nội" and d[2].kind == "T"


def test_sheet_label_tolerance():
    import unicodedata

    from apps.harness.office_text import section_title

    wb = ao.load(saved(stock_book(), "kho.xlsx"))
    for number, name in enumerate(wb.sheetnames, 1):
        label = section_title("xlsx", number, name)
        assert label.startswith("--- Trang tính")
        assert wb[label].title == name
        assert wb[label.strip("- ")].title == name
    assert (
        wb[0].title == "Kho" and wb[1].title == "Tóm tắt" and wb[-1].title == "Tóm tắt"
    )
    assert wb["kho"].title == "Kho" and wb["TÓM TẮT"].title == "Tóm tắt"
    assert wb[unicodedata.normalize("NFD", "Tóm tắt")].title == "Tóm tắt"
    assert wb.sheet_names == wb.sheetnames == ["Kho", "Tóm tắt"]
    ws = wb["Kho"]
    assert isinstance(ws.rows, tuple) and ws.rows[0][0].value == "Mã"
    assert isinstance(ws.columns, tuple) and ws.columns[1][1].value == "Bút"
    assert len(ws) == 6 and bool(ws) and len(wb.active) == 6
    fresh = wb.create_sheet("Trống")
    assert len(fresh) == 0 and bool(fresh) and fresh.rows == ()
    two = Workbook()
    two.active.title = "Data"
    two.create_sheet("Data ")
    clash = ao.load(saved(two, "hai.xlsx"))
    assert clash.sheetnames == ["Data", "Data "] and clash["Data "].title == "Data "
    with pytest.raises(KeyError, match="matches several sheets"):
        clash["data"]


def test_sheet1_missing_raises_with_names():
    book = Workbook()
    book.active.title = "Kho"
    wb = ao.load(saved(book, "mot sheet.xlsx"))
    # Never the only sheet in place of a missing name.
    with pytest.raises(KeyError) as missing:
        wb["Sheet1"]
    assert "Sheet1" in str(missing.value) and "['Kho']" in str(missing.value)
    with pytest.raises(KeyError, match="no sheet number 3"):
        wb[3]
    with pytest.raises(KeyError, match="Trang tính 2"):
        wb["--- Trang tính 2: Khác ---"]


def test_find_needle_normalisation():
    d = loaded_minutes()
    assert ao.find(d, "# Biên bản họp nhóm dự án") == [0]
    assert ao.find(d, "| An | Trưởng nhóm |") == [2]
    assert ao.find(d, "An | Trưởng nhóm") == [2]
    assert ao.find(d, "  Địa   điểm:  Hà Nội ") == [1]
    assert ao._needle("--- Trang tính 1: Kho ---") == "Trang tính 1: Kho"
    assert ao._needle("A12: Tổng | B12: 5") == "Tổng | 5"
    assert ao._needle("a \\| b") == "a | b"
    with pytest.raises(ValueError, match="some text"):
        ao.find(d, "| |")
    with pytest.raises(AttributeError, match=r"take one first: m\[0\]\.text"):
        ao.find(d, "Thư ký").text
    with pytest.raises(AttributeError, match="found nothing"):
        ao.find(d, "không có").text
    with pytest.raises(TypeError, match="loaded object"):
        ao.find("bien ban.docx", "x")
    wb = ao.load(saved(stock_book(), "kho.xlsx"))
    hits = ao.find(wb["Kho"], "B5: Tổng")
    assert hits == [("Kho", "B5")] and hits[0].value == "Tổng"
    assert hits[0].cell.coordinate == "B5" and hits[0].row == 5 and hits[0].font.b
    assert ao.find(wb["Kho"], "A2: A1 | B2: Bút") == [("Kho", "A2")]
    deck = ao.load(saved(deck_with_picture(), "trinh bay.pptx"))
    assert ao.find(deck, "Phần 2") == [1]


def test_save_refuses_unchanged(capsys):
    saved(minutes_doc(), "goc.docx")
    d = ao.load("goc.docx")
    with pytest.raises(ValueError, match="nothing changed"):
        ao.save(d)
    with pytest.raises(ValueError, match="nothing changed"):
        d.save("ten moi.docx")
    # Document properties alone are no change.
    d.core_properties.title = "Chỉ đổi thuộc tính"
    with pytest.raises(ValueError, match="nothing changed"):
        ao.save(d)
    assert sorted(os.listdir(".")) == ["goc.docx"]
    assert ao.save(d, "giu nguyen.docx", allow_unchanged=True) == "giu nguyen.docx"
    assert "changed: nothing" in capsys.readouterr().out
    for fixture, name in ((stock_book(), "kho.xlsx"), (deck_with_picture(), "tb.pptx")):
        with pytest.raises(ValueError, match="nothing changed"):
            ao.save(ao.load(saved(fixture, name)))
    edited = ao.load("goc.docx")
    edited[1].text = "Địa điểm: Huế"
    ao.save(edited, "da sua.docx")
    assert "changed: 1 block)" in capsys.readouterr().out
    book = ao.load("kho.xlsx")
    ao.set_text(book["Kho"]["C2"], 11)
    ao.set_text(book["Kho"]["C3"], 21)
    ao.save(book)
    assert "changed: 2 cells)" in capsys.readouterr().out
    stream = io.BytesIO()
    ao.load("goc.docx").save(stream)
    assert stream.getvalue().startswith(b"PK")


def test_save_refuses_bad_formula():
    wb = ao.load(saved(stock_book(), "kho.xlsx"))
    sheet = wb["Kho"]
    for formula, reason in (
        ('=HYPERLINK("http://x", "y")', "calls HYPERLINK"),
        ("=SUM(Thiếu!A1:A2)", "refers to a sheet the workbook does not have"),
        ("=#REF!+1", "holds the error #REF!"),
        ("=Hang*2", "uses the name Hang"),
        ("=_xlfn.XLOOKUP(1,A1:A2,B1:B2)", "calls _XLFN.XLOOKUP"),
    ):
        sheet["F2"] = formula
        with pytest.raises(ValueError, match=rf"Kho!F2 {re.escape(reason)}"):
            ao.save(wb)
        assert os.listdir(".") == ["kho.xlsx"]
    sheet["F2"] = "=ROUND(SUM(C2:C4),0)+'Tóm tắt'!B1"
    ao.save(wb, "kho moi.xlsx")
    assert load_workbook("kho moi.xlsx")["Kho"]["F2"].value.startswith("=ROUND")


def test_save_no_partial_file(monkeypatch):
    doc = minutes_doc()

    def broken(descriptor):
        raise OSError(28, "No space left on device")

    real = ao.os.fsync
    monkeypatch.setattr(ao.os, "fsync", broken)
    with pytest.raises(OSError, match="No space"):
        ao.save(doc, "ra.docx")
    assert not os.path.lexists("ra.docx")
    monkeypatch.setattr(ao.os, "fsync", real)
    monkeypatch.setattr(ao, "MAX_SAVE_BYTES", 10)
    with pytest.raises(ValueError, match="over 50 MiB"):
        ao.save(doc, "ra.docx")
    monkeypatch.setattr(ao, "MAX_SAVE_BYTES", 50 * 1024 * 1024)
    deck = deck_with_picture()
    naive_duplicate(deck, 1)
    with pytest.warns(UserWarning, match="Duplicate name"):
        with pytest.raises(ValueError, match="duplicate part names"):
            ao.save(deck, "ra.pptx")
    assert os.listdir(".") == []


def test_save_exclusive():
    doc = minutes_doc()
    with open("da co.docx", "wb") as stream:
        stream.write(b"x")
    with pytest.raises(FileExistsError, match="already exists"):
        ao.save(doc, "da co.docx")
    with open("da co.docx", "rb") as stream:
        assert stream.read() == b"x"
    os.symlink("/nonexistent/aevra-target.docx", "lien ket.docx")
    with pytest.raises(FileExistsError):
        ao.save(doc, "lien ket.docx")
    assert os.path.islink("lien ket.docx")
    assert not os.path.exists("/nonexistent/aevra-target.docx")
    for name in ("sub/x.docx", "/tmp/x.docx", ".an.docx", ".."):
        with pytest.raises(ValueError, match="bare file name"):
            ao.save(doc, name)
    assert ao.save(doc, "./ok.docx") == "ok.docx"
    with pytest.raises(ValueError, match="docx object under a .docx name"):
        ao.save(doc, "x.xlsx")
    assert ao.save(doc) == "Aevra - bản sửa.docx"
    assert ao.save(doc) == "Aevra - bản sửa 2.docx"
    # A name taken between the check and the write still fails without touching it.
    original = ao.os.path.lexists
    try:
        ao.os.path.lexists = lambda path: (
            False if path == "da co.docx" else original(path)
        )
        with pytest.raises(FileExistsError):
            ao.save(doc, "da co.docx")
    finally:
        ao.os.path.lexists = original
    with open("da co.docx", "rb") as stream:
        assert stream.read() == b"x"
    with pytest.raises(TypeError, match="loaded object"):
        ao.save("goc.docx")


def test_save_message_has_no_name_or_saved(capsys):
    d = ao.load(saved(minutes_doc(), "hop dong.docx"))
    d[0].text = "Biên bản mới"
    name = ao.save(d)
    out = capsys.readouterr().out
    assert name == "hop dong - bản sửa.docx"
    assert out.startswith("ao: wrote the edited copy (") and "changed: 1 block)" in out
    assert "Not kept yet" in out and "read Files: in the result" in out
    assert "hop dong" not in out and "bản sửa" not in out and "saved" not in out.lower()
    assert Document(name).paragraphs[0].text == "Biên bản mới"


def test_replace_text_errors():
    d = loaded_minutes()
    with pytest.raises(TypeError, match=r"d\[2\]"):
        ao.replace_text(2, "a", "b")
    with pytest.raises(TypeError, match="loaded object"):
        ao.replace_text("bien ban.docx", "a", "b")
    with pytest.raises(TypeError, match=r"m\[0\]"):
        ao.replace_text(ao.find(d, "Thư ký"), "Thư ký", "x")
    with pytest.raises(LookupError, match="closest: block 1 'Địa điểm: Hà Nội'"):
        ao.replace_text(d, "Địa điểm: Hà Nam", "x")
    with pytest.raises(LookupError, match="block 1 has it with other spacing or case"):
        ao.replace_text(d, "địa điểm:  hà nội", "x")
    with pytest.raises(LookupError, match=r"spans paragraphs \(block 3...block 5\)"):
        ao.replace_text(d, "minh họa: Ghi chú", "x")
    assert ao.replace_text(d, "không có", "x", missing_ok=True) == 0
    assert ao.replace_text(d[1], "Hà Nội", "Huế") == 1 and d[1].text == "Địa điểm: Huế"
    wb = ao.load(saved(stock_book(), "kho.xlsx"))
    assert ao.replace_text(ao.find(wb, "Bút")[0], "Bút", "Bút bi") == 1
    with pytest.raises(LookupError, match=r"Kho!C3 holds the number 20.*ao\.set_text"):
        ao.replace_text(wb["Kho"], "20", "25")
    with pytest.raises(LookupError, match="inside the formula of Kho!C5"):
        ao.replace_text(wb["Kho"], "SUM", "AVERAGE")
    deck = ao.load(saved(deck_with_picture(), "tb.pptx"))
    with pytest.raises(LookupError, match="closest: slide 2 'Phần 3'"):
        ao.replace_text(deck, "Phần 3 mới", "x")


def test_set_text_numeric():
    wb = ao.load(saved(stock_book(), "kho.xlsx"))
    ws = wb["Kho"]
    assert ao.set_cell_text is ao.set_text
    ao.set_text(ws["C2"], "15")
    assert ws["C2"].value == 15 and type(ws["C2"].value) is int
    ao.set_text(ws["D2"], " 5500.5 ")
    assert ws["D2"].value == 5500.5 and ws["D2"].number_format == "#,##0"
    for text in ("12,5", "1.250,5", "1,000"):
        with pytest.raises(ValueError, match="comma"):
            ao.set_text(ws["C3"], text)
    assert ws["C3"].value == 20
    ao.set_text(ws["C3"], 7)
    assert ws["C3"].value == 7
    ao.set_text(ws["B2"], "123")
    assert ws["B2"].value == "123"
    ao.set_text(ws["C4"], "=C2+C3")
    assert ws["C4"].value == "=C2+C3"
    ao.set_text(ws["B8"], "Mới", like=ws["B5"])
    assert ws["B8"].value == "Mới" and ws["B8"].font.b is True
    with pytest.raises(ValueError, match="merged range"):
        ao.set_text(ws["B6"], "x")
    d = loaded_minutes()
    ao.set_text(d[1], "Nơi họp: Huế")
    assert d[1].runs[0].bold is True and d[1].text == "Nơi họp: Huế"
    ao.set_text(d.tables[0].cell(1, 1), 5)
    assert d.tables[0].cell(1, 1).text == "5"
    ao.set_text(d[5], "Phụ lục", like=d[0])
    assert d[5].style.name == "Heading 1" and d[5].text == "Phụ lục"
    with pytest.raises(TypeError, match="table"):
        ao.set_text(d[2], "x")


def test_append_above_totals(capsys):
    wb = ao.load(saved(stock_without_note(), "kho.xlsx"))
    ws = wb["Kho"]
    assert ao.append_row_like(ws, ["A4", "Tẩy", 7, 3000]) == 5
    assert "row 5 looks like a totals row" in capsys.readouterr().out
    assert [ws.cell(5, c).value for c in range(1, 6)] == [
        "A4",
        "Tẩy",
        7,
        3000,
        "=C5*D5",
    ]
    assert ws["D5"].number_format == "#,##0" and ws.row_dimensions[5].height == 21
    assert ws["B6"].value == "Tổng" and ws["C6"].value == "=SUM(C2:C5)"
    assert ws["E6"].value == "=SUM(E2:E5)"
    assert wb["Tóm tắt"]["B1"].value == "='Kho'!E6"
    assert wb["Tóm tắt"]["B2"].value == "=SUM(Kho!E2:E5)"
    # An explicit src_row skips the rule: the row goes below the totals.
    assert ao.append_row_like(ws, ["Z"], src_row=4) == 7
    assert "totals" not in capsys.readouterr().out
    # The r2 call shape (ws, src_row, values) still appends below.
    assert ao.append_row_like(ws, 4, ["Y"]) == 8
    # A SUM alone or an English label marks a totals row too.
    book = Workbook()
    sheet = book.active
    sheet.append(["Item", "Qty"])
    sheet.append(["a", 1])
    sheet.append(["b", 2])
    sheet.append(["", "=SUM(B2:B3)"])
    plain = ao.load(saved(book, "en.xlsx"))
    assert ao.append_row_like(plain.active, ["c", 3]) == 4
    assert plain.active["B5"].value == "=SUM(B2:B4)"
    with pytest.raises(TypeError, match="one sheet"):
        ao.append_row_like(wb, ["x"])


@pytest.mark.parametrize(
    ("header", "formula", "shown"),
    [
        ("Phần trăm", "=E2/E$5", "0.00%"),
        ("Tỷ trọng", "=E{row}/SUM(E$2:E$4)", "0.00%"),
        ("Phần trăm", "=E2/E$5*100", "#,##0"),
        ("Giá mỗi cái", "=E2/D2", "#,##0"),
        ("Phần trăm", 5, "#,##0"),
    ],
)
def test_a_new_column_of_shares_is_shown_as_percentages(header, formula, shown):
    """Excel showed 0,405258 under "Phần trăm" (2026-12-31)."""
    ws = ao.load(saved(stock_book(), "kho.xlsx"))["Kho"]
    letter = ao.add_column_like(ws, header, formula, like="E")
    assert [ws[f"{letter}{row}"].number_format for row in (2, 3, 4)] == [shown] * 3
    assert "%" not in ws[f"{letter}1"].number_format


def test_add_column_like():
    wb = ao.load(saved(stock_book(), "kho.xlsx"))
    ws = wb["Kho"]
    assert ao.add_column_like(ws, "Thuế", "=E2*0.1", total=True) == "F"
    assert ws["F1"].value == "Thuế" and ws["F1"].font.b is True
    assert ws["F1"].fill.fgColor.rgb.endswith("1F4E78")
    assert [ws[f"F{row}"].value for row in (2, 3, 4)] == [
        "=E2*0.1",
        "=E3*0.1",
        "=E4*0.1",
    ]
    assert ws["F2"].number_format == "#,##0"
    assert ws["F5"].value == "=SUM(F2:F4)" and ws["F6"].value is None
    assert ao.add_column_like(ws, "Cộng 1", "=C{row}+1", like="C") == "G"
    assert ws["G3"].value == "=C3+1" and ws["G3"].alignment.horizontal is None
    assert ao.add_column_like(ws, "Kho", "HN", like=1) == "H"
    assert [ws[f"H{row}"].value for row in (2, 3, 4)] == ["HN"] * 3
    assert ws["H5"].value is None
    with pytest.raises(IndexError, match="like out of range"):
        ao.add_column_like(ws, "x", None, like=20)
    plain = Workbook()
    plain.active.append(["a", "b"])
    plain.active.append([1, 2])
    with pytest.raises(ValueError, match="no totals row"):
        ao.add_column_like(
            ao.load(saved(plain, "p.xlsx")).active, "c", "=A2+B2", total=True
        )
    ao.save(wb, "kho them cot.xlsx")
    assert load_workbook("kho them cot.xlsx")["Kho"]["F5"].value == "=SUM(F2:F4)"


def footer_deck():
    """One title-and-content slide: a bold navy body run and a footer text box."""
    from pptx.util import Pt

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Giới thiệu"
    frame = slide.placeholders[1].text_frame
    frame.text = "Ý một"
    run = frame.paragraphs[0].runs[0]
    run.font.bold = True
    run.font.size = Pt(20)
    run.font.color.rgb = NAVY
    footer = slide.shapes.add_textbox(Inches(0.5), Inches(7), Inches(4), Inches(0.4))
    footer.text_frame.text = "Công ty Aevra — tài liệu nội bộ, không phát hành"
    return deck


def test_add_slide_like_keeps_footer():
    prs = ao.load(saved(footer_deck(), "bo slide.pptx"))
    new = ao.add_slide_like(prs, 0, "Kế hoạch", ["Bước 1", "Bước 2", (1, "Chi tiết")])
    assert len(prs.slides) == 2 and new.shapes.title.text == "Kế hoạch"
    texts = [shape.text_frame.text for shape in new.shapes if shape.has_text_frame]
    assert "Công ty Aevra — tài liệu nội bộ, không phát hành" in texts
    paragraphs = new.placeholders[1].text_frame.paragraphs
    assert [p.text for p in paragraphs] == ["Bước 1", "Bước 2", "Chi tiết"]
    for paragraph in paragraphs:
        font = paragraph.runs[0].font
        assert font.bold is True and font.color.rgb == NAVY
    assert paragraphs[2].level == 1
    assert prs.slides[0].shapes.title.text == "Giới thiệu"
    ao.swap_slides(prs, 0, 1)
    assert slide_titles(prs) == ["Kế hoạch", "Giới thiệu"]
    name = ao.save(prs)
    assert slide_titles(Presentation(name)) == ["Kế hoạch", "Giới thiệu"]
    with pytest.raises(LookupError, match="not in this presentation"):
        ao.add_slide_like(prs, Presentation().slides.add_slide(prs.slide_layouts[0]))


def test_add_paragraph_like_and_append_table_row():
    d = loaded_minutes()
    new = ao.add_paragraph_like(d[1], "Thời gian: 9 giờ")
    assert new == 2 and d[2].text == "Thời gian: 9 giờ"
    assert d[2].runs[0].bold is True and len(d[2].runs) == 1
    tail = ao.add_paragraph_like(d[0], "Mục cuối", after=d[-1])
    assert tail == len(d) - 1 and d[-1].style.name == "Heading 1"
    table = d[3]
    row = ao.append_table_row(table, ["Chi", "Thành viên"])
    assert [cell.text for cell in row.cells] == ["Chi", "Thành viên"]
    assert row.cells[0].paragraphs[0].runs[0].font.color.rgb == TEAL
    end = ao.insert_table_row_like(table, row, at="end")
    assert table.rows[-1]._tr is end._tr and len(table.rows) == 5
    with pytest.raises(ValueError, match="3 values for a row of 2 cells"):
        ao.append_table_row(table, ["a", "b", "c"])
    with pytest.raises(TypeError, match="Word table"):
        ao.append_table_row(d[0], ["a"])
    with pytest.raises(TypeError, match="paragraph block"):
        ao.add_paragraph_like(d[3], "x")
    ao.save(d)


@pytest.fixture
def patched():
    assert ao.patch_setters() is True
    yield
    ao._unpatch_setters()


def test_setter_patch_keeps_format(patched):
    deck = footer_deck()
    body = deck.slides[0].placeholders[1]
    # FP-05: shape.text = ... keeps the bold navy run.
    body.text = "Nội dung mới\nDòng hai"
    for paragraph in body.text_frame.paragraphs:
        font = paragraph.runs[0].font
        assert font.bold is True and font.color.rgb == NAVY
    title = deck.slides[0].shapes.title
    title.text_frame.text = "Tiêu đề mới"
    assert title.text == "Tiêu đề mới"
    doc = minutes_doc()
    doc.paragraphs[1].text = "Nơi họp: Huế"
    assert doc.paragraphs[1].runs[0].bold is True
    assert doc.paragraphs[1].text == "Nơi họp: Huế"


def test_setters_are_library_ones_outside_the_sandbox():
    from docx.text.paragraph import Paragraph
    from pptx.text.text import TextFrame

    from src.infrastructure.code_sandbox import LIB_MOUNT

    assert ao.SANDBOX_PATH == LIB_MOUNT and not ao._ORIGINAL_SETTERS
    assert Paragraph.text.fset.__module__ == "docx.text.paragraph"
    assert TextFrame.text.fset.__module__ == "pptx.text.text"
    doc = minutes_doc()
    doc.paragraphs[1].text = "Nơi họp"
    assert doc.paragraphs[1].runs[0].bold is None


def test_module_getattr_hints():
    with pytest.raises(AttributeError, match=r"use d\.blocks or d\[i\]"):
        ao.get_blocks
    with pytest.raises(AttributeError, match="the host names the copy"):
        ao.save_as
    with pytest.raises(AttributeError, match="did you mean ao.replace_text"):
        ao.replace_txt
    with pytest.raises(AttributeError, match="see ao.__all__"):
        ao.zzz_unknown
    assert not hasattr(ao, "open_file") and getattr(ao, "nothing", None) is None
    d = loaded_minutes()
    with pytest.raises(AttributeError, match=r"use ao\.find\(d, text\)"):
        d.find("x")
    assert getattr(d, "missing", None) is None
    wb = ao.load(saved(stock_book(), "kho.xlsx"))
    with pytest.raises(AttributeError, match=r"wb\['name'\]"):
        wb.sheet("Kho")
    with pytest.raises(AttributeError, match=r"len\(ws\)"):
        wb["Kho"].last_row
    prs = ao.load(saved(deck_with_picture(), "tb.pptx"))
    with pytest.raises(AttributeError, match="ao.add_slide_like"):
        prs.copy_slide(0)
    with pytest.raises(AttributeError, match="did you mean"):
        d.paragrahps


def test_formula_functions_parity():
    from src.application.services.office_plan_contract import FORMULA_FUNCTIONS

    assert ao.FORMULA_FUNCTIONS == FORMULA_FUNCTIONS


def test_lock_parity():
    import docx
    import openpyxl
    import pptx

    from src.infrastructure.code_sandbox import ROOT

    packages = {"docx": "python-docx", "openpyxl": "openpyxl", "pptx": "python-pptx"}
    lock = (ROOT / "configs" / "code-venv" / "requirements.lock").read_text()
    host = (ROOT / "uv.lock").read_text()
    for module, package in packages.items():
        assert re.search(rf"^{package}=={re.escape(ao.PINNED[module])} ", lock, re.M)
        assert re.search(
            rf'^name = "{package}"\nversion = "{re.escape(ao.PINNED[module])}"',
            host,
            re.M,
        )
    assert (docx.__version__, openpyxl.__version__, pptx.__version__) == (
        ao.PINNED["docx"],
        ao.PINNED["openpyxl"],
        ao.PINNED["pptx"],
    )


@needs_sandbox
def test_every_r3_helper_output_passes_the_open_check():
    sources = {
        "bien ban.docx": minutes_doc(),
        "kho.xlsx": stock_without_note(),
        "bo slide.pptx": footer_deck(),
    }
    for name, obj in sources.items():
        saved(obj, name)
    d = ao.load("bien ban.docx")
    ao.add_paragraph_like(d[1], "Thời gian: 9 giờ")
    ao.append_table_row(d[3], ["Chi", "Thành viên"])
    ao.copy_block(d, d[0], after=d[-1])
    d[0].text = "Biên bản (bản sửa)"
    wb = ao.load("kho.xlsx")
    ao.append_row_like(wb["Kho"], ["A4", "Tẩy", 7, 3000])
    ao.add_column_like(wb["Kho"], "Thuế", "=E2*0.1", total=True)
    prs = ao.load("bo slide.pptx")
    ao.add_slide_like(prs, 0, "Kế hoạch", ["Bước 1", "Bước 2"])
    ao.swap_slides(prs, 0, 1)
    for obj, source in ((d, "bien ban.docx"), (wb, "kho.xlsx"), (prs, "bo slide.pptx")):
        name = ao.save(obj)
        with open(source, "rb") as stream:
            original = stream.read()
        media, _ = verify(name, open_check=True, inputs=[original])
        assert media.startswith("application/vnd.openxmlformats-officedocument")
    # A copy written unchanged on purpose is refused by the host as no_change.
    same = ao.save(ao.load("bien ban.docx"), "giong.docx", allow_unchanged=True)
    with open("bien ban.docx", "rb") as stream:
        original = stream.read()
    with pytest.raises(GeneratedOutputError) as refused:
        verify(same, open_check=True, inputs=[original])
    assert refused.value.reason == "no_change"
    verify(same)


R3_SANDBOX_PROGRAM = """
import aevra_office as ao
print('patched', bool(ao._ORIGINAL_SETTERS))
d = ao.load('bien ban.docx')
b = ao.find(d, '| An | Trưởng nhóm |')[0]
print('block', b, b.kind, len(d))
ao.add_paragraph_like(d[1], 'Thời gian: 9 giờ')
d[0].text = 'Biên bản họp (bản sửa)'
p = ao.save(d)
print('reopened', ao.load(p)[2].text)
wb = ao.load('kho.xlsx')
ws = wb['--- Trang tính 1: Kho ---']
print('appended', ao.append_row_like(ws, ['A4', 'Tẩy', 7, 3000]))
print('column', ao.add_column_like(ws, 'Thuế', '=E2*0.1', total=True))
ao.save(wb)
prs = ao.load('bo slide.pptx')
ao.add_slide_like(prs, 0, 'Kế hoạch', ['Bước 1', 'Bước 2'])
prs.slides[0].placeholders[1].text = 'Ý mới'
ao.save(prs)
try:
    ao.save(ao.load('bien ban.docx'))
except ValueError as error:
    print('unchanged', str(error)[:15])
try:
    ao.get_blocks
except AttributeError as error:
    print('hint', 'd.blocks' in str(error))
"""


@needs_sandbox
@pytest.mark.asyncio
async def test_the_r3_library_runs_in_the_code_venv_and_its_outputs_are_kept(
    code_venv, tmp_path
):
    from src.application.services.code_intent import file_code_inputs
    from src.application.services.tool_registry import ToolRegistry
    from src.infrastructure.artifact_store import ArtifactStore
    from src.infrastructure.code_sandbox import CodeRunner
    from src.infrastructure.office_create import OfficeWorker
    from tests.test_agent_create_tools import ReadyTools, Retrieval

    class OfficeTools(ReadyTools):
        def __init__(self):
            super().__init__()
            self.office = OfficeWorker()

    store = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    try:
        owner = uuid4()
        uploads = []
        for name, obj in (
            ("bien ban.docx", minutes_doc()),
            ("kho.xlsx", stock_without_note()),
            ("bo slide.pptx", footer_deck()),
        ):
            output = io.BytesIO()
            obj.save(output)
            uploads.append(
                store.put(
                    owner, output.getvalue(), name=name, kind="files", source="upload"
                )
            )

        def kept(file_id):
            row = store.get(owner, file_id, "files")
            return row["name"], row["size"]

        inputs = file_code_inputs(
            [], [UUID(row["id"]) for row in reversed(uploads)], kept
        ).inputs
        runner = CodeRunner(code_venv)
        assert await runner.probe(), runner.reason
        registry = ToolRegistry(
            OfficeTools(),
            owner,
            retrieval=Retrieval(),
            store=store,
            code_runner=runner,
            code_inputs=inputs,
            file_code=True,
            file_user_texts=("Sửa ba tệp giúp tôi",),
        )
        result = await registry.execute("code.run", {"code": R3_SANDBOX_PROGRAM})
        assert result.display["status"] == "completed", result.display["stderr"]
        out = result.display["stdout"]
        assert "patched True" in out and "block 2 T 6" in out
        assert "reopened Thời gian: 9 giờ" in out
        assert "appended 5" in out and "column F" in out
        assert "unchanged nothing changed" in out and "hint True" in out
        assert "saved" not in out.lower()
        assert sorted(row["name"] for row in result.artifacts) == [
            "bien ban - bản sửa.docx",
            "bo slide - bản sửa.pptx",
            "kho - bản sửa.xlsx",
        ]
        assert all(item["state"] == "stored" for item in result.display["files"])
        deck = next(r for r in result.artifacts if r["name"].endswith(".pptx"))
        _, stream = store.open(owner, UUID(deck["id"]), "artifacts")
        with stream:
            body = Presentation(stream).slides[0].placeholders[1]
        font = body.text_frame.paragraphs[0].runs[0].font
        assert body.text_frame.text == "Ý mới"
        assert font.bold is True and font.color.rgb == NAVY
    finally:
        store.close()


# --- set_shape_text splits \n into real paragraphs (ADR-231 §5) ------------------------------------


def test_set_shape_text_multi_line_makes_real_paragraphs():
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    body = slide.shapes.add_textbox(0, 0, 10, 10)
    first = body.text_frame.paragraphs[0]
    run = first.add_run()
    run.text = "dòng gốc"
    ao.set_text(body, "Buổi tối thứ Ba\nHọc phí 3.900.000 đồng")
    paragraphs = body.text_frame.paragraphs
    assert [p.text for p in paragraphs] == ["Buổi tối thứ Ba", "Học phí 3.900.000 đồng"]
    # The newline lives between paragraphs (text_frame.text joins with \n), never inside one.
    assert all("\n" not in p.text for p in paragraphs)


def test_set_shape_text_single_line_keeps_one_paragraph():
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    body = slide.shapes.add_textbox(0, 0, 10, 10)
    run = body.text_frame.paragraphs[0].add_run()
    run.text = "tiêu đề"
    ao.set_text(body, "Tiêu đề đã sửa")
    assert [p.text for p in body.text_frame.paragraphs] == ["Tiêu đề đã sửa"]
