"""The pictures of Office files: where they are, which are readable, and one of them rendered."""

import base64
import hashlib
import io
import json
import os
import subprocess
import zipfile
from functools import cache

import pytest
from PIL import Image

from apps.harness.attachments import READS, SOURCE_POLICY
from apps.harness.office_text import (
    HIDDEN_SHEET_LINE,
    HIDDEN_SLIDE_LINE,
    pptx_sections,
    xlsx_sections,
)
from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.infrastructure import office_pictures, office_pictures_worker
from src.infrastructure.office_pictures import (
    MAX_LIST_BYTES,
    MAX_PICTURE_BYTES,
    MIN_PICTURE_SIDE,
    list_pictures,
    picture_page,
)
from src.infrastructure.pptx_processor import process_pptx
from src.infrastructure.xlsx_processor import process_xlsx
from tests.test_office_links_and_pictures import changed, held

needs_bwrap = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)
LIMIT = SOURCE_POLICY.max_file_bytes
ODR = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
RICH = "http://schemas.microsoft.com/office/spreadsheetml/2017/richdata"
EMF = b"\x01\x00\x00\x00\x6c\x00\x00\x00" + bytes(32) + b" EMF" + bytes(64)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="500" height="500"/>'


@cache
def picture(color, size=(200, 150), fmt="PNG"):
    """The bytes of a picture of one colour."""
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, fmt)
    return output.getvalue()


def saved(document):
    """The bytes of a python-docx, python-pptx or openpyxl document."""
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def word(*shown):
    """A Word file: a paragraph and a picture for each of the given bytes."""
    from docx import Document

    document = Document()
    for number, data in enumerate(shown, 1):
        document.add_paragraph(f"Đoạn {number}")
        document.add_picture(io.BytesIO(data))
    return saved(document)


def deck(*slides, order=None, hidden=()):
    """A deck: the pictures of each slide; ``order`` moves slides, ``hidden`` hides them."""
    from pptx import Presentation

    document = Presentation()
    for number, shown in enumerate(slides, 1):
        slide = document.slides.add_slide(document.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, 99999, 99999).text_frame.text = f"Trang {number}"
        for data in shown:
            slide.shapes.add_picture(io.BytesIO(data), 0, 0)
        if number in hidden:
            slide._element.set("show", "0")
    if order:
        listed = document.slides._sldIdLst
        items = list(listed)
        for number in order:
            listed.append(items[number - 1])
    return saved(document)


def book(sheets, hidden=()):
    """A workbook from {sheet name: [(cell, picture bytes)]}, one text cell on each sheet."""
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as SheetImage

    document = Workbook()
    document.remove(document.active)
    for name, shown in sheets.items():
        sheet = document.create_sheet(name)
        sheet["A1"] = f"Chữ của {name}"
        for cell, data in shown:
            sheet.add_image(SheetImage(io.BytesIO(data)), cell)
        if name in hidden:
            sheet.sheet_state = "hidden"
    return saved(document)


def media(data, pictured):
    """The package member holding the given picture bytes."""
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return next(
            name
            for name in package.namelist()
            if "/media/" in name and package.read(name) == pictured
        )


def listed(data, suffix):
    """(pictures, unreadable) of an Office file, through the real sandbox."""
    with held(data) as source:
        return list_pictures(source, suffix, max_file_bytes=LIMIT)


def digests(items):
    """The digests of listed pictures, in their order."""
    return [item["digest"] for item in items]


def sha(*shown):
    """The digests of picture bytes, in their order."""
    return [hashlib.sha256(data).hexdigest() for data in shown]


