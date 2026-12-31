"""Exercise the output checks of the creation sandbox against hostile packages, PDFs and text (ADR-202 D9)."""

import io
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook
from pypdf import PdfWriter
from pypdf.annotations import Link
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from src.infrastructure import office_output_checks as checks
from src.infrastructure.office_create_worker import HTML_STYLE
from src.infrastructure.office_output_checks import OutputRejected

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx_package():
    """Return a minimal python-docx document."""
    document = Document()
    document.add_paragraph("Xin chào")
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def xlsx_package(formula=None):
    """Return an openpyxl workbook with relative targets, optionally with one formula."""
    workbook = Workbook()
    workbook.active.title = "Data"
    workbook.active["A1"] = 1
    if formula is not None:
        workbook.active["A2"] = formula
    output = io.BytesIO()
    workbook.save(output)
    return checks.normalize_targets(output.getvalue())


def rewrite(data, changes=None, extra=None):
    """Return the package with some members replaced by a function of their text, or added."""
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for item in source.infolist():
            raw = source.read(item)
            if changes and item.filename in changes:
                raw = changes[item.filename](raw.decode()).encode()
            target.writestr(item.filename, raw)
        for name, raw in (extra or {}).items():
            target.writestr(name, raw)
    return output.getvalue()


def body(xml):
    """Return a replacement for word/document.xml that inserts xml at the start of the body."""
    return lambda text: text.replace("<w:body>", "<w:body>" + xml, 1)


def rejected(function, *arguments):
    """Return the finite refusal code."""
    with pytest.raises(OutputRejected) as error:
        function(*arguments)
    return error.value.code


def test_clean_docx_and_xlsx_pass():
    """Packages written by the builders' libraries pass and report counts."""
    assert checks.verify_docx_output(docx_package())["paragraphs"] == 1
    report = checks.verify_xlsx_output(xlsx_package("=SUM(A1:A1)"))
    assert report["sheets"] == 1 and report["formulas"] == 1


@pytest.mark.parametrize(
    "mutation",
    [
        dict(extra={"word/vbaProject.bin": b"x"}),
        dict(extra={"word/embeddings/oleObject1.bin": b"x"}),
        dict(extra={"word/activeX/activeX1.xml": b"<x/>"}),
        dict(changes={"word/document.xml": body('<w:altChunk r:id="rId99"/>')}),
        dict(changes={"word/document.xml": body("<w:object/>")}),
        dict(
            changes={
                "word/document.xml": body(
                    '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                    "<w:r><w:instrText>INCLUDE</w:instrText></w:r>"
                    '<w:r><w:instrText>TEXT "https://evil"</w:instrText></w:r>'
                    '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
                )
            }
        ),
        dict(
            changes={
                "word/document.xml": body(
                    '<w:p><w:fldSimple w:instr="DDEAUTO cmd /c calc"/></w:p>'
                )
            }
        ),
        dict(
            changes={
                "word/_rels/document.xml.rels": lambda text: text.replace(
                    "</Relationships>",
                    '<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/'
                    'officeDocument/2006/relationships/image" Target="https://evil/x.png" '
                    'TargetMode="External"/></Relationships>',
                )
            }
        ),
        dict(
            changes={
                "word/_rels/document.xml.rels": lambda text: text.replace(
                    "</Relationships>",
                    '<Relationship Id="rId98" Type="http://schemas.openxmlformats.org/'
                    'officeDocument/2006/relationships/attachedTemplate" '
                    'Target="settings.xml"/></Relationships>',
                )
            }
        ),
        dict(
            changes={
                "[Content_Types].xml": lambda text: text.replace(
                    "document.main+xml", "document.macroEnabled.main+xml"
                )
            }
        ),
        dict(
            changes={
                "word/_rels/document.xml.rels": lambda text: text.replace(
                    'Target="styles.xml"', 'Target="/word/styles.xml"'
                )
            }
        ),
    ],
)
def test_hostile_docx_is_refused(mutation):
    """Macros, embeddings, ActiveX, altChunk, objects, dangerous fields, external or template relations are refused."""
    data = rewrite(docx_package(), **mutation)
    assert rejected(checks.verify_docx_output, data) == "output_rejected"


def test_allowed_page_field_passes():
    """A PAGE field split over runs is allowed."""
    data = rewrite(
        docx_package(),
        changes={
            "word/document.xml": body(
                '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                "<w:r><w:instrText> PA</w:instrText></w:r>"
                "<w:r><w:instrText>GE </w:instrText></w:r>"
                '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                '<w:r><w:t>1</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
            )
        },
    )
    assert checks.verify_docx_output(data)["paragraphs"] == 2


