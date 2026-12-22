"""Reference output bytes for the registered r3 structural checks (test helper).

Every r3 edit case gets one byte-exact correct edit built here with plain python-docx,
openpyxl and python-pptx (never the helper library), so the registered checks can be shown
to accept a correct file and reject the original. This module is part of the scorer
registration test only; the oracle step's ``oracle_r3.edit_program`` (run in the real
sandbox by the dry run) is the registered reference for the runner.
"""

from __future__ import annotations

import io
from copy import copy

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import RGBColor
from openpyxl import load_workbook
from openpyxl.styles import Font, PatternFill
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGB
from pptx.util import Inches, Pt as PptxPt

from benchmarks.file_code import corpus_r3 as c


def _cell_text(cell, text, bold=False, color=None, align=None):
    paragraph = cell.paragraphs[0]
    run = paragraph.add_run(text)
    run.bold = bold or None
    if color:
        run.font.color.rgb = RGBColor.from_string(color)
    if align is not None:
        paragraph.alignment = align
    return run


def _shade(cell, fill):
    properties = cell._tc.get_or_add_tcPr()
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:color"), "auto")
    shading.set(qn("w:fill"), fill)
    properties.append(shading)


def _set_cell_text(cell, text, color=None):
    for paragraph in cell.paragraphs:
        for run in paragraph.runs:
            run.text = ""
    paragraph = cell.paragraphs[0]
    if not paragraph.runs:
        paragraph.add_run(text)
    else:
        paragraph.runs[0].text = text
    if color:
        paragraph.runs[0].font.color.rgb = RGBColor.from_string(color)


def _patient_block(document, number, name, info, treatments, comment):
    document.add_paragraph(f"Bệnh nhân {number}: {name}", style="Heading 2")
    info_table = document.add_table(rows=len(c.CLINIC_INFO_LABELS), cols=2)
    info_table.style = "Table Grid"
    for row, (label, value) in enumerate(zip(c.CLINIC_INFO_LABELS, info)):
        _cell_text(info_table.cell(row, 0), label, bold=True)
        _shade(info_table.cell(row, 0), c.LABEL_FILL)
        _cell_text(info_table.cell(row, 1), value)
    table = document.add_table(rows=1 + len(treatments), cols=3)
    table.style = "Table Grid"
    for column, label in enumerate(c.CLINIC_RESULT_HEADER):
        _cell_text(table.cell(0, column), label, bold=True)
        _shade(table.cell(0, column), c.HEAD_FILL)
    for row, (service, price, paid) in enumerate(treatments, 1):
        _cell_text(table.cell(row, 0), service)
        _cell_text(table.cell(row, 1), price, align=WD_ALIGN_PARAGRAPH.RIGHT)
        _cell_text(
            table.cell(row, 2),
            c.PAID_TEXT if paid else c.UNPAID_TEXT,
            bold=True,
            color=c.PASS_GREEN if paid else c.FAIL_RED,
        )
    note = document.add_paragraph()
    note.add_run(c.CLINIC_NOTE_LABEL).bold = True
    note.add_run(comment).italic = True
    paragraph = document.add_paragraph()
    properties = paragraph._p.get_or_add_pPr()
    border = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for key, value in (("w:val", "single"), ("w:sz", "8"), ("w:color", c.ORANGE)):
        bottom.set(qn(key), value)
    border.append(bottom)
    properties.append(border)


def _docx(key):
    return Document(io.BytesIO(c.file_bytes(key)))


def _save_docx(document):
    out = io.BytesIO()
    document.save(out)
    return c.normalized(out.getvalue())


def _book(key):
    return load_workbook(io.BytesIO(c.file_bytes(key)))


def _save_book(book):
    out = io.BytesIO()
    book.save(out)
    return c.normalized(out.getvalue())


def _copy_row_style(sheet, source_row, target_row, width):
    for column in range(1, width + 1):
        target = sheet.cell(row=target_row, column=column)
        source = sheet.cell(row=source_row, column=column)
        target.font = copy(source.font)
        target.fill = copy(source.fill)
        target.border = copy(source.border)
        target.number_format = source.number_format
        target.alignment = copy(source.alignment)


