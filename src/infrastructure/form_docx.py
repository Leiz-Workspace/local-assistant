"""Draw one checked form layout as a Word file with python-docx, inside the creation sandbox."""

import io
from datetime import datetime, timezone

from src.application.services.form_layout import (
    A4_HEIGHT_MM,
    A4_WIDTH_MM,
    text_width_mm,
)

FONT = "Times New Roman"
RULE_SIZE = "6"  # 0.75 pt, in eighths of a point
LAYOUT_TYPES = {"left": 0, "center": 1, "right": 2, "justify": 3}


def element(tag, **attributes):
    """Create one WordprocessingML element with w: attributes."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    node = OxmlElement(tag)
    for name, value in attributes.items():
        node.set(qn("w:" + name), str(value))
    return node


def set_font(target):
    """Give a style or run the form font for every script, so Vietnamese never falls back."""
    from docx.oxml.ns import qn

    target.font.name = FONT
    fonts = target.element.get_or_add_rPr().get_or_add_rFonts()
    for script in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(qn("w:" + script), FONT)
    for theme in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
        fonts.attrib.pop(qn("w:" + theme), None)


def shape_paragraph(paragraph, line):
    """Apply the spacing, indents and alignment of one line."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Mm, Pt

    layout = paragraph.paragraph_format
    layout.alignment = WD_ALIGN_PARAGRAPH(LAYOUT_TYPES[line["align"]])
    layout.space_before, layout.space_after = (
        Pt(line["before_pt"]),
        Pt(line["after_pt"]),
    )
    layout.line_spacing = Pt(line["exact_pt"]) if line["exact_pt"] else line["spacing"]
    layout.widow_control = True
    if line["first_line_mm"]:
        layout.first_line_indent = Mm(line["first_line_mm"])
    if line["left_mm"]:
        layout.left_indent = Mm(line["left_mm"])
    if line["keep_next"]:
        layout.keep_with_next = True
    if line.get("new_page"):
        layout.page_break_before = True


def add_line(container, line, width_mm, paragraph=None):
    """Write one line into the page or a cell, and the rule under it when it has one."""
    from docx.shared import Mm, Pt

    paragraph = container.add_paragraph() if paragraph is None else paragraph
    shape_paragraph(paragraph, line)
    for item in line["runs"]:
        run = paragraph.add_run(item["text"])
        run.bold, run.italic = item["bold"] or None, item["italic"] or None
        run.underline = item["underline"] or None
        run.font.size = Pt(line["size"])
    if not line["rule"]:
        return
    # The rule is the top border of a one-point paragraph, indented on both sides to its width.
    longest = max(
        (
            text_width_mm(part, line["size"], any(run["bold"] for run in line["runs"]))
            for part in "".join(run["text"] for run in line["runs"]).split("\n")
        ),
        default=0,
    )
    # A rule without text runs across the whole width.
    longest = longest or width_mm
    side = max(0, (width_mm - min(longest, width_mm) * line["rule"]) / 2)
    rule = container.add_paragraph()
    layout = rule.paragraph_format
    layout.left_indent = layout.right_indent = Mm(side)
    layout.space_before, layout.space_after = Pt(1), Pt(0)
    layout.line_spacing = Pt(3)
    rule.add_run("").font.size = Pt(1)
    borders = element("w:pBdr")
    borders.append(
        element("w:top", val="single", sz=RULE_SIZE, space="1", color="000000")
    )
    properties = rule._p.get_or_add_pPr()
    properties.insert_element_before(
        borders,
        "w:shd",
        "w:tabs",
        "w:suppressAutoHyphens",
        "w:spacing",
        "w:ind",
        "w:jc",
        "w:rPr",
    )


def field(paragraph, instruction, shown, size):
    """Write one Word field with the text it shows until Word updates it."""
    from docx.shared import Pt

    for kind in ("begin", "instruction", "separate", "shown", "end"):
        run = paragraph.add_run(shown if kind == "shown" else "")
        run.font.size = Pt(size)
        if kind == "instruction":
            node = element("w:instrText")
            node.text = f" {instruction} "
            node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            run._r.append(node)
        elif kind != "shown":
            run._r.append(element("w:fldChar", fldCharType=kind))


