"""Office text keeps text boxes once, table columns aligned, and range errors finite."""

import io
import zipfile
from uuid import uuid4

import pytest

from apps.harness.office_text import docx_sections, pptx_sections
from src.application.services.harness_file_tools import FileToolError, HarnessFileTools
from src.infrastructure.docx_content import inspect_document, parse_xml
from src.infrastructure.pptx_content import read_presentation
from tests.office_builders import docx_bytes, pptx_bytes

MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
# A Word text box: a DrawingML choice and a VML fallback, both holding the same paragraph.
TEXT_BOX = (
    "<w:p><w:r><w:t>Before box</w:t></w:r><w:r>"
    f'<mc:AlternateContent xmlns:mc="{MC}">'
    '<mc:Choice Requires="wps"><w:drawing>'
    '<wp:anchor xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
    '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
    '<a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
    '<wps:wsp xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape">'
    "<wps:txbx><w:txbxContent><w:p><w:r><w:t>Tong: 500000</w:t></w:r></w:p>"
    "</w:txbxContent></wps:txbx></wps:wsp></a:graphicData></a:graphic></wp:anchor>"
    "</w:drawing></mc:Choice>"
    '<mc:Fallback><w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml"><v:textbox>'
    "<w:txbxContent><w:p><w:r><w:t>Tong: 500000</w:t></w:r></w:p></w:txbxContent>"
    "</v:textbox></v:shape></w:pict></mc:Fallback>"
    "</mc:AlternateContent></w:r></w:p>"
)


def view_of(data):
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return inspect_document(package, parse_xml(package.read("word/document.xml")))


def with_body(data, xml):
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for item in source.infolist():
            body = source.read(item.filename)
            if item.filename == "word/document.xml":
                body = body.replace(b"<w:sectPr", xml.encode() + b"<w:sectPr", 1)
            target.writestr(item, body)
    return out.getvalue()


def test_a_text_box_is_read_once():
    view = view_of(with_body(docx_bytes(["Intro"]), TEXT_BOX))
    lines = docx_sections(view)[0][2]
    assert lines == ["Intro", "Before box", "Tong: 500000"]
    # Paragraph numbering is unchanged (edit plans address paragraphs by position); the
    # fallback copy keeps its number but shows no text and is never editable.
    fallback = view["paragraphs"][-1]
    assert (fallback["text"], fallback["editable"], fallback["runs"]) == ("", False, [])
    assert len(view["paragraphs"]) == 4
    # The Choice copy has a Fallback twin, so it is never offered for editing either.
    assert view["paragraphs"][2]["editable"] is False


def rewrite(data, paragraph_id):
    import hashlib

    from src.infrastructure.docx_content import rewrite_document

    with zipfile.ZipFile(io.BytesIO(data)) as package:
        root = parse_xml(package.read("word/document.xml"))
        return rewrite_document(
            package,
            root,
            {
                "source_sha256": hashlib.sha256(data).hexdigest(),
                "edits": [
                    {
                        "paragraph_id": paragraph_id,
                        "run_index": 1,
                        "text": "Tong: 900000",
                    }
                ],
            },
        )


@pytest.mark.parametrize("paragraph_id", [3, 4])
def test_neither_copy_of_a_text_box_with_a_fallback_is_edited(paragraph_id):
    from src.application.services.file_storage_policy import StoragePolicyError

    data = with_body(docx_bytes(["Intro"]), TEXT_BOX)
    with pytest.raises(StoragePolicyError) as error:
        rewrite(data, paragraph_id)
    assert error.value.code == "unsupported_docx_edit"


def test_text_only_in_a_fallback_is_kept():
    # A Choice drawing without text beside a VML text box: the Fallback is the only text.
    xml = TEXT_BOX.replace(
        "<wps:txbx><w:txbxContent><w:p><w:r><w:t>Tong: 500000</w:t></w:r></w:p>"
        "</w:txbxContent></wps:txbx>",
        "",
    ).replace("Tong: 500000", "Only in fallback")
    lines = docx_sections(view_of(with_body(docx_bytes(["Intro"]), xml)))[0][2]
    assert lines == ["Intro", "Before box", "Only in fallback"]