def _header_style(sheet, source_cell, target_cell):
    target_cell.font = copy(source_cell.font)
    target_cell.fill = copy(source_cell.fill)
    target_cell.border = copy(source_cell.border)
    target_cell.number_format = source_cell.number_format
    target_cell.alignment = copy(source_cell.alignment)


def _deck_footer(deck):
    for slide in deck.slides:
        for shape in slide.shapes:
            if shape.is_placeholder or not shape.has_text_frame:
                continue
            text = shape.text_frame.text.strip()
            if text in c.FOOTERS.values():
                return text
    return c.FOOTERS["cafe"]


def _new_slide(deck, template, title, lines):
    slide = deck.slides.add_slide(template.slide_layout)
    slide.shapes.title.text = title
    body = slide.placeholders[1].text_frame
    body.clear()
    body.text = lines[0]
    for line in lines[1:]:
        body.add_paragraph().text = line
    box = slide.shapes.add_textbox(Inches(6.2), Inches(6.9), Inches(3.4), Inches(0.4))
    run = box.text_frame.paragraphs[0].add_run()
    run.text = _deck_footer(deck)
    run.font.bold = True
    run.font.size = PptxPt(11)
    run.font.color.rgb = PptxRGB.from_string(c.NAVY)
    return slide


# --- docx ----------------------------------------------------------------------------------------


def fd01():
    document = _docx("clinic")
    _patient_block(
        document,
        13,
        "Ngô Quang Dũng",
        ("NKD-013", "03/07/1990", "0905 811 223", "Khám định kỳ"),
        (("Trám răng", "250.000", 1), ("Tẩy trắng", "1.500.000", 0)),
        "Hẹn tái khám sau 6 tháng.",
    )
    return _save_docx(document)


def fd02():
    document = _docx("clinic")
    _patient_block(
        document,
        13,
        "Đặng Thị Kim Chi",
        ("NKD-013", "11/09/1986", "0944 123 505", "Lấy cao răng"),
        (("Lấy cao răng", "350.000", 1),),
        c.CLINIC_COMMENT_PAID,
    )
    _patient_block(
        document,
        14,
        "Lê Quốc Thịnh",
        ("NKD-014", "25/12/1995", "0966 874 019", "Trám răng"),
        (("Trám răng", "250.000", 0),),
        c.CLINIC_COMMENT_PART,
    )
    return _save_docx(document)


def fd03():
    document = _docx("clinic")
    table = document.tables[3]
    _set_cell_text(table.cell(2, 2), c.PAID_TEXT, c.PASS_GREEN)
    table.cell(2, 2).paragraphs[0].runs[0].bold = True
    return _save_docx(document)


def fd04():
    document = _docx("library")
    removed = {c.LIBRARY_SECTIONS[3][0], *c.LIBRARY_SECTIONS[3][1]}
    for paragraph in list(document.paragraphs):
        if paragraph.text in removed:
            paragraph._p.getparent().remove(paragraph._p)
    for paragraph in document.paragraphs:
        if paragraph.text == c.LIBRARY_SECTIONS[4][0]:
            for run in paragraph.runs:
                run.text = ""
            paragraph.runs[0].text = "4." + c.LIBRARY_SECTIONS[4][0][2:]
        if paragraph.text == c.LIBRARY_SECTIONS[5][0]:
            for run in paragraph.runs:
                run.text = ""
            paragraph.runs[0].text = "5." + c.LIBRARY_SECTIONS[5][0][2:]
    return _save_docx(document)


def fd05():
    document = _docx("library")
    for paragraph in document.paragraphs:
        if paragraph.text == c.LIBRARY_SECTIONS[2][0]:
            paragraph.style = document.styles["Heading 2"]
    return _save_docx(document)