def add_heading(document, line, width_mm, number):
    """Write a heading in Word's own style, under a bookmark the contents point to."""
    paragraph = document.add_paragraph(style=f"Heading {line['level']}")
    add_line(document, line, width_mm, paragraph)
    first = paragraph.runs[0]._r
    first.addprevious(element("w:bookmarkStart", id=number, name=f"_Toc{number:08d}"))
    paragraph._p.append(element("w:bookmarkEnd", id=number))


def add_contents(document, block, width_mm):
    """Write the table of contents as a real field, already filled with entries and pages."""
    from docx.enum.text import WD_TAB_ALIGNMENT, WD_TAB_LEADER
    from docx.shared import Mm, Pt

    entries, size = block["entries"], block["size"]
    for index, entry in enumerate(entries):
        paragraph = document.add_paragraph()
        layout = paragraph.paragraph_format
        layout.left_indent = Mm(6 * (entry["level"] - 1))
        layout.space_before, layout.space_after = Pt(0), Pt(4)
        layout.line_spacing = 1.2
        layout.tab_stops.add_tab_stop(
            Mm(width_mm), WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS
        )
        if index == 0:
            for kind in ("begin", "instruction", "separate"):
                run = paragraph.add_run()
                if kind == "instruction":
                    node = element("w:instrText")
                    node.text = ' TOC \\o "1-2" \\h \\z '
                    node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                    run._r.append(node)
                else:
                    run._r.append(element("w:fldChar", fldCharType=kind))
        mark = f"_Toc{index + 1:08d}"
        before = len(paragraph._p)
        run = paragraph.add_run(entry["text"] + "\t")
        run.font.size, run.bold = Pt(size), entry["level"] == 1 or None
        field(paragraph, f"PAGEREF {mark} \\h", str(entry["page"] or ""), size)
        link = element("w:hyperlink", anchor=mark, history="1")
        for node in list(paragraph._p)[before:]:
            link.append(node)
        paragraph._p.append(link)
        if index == len(entries) - 1:
            paragraph.add_run()._r.append(element("w:fldChar", fldCharType="end"))


def plain_headings(document):
    """Make Word's heading styles look like the text; each line sets its own weight and size."""
    from docx.shared import Pt, RGBColor

    for level in (1, 2, 3):
        style = document.styles[f"Heading {level}"]
        set_font(style)
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.font.bold = style.font.italic = False
        style.paragraph_format.space_before = Pt(0)
        style.paragraph_format.space_after = Pt(0)


def add_table(document, widths, rows, bordered):
    """Create a fixed-width table, with or without its grid lines."""
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.oxml.ns import qn
    from docx.shared import Mm

    table = document.add_table(rows=rows, cols=len(widths))
    table.autofit = False
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    if bordered:
        table.style = "Table Grid"
    for column, width in zip(table.columns, widths):
        column.width = Mm(width)
        for cell in column.cells:
            cell.width = Mm(width)
    if not bordered:
        # Said outright, so no program falls back to a table style with lines.
        borders = element("w:tblBorders")
        for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
            borders.append(element(f"w:{side}", val="nil"))
        table._tbl.tblPr.find(qn("w:tblLayout")).addprevious(borders)
    margins = element("w:tblCellMar")
    for side in ("left", "right"):
        margins.append(element(f"w:{side}", w=85 if bordered else 0, type="dxa"))
    table._tbl.tblPr.append(margins)
    return table


def keep_row(row, header=False):
    """Never split a row over two pages; repeat the header row of a table."""
    properties = row._tr.get_or_add_trPr()
    properties.append(element("w:cantSplit"))
    if header:
        properties.append(element("w:tblHeader"))


def add_columns(document, block):
    """Draw a borderless block of side-by-side cells."""
    table = add_table(document, block["widths"], len(block["rows"]), bordered=False)
    for row, cells in zip(table.rows, block["rows"]):
        keep_row(row)
        for cell, lines, width in zip(row.cells, cells, block["widths"]):
            for index, line in enumerate(lines):
                add_line(cell, line, width, cell.paragraphs[0] if index == 0 else None)


