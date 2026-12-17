"""Synthetic office files and stub programs for the ADR-221 files-layout tests (no owner data)."""

import io

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import RGBColor
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from pptx import Presentation
from pptx.util import Inches

MEMBERS = 17
TEAL = RGBColor(0x0F, 0x76, 0x6E)
GREY = RGBColor(0xC8, 0xD6, 0xD3)
CRITERIA = (
    "Chuyên cần",
    "Chất lượng công việc",
    "Tinh thần hợp tác",
    "Chủ động",
    "Quản trị dữ liệu",
    "Trình bày",
    "Đúng hạn",
)
INFO_FIELDS = ("Họ và tên", "Mã số", "Vai trò", "Nhóm", "Email", "Ghi chú")


def score_of(member, row):
    """A deterministic 3..5 score for one synthetic criterion."""
    return 3 + (member + row) % 3


def glyph_runs(paragraph, filled):
    """Write a 5-block level as a teal run of filled blocks and a grey run of the rest."""
    teal = paragraph.add_run("■" * filled)
    teal.font.color.rgb = TEAL
    if filled < 5:
        grey = paragraph.add_run("■" * (5 - filled))
        grey.font.color.rgb = GREY


def bordered(paragraph):
    """Give a paragraph a bottom border, like the report's block separator."""
    properties = paragraph._p.get_or_add_pPr()
    border = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    for key, value in (("w:val", "single"), ("w:sz", "6"), ("w:color", "0F766E")):
        bottom.set(qn(key), value)
    border.append(bottom)
    properties.append(border)


def members_report(count=MEMBERS):
    """Return a docx of ``count`` member blocks, each shaped like the owner's report.

    One block: an info table 6x3, a heading paragraph, a score table 8x3 whose level cells
    hold two-colour block-glyph runs, an expectation paragraph and a bordered empty spacer.
    The body ends with its sectPr, as python-docx writes it.
    """
    document = Document()
    for member in range(1, count + 1):
        info = document.add_table(rows=6, cols=3)
        for row, label in enumerate(INFO_FIELDS):
            info.cell(row, 0).text = label
            info.cell(row, 1).text = (
                f"{label} {member}" if row else f"Thành viên {member}"
            )
            info.cell(row, 2).text = ""
        document.add_paragraph(f"Đánh giá thành viên {member}")
        scores = document.add_table(rows=8, cols=3)
        scores.cell(0, 0).text = "Tiêu chí"
        scores.cell(0, 1).text = "Mức"
        scores.cell(0, 2).text = "Điểm"
        for row, criterion in enumerate(CRITERIA, start=1):
            value = score_of(member, row)
            scores.cell(row, 0).text = criterion
            glyph_runs(scores.cell(row, 1).paragraphs[0], value)
            scores.cell(row, 2).text = f"{value}/5"
        document.add_paragraph(f"Kỳ vọng: thành viên {member} tiếp tục phát triển.")
        bordered(document.add_paragraph())
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def sales_book():
    """Return a small styled workbook: a bold filled header row and three data rows."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Doanh thu"
    sheet.append(["Tháng", "Doanh thu"])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="0F766E")
    for month, value in (("1", 120), ("2", 135), ("3", 150)):
        sheet.append([month, value])
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def plain_deck(count=2):
    """Return a deck of ``count`` title-and-body slides."""
    deck = Presentation()
    for number in range(1, count + 1):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"Trang {number}"
        slide.placeholders[1].text = f"Nội dung {number}"
    output = io.BytesIO()
    deck.save(output)
    return output.getvalue()


def picture_free_shape(slide):
    """Add one text box so a duplicated slide has a non-placeholder shape to copy."""
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1))
    box.text_frame.text = "ghi chú"
    return box


# The three programs a model would write for "add member 18 at the end in the form of
# member 1" (inspect -> edit -> check), as the stubbed model sends them.
INSPECT_PROGRAM = """
import os
from docx import Document
print(sorted(os.listdir('.')))
d = Document('members.docx')
kinds = [el.tag.split('}')[1] for el in d.element.body.iterchildren()]
print('body', len(kinds), kinds[:5], kinds[-1])
print('tables', len(d.tables), 'paragraphs', len(d.paragraphs))
print('shapes', [(len(t.rows), len(t.columns)) for t in d.tables[:2]])
for row in d.tables[1].rows[1:3]:
    cell = row.cells[1].paragraphs[0]
    print([(r.text, str(r.font.color.rgb)) for r in cell.runs])
"""

EDIT_PROGRAM = """
import copy
from docx import Document
from docx.oxml.ns import qn
d = Document('members.docx')
body = d.element.body
block = list(body.iterchildren())[0:5]
sect = body.find(qn('w:sectPr'))
copies = [copy.deepcopy(el) for el in block]
for el in copies:
    sect.addprevious(el)
info, heading, scores = d.tables[-2], d.paragraphs[-3], d.tables[-1]
def put(paragraph, text):
    runs = paragraph.runs
    runs[0].text = text
    for run in runs[1:]:
        run.text = ''
put(info.cell(0, 1).paragraphs[0], 'Thành viên 18')
for row in range(1, 6):
    put(info.cell(row, 1).paragraphs[0], info.cell(row, 0).text + ' 18')
put(heading, 'Đánh giá thành viên 18')
three = None
for t in d.tables:
    for row in t.rows[1:]:
        if row.cells[2].text == '3/5':
            three = row
            break
    if three is not None:
        break
for row in scores.rows[1:]:
    if row.cells[0].text == 'Quản trị dữ liệu':
        continue
    for column in (1, 2):
        old = row.cells[column]._tc
        new = copy.deepcopy(three.cells[column]._tc)
        old.addnext(new)
        old.getparent().remove(old)
d.save('members-18.docx')
print('saved members-18.docx')
"""

CHECK_PROGRAM = """
from docx import Document
d = Document('members-18.docx')
print('tables', len(d.tables))
print('last', d.tables[-2].cell(0, 1).text)
print('scores', [row.cells[2].text for row in d.tables[-1].rows[1:]])
print('sectPr last', d.element.body[-1].tag.endswith('sectPr'))
"""