def fd06():
    document = _docx("library")
    for paragraph in document.paragraphs:
        if paragraph.text.startswith(c.LIBRARY_DEPOSIT_LABEL.strip()):
            paragraph.runs[1].text = "120.000 đồng"
            paragraph.runs[
                2
            ].text = " (một trăm hai mươi nghìn đồng), hoàn trả khi trả thẻ."
    return _save_docx(document)


def fd07():
    document = _docx("tourreg")
    table = document.tables[0]
    table.cell(0, 2).merge(table.cell(0, 3))
    cell = table.cell(0, 2)
    for paragraph in cell.paragraphs:
        for run in paragraph.runs:
            run.text = ""
    run = cell.paragraphs[0].add_run("Liên hệ / vé")
    run.bold = True
    return _save_docx(document)


def fd08():
    document = _docx("tourreg")
    for paragraph in document.paragraphs:
        if "Nguyễn Thị Bé Tư" in paragraph.text:
            paragraph.runs[0].text = (
                paragraph.runs[0]
                .text.replace("chị Nguyễn Thị Bé Tư", "anh Trương Văn Bảy")
                .replace("số máy lẻ 312", "số máy lẻ 218")
            )
    return _save_docx(document)


def fd09():
    document = _docx("tourreg")
    for paragraph in list(document.paragraphs):
        if "khách sạn Liên Hoa" in paragraph.text:
            paragraph._p.getparent().remove(paragraph._p)
    return _save_docx(document)


def fd10():
    from docx.text.paragraph import Paragraph

    document = _docx("clinic")
    children = list(document.element.body.iterchildren())
    index = None
    for position, element in enumerate(children):
        if element.tag == qn("w:p"):
            paragraph = Paragraph(element, document._body)
            if (
                paragraph.style is not None
                and paragraph.style.name == "Heading 2"
                and paragraph.text == "Bệnh nhân 7: Lương Tuấn Kiệt"
            ):
                index = position
                break
    for element in children[index : index + 5]:
        element.getparent().remove(element)
    return _save_docx(document)


# --- xlsx ----------------------------------------------------------------------------------------


def fx01():
    book = _book("bikes")
    sheet = book["Tồn kho"]
    total = c.BIKE_TOTAL_ROW
    sheet.insert_rows(total)
    for column, value in enumerate(
        ("XD-111", "Folding T2", "Gấp gọn", 5, 8_900_000, 18), 1
    ):
        sheet.cell(row=total, column=column).value = value
    _copy_row_style(sheet, total - 1, total, len(c.BIKE_HEADER))
    sheet.cell(row=total + 1, column=4).value = f"=SUM(D2:D{total})"
    return _save_book(book)


def fx02():
    book = _book("bikes")
    book["Tồn kho"].delete_cols(6, 1)
    return _save_book(book)


def fx03():
    book = _book("fees")
    sheet = book["Học phí"]
    for row in range(2, sheet.max_row + 1):
        sheet.cell(row=row, column=4).number_format = "#,##0"
    return _save_book(book)


def fx04():
    book = _book("fees")
    sheet = book["Học phí"]
    for row in range(2, sheet.max_row + 1):
        if sheet.cell(row=row, column=1).value == "Guitar đệm hát":
            sheet.cell(row=row, column=4).value = 260_000
    return _save_book(book)


def fx05():
    book = _book("fees")
    sheet = book["Học phí"]
    width = sheet.max_column
    _header_style(
        sheet, sheet.cell(row=1, column=width), sheet.cell(row=1, column=width + 1)
    )
    sheet.cell(row=1, column=width + 1).value = "TB buổi"
    for row in range(2, sheet.max_row + 1):
        cell = sheet.cell(row=row, column=width + 1)
        cell.value = "=ROUND(AVERAGE($C$2:$C$13),1)"
        _header_style(sheet, sheet.cell(row=row, column=width), cell)
    return _save_book(book)