def test_a_symbol_run_keeps_its_fallback_character():
    run = (
        f'<w:p><w:r><w:t>Vui </w:t></w:r><w:r><mc:AlternateContent xmlns:mc="{MC}">'
        '<mc:Choice Requires="w16se"><w16se:symEx '
        'xmlns:w16se="http://schemas.microsoft.com/office/word/2015/wordml/symex" '
        'w16se:font="Segoe UI Emoji" w16se:char="1F600"/></mc:Choice>'
        "<mc:Fallback><w:t>\U0001f600</w:t></mc:Fallback></mc:AlternateContent></w:r></w:p>"
    )
    lines = docx_sections(view_of(with_body(docx_bytes(["Intro"]), run)))[0][2]
    assert lines == ["Intro", "Vui \U0001f600"]


def test_a_table_inside_a_text_box_is_read_once():
    table = (
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc></w:tr></w:tbl><w:p/>"
    )
    box = "<w:p><w:r><w:t>Tong: 500000</w:t></w:r></w:p>"
    view = view_of(with_body(docx_bytes(["Intro"]), TEXT_BOX.replace(box, table)))
    assert len(view["tables"]) == 1
    assert docx_sections(view)[0][2] == ["Intro", "Before box", "| A | B |"]


def test_a_row_starting_later_in_the_grid_keeps_its_columns():
    def tc(text):
        return f"<w:tc><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>"

    rows = (
        "<w:tr>" + tc("H1") + tc("H2") + tc("H3") + "</w:tr>"
        '<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr>'
        + tc("b2")
        + tc("b3")
        + "</w:tr>"
    )
    grid = "<w:tblGrid><w:gridCol/><w:gridCol/><w:gridCol/></w:tblGrid>"
    view = view_of(with_body(docx_bytes(["Intro"]), f"<w:tbl>{grid}{rows}</w:tbl>"))
    assert docx_sections(view)[0][2] == [
        "Intro",
        "| H1 | H2 | H3 |",
        "|  | b2 | b3 |",
    ]


@pytest.mark.parametrize("raw", ["abc", "0", "20000"])
def test_malformed_grid_spans_are_clamped(raw):
    cell = (
        f'<w:tc><w:tcPr><w:gridSpan w:val="{raw}"/></w:tcPr>'
        "<w:p><w:r><w:t>x</w:t></w:r></w:p></w:tc>"
    )
    view = view_of(
        with_body(docx_bytes(["Intro"]), f"<w:tbl><w:tr>{cell}</w:tr></w:tbl>")
    )
    assert 1 <= view["tables"][0]["cells"][0]["grid_span"] <= 10000


def test_a_horizontally_merged_cell_keeps_the_next_cell_under_its_header():
    from docx import Document

    document = Document()
    table = document.add_table(rows=3, cols=3)
    for column, text in enumerate(["Muc", "Q1", "Q2"]):
        table.cell(0, column).text = text
    for column, text in enumerate(["Ban hang", "100", "200"]):
        table.cell(1, column).text = text
    table.cell(2, 0).merge(table.cell(2, 1)).text = "Tong"
    table.cell(2, 2).text = "300"
    data = io.BytesIO()
    document.save(data)
    lines = docx_sections(view_of(data.getvalue()))[0][2]
    assert lines == [
        "| Muc | Q1 | Q2 |",
        "| Ban hang | 100 | 200 |",
        "| Tong |  | 300 |",
    ]


def cell(text):
    run = f"<a:r><a:t>{text}</a:t></a:r>" if text else ""
    return f"<a:tc><a:txBody><a:bodyPr/><a:p>{run}</a:p></a:txBody></a:tc>"