def field(instruction, inner="", separate=True):
    """Return one complex field run sequence, optionally with a nested field before its separate."""
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f"<w:r><w:instrText>{instruction}</w:instrText></w:r>"
        + inner
        + ('<w:r><w:fldChar w:fldCharType="separate"/></w:r>' if separate else "")
        + '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )


def test_nested_fields_are_each_checked():
    """An inner allowed field never hides the outer field's instruction from the allowlist."""
    hostile = field('INCLUDEPICTURE "https://x/a.png" \\d ', field("PAGE"))
    data = rewrite(
        docx_package(), changes={"word/document.xml": body(f"<w:p>{hostile}</w:p>")}
    )
    assert rejected(checks.verify_docx_output, data) == "output_rejected"
    hidden = field("PAGE", field('INCLUDETEXT "x"', separate=False))
    data = rewrite(
        docx_package(), changes={"word/document.xml": body(f"<w:p>{hidden}</w:p>")}
    )
    assert rejected(checks.verify_docx_output, data) == "output_rejected"
    allowed = field("PAGE", field("NUMPAGES"))
    data = rewrite(
        docx_package(), changes={"word/document.xml": body(f"<w:p>{allowed}</w:p>")}
    )
    assert checks.verify_docx_output(data)["paragraphs"] == 2


def test_unbalanced_fields_are_refused():
    """A stray separate or end, or a field left open, is refused."""
    for xml in (
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>',
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        "<w:r><w:instrText>PAGE</w:instrText></w:r>",
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        "<w:r><w:instrText>PAGE</w:instrText></w:r>"
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        "<w:r><w:instrText>INCLUDETEXT</w:instrText></w:r>"
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>',
    ):
        data = rewrite(
            docx_package(), changes={"word/document.xml": body(f"<w:p>{xml}</w:p>")}
        )
        assert rejected(checks.verify_docx_output, data) == "output_rejected"


@pytest.mark.parametrize(
    "formula",
    ['=WEBSERVICE("https://evil")', '=HYPERLINK("https://evil")', "=[1]Data!A1"],
)
def test_xlsx_with_forbidden_formula_is_refused(formula):
    """Every stored formula passes the plan allowlist again, whatever wrote the workbook."""
    assert (
        rejected(checks.verify_xlsx_output, xlsx_package(formula))
        == "output_formula_refused"
    )


def test_xlsx_links_and_connections_are_refused():
    """External links, data connections and hyperlink elements are refused."""
    data = xlsx_package()
    linked = rewrite(data, extra={"xl/externalLinks/externalLink1.xml": b"<x/>"})
    assert rejected(checks.verify_xlsx_output, linked) == "output_rejected"
    connected = rewrite(data, extra={"xl/connections.xml": b"<x/>"})
    assert rejected(checks.verify_xlsx_output, connected) == "output_rejected"
    hyperlinked = rewrite(
        data,
        changes={
            "xl/worksheets/sheet1.xml": lambda text: text.replace(
                "</worksheet>",
                '<hyperlinks><hyperlink ref="A1"/></hyperlinks></worksheet>',
            )
        },
    )
    assert rejected(checks.verify_xlsx_output, hyperlinked) == "output_rejected"
    named = rewrite(
        data,
        changes={
            "xl/workbook.xml": lambda text: text.replace(
                "</workbook>",
                '<definedNames><definedName name="x">WEBSERVICE("https://e")</definedName>'
                "</definedNames></workbook>",
            )
        },
    )
    assert rejected(checks.verify_xlsx_output, named) == "output_formula_refused"


def test_normalize_targets_makes_openpyxl_packages_relative():
    """Absolute targets become relative; nothing else changes, and a clean package is returned as is."""
    workbook = Workbook()
    output = io.BytesIO()
    workbook.save(output)
    raw = output.getvalue()
    with zipfile.ZipFile(io.BytesIO(raw)) as package:
        before = package.read("xl/_rels/workbook.xml.rels").decode()
    assert 'Target="/xl/worksheets/sheet1.xml"' in before
    fixed = checks.normalize_targets(raw)
    with zipfile.ZipFile(io.BytesIO(fixed)) as package:
        after = package.read("xl/_rels/workbook.xml.rels").decode()
        names = package.namelist()
    assert 'Target="worksheets/sheet1.xml"' in after and 'Target="/' not in after
    assert names[0] == "[Content_Types].xml"
    assert checks.normalize_targets(fixed) == fixed