def fx06():
    book = _book("sales")
    sheet = book["Bán hàng"]
    total = c.SALES_TOTAL_ROW
    rows = (
        ("08/12", "Cà phê sữa", 58, 1_856_000),
        ("08/12", "Trà atiso", 24, 840_000),
    )
    for offset, values in enumerate(rows):
        row = total + 1 + offset
        for column, value in enumerate(values, 1):
            sheet.cell(row=row, column=column).value = value
        _copy_row_style(sheet, total - 1, row, len(c.SALES_HEADER))
    return _save_book(book)


def fx07():
    book = _book("sales")
    sheet = book["Bán hàng"]
    for row in range(2, c.SALES_TOTAL_ROW):
        value = sheet.cell(row=row, column=3).value
        if isinstance(value, (int, float)) and value < 30:
            sheet.cell(row=row, column=3).fill = PatternFill("solid", fgColor="FFFF00")
    return _save_book(book)


def fx08():
    book = _book("bikes")
    sheet = book["Tồn kho"]
    total = c.BIKE_TOTAL_ROW
    rows = [
        [sheet.cell(row=row, column=column).value for column in range(1, 7)]
        for row in range(2, total)
    ]
    rows.sort(key=lambda values: -values[4])
    for index, values in enumerate(rows, start=2):
        for column, value in enumerate(values, 1):
            sheet.cell(row=index, column=column).value = value
    return _save_book(book)


# --- pptx ----------------------------------------------------------------------------------------


def fp01():
    deck = _deck("menu")
    source = deck.slides[1]
    _new_slide(
        deck,
        source,
        source.shapes.title.text,
        source.placeholders[1].text_frame.text.split("\n"),
    )
    xml_slides = deck.slides._sldIdLst
    new_id = list(xml_slides)[-1]
    xml_slides.remove(new_id)
    xml_slides.insert(2, new_id)
    ids = list(xml_slides)
    xml_slides.remove(ids[5])
    return _save_deck(deck)


def fp02():
    deck = _deck("tour")
    _new_slide(
        deck,
        deck.slides[2],
        "Kế hoạch mùa hè",
        ("Mở tuyến Nha Trang", "Tăng giờ xuất phát"),
    )
    xml_slides = deck.slides._sldIdLst
    ids = list(xml_slides)
    xml_slides.remove(ids[3])
    return _save_deck(deck)


def fp03():
    deck = _deck("menu")
    xml_slides = deck.slides._sldIdLst
    ids = list(xml_slides)
    xml_slides.remove(ids[3])
    xml_slides.insert(2, ids[3])
    return _save_deck(deck)


def fp04():
    deck = _deck("tour")
    body = deck.slides[2].placeholders[1].text_frame
    body._txBody.remove(body.paragraphs[-1]._p)
    return _save_deck(deck)


def fp05():
    deck = _deck("menu")
    _new_slide(
        deck,
        deck.slides[1],
        "Đồ uống mới tháng 1",
        ("Cà phê kem muối 39.000", "Trà hoa cúc 33.000"),
    )
    xml_slides = deck.slides._sldIdLst
    new_id = list(xml_slides)[-1]
    xml_slides.remove(new_id)
    xml_slides.insert(1, new_id)
    return _save_deck(deck)


def fp06():
    deck = _deck("tour")
    xml_slides = deck.slides._sldIdLst
    ids = list(xml_slides)
    xml_slides.remove(ids[3])
    moving = ids[4]
    xml_slides.remove(moving)
    xml_slides.insert(1, moving)
    return _save_deck(deck)


def fu01():
    document = _docx("clinic")
    _set_cell_text(document.tables[4].cell(2, 1), "0912 345 678")
    return _save_docx(document)


def fu02():
    book = _book("bikes")
    book["Tồn kho"].cell(row=5, column=4).value = 18
    return _save_book(book)


def fu03():
    deck = _deck("tour")
    xml_slides = deck.slides._sldIdLst
    ids = list(xml_slides)
    xml_slides.remove(ids[3])
    return _save_deck(deck)