def test_a_slide_table_keeps_rows_and_empty_cells():
    rows = [
        ["Muc", "Q1", "Q2"],
        ["Ban hang", "", "200"],
        ["Chi phi", "50", "a|b"],
        ["", "", ""],
    ]
    table = "".join(
        '<a:tr h="0">' + "".join(map(cell, row)) + "</a:tr>" for row in rows
    )
    slide = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree>'
        "<p:sp><p:txBody><a:p><a:r><a:t>Bang doanh thu</a:t></a:r></a:p></p:txBody></p:sp>"
        "<p:graphicFrame><a:graphic>"
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
        f"<a:tbl>{table}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
        "</p:spTree></p:cSld></p:sld>"
    )
    data = pptx_bytes([["x"]], extra={"ppt/slides/slide1.xml": slide})
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        view = read_presentation(package)
    assert pptx_sections(view)[0][2] == [
        "Bang doanh thu",
        "| Muc | Q1 | Q2 |",
        "| Ban hang |  | 200 |",
        "| Chi phi | 50 | a\\|b |",
    ]


class Store:
    def __init__(self, name, body):
        self.row = {"id": str(uuid4()), "name": name, "sha256": "a" * 64}
        self.body = body

    def get(self, owner, identifier, kind):
        return self.row

    def list(self, owner, kind):
        return [self.row]

    def open(self, owner, identifier, kind):
        return None, io.BytesIO(self.body)


def test_a_pdf_range_past_the_extractor_limit_is_a_range_error(monkeypatch):
    monkeypatch.setattr(
        "src.infrastructure.file_verifier.verify_file", lambda *args, **kwargs: None
    )
    store = Store("doc.pdf", b"%PDF-1.4\n")
    with pytest.raises(FileToolError) as error:
        HarnessFileTools(store, uuid4()).read_range(
            store.row["id"], start=1001, end=1001
        )
    assert (error.value.code, error.value.status) == ("file_range_invalid", 422)


def slide_xml(body):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        f'xmlns:mc="{MC}"><p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:sld>'
    )


def slide_lines(body):
    data = pptx_bytes([["x"]], extra={"ppt/slides/slide1.xml": slide_xml(body)})
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return pptx_sections(read_presentation(package))[0][2]


def test_text_hidden_under_a_slide_table_merge_is_left_out():
    def tc(text, extra=""):
        return (
            f"<a:tc{extra}><a:txBody><a:bodyPr/><a:p><a:r><a:t>{text}</a:t></a:r>"
            "</a:p></a:txBody></a:tc>"
        )

    rows = (
        '<a:tr h="0">' + tc("Muc") + tc("Q1") + tc("Q2") + "</a:tr>"
        '<a:tr h="0">'
        + tc("Tong", ' gridSpan="2"')
        + tc("an", ' hMerge="1"')
        + tc("300")
        + "</a:tr>"
        '<a:tr h="0">' + tc("Nhom", ' rowSpan="2"') + tc("1") + tc("2") + "</a:tr>"
        '<a:tr h="0">' + tc("an", ' vMerge="1"') + tc("3") + tc("4") + "</a:tr>"
    )
    table = (
        '<p:graphicFrame><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/'
        f'drawingml/2006/table"><a:tbl>{rows}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
    )
    assert slide_lines(table) == [
        "| Muc | Q1 | Q2 |",
        "| Tong |  | 300 |",
        "| Nhom | 1 | 2 |",
        "|  | 3 | 4 |",
    ]


def test_slide_alternate_content_is_read_once():
    shape = (
        "<p:sp><p:txBody><a:p><a:r><a:t>Shared text</a:t></a:r></a:p></p:txBody></p:sp>"
    )
    body = (
        "<p:sp><p:txBody><a:p><a:r><a:t>Title</a:t></a:r></a:p></p:txBody></p:sp>"
        f'<mc:AlternateContent><mc:Choice Requires="p14">{shape}</mc:Choice>'
        f"<mc:Fallback>{shape}</mc:Fallback></mc:AlternateContent>"
    )
    assert slide_lines(body) == ["Title", "Shared text"]