def test_unsafe_packages_are_refused():
    """Traversal names, non-ZIP bytes and oversized member counts are refused."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as package:
        package.writestr("../evil.xml", b"<x/>")
    assert rejected(checks.read_package, output.getvalue()) == "output_rejected"
    assert rejected(checks.read_package, b"not a zip") == "output_rejected"
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as package:
        for index in range(checks.MAX_PARTS + 1):
            package.writestr(f"p{index}.xml", b"<x/>")
    assert rejected(checks.read_package, output.getvalue()) == "output_limits_exceeded"


def pdf_bytes(action=None):
    """Return a one-page PDF, optionally with a script or a link."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    if action == "js":
        writer.root_object[NameObject("/OpenAction")] = DictionaryObject(
            {
                NameObject("/S"): NameObject("/JavaScript"),
                NameObject("/JS"): TextStringObject("app.alert(1)"),
            }
        )
    if action == "link":
        writer.add_annotation(0, Link(rect=(0, 0, 50, 50), url="https://evil.example"))
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def test_pdf_checks():
    """A plain PDF passes; scripts and links are refused, as are non-PDF bytes."""
    assert checks.verify_pdf_output(pdf_bytes()) == dict(pages=1)
    assert rejected(checks.verify_pdf_output, pdf_bytes("js")) == "output_rejected"
    assert rejected(checks.verify_pdf_output, pdf_bytes("link")) == "output_rejected"
    assert rejected(checks.verify_pdf_output, b"PK\x03\x04") == "output_rejected"


def annotated_pdf(annotation):
    """Return a one-page PDF whose page carries one raw annotation dictionary."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.add_annotation(0, annotation)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def link_with_action(action):
    """Return a link annotation whose /A is the given action dictionary."""
    return DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): ArrayObject(
                [NumberObject(0)] * 2 + [NumberObject(50)] * 2
            ),
            NameObject("/A"): DictionaryObject(action),
        }
    )


def name(value):
    """Return a PDF name object."""
    return NameObject(value)


HOSTILE_PDF_ANNOTATIONS = {
    "launch": lambda: link_with_action(
        {name("/S"): name("/Launch"), name("/F"): TextStringObject("calc.exe")}
    ),
    "gotor": lambda: link_with_action(
        {name("/S"): name("/GoToR"), name("/F"): TextStringObject("x.pdf")}
    ),
    "submit": lambda: link_with_action(
        {name("/S"): name("/SubmitForm"), name("/Flags"): NumberObject(0)}
    ),
    "hide": lambda: link_with_action({name("/S"): name("/Hide")}),
    "named": lambda: link_with_action(
        {name("/S"): name("/Named"), name("/N"): name("/Print")}
    ),
    "next_launch": lambda: link_with_action(
        {
            name("/S"): name("/GoTo"),
            name("/D"): ArrayObject([NumberObject(0), name("/Fit")]),
            name("/Next"): DictionaryObject({name("/S"): name("/Launch")}),
        }
    ),
    "attachment": lambda: DictionaryObject(
        {
            name("/Type"): name("/Annot"),
            name("/Subtype"): name("/FileAttachment"),
            name("/Rect"): ArrayObject([NumberObject(0)] * 2 + [NumberObject(10)] * 2),
            name("/Name"): name("/PushPin"),
        }
    ),
    "screen": lambda: DictionaryObject(
        {
            name("/Type"): name("/Annot"),
            name("/Subtype"): name("/Screen"),
            name("/Rect"): ArrayObject([NumberObject(0)] * 2 + [NumberObject(10)] * 2),
        }
    ),
}


def embedded_attachment_pdf():
    """Return a PDF whose file-attachment annotation embeds a file through /FS and /EF."""
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    stream = DecodedStreamObject()
    stream.set_data(b"MZ")
    annotation = DictionaryObject(
        {
            name("/Type"): name("/Annot"),
            name("/Subtype"): name("/Text"),
            name("/Rect"): ArrayObject([NumberObject(0)] * 2 + [NumberObject(10)] * 2),
            name("/FS"): DictionaryObject(
                {
                    name("/Type"): name("/Filespec"),
                    name("/F"): TextStringObject("invoice.exe"),
                    name("/EF"): DictionaryObject(
                        {name("/F"): writer._add_object(stream)}
                    ),
                }
            ),
        }
    )
    writer.add_annotation(0, annotation)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("kind", sorted(HOSTILE_PDF_ANNOTATIONS))
def test_pdf_actions_and_attachments_are_refused(kind):
    """Launch, remote GoTo, form, named and chained actions and media annotations are refused."""
    data = annotated_pdf(HOSTILE_PDF_ANNOTATIONS[kind]())
    assert rejected(checks.verify_pdf_output, data) == "output_rejected"


def test_pdf_embedded_file_is_refused():
    """A filespec with an embedded file never passes, whatever annotation carries it."""
    assert (
        rejected(checks.verify_pdf_output, embedded_attachment_pdf())
        == "output_rejected"
    )


def test_pdf_internal_goto_link_and_struct_attributes_pass():
    """A GoTo link inside the document is kept; a structure element's /A attributes are not actions."""
    internal = link_with_action(
        {
            name("/S"): name("/GoTo"),
            name("/D"): ArrayObject([NumberObject(0), name("/Fit")]),
        }
    )
    assert checks.verify_pdf_output(annotated_pdf(internal)) == dict(pages=1)
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    element = DictionaryObject(
        {
            name("/Type"): name("/StructElem"),
            name("/S"): name("/P"),
            name("/K"): NumberObject(0),
            name("/A"): DictionaryObject({name("/O"): name("/Layout")}),
        }
    )
    writer.root_object[name("/StructTreeRoot")] = DictionaryObject(
        {
            name("/Type"): name("/StructTreeRoot"),
            name("/K"): writer._add_object(element),
        }
    )
    output = io.BytesIO()
    writer.write(output)
    assert checks.verify_pdf_output(output.getvalue()) == dict(pages=1)