def fu04():
    document = _docx("library")
    table = document.tables[0]
    row = table.add_row()
    for column, text in enumerate(("Sách quý hiếm", "5.000", "120.000")):
        paragraph = row.cells[column].paragraphs[0]
        paragraph.alignment = table.cell(3, column).paragraphs[0].alignment
        paragraph.add_run(text)
    return _save_docx(document)


def fu05():
    book = _book("fees")
    book["Học phí"].cell(row=5, column=4).value = 440_000
    return _save_book(book)


def fu06():
    document = _docx("tourreg")
    for paragraph in document.paragraphs:
        if "Xuất phát: thứ Bảy" in paragraph.text:
            paragraph.runs[1].text = "thứ Chủ nhật, 14/02/2027."
        if "Ngày về: thứ Ba" in paragraph.text:
            paragraph.runs[0].text = "Ngày về: thứ Tư, 17/02/2027."
    return _save_docx(document)


def fu07():
    deck = _deck("menu")
    xml_slides = deck.slides._sldIdLst
    ids = list(xml_slides)
    xml_slides.remove(ids[3])
    return _save_deck(deck)


def fu08():
    book = _book("sales")
    sheet = book["Bán hàng"]
    for column in range(1, 5):
        old = sheet.cell(row=c.SALES_TOTAL_ROW, column=column)
        sheet.cell(row=c.SALES_TOTAL_ROW, column=column).font = Font(
            name=old.font.name, size=old.font.size, bold=True, color="FFFF0000"
        )
    return _save_book(book)


def fl01():
    document = _docx("tourreg")
    _set_cell_text(document.tables[0].cell(2, 2), "0938 112 998")
    return _save_docx(document)


def fl02():
    book = _book("bikes")
    sheet = book["Tồn kho"]
    width = sheet.max_column
    _header_style(
        sheet, sheet.cell(row=1, column=width), sheet.cell(row=1, column=width + 1)
    )
    sheet.cell(row=1, column=width + 1).value = "Gia nhap kho"
    for row in range(2, c.BIKE_TOTAL_ROW):
        cell = sheet.cell(row=row, column=width + 1)
        cell.value = f"=E{row}-2000000"
        _header_style(sheet, sheet.cell(row=row, column=width), cell)
    return _save_book(book)


def fl03():
    deck = _deck("menu")
    source = deck.slides[1]
    _new_slide(
        deck,
        source,
        source.shapes.title.text,
        source.placeholders[1].text_frame.text.split("\n"),
    )
    xml_slides = deck.slides._sldIdLst
    new_id = list(xml_slides)[-1]
    xml_slides.remove(new_id)
    xml_slides.insert(2, new_id)
    ids = list(xml_slides)
    xml_slides.remove(ids[3])
    return _save_deck(deck)


def fl04():
    book = _book("fees")
    book["Học phí"].title = "Học phí kỳ 1"
    return _save_book(book)


def fl05():
    document = _docx("library")
    for paragraph in document.paragraphs:
        if paragraph.text.startswith(c.LIBRARY_DEPOSIT_LABEL.strip()):
            paragraph.runs[1].text = "120.000 đồng"
    return _save_docx(document)


def fl06():
    book = _book("sales")
    summary = book.create_sheet("Summary")
    summary.append(("Ngày", "Ly", "Doanh thu (đồng)"))
    for index, day in enumerate(("05/12", "06/12", "07/12"), start=2):
        summary.cell(row=index, column=1).value = day
    summary["B2"] = "=SUM('Bán hàng'!C2:C4)"
    summary["C2"] = "=SUM('Bán hàng'!D2:D4)"
    summary["B3"] = "=SUM('Bán hàng'!C5:C7)"
    summary["C3"] = "=SUM('Bán hàng'!D5:D7)"
    summary["B4"] = "=SUM('Bán hàng'!C8:C11)"
    summary["C4"] = "=SUM('Bán hàng'!D8:D11)"
    return _save_book(book)


def fl07():
    deck = _deck("tour")
    xml_slides = deck.slides._sldIdLst
    ids = list(xml_slides)
    moving = ids[-1]
    xml_slides.remove(moving)
    xml_slides.insert(1, moving)
    return _save_deck(deck)