def add_grid(document, block):
    """Draw a bordered table of plain text cells."""
    table = add_table(document, block["widths"], len(block["rows"]), bordered=True)
    plain = dict(
        first_line_mm=0,
        left_mm=0,
        before_pt=2,
        after_pt=2,
        spacing=1,
        exact_pt=0,
        keep_next=False,
        rule=0,
        size=block["size"],
    )
    for index, values in enumerate(block["rows"]):
        header = block["header"] and index == 0
        keep_row(table.rows[index], header)
        for cell, value in zip(table.rows[index].cells, values):
            run = dict(text=value, bold=header, italic=False, underline=False)
            line = dict(plain, runs=[run], align="center" if header else "left")
            add_line(cell, line, 0, cell.paragraphs[0])


def add_page_numbers(document, mode):
    """Put the page number in the top margin; official documents leave page one unnumbered."""
    from docx.shared import Pt

    if mode == "none":
        return
    for section in document.sections:
        section.different_first_page_header_footer = mode != "top_center_all"
    section = document.sections[0]
    place = section.footer if mode == "bottom_center" else section.header
    paragraph = place.paragraphs[0]
    paragraph.style = document.styles["Normal"]
    paragraph.alignment = LAYOUT_TYPES["right" if mode == "top_right" else "center"]
    run = paragraph.add_run()
    run.font.size = Pt(14 if mode == "top_center_large" else 13)
    run._r.append(element("w:fldChar", fldCharType="begin"))
    instruction = element("w:instrText")
    instruction.text = " PAGE "
    run._r.append(instruction)
    run._r.append(element("w:fldChar", fldCharType="end"))


def build_form(layout):
    """Return the Word bytes, the texts a reopened file must contain and its table count."""
    from docx import Document
    from docx.enum.text import WD_LINE_SPACING
    from docx.shared import Mm, Pt

    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Mm(A4_WIDTH_MM), Mm(A4_HEIGHT_MM)
    top, bottom, left, right = layout["margins_mm"]
    section.top_margin, section.bottom_margin = Mm(top), Mm(bottom)
    section.left_margin, section.right_margin = Mm(left), Mm(right)
    section.header_distance = Mm(min(10, top))
    if layout["page_numbers"] == "bottom_center":
        section.footer_distance = Mm(min(10, bottom))
    normal = document.styles["Normal"]
    set_font(normal)
    normal.font.size = Pt(14)
    width = A4_WIDTH_MM - left - right
    expected, tables, after_table, headings = [], 0, False, 0
    if any(block.get("level") for block in layout["blocks"]):
        plain_headings(document)
    for block in layout["blocks"]:
        kind = block["type"]
        if kind == "contents":
            add_contents(document, block, width)
            after_table = False
            continue
        if kind == "text":
            if block["level"] and block["runs"]:
                headings += 1
                add_heading(document, block, width, headings)
            else:
                add_line(document, block, width)
            expected.append("".join(run["text"] for run in block["runs"]))
            after_table = False
            continue
        if kind == "page_break":
            # What follows is an attached document: its own pages, numbered from one.
            section = document.add_section()
            section._sectPr.append(element("w:pgNumType", start="1"))
            after_table = False
            continue
        if after_table:
            # Two tables in a row merge into one in Word without a paragraph between them.
            document.add_paragraph().paragraph_format.space_after = Pt(0)
        add_columns(document, block) if kind == "columns" else add_grid(document, block)
        tables += 1
        after_table = True
    if after_table:
        # Word wants a paragraph after the last table. In the size of the text it opened a blank
        # page after a signature at the foot of one (measured 2026-12-29).
        last = document.add_paragraph()
        last.paragraph_format.space_after = Pt(0)
        last.paragraph_format.line_spacing = Pt(1)
        last.paragraph_format.line_spacing_rule = WD_LINE_SPACING.EXACTLY
        last.add_run().font.size = Pt(1)
    add_page_numbers(document, layout["page_numbers"])
    properties = document.core_properties
    properties.title = layout["title"]
    properties.author = properties.last_modified_by = ""
    properties.comments = properties.subject = properties.keywords = ""
    properties.category = properties.identifier = ""
    stamp = datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None)
    properties.created = properties.modified = stamp
    properties.revision = 1
    output = io.BytesIO()
    document.save(output)
    return output.getvalue(), expected, tables