def test_text_checks():
    """Markdown without raw HTML, guarded CSV, strict JSON; control characters are refused."""
    assert checks.verify_markdown_output("# A\n\n```\n<b>\n```\n".encode())
    assert rejected(checks.verify_markdown_output, b"<script>x</script>")
    assert rejected(checks.verify_markdown_output, b"[x](javascript:alert(1))")
    assert rejected(checks.verify_markdown_output, b"```\nopen fence")
    assert rejected(checks.verify_markdown_output, b"bell\x07")
    assert checks.verify_csv_output("﻿a,-5\r\n'=1,2\r\n".encode()) == dict(rows=2)
    assert rejected(checks.verify_csv_output, b"a,=HYPERLINK(1)\r\n")
    assert rejected(checks.verify_csv_output, b"@SUM(1)\r\n")
    assert checks.verify_json_output(b'{"a": 1}')
    assert rejected(checks.verify_json_output, b'{"a": NaN}')
    assert rejected(checks.verify_json_output, b"")


@pytest.mark.parametrize(
    "hostile",
    [
        b"[click][x]\n\n[x]: javascript:alert(1)\n",
        b"> [x]: javascript:alert(1)\n",
        b"- [x]:\n  javascript:alert(1)\n",
        b"[a\nb]: javascript:alert(1)\n",
        b"[x]: https://example.org\n",
    ],
)
def test_markdown_reference_definitions_are_refused(hostile):
    """A link reference definition can carry any target, so the verifier refuses every one."""
    assert rejected(checks.verify_markdown_output, hostile) == "output_rejected"


def test_rendered_markdown_keeps_reference_labels_literal():
    """Plan text shaped like a reference definition is escaped and still passes the verifier."""
    from src.application.services.office_plan_contract import validate_plan
    from src.infrastructure.office_create_worker import render_markdown

    plan = validate_plan(
        "md",
        {
            "title": "t",
            "blocks": [
                {"type": "paragraph", "text": "[click][x]"},
                {"type": "paragraph", "text": "[x]: javascript:alert(1)"},
                {"type": "list", "ordered": False, "items": ["[y]:\njavascript:1"]},
                {"type": "paragraph", "text": "[ok](https://example.org) [n]: 1"},
            ],
        },
    )
    output = render_markdown(plan)
    text = output.decode()
    assert "\\[x]: javascript:alert(1)" in text and "- \\[y]:" in text
    assert "[ok](https://example.org) \\[n]: 1" in text
    assert checks.verify_markdown_output(output)


def page(body_html, style=HTML_STYLE):
    """Return an HTML page in the builder's shape."""
    return (
        '<!DOCTYPE html>\n<html lang="vi"><head><meta charset="utf-8">'
        f"<title>t</title><style>{style}</style></head><body>{body_html}</body></html>"
    ).encode()