def fl08():
    book = _book("bikes")
    book["Tồn kho"].freeze_panes = "A2"
    return _save_book(book)


# --- FI edit cases (report only) -----------------------------------------------------------------


def fi01():
    document = _docx("fi01")
    _patient_block(
        document,
        13,
        "Trâm Anh Thị",
        ("NKD-013", "07/08/1990", "0905 771 223", "Khám định kỳ"),
        (("Khám định kỳ", "120.000", 1),),
        c.CLINIC_COMMENT_PAID,
    )
    return _save_docx(document)


def fi02():
    book = _book("fi02")
    book["Tồn kho"].cell(row=6, column=4).value = 25
    return _save_book(book)


def fi03():
    document = _docx("fi03")
    for paragraph in document.paragraphs:
        if "Mỗi cuốn được mượn tối đa 14 ngày" in paragraph.text:
            paragraph.runs[
                0
            ].text = "Mỗi cuốn được mượn tối đa 21 ngày; sách giáo khoa là 21 ngày."
    return _save_docx(document)


def fi04():
    book = _book("fi04")
    sheet = book["Học phí"]
    width = sheet.max_column
    _header_style(
        sheet, sheet.cell(row=1, column=width), sheet.cell(row=1, column=width + 1)
    )
    sheet.cell(row=1, column=width + 1).value = "Khoản thu kỳ"
    for row in range(2, sheet.max_row + 1):
        cell = sheet.cell(row=row, column=width + 1)
        cell.value = f"=C{row}*D{row}"
        _header_style(sheet, sheet.cell(row=row, column=width), cell)
    return _save_book(book)


def fi05():
    document = _docx("fi05")
    for paragraph in document.paragraphs:
        if "Ngày về: thứ Ba" in paragraph.text:
            paragraph.runs[0].text = "Ngày về: thứ Năm, 18/02/2027."
    return _save_docx(document)


def fi08():
    document = _docx("fi08")
    table = document.tables[1]
    row = table.add_row()
    _cell_text(row.cells[0], "Tẩy trắng hộp")
    _cell_text(row.cells[1], "2.000.000", align=WD_ALIGN_PARAGRAPH.RIGHT)
    _cell_text(row.cells[2], c.UNPAID_TEXT, bold=True, color=c.FAIL_RED)
    return _save_docx(document)


def _deck(key):
    return Presentation(io.BytesIO(c.file_bytes(key)))


def _save_deck(deck):
    out = io.BytesIO()
    deck.save(out)
    return c.normalized(out.getvalue())


ORACLES = {
    "FD-01": fd01,
    "FD-02": fd02,
    "FD-03": fd03,
    "FD-04": fd04,
    "FD-05": fd05,
    "FD-06": fd06,
    "FD-07": fd07,
    "FD-08": fd08,
    "FD-09": fd09,
    "FD-10": fd10,
    "FX-01": fx01,
    "FX-02": fx02,
    "FX-03": fx03,
    "FX-04": fx04,
    "FX-05": fx05,
    "FX-06": fx06,
    "FX-07": fx07,
    "FX-08": fx08,
    "FP-01": fp01,
    "FP-02": fp02,
    "FP-03": fp03,
    "FP-04": fp04,
    "FP-05": fp05,
    "FP-06": fp06,
    "FU-01": fu01,
    "FU-02": fu02,
    "FU-03": fu03,
    "FU-04": fu04,
    "FU-05": fu05,
    "FU-06": fu06,
    "FU-07": fu07,
    "FU-08": fu08,
    "FL-01": fl01,
    "FL-02": fl02,
    "FL-03": fl03,
    "FL-04": fl04,
    "FL-05": fl05,
    "FL-06": fl06,
    "FL-07": fl07,
    "FL-08": fl08,
    "FI-01": fi01,
    "FI-02": fi02,
    "FI-03": fi03,
    "FI-04": fi04,
    "FI-05": fi05,
    "FI-08": fi08,
}