def color_of(page):
    """The colour in the middle of a rendered page."""
    image = Image.open(io.BytesIO(base64.b64decode(page["image_base64"])))
    return image.convert("RGB").getpixel((image.width // 2, image.height // 2))


RED, GREEN, BLUE = picture("red"), picture("lime"), picture("blue")


# --- the list ---------------------------------------------------------------------------------


@needs_bwrap
def test_word_pictures_have_no_place_and_keep_their_order():
    jpeg = picture("yellow", (321, 123), "JPEG")
    items, unreadable = listed(word(BLUE, jpeg, RED), "docx")
    assert items == [
        dict(
            n=n,
            place=None,
            width=w,
            height=h,
            format=fmt,
            digest=digest,
            hidden=False,
        )
        for n, (w, h, fmt), digest in zip(
            (1, 2, 3),
            ((200, 150, "png"), (321, 123, "jpg"), (200, 150, "png")),
            sha(BLUE, jpeg, RED),
        )
    ]
    assert unreadable == 0


@needs_bwrap
def test_document_order_decides_and_not_the_order_of_the_relationships():
    """Word writes relationships in any order; here the last picture moves to the top."""

    def turned(body):
        start, end = body.index(b"<w:body>") + 8, body.index(b"<w:sectPr")
        paragraphs = body[start:end].split(b"<w:p>")[1:]
        moved = b"".join(b"<w:p>" + item for item in reversed(paragraphs))
        return body[:start] + moved + body[end:]

    data = changed(word(RED, GREEN, BLUE), {"word/document.xml": turned})
    assert digests(listed(data, "docx")[0]) == sha(BLUE, GREEN, RED)


@needs_bwrap
def test_slide_numbers_are_those_of_the_text_view():
    """The deck shows its slides in another order than their parts, and hides one."""
    data = deck([RED], [], [GREEN], [BLUE], order=(4, 2, 1, 3), hidden=(1,))
    items, _ = listed(data, "pptx")
    with held(data) as source:
        sections = pptx_sections(process_pptx(source, mark_hidden=True, **READS))
    text = {number: "\n".join(lines) for number, _, lines in sections}
    places = {item["digest"]: item["place"] for item in items}
    for shown, title in ((RED, "Trang 1"), (GREEN, "Trang 3"), (BLUE, "Trang 4")):
        assert title in text[places[sha(shown)[0]]["slide"]]
    assert [item["place"] for item in items] == [{"slide": n} for n in (1, 3, 4)]
    assert text[3].startswith(HIDDEN_SLIDE_LINE)


@needs_bwrap
def test_sheet_names_are_those_of_the_text_view():
    """A hidden sheet is listed too: the text view shows it under its own name."""
    names = ("Tháng 2", "Bảng & biểu", "Tháng 1")
    shown = dict(zip(names, (RED, GREEN, BLUE)))
    data = book({name: [("C3", shown[name])] for name in names}, hidden=("Tháng 1",))
    items, _ = listed(data, "xlsx")
    with held(data) as source:
        view = process_xlsx(source, "display", mark_hidden=True, **READS)
    sections = xlsx_sections(view)
    assert [item["place"]["sheet"] for item in items] == [
        name for _, name, _ in sections
    ]
    assert digests(items) == sha(RED, GREEN, BLUE)
    assert sections[2][2][0] == HIDDEN_SHEET_LINE


@needs_bwrap
def test_the_pictures_of_a_sheet_are_read_by_row_then_column():
    shown = [("B40", RED), ("H2", GREEN), ("B2", BLUE)]
    assert digests(listed(book({"S": shown}), "xlsx")[0]) == sha(BLUE, GREEN, RED)


@needs_bwrap
def test_a_repeated_picture_is_listed_once_at_its_first_place():
    data = deck([RED], [BLUE, RED], [GREEN, BLUE])
    items, unreadable = listed(data, "pptx")
    assert [(item["n"], item["place"]["slide"]) for item in items] == [
        (1, 1),
        (2, 2),
        (3, 3),
    ]
    assert digests(items) == sha(RED, BLUE, GREEN) and unreadable == 0


@needs_bwrap
def test_the_same_bytes_under_two_names_are_one_picture():
    """openpyxl stores a file for every use."""
    data = book({"A": [("B2", RED)], "B": [("B2", RED), ("B9", BLUE)]})
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert sum("/media/" in name for name in package.namelist()) == 3
    items, _ = listed(data, "xlsx")
    assert [item["place"]["sheet"] for item in items] == ["A", "B"]
    assert digests(items) == sha(RED, BLUE)


@needs_bwrap
def test_a_side_under_the_limit_is_left_out_and_not_counted():
    side = MIN_PICTURE_SIDE
    small = picture("red", (side - 1, 900)), picture("red", (900, side - 1))
    kept = picture("red", (side, side))
    items, unreadable = listed(word(small[0], kept, small[1]), "docx")
    assert digests(items) == sha(kept)
    assert (items[0]["n"], unreadable) == (1, 0)


@needs_bwrap
@pytest.mark.parametrize("broken", [EMF, b"\xd7\xcd\xc6\x9a" + bytes(80), SVG, b"none"])
def test_a_format_no_reader_opens_is_counted_apart(broken):
    data = word(RED, GREEN)
    data = changed(data, {media(data, RED): broken})
    items, unreadable = listed(data, "docx")
    assert (digests(items), unreadable) == (sha(GREEN), 1)


def with_svg(data, twin):
    """The deck with an SVG in its first picture: beside the PNG, or instead of it."""

    def edit(body):
        start = body.index(b"<a:blip ")
        end = body.index(b"/>", start) + 2
        svg = (
            b'<a:extLst><a:ext uri="{96DAC541-7B7A-43D3-8B79-37D633B846F1}">'
            b'<asvg:svgBlip xmlns:asvg="http://schemas.microsoft.com/office/drawing/2016/'
            b'SVG/main" r:embed="rSvg"/></a:ext></a:extLst></a:blip>'
        )
        head = body[start : end - 2] if twin else b"<a:blip"
        return body[:start] + head + b">" + svg + body[end:]

    entry = f'<Relationship Id="rSvg" Type="{ODR}/image" Target="../media/a.svg"/>'
    return changed(
        data,
        {
            "ppt/slides/slide1.xml": edit,
            "ppt/slides/_rels/slide1.xml.rels": lambda body: body.replace(
                b"</Relationships>", entry.encode() + b"</Relationships>"
            ),
            "ppt/media/a.svg": SVG,
        },
    )


@needs_bwrap
def test_an_svg_beside_its_png_is_that_picture_and_alone_is_unreadable():
    items, unreadable = listed(with_svg(deck([RED]), twin=True), "pptx")
    assert (digests(items), unreadable) == (sha(RED), 0)
    assert listed(with_svg(deck([RED]), twin=False), "pptx") == ([], 1)


@needs_bwrap
def test_a_picture_the_text_no_longer_shows_is_not_listed():
    """A relationship may outlive the picture that was deleted from the page."""

    def without(body):
        start = body.index(b"<w:drawing>")
        end = body.index(b"</w:drawing>") + len(b"</w:drawing>")
        return body[:start] + body[end:]

    data = changed(word(RED, GREEN), {"word/document.xml": without})
    assert digests(listed(data, "docx")[0]) == sha(GREEN)


@needs_bwrap
def test_a_picture_whose_deletion_is_tracked_is_not_listed():
    """The text view leaves the text of a tracked deletion out as well."""

    def deleted(body):
        start = body.index(b"<w:r><w:drawing>")
        end = body.index(b"</w:r>", start) + len(b"</w:r>")
        return (
            body[:start]
            + b'<w:del w:id="9" w:author="x">'
            + body[start:end]
            + b"</w:del>"
            + body[end:]
        )

    data = changed(word(RED, GREEN), {"word/document.xml": deleted})
    assert digests(listed(data, "docx")[0]) == sha(GREEN)


def with_fallback(data, choice):
    """The Word file with its first picture, or an empty Choice, beside a Fallback copy."""

    def edit(body):
        start = body.index(b"<w:drawing>")
        end = body.index(b"</w:drawing>") + len(b"</w:drawing>")
        return (
            body[:start]
            + b'<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/'
            b'markup-compatibility/2006"><mc:Choice Requires="wpg">'
            + (body[start:end] if choice else b"")
            + b"</mc:Choice><mc:Fallback><w:pict>"
            b'<v:shape xmlns:v="urn:schemas-microsoft-com:vml">'
            b'<v:imagedata r:id="rCopy"/></v:shape></w:pict></mc:Fallback>'
            b"</mc:AlternateContent>" + body[end:]
        )

    entry = f'<Relationship Id="rCopy" Type="{ODR}/image" Target="media/copy.jpg"/>'
    return changed(
        data,
        {
            "word/document.xml": edit,
            "word/_rels/document.xml.rels": lambda body: body.replace(
                b"</Relationships>", entry.encode() + b"</Relationships>"
            ),
            "word/media/copy.jpg": picture("red", fmt="JPEG"),
        },
    )


@needs_bwrap
def test_a_fallback_copy_is_listed_only_where_nothing_else_shows_the_picture():
    copy = picture("red", fmt="JPEG")
    data = word(RED, GREEN)
    assert digests(listed(with_fallback(data, True), "docx")[0]) == sha(RED, GREEN)
    assert digests(listed(with_fallback(data, False), "docx")[0]) == sha(copy, GREEN)


@needs_bwrap
def test_a_logo_of_the_slide_layout_is_not_listed():
    from pptx import Presentation

    document = Presentation()
    layout = document.slide_layouts[6]
    layout.part.get_or_add_image_part(io.BytesIO(RED))
    document.slides.add_slide(layout)
    assert listed(saved(document), "pptx") == ([], 0)


@needs_bwrap
@pytest.mark.parametrize(
    "suffix, data",
    [("docx", word()), ("pptx", deck([])), ("xlsx", book({"S": []}))],
    # The files hold the time; workers of one run must find tests of the same names.
    ids=["docx", "pptx", "xlsx"],
)
def test_a_file_without_pictures_gives_an_empty_list(suffix, data):
    assert listed(data, suffix) == ([], 0)


# --- pictures a reader of the file does not see ------------------------------------------------


def flags(data, suffix):
    """{digest: hidden} of the listed pictures."""
    return {item["digest"]: item["hidden"] for item in listed(data, suffix)[0]}


def expected(shown, hidden):
    """The flags of pictures by their bytes."""
    return dict(zip(sha(*shown, *hidden), [False] * len(shown) + [True] * len(hidden)))


@needs_bwrap
def test_pictures_a_word_reader_does_not_see_are_marked():
    from docx import Document
    from docx.enum.style import WD_STYLE_TYPE

    document = Document()
    secret = document.styles.add_style("Ẩn", WD_STYLE_TYPE.CHARACTER)
    secret.font.hidden = True
    colors = "red", "lime", "blue", "white", "black", "yellow"
    shown = [picture(color) for color in colors]
    runs = [document.add_paragraph().add_run() for _ in shown]
    drawn = [run.add_picture(io.BytesIO(data)) for run, data in zip(runs, shown)]
    runs[1].font.hidden = True
    runs[2].style = secret
    drawn[3]._inline.docPr.set("hidden", "1")
    drawn[4].height = 1
    # Letters this small are hidden text; a picture is not drawn smaller for it.
    runs[5].font.size = 12700
    data = saved(document)
    assert flags(data, "docx") == expected([shown[0], shown[5]], shown[1:5])


@needs_bwrap
def test_pictures_a_deck_does_not_show_are_marked():
    from pptx import Presentation

    document = Presentation()
    shapes = document.slides.add_slide(document.slide_layouts[6]).shapes
    colors = "red", "lime", "blue", "white", "black", "yellow", "gray", "pink"
    shown = [picture(color) for color in colors]
    streams = [io.BytesIO(data) for data in shown]
    shapes.add_picture(streams[0], 0, 0)
    shapes.add_picture(streams[1], 0, 0)._element.nvPicPr.cNvPr.set("hidden", "1")
    shapes.add_picture(streams[2], 0, 0, 1, 1)
    shapes.add_picture(streams[3], document.slide_width, 0)
    group = shapes.add_group_shape()
    group.shapes.add_picture(streams[4], 0, 0)
    group._element.nvGrpSpPr.cNvPr.set("hidden", "1")
    # A group draws what is in it at its own scale: here far smaller, below far larger.
    group = shapes.add_group_shape()
    group.shapes.add_picture(streams[5], 0, 0, 10**6, 10**6)
    group.width = group.height = 1000
    group = shapes.add_group_shape()
    group.shapes.add_picture(streams[6], 0, 0, 1000, 1000)
    group.width = group.height = 10**6
    hidden = document.slides.add_slide(document.slide_layouts[6])
    hidden.shapes.add_picture(streams[7], 0, 0)
    hidden._element.set("show", "0")
    data = saved(document)
    assert flags(data, "pptx") == expected(
        [shown[0], shown[6]], [*shown[1:6], shown[7]]
    )


def span(sheet, data, start, end, inset=0):
    """Put a picture between two cells (column, row), as Excel anchors it, ``inset`` past the last."""
    from openpyxl.drawing.image import Image as SheetImage
    from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor

    image = SheetImage(io.BytesIO(data))
    image.anchor = TwoCellAnchor(
        _from=AnchorMarker(col=start[0], row=start[1]),
        to=AnchorMarker(col=end[0], row=end[1], colOff=10**6, rowOff=inset),
    )
    sheet.add_image(image)


@needs_bwrap
def test_pictures_in_hidden_cells_are_marked():
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as SheetImage

    document = Workbook()
    sheet = document.active
    for row in (5, 6, 7):
        sheet.row_dimensions[row].hidden = True
    sheet.column_dimensions["H"].hidden = True
    colors = "red", "lime", "blue", "white", "black", "yellow", "gray", "pink"
    shown = [picture(color) for color in colors]
    for cell, data in (("B2", shown[0]), ("A5", shown[1]), ("H2", shown[2])):
        sheet.add_image(SheetImage(io.BytesIO(data)), cell)
    # Rows are counted from 0: from row 5 to the start of row 8, and well into row 8.
    span(sheet, shown[3], (0, 4), (3, 7))
    span(sheet, shown[4], (0, 4), (3, 7), 10**6)
    span(sheet, shown[5], (0, 1), (3, 1), 1)
    span(sheet, shown[6], (0, 1), (3, 1), 10**6)
    other = document.create_sheet("B")
    other.sheet_state = "hidden"
    other.add_image(SheetImage(io.BytesIO(shown[7])), "B2")
    assert flags(saved(document), "xlsx") == expected(
        [shown[0], shown[4], shown[6]], [*shown[1:4], shown[5], shown[7]]
    )


@needs_bwrap
def test_a_picture_in_a_cell_of_a_hidden_row_is_marked():
    data = with_cell_pictures(book({"A": [("B2", BLUE)], "B": []}), [GREEN], {1: 1})
    assert flags(data, "xlsx") == expected([BLUE, GREEN], [])
    data = changed(
        data,
        {
            "xl/worksheets/sheet1.xml": lambda body: body.replace(
                b'<row r="5">', b'<row r="5" hidden="1">'
            )
        },
    )
    assert listed(data, "xlsx")[1] == 0
    assert flags(data, "xlsx") == expected([BLUE], [GREEN])


@needs_bwrap
def test_a_picture_seen_at_one_place_counts_there_and_not_where_it_is_hidden():
    """One member shown twice, and in a workbook the same bytes under two names."""
    items, _ = listed(deck([RED, BLUE], [GREEN], [RED], hidden=(1,)), "pptx")
    assert [(item["digest"], item["place"], item["hidden"]) for item in items] == [
        (*sha(BLUE), {"slide": 1}, True),
        (*sha(GREEN), {"slide": 2}, False),
        (*sha(RED), {"slide": 3}, False),
    ]
    data = book({"A": [("B2", RED)], "B": [("B2", RED)]}, hidden=("A",))
    items, _ = listed(data, "xlsx")
    assert [(item["place"], item["hidden"]) for item in items] == [
        ({"sheet": "B"}, False)
    ]


# --- pictures placed in cells ------------------------------------------------------------------


def with_cell_pictures(data, shown, vms, damaged=False):
    """The workbook with pictures held in cells, as Excel writes "Place in Cell".

    ``vms`` maps a sheet number to the vm of a new cell B5 there. The tables are written in
    turned order, so that each step has to be followed.
    """
    count = len(shown)
    back = [str(count - 1 - n) for n in range(count)]
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parts = {
        "xl/metadata.xml": f'<metadata xmlns="{main}" xmlns:x="{RICH}"><metadataTypes>'
        '<metadataType name="XLDAPR"/><metadataType name="XLRICHVALUE"/></metadataTypes>'
        '<futureMetadata name="XLDAPR"><bk/></futureMetadata>'
        '<futureMetadata name="XLRICHVALUE">'
        + "".join(
            f'<bk><extLst><ext uri="u"><x:rvb i="{n}"/></ext></extLst></bk>'
            for n in back
        )
        + "</futureMetadata><valueMetadata>"
        + "".join(f'<bk><rc t="2" v="{n}"/></bk>' for n in range(count))
        + "</valueMetadata></metadata>",
        "xl/richData/rdrichvalue.xml": f'<rvData xmlns="{RICH}">'
        + "".join(
            f'<rv s="{9 if damaged else 1}"><v>5</v><v>{n}</v></rv>'
            for n in range(count)
        )
        + "</rvData>",
        "xl/richData/rdrichvaluestructure.xml": f'<rvStructures xmlns="{RICH}">'
        '<s t="_error"><k n="errorType" t="i"/></s><s t="_localImage">'
        '<k n="CalcOrigin" t="i"/><k n="_rvRel:LocalImageIdentifier" t="i"/></s>'
        "</rvStructures>",
        "xl/richData/richValueRel.xml": f'<richValueRels xmlns="{RICH}" xmlns:r="{ODR}">'
        + "".join(f'<rel r:id="rId{n}"/>' for n in back)
        + "</richValueRels>",
        "xl/richData/_rels/richValueRel.xml.rels": f'<Relationships xmlns="{PKG}">'
        + "".join(
            f'<Relationship Id="rId{n}" Type="{ODR}/image" Target="../media/c{n}.png"/>'
            for n in range(count)
        )
        + "</Relationships>",
        **{f"xl/media/c{n}.png": item for n, item in enumerate(shown)},
    }
    for number, vm in vms.items():
        row = (
            f'<row r="5"><c r="B5" t="e" vm="{vm}"><v>#VALUE!</v></c></row></sheetData>'
        )
        parts[f"xl/worksheets/sheet{number}.xml"] = lambda body, row=row: body.replace(
            b"</sheetData>", row.encode()
        )
    return changed(
        data,
        {
            name: body.encode() if isinstance(body, str) else body
            for name, body in parts.items()
        },
    )


@needs_bwrap
def test_a_picture_placed_in_a_cell_is_on_the_sheet_of_that_cell():
    """vm n leads to picture n - 1; on sheet A it lies between two floating pictures."""
    white, black = picture("white"), picture("black")
    data = book({"A": [("B9", RED), ("B2", BLUE)], "B": []})
    data = with_cell_pictures(data, [white, black], {1: 2, 2: 1})
    items, unreadable = listed(data, "xlsx")
    assert digests(items) == sha(BLUE, black, RED, white)
    assert [item["place"]["sheet"] for item in items] == ["A", "A", "A", "B"]
    assert unreadable == 0


@needs_bwrap
def test_a_cell_picture_that_cannot_be_placed_is_unreadable_and_spoils_nothing():
    icon = picture("red", (16, 16))
    data = with_cell_pictures(
        book({"A": [("B2", BLUE)]}), [GREEN, icon], {1: 1}, damaged=True
    )
    items, unreadable = listed(data, "xlsx")
    assert (digests(items), unreadable) == (sha(BLUE), 1)


# --- one picture --------------------------------------------------------------------------------


@needs_bwrap
@pytest.mark.parametrize(
    "suffix, data",
    [
        ("docx", word(RED, GREEN, BLUE)),
        ("pptx", deck([RED], [GREEN, BLUE])),
        ("xlsx", book({"A": [("B2", RED)], "B": [("B2", GREEN), ("B9", BLUE)]})),
    ],
    ids=["docx", "pptx", "xlsx"],
)
def test_the_numbered_picture_is_rendered_as_a_page(suffix, data):
    with held(data) as source:
        for number, color in enumerate(((255, 0, 0), (0, 255, 0), (0, 0, 255)), 1):
            page = picture_page(source, suffix, number, max_file_bytes=LIMIT)
            assert page["method"] == "vlm_pending" and color_of(page) == color
            assert (page["page_number"], page["page_count"]) == (1, 1)


@needs_bwrap
@pytest.mark.parametrize("fmt", ["JPEG", "GIF", "BMP", "TIFF"])
def test_other_rasters_are_converted_first(fmt):
    # Noise around the blue middle: a flat bitmap compresses past the verifier's ratio.
    image = Image.frombytes("RGB", (200, 200), os.urandom(120000))
    image.paste("blue", (50, 50, 150, 150))
    output = io.BytesIO()
    image.save(output, fmt)
    data = word(RED)
    data = changed(data, {media(data, RED): output.getvalue()})
    assert listed(data, "docx")[0][0]["format"] == {"JPEG": "jpg"}.get(fmt, fmt.lower())
    with held(data) as source:
        red, green, blue = color_of(
            picture_page(source, "docx", 1, max_file_bytes=LIMIT)
        )
    assert red < 5 and green < 5 and blue > 250


@needs_bwrap
def test_a_damaged_picture_is_refused_and_the_next_one_still_read():
    noise = Image.frombytes("RGB", (200, 200), os.urandom(120000))
    output = io.BytesIO()
    noise.save(output, "PNG")
    data = word(RED, GREEN)
    data = changed(data, {media(data, RED): output.getvalue()[:5000]})
    assert len(listed(data, "docx")[0]) == 2
    with held(data) as source:
        with pytest.raises(StoragePolicyError) as error:
            picture_page(source, "docx", 1, max_file_bytes=LIMIT)
        assert error.value.status_code == 415
        page = picture_page(source, "docx", 2, max_file_bytes=LIMIT)
        assert color_of(page) == (0, 255, 0)


@needs_bwrap
@pytest.mark.parametrize("number", [0, 2, 1000, 1001, True, "1"])
def test_a_number_outside_the_list_is_not_found(number):
    with held(word(RED)) as source, pytest.raises(StoragePolicyError) as error:
        picture_page(source, "docx", number, max_file_bytes=LIMIT)
    assert (error.value.code, error.value.status_code) == ("picture_not_found", 422)


# --- limits and refusals --------------------------------------------------------------------------


def test_a_picture_over_the_size_bound_is_never_opened(monkeypatch):
    data = word(RED, GREEN)
    big = RED + bytes(len(GREEN) + 1 - len(RED) + 100)
    data = changed(data, {media(data, RED): big})
    monkeypatch.setattr(office_pictures, "MAX_PICTURE_BYTES", len(big) - 1)
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        found = list(office_pictures_worker.pictures(package, "docx"))
        assert found[0] is None and found[1][1] == GREEN
        monkeypatch.setattr(office_pictures, "MAX_PICTURE_BYTES", len(big))
        assert next(office_pictures_worker.pictures(package, "docx"))[1] == big


def test_a_raster_past_the_pixel_bound_is_unreadable(monkeypatch):
    from src.infrastructure import image_normalizer

    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", Image.MAX_IMAGE_PIXELS)
    monkeypatch.setattr(image_normalizer, "MAX_DECLARED_PIXELS", 200 * 150)
    assert office_pictures_worker.measure(RED) == ("png", 200, 150)
    monkeypatch.setattr(image_normalizer, "MAX_DECLARED_PIXELS", 200 * 150 - 1)
    assert office_pictures_worker.measure(RED) is None


def test_running_out_of_memory_is_a_limit_and_not_an_unreadable_picture(monkeypatch):
    def fail(*args, **options):
        raise MemoryError

    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", Image.MAX_IMAGE_PIXELS)
    monkeypatch.setattr(Image, "open", fail)
    with pytest.raises(MemoryError):
        office_pictures_worker.measure(RED)


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_a_file_that_is_not_what_its_suffix_says_is_refused(suffix):
    other = deck([RED]) if suffix == "docx" else word(RED)
    for data in (b"not a package", other):
        with held(data) as source:
            with pytest.raises(StoragePolicyError) as error:
                list_pictures(source, suffix, max_file_bytes=LIMIT)
            assert error.value.code == f"invalid_{suffix}_content"
            with pytest.raises(StoragePolicyError) as error:
                picture_page(source, suffix, 1, max_file_bytes=LIMIT)
            assert error.value.code == f"invalid_{suffix}_content"


@needs_bwrap
def test_the_size_bound_is_the_callers():
    small = DEFAULT_POLICY.chunk_bytes
    data = word(RED) + bytes(small)
    with held(data) as source, pytest.raises(StoragePolicyError) as error:
        list_pictures(source, "docx", max_file_bytes=small)
    assert (error.value.code, error.value.status_code) == ("docx_limits_exceeded", 413)


def test_another_suffix_is_refused_before_the_sandbox(monkeypatch):
    monkeypatch.setattr(office_pictures, "run_sandbox", None)
    with held(b"%PDF") as source, pytest.raises(StoragePolicyError) as error:
        list_pictures(source, "pdf", max_file_bytes=LIMIT)
    assert error.value.code == "unsupported_file_type"


# --- the host's side of the worker ------------------------------------------------------------------


def answering(monkeypatch, reply=b"", returncode=0, raised=None):
    """Replace the sandbox by one that writes a reply, fails or is interrupted."""

    def run(command, *, stdout, stdin, **options):
        stdin.read(3)
        if raised is not None:
            raise raised
        stdout.write(reply)
        stdout.flush()
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr(office_pictures, "run_sandbox", run)


ITEM = dict(
    n=1,
    place=None,
    width=200,
    height=150,
    format="png",
    digest="a" * 64,
    hidden=False,
)


@pytest.mark.parametrize(
    "suffix, reply",
    [
        ("docx", b""),
        ("docx", b"[]"),
        ("docx", b'{"error":"/etc/passwd"}'),
        ("docx", b'{"error":["x"]}'),
        ("docx", {"pictures": [], "unreadable": -1}),
        ("docx", {"pictures": [ITEM]}),
        ("docx", {"pictures": [{**ITEM, "n": 2}], "unreadable": 0}),
        ("docx", {"pictures": [{**ITEM, "width": 119}], "unreadable": 0}),
        ("docx", {"pictures": [{**ITEM, "format": "svg"}], "unreadable": 0}),
        ("docx", {"pictures": [{**ITEM, "digest": "../x"}], "unreadable": 0}),
        ("docx", {"pictures": [{**ITEM, "hidden": "no"}], "unreadable": 0}),
        ("docx", {"pictures": [{**ITEM, "place": {"slide": 1}}], "unreadable": 0}),
        ("pptx", {"pictures": [ITEM], "unreadable": 0}),
        ("pptx", {"pictures": [{**ITEM, "place": {"slide": "1"}}], "unreadable": 0}),
        ("xlsx", {"pictures": [{**ITEM, "place": {"slide": 1}}], "unreadable": 0}),
        ("xlsx", {"pictures": [{**ITEM, "place": {}}], "unreadable": 0}),
        ("docx", b" " * MAX_LIST_BYTES + b'{"pictures":[],"unreadable":0}'),
    ],
)
def test_a_list_that_is_not_as_agreed_fails_closed(monkeypatch, suffix, reply):
    answering(
        monkeypatch, reply if isinstance(reply, bytes) else json.dumps(reply).encode()
    )
    with held(b"x") as source, pytest.raises(StoragePolicyError) as error:
        list_pictures(source, suffix, max_file_bytes=LIMIT)
    assert error.value.code == f"{suffix}_processing_unavailable"


@pytest.mark.parametrize(
    "header, data",
    [
        ({"bytes": 3}, b"four"),
        ({"bytes": 0}, b""),
        ({"bytes": 4, "more": 1}, b"four"),
        ({"error": "other"}, b""),
    ],
)
def test_a_picture_that_is_not_as_agreed_fails_closed(monkeypatch, header, data):
    answering(monkeypatch, data + office_pictures_worker.trailer(header))
    monkeypatch.setattr(office_pictures, "normalize_image", None)
    with held(b"x") as source, pytest.raises(StoragePolicyError) as error:
        picture_page(source, "docx", 1, max_file_bytes=LIMIT)
    assert error.value.code == "docx_processing_unavailable"


@pytest.mark.parametrize(
    "failure, code, status",
    [
        (dict(returncode=1), "docx_processing_unavailable", 503),
        (dict(raised=OSError()), "docx_processing_unavailable", 503),
        (
            dict(raised=subprocess.TimeoutExpired("x", 1)),
            "docx_processing_timeout",
            413,
        ),
    ],
)
def test_a_worker_that_fails_gives_a_finite_code(monkeypatch, failure, code, status):
    answering(monkeypatch, **failure)
    with held(b"whole") as source:
        for call in (
            lambda: list_pictures(source, "docx", max_file_bytes=LIMIT),
            lambda: picture_page(source, "docx", 1, max_file_bytes=LIMIT),
        ):
            with pytest.raises(StoragePolicyError) as error:
                call()
            assert (error.value.code, error.value.status_code) == (code, status)
            assert source.read() == b"whole"


def test_an_interrupted_read_leaves_the_file_ready_for_the_next_one(monkeypatch):
    answering(monkeypatch, raised=KeyboardInterrupt())
    with held(b"whole") as source:
        with pytest.raises(KeyboardInterrupt):
            picture_page(source, "docx", 1, max_file_bytes=LIMIT)
        assert source.read() == b"whole"


@needs_bwrap
def test_the_audit_lines_carry_counts_only(caplog):
    caplog.set_level("INFO")
    data = book({"Lương bí mật": [("B2", RED)]})
    with held(data) as source:
        list_pictures(source, "xlsx", max_file_bytes=LIMIT)
        picture_page(source, "xlsx", 1, max_file_bytes=LIMIT)
    assert "office_pictures_listed suffix=xlsx pictures=1 unreadable=0" in caplog.text
    assert "office_picture_prepared suffix=xlsx number=1" in caplog.text
    assert "bí mật" not in caplog.text and sha(RED)[0] not in caplog.text


@needs_bwrap
def test_a_picture_near_the_size_bound_passes_through_the_worker():
    side = 2550
    output = io.BytesIO()
    noise = Image.frombytes("RGB", (side, side), os.urandom(side * side * 3))
    noise.save(output, "PNG", compress_level=0)
    data = output.getvalue()
    assert MAX_PICTURE_BYTES - 2 * 1024 * 1024 < len(data) <= MAX_PICTURE_BYTES
    with held(word(data)) as source:
        assert (
            list_pictures(source, "docx", max_file_bytes=LIMIT)[0][0]["width"] == side
        )
        assert picture_page(source, "docx", 1, max_file_bytes=LIMIT)["image_base64"]


@needs_bwrap
def test_only_the_bytes_of_the_picture_reach_the_normalizer(monkeypatch):
    """The worker's trailer is cut off, so what is rendered has the listed digest."""
    seen = []

    def normalize(source, output):
        source.seek(0)
        seen.append(source.read())
        raise StoragePolicyError("image_too_large", 413)

    monkeypatch.setattr(office_pictures, "normalize_image", normalize)
    with held(word(RED)) as source, pytest.raises(StoragePolicyError):
        picture_page(source, "docx", 1, max_file_bytes=LIMIT)
    assert seen == [RED]