@pytest.mark.parametrize(
    "hostile",
    [
        "<script>alert(1)</script>",
        '<p onclick="alert(1)">x</p>',
        '<img src="x">',
        '<a href="https://evil">x</a>',
        "<iframe></iframe>",
        "<!--[if IE]><script></script><![endif]-->",
        '<meta http-equiv="refresh" content="0;url=https://evil">',
        "<svg></svg>",
    ],
)
def test_html_outside_the_allowlist_is_refused(hostile):
    """Scripts, handlers, links, frames, comments and refreshes are refused."""
    assert checks.verify_html_output(page("<p>ok</p>"), HTML_STYLE)
    assert rejected(checks.verify_html_output, page(hostile), HTML_STYLE)


def test_html_with_another_stylesheet_is_refused():
    """Only the builder's fixed stylesheet may appear."""
    hostile = page("<p>x</p>", style="body{background:url(https://evil)}")
    assert rejected(checks.verify_html_output, hostile, HTML_STYLE)


@pytest.mark.parametrize(
    "hostile",
    [
        "<script>alert(1)</script>",
        '<a href="https://evil"><text x="0" y="0">x</text></a>',
        '<image href="https://evil/x.png"/>',
        '<rect x="0" y="0" width="1" height="1" onload="alert(1)"/>',
        '<rect x="0" y="0" width="1" height="1" style="fill:url(https://e)"/>',
        "<foreignObject><div>x</div></foreignObject>",
        '<use xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="#a"/>',
    ],
)
def test_svg_outside_the_allowlist_is_refused(hostile):
    """Scripts, links, images, handlers, styles and foreign content are refused."""
    head = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
    assert checks.verify_svg_output((head + "<title>t</title></svg>").encode())
    assert rejected(checks.verify_svg_output, (head + hostile + "</svg>").encode())
    doctype = '<!DOCTYPE svg [<!ENTITY x "y">]>' + head + "</svg>"
    assert rejected(checks.verify_svg_output, doctype.encode())


# --- ADR-222 §12.9: the open-mode frames are bounded before anything is parsed ---------------


def frames(*lengths, bodies=None, count=None):
    import struct

    from src.infrastructure.office_create_worker import FRAME_MAGIC

    head = FRAME_MAGIC + bytes([len(lengths) if count is None else count])
    table = struct.pack(f"<{len(lengths)}Q", *lengths)
    return io.BytesIO(head + table + (bodies or b""))


def test_caps_before_parse(monkeypatch):
    import sys

    from src.infrastructure import office_create_worker as worker

    # Declared sizes over the caps are refused before a body is read.
    with pytest.raises(OutputRejected) as refused:
        worker.read_frames(frames(worker.MAX_SOURCE_BYTES + 1))
    assert refused.value.code == "output_limits_exceeded"
    with pytest.raises(OutputRejected) as refused:
        worker.read_frames(frames(10, worker.MAX_FRAME_BYTES))
    assert refused.value.code == "output_limits_exceeded"
    for stream in (
        frames(3, bodies=b"ab"),
        frames(2, bodies=b"abc"),
        frames(1, 0, bodies=b"a"),
        frames(count=0),
        frames(
            *[1] * (worker.MAX_COMPARE_INPUTS + 2),
            bodies=b"a" * (worker.MAX_COMPARE_INPUTS + 2),
        ),
        io.BytesIO(b"PK\x03\x04"),
    ):
        with pytest.raises(OutputRejected):
            worker.read_frames(stream)
    assert worker.read_frames(frames(2, 1, bodies=b"abc")) == (b"ab", [b"c"])
    # The open mode exists for docx, xlsx and pptx only.
    outputs = []
    for argv in (
        ["worker", "verify", "pdf", "open"],
        ["worker", "verify", "docx", "other"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        outputs.append(worker.verify_main())
    assert outputs == [b'{"error":"output_rejected"}'] * 2


def test_same_content_compares_canonical_parts_without_doc_props():
    from src.infrastructure.office_create_worker import comparable_parts, same_content

    original = docx_package()
    document = Document(io.BytesIO(original))
    document.core_properties.author = "khác"
    rewritten = io.BytesIO()
    document.save(rewritten)
    assert same_content(rewritten.getvalue(), [original])
    document.add_paragraph("thêm")
    changed = io.BytesIO()
    document.save(changed)
    assert not same_content(changed.getvalue(), [original])
    assert not same_content(original, [])
    assert comparable_parts(b"not a zip") is None
    assert not same_content(original, [b"not a zip"])
    assert all(not name.startswith("docProps/") for name in comparable_parts(original))
