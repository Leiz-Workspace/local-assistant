"""Office files read with web links, chart data and unread pictures (ADR-202 D13)."""

import asyncio
import hashlib
import io
import os
import re
import tempfile
import zipfile
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import attachments, docx_edit_tool, edit_plan_tool, office_text
from apps.harness.attachments import READS, SOURCE_POLICY, office_reader
from apps.harness.service import HarnessError
from src.application.services import file_claim_guard
from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.infrastructure import file_verifier, office_output_checks
from src.infrastructure.docx_processor import process_docx
from src.infrastructure.file_content_verifier import detect_content
from src.infrastructure.file_verifier import verify_file
from src.infrastructure.generated_output import SNIFF_REASONS
from src.infrastructure.office_reading import read_arguments, read_policy
from src.infrastructure.pptx_processor import process_pptx
from src.infrastructure.xlsx_processor import process_xlsx
from tests.office_builders import docx_bytes, pptx_bytes, xlsx_bytes

ROOT = Path(__file__).resolve().parents[1]
MIB = 1024 * 1024
DOC = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
STRICT = "http://purl.oclc.org/ooxml/officeDocument/relationships/"
LINK = DOC + "hyperlink"
RELS = {
    "docx": "word/_rels/document.xml.rels",
    "pptx": "ppt/slides/_rels/slide1.xml.rels",
    "xlsx": "xl/worksheets/_rels/sheet1.xml.rels",
}
needs_bwrap = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)
needs_office = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap") or not os.path.exists("/usr/bin/libreoffice"),
    reason="needs /usr/bin/bwrap and /usr/bin/libreoffice",
)


def held(data):
    """An open anonymous file holding the bytes, as the upload route holds one."""
    source = tempfile.TemporaryFile()
    source.write(data)
    source.flush()
    source.seek(0)
    return source


def verdict(data, suffix, reading=True):
    """The media type of the bytes, or the code they are refused with."""
    with held(data) as source:
        try:
            return detect_content(source, suffix, SOURCE_POLICY, reading)
        except StoragePolicyError as error:
            return error.code


def changed(data, members):
    """Copy a package with members added, replaced (a value) or rewritten (a function)."""
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for name in source.namelist():
            body = source.read(name)
            change = members.get(name)
            target.writestr(name, change(body) if callable(change) else change or body)
        for name in members.keys() - set(source.namelist()):
            target.writestr(name, members[name])
    return output.getvalue()


@cache
def plain(suffix):
    """A small file of the suffix with one line of text."""
    if suffix == "docx":
        return docx_bytes(["Xem trang web"])
    if suffix == "pptx":
        return pptx_bytes([["Xem trang web"]])
    return xlsx_bytes({"So": [["Xem trang web"]]})


def related(suffix, target, kind=LINK, mode='TargetMode="External"', extra=None):
    """A file whose main content part has one more relationship, written as given."""
    entry = f'<Relationship Id="rLink" Type="{kind}" Target="{target}" {mode}/>'
    name = RELS[suffix]
    with zipfile.ZipFile(io.BytesIO(plain(suffix))) as package:
        found = package.read(name).decode() if name in package.namelist() else None
    rels = (
        found.replace("</Relationships>", entry + "</Relationships>")
        if found
        else '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        f'relationships">{entry}</Relationships>'
    )
    return changed(plain(suffix), {name: rels.encode(), **(extra or {})})


@cache
def noise_png(side, seed=1):
    """A PNG of random pixels: nearly as large as its raw data, so nothing compresses it."""
    import random

    from PIL import Image

    raw = random.Random(seed).randbytes(side * side * 3)
    output = io.BytesIO()
    Image.frombytes("RGB", (side, side), raw).save(output, "PNG", compress_level=0)
    return output.getvalue()


@cache
def deck(chart=True, pictures=0, link=None, text="Doanh thu quý 1"):
    """A python-pptx deck: a chart with its workbook, pictures and a linked title."""
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = text
    if link:
        run = slide.shapes.title.text_frame.paragraphs[0].runs[0]
        run.hyperlink.address = link
    if chart:
        data = CategoryChartData()
        data.categories = ["Tháng 1", "Tháng 2"]
        data.add_series("Doanh thu", (10, 20))
        box = (0, 0, Inches(4), Inches(3))
        slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, *box, data)
    for seed in range(pictures):
        slide.shapes.add_picture(io.BytesIO(noise_png(20, seed)), 0, 0)
    output = io.BytesIO()
    deck.save(output)
    return output.getvalue()


def book_name():
    """The workbook part python-pptx puts beside a chart."""
    with zipfile.ZipFile(io.BytesIO(deck())) as package:
        (name,) = [n for n in package.namelist() if "embeddings/" in n]
    return name


def chart_rels():
    """The relationships part of that chart."""
    with zipfile.ZipFile(io.BytesIO(deck())) as package:
        (name,) = [n for n in package.namelist() if n.startswith("ppt/charts/_rels/")]
    return name


# --- links ------------------------------------------------------------------------------------


@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
@pytest.mark.parametrize(
    "target",
    [
        "https://aevra.test/a?b=1&amp;c=2#d",
        "http://aevra.test",
        "Https://aevra.test/",
        "mailto:to-dan-pho@aevra.test?subject=H%E1%BB%8Fp",
    ],
    ids=["https", "http", "upper", "mail"],
)
def test_web_and_mail_links_are_accepted_for_reading_only(suffix, target):
    """The old rule refused all of these; the strict rule, for written files, still does."""
    data = related(suffix, target)
    assert "openxmlformats" in verdict(data, suffix)
    assert verdict(data, suffix, reading=False) == "office_external_link"


def test_a_strict_namespace_link_is_accepted():
    data = related("docx", "https://aevra.test/", kind=STRICT + "hyperlink")
    assert "openxmlformats" in verdict(data, "docx")


HARMLESS = {
    "phone": "tel:0900000000",
    "ftp": "ftp://aevra.test/a",
    "file": "file:///etc/passwd",
    "file-upper": "FILE://may-chu/chia-se/a.docx",
    "unc": r"\\may-chu\chia-se\a.docx",
    "unc-slash": "//may-chu/chia-se/a.docx",
    "drive": r"C:\Tai lieu\a.docx",
    "smb": "smb://aevra.test/a",
    "app": "ms-word:ofe|u|https://aevra.test/a.docx",
    "neighbour": "ban-khac.docx",
    "folder-up": "../khac/b%20c.pdf#trang2",
    "bad-host": "http://[::1",
    "spaced": " https://aevra.test/",
    "empty": "",
}
SCRIPTS = {
    "javascript": "javascript:alert(1)",
    "letter-entity": "&#106;avascript:alert(1)",
    "mixed-case": " JavaScript :alert(1)",
    "escaped": "java%73cript:alert(1)",
    "escaped-twice": "java%2573cript:alert(1)",
    "escaped-break": "java%0ascript:alert(1)",
    "tab-inside": "java&#9;script:alert(1)",
    "line-break": "ht&#10;tps://aevra.test/",
    "delete-character": "&#127;https://aevra.test/",
    "vbscript": "vbscript:x",
    "data": "data:text/html,x",
}


@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
@pytest.mark.parametrize("target", HARMLESS.values(), ids=HARMLESS)
def test_a_link_of_any_harmless_kind_is_read(suffix, target):
    """Nothing opens it, so a phone number or a network folder does not block the file."""
    data = related(suffix, target)
    assert "openxmlformats" in verdict(data, suffix)
    assert verdict(data, suffix, reading=False) == "office_external_link"


@pytest.mark.parametrize("target", SCRIPTS.values(), ids=SCRIPTS)
def test_a_script_link_stays_refused(target):
    assert verdict(related("docx", target), "docx") == "office_external_link"


@pytest.mark.parametrize(
    "kind",
    [
        DOC + "attachedTemplate",
        DOC + "image",
        DOC + "frame",
        DOC + "oleObject",
        DOC + "externalLinkPath",
        DOC + "subDocument",
        DOC + "video",
        DOC + "Hyperlink",
        DOC + "hyperlink ",
        DOC + "x/hyperlink",
        "hyperlink",
        "https://aevra.test/hyperlink",
        "",
    ],
    ids=lambda kind: kind.removeprefix(DOC) or "none",
)
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_an_external_part_that_is_no_hyperlink_stays_refused(suffix, kind):
    """A template, a picture or a frame from the web would be fetched by an Office program."""
    data = related(suffix, "https://aevra.test/a", kind=kind)
    assert verdict(data, suffix) == "office_external_link"


@pytest.mark.parametrize("mode", ["external", "EXTERNAL", "External ", ""])
def test_only_the_exact_external_mode_counts(mode):
    data = related("docx", "https://aevra.test/", mode=f'TargetMode="{mode}"')
    assert verdict(data, "docx") == "office_external_link"


def test_a_link_without_a_mode_is_a_missing_part():
    assert verdict(related("docx", "https://aevra.test/", mode=""), "docx") == (
        "invalid_file_content"
    )


def test_an_entity_in_a_target_is_refused():
    rels = (
        '<!DOCTYPE r [<!ENTITY h "https://aevra.test/">]><Relationships xmlns="http://'
        'schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" '
        f'Type="{LINK}" Target="&h;" TargetMode="External"/></Relationships>'
    )
    data = changed(plain("pptx"), {RELS["pptx"]: rels.encode()})
    with pytest.raises(Exception) as error:
        verdict(data, "pptx")
    assert "Forbidden" in type(error.value).__name__


def test_a_good_link_does_not_cover_a_bad_one_beside_it():
    data = related("docx", "https://aevra.test/")
    bad = (
        f'<Relationship Id="rBad" Type="{DOC}attachedTemplate" '
        'Target="https://aevra.test/t.dotm" TargetMode="External"/></Relationships>'
    )
    data = changed(
        data,
        {RELS["docx"]: lambda body: body.replace(b"</Relationships>", bad.encode())},
    )
    assert verdict(data, "docx") == "office_external_link"


def test_an_outside_part_may_not_hide_behind_a_harmless_target():
    """The type decides: a phone number is no excuse for a template or a picture."""
    for kind in ("attachedTemplate", "image", "oleObject"):
        for target in ("tel:0900000000", "ban-khac.docx"):
            data = related("docx", target, kind=DOC + kind)
            assert verdict(data, "docx") == "office_external_link"


# --- chart data and embedded parts ------------------------------------------------------------


def test_a_chart_workbook_is_accepted_for_reading_only():
    assert "presentationml" in verdict(deck(), "pptx")
    assert verdict(deck(), "pptx", reading=False) == "office_embedded_object"


def swap_type(old, new):
    """A change that gives one relationship another type."""
    return lambda body: body.replace(old.encode(), new.encode())


def hostile_embeddings():
    """(name, package) of every embedded part that is not a chart's own .xlsx data."""
    book = book_name()
    with zipfile.ZipFile(io.BytesIO(deck())) as package:
        workbook = package.read(book)
    package_link = f'<Relationship Id="rBook" Type="{DOC}package" Target="{{}}"/>'

    def also_from(rels, target):
        entry = package_link.format(target) + "</Relationships>"
        return {rels: lambda body: body.replace(b"</Relationships>", entry.encode())}

    return {
        "orphan": changed(deck(), {"ppt/embeddings/khac.xlsx": workbook}),
        "reached from a slide too": changed(
            deck(), also_from(RELS["pptx"], "../" + book.removeprefix("ppt/"))
        ),
        "reached from the slide only": related(
            "pptx",
            "../embeddings/a.xlsx",
            kind=DOC + "package",
            mode="",
            extra={"ppt/embeddings/a.xlsx": workbook},
        ),
        "an OLE relationship": changed(
            deck(),
            {
                chart_rels(): swap_type(
                    "relationships/package", "relationships/oleObject"
                )
            },
        ),
        "an OLE file named .xlsx": changed(
            deck(), {book: b"\xd0\xcf\x11\xe0" + b"\0" * 64}
        ),
        "text named .xlsx": changed(deck(), {book: b"khong phai so"}),
        "an OLE object": changed(
            plain("pptx"), {"ppt/embeddings/oleObject1.bin": b"\xd0\xcf\x11\xe0"}
        ),
        "a macro workbook": changed(deck(), {"ppt/embeddings/a.xlsm": workbook}),
        "a document": changed(deck(), {"ppt/embeddings/a.docx": workbook}),
        "a nested folder": changed(deck(), {"ppt/embeddings/x/a.xlsx": workbook}),
        "another root": changed(deck(), {"embeddings/a.xlsx": workbook}),
        "an ActiveX control": changed(
            plain("pptx"), {"ppt/activeX/activeX1.bin": b"x"}
        ),
    }


@pytest.mark.parametrize("name", sorted(hostile_embeddings()))
def test_every_other_embedded_part_stays_refused(name):
    assert verdict(hostile_embeddings()[name], "pptx") == "office_embedded_object"


def test_a_container_outside_the_chart_data_folder_stays_refused():
    with zipfile.ZipFile(io.BytesIO(deck())) as package:
        workbook = package.read(book_name())
    data = changed(deck(), {"ppt/media/a.bin": workbook})
    assert verdict(data, "pptx") == "invalid_file_content"


def test_chart_data_counts_toward_the_same_size_bounds():
    """A workbook that inflates past the ratio bound is refused before anything opens it."""
    bomb = b"PK\x03\x04" + b"\0" * (4 * MIB)
    assert verdict(changed(deck(), {book_name(): bomb}), "pptx") == "document_too_large"


@pytest.mark.parametrize("name", ["ppt/vbaProject.bin", "ppt/macrosheets/sheet1.xml"])
def test_a_macro_is_named_as_the_reason(name):
    data = changed(plain("pptx"), {name: b"<x/>"})
    assert verdict(data, "pptx") == "office_macro"
    assert verdict(data, "pptx", reading=False) == "office_macro"


def test_active_content_types_are_refused_with_their_reason():
    def typed(value):
        entry = f'<Override PartName="/ppt/x.bin" ContentType="{value}"/></Types>'
        return changed(
            plain("pptx"),
            {
                "ppt/x.bin": b"x",
                "[Content_Types].xml": lambda body: body.replace(
                    b"</Types>", entry.encode()
                ),
            },
        )

    assert verdict(typed("application/vnd.ms-office.vbaProject"), "pptx") == (
        "office_macro"
    )
    assert verdict(typed("application/vnd.ms-office.activeX"), "pptx") == (
        "office_embedded_object"
    )


# --- the sandboxed verifier and readers -------------------------------------------------------


@needs_bwrap
def test_the_sandboxed_verifier_is_strict_unless_the_caller_reads():
    """The codes cross the process boundary; the /files API and saved copies pass no flag."""
    linked = related("docx", "https://aevra.test/")
    for data, name, refusal in (
        (linked, "a.docx", "office_external_link"),
        (deck(), "a.pptx", "office_embedded_object"),
    ):
        with held(data) as source:
            assert "openxmlformats" in verify_file(source, name, reading=True)
            source.seek(0)
            with pytest.raises(StoragePolicyError) as error:
                verify_file(source, name)
            assert (error.value.code, error.value.status_code) == (refusal, 415)
    with held(changed(plain("docx"), {"word/vbaProject.bin": b"x"})) as source:
        with pytest.raises(StoragePolicyError) as error:
            verify_file(source, "a.docx", reading=True)
    assert error.value.code == "office_macro"


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_the_app_readers_return_the_text_of_a_linked_file(suffix):
    reader, render = office_reader(suffix)
    with held(related(suffix, "https://aevra.test/")) as source:
        sections = render(reader(source))
    assert "Xem trang web" in str(sections)


@needs_bwrap
def test_a_reader_without_the_flag_stays_strict():
    """The /files API passes no flag; its rewrites refuse a linked file too."""
    linked = related("docx", "https://aevra.test/")
    for process in (process_docx, process_xlsx, process_pptx):
        suffix = process.__name__[-4:]
        with held(related(suffix, "https://aevra.test/")) as source:
            with pytest.raises(StoragePolicyError) as error:
                process(source)
        assert error.value.code == f"invalid_{suffix}_content"
    plan = {
        "source_sha256": hashlib.sha256(linked).hexdigest(),
        "edits": [{"paragraph_id": 1, "run_index": 1, "text": "Khác"}],
    }
    with held(linked) as source:
        with pytest.raises(StoragePolicyError) as error:
            process_docx(source, "rewrite", plan)
        assert error.value.code == "invalid_docx_content"
        source.seek(0)
        assert process_docx(source, "rewrite", plan, reading=True).startswith(b"PK")
    for options in ({"reading": True}, {"max_file_bytes": 50 * MIB}):
        with held(related("xlsx", "https://aevra.test/")) as source:
            with pytest.raises(StoragePolicyError) as error:
                process_xlsx(source, "rewrite", {}, **options)
        assert error.value.code == "invalid_xlsx_operation"


@pytest.mark.parametrize(
    "size",
    [0, -1, True, "26214400", 65 * MIB, DEFAULT_POLICY.chunk_bytes - 1],
    ids=["zero", "negative", "bool", "text", "65-mib", "one-chunk"],
)
def test_a_reader_takes_only_a_bounded_size(size):
    with pytest.raises(StoragePolicyError) as error:
        read_arguments(size, True)
    assert error.value.code == "invalid_file_size"


def test_read_arguments_reach_the_worker_unchanged():
    assert read_arguments(None, False) == []
    assert read_policy([]) == (DEFAULT_POLICY, False)
    policy, reading = read_policy(read_arguments(50 * MIB, True))
    assert (policy.max_file_bytes, reading) == (50 * MIB, True)
    assert read_policy(read_arguments(50 * MIB, False))[1] is False
    assert read_policy(read_arguments(None, True))[0] == DEFAULT_POLICY
    for wrong in (["1", "strict"], ["1", "reading", "x"], ["x"]):
        with pytest.raises(ValueError):
            read_policy(wrong)


@cache
def big(suffix):
    """A ~45 MiB Word file or deck: five pictures of random pixels and one line of text."""
    pictures = [noise_png(1770, seed) for seed in range(5)]
    output = io.BytesIO()
    if suffix == "docx":
        from docx import Document
        from docx.shared import Cm

        document = Document()
        document.add_paragraph("Ảnh hiện trường")
        for picture in pictures:
            document.add_picture(io.BytesIO(picture), width=Cm(5))
        document.save(output)
    else:
        from pptx import Presentation

        document = Presentation()
        slide = document.slides.add_slide(document.slide_layouts[5])
        slide.shapes.title.text = "Ảnh hiện trường"
        for picture in pictures:
            slide.shapes.add_picture(io.BytesIO(picture), 0, 0)
        document.save(output)
    return output.getvalue()


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx"])
def test_a_45_mib_office_file_is_read_with_its_pictures_counted(suffix):
    """The old readers stopped at 25 MiB although the upload route accepted 50 MiB."""
    data = big(suffix)
    assert 44 * MIB < len(data) < 50 * MIB
    with held(data) as source:
        verify_file(source, f"a.{suffix}", policy=SOURCE_POLICY, reading=True)
        source.seek(0)
        reader, render = office_reader(suffix)
        view = reader(source)
        assert "Ảnh hiện trường" in str(render(view))
        assert view["pictures"] == 5
        source.seek(0)
        with pytest.raises(StoragePolicyError) as error:
            # The /files API passes no size of its own and keeps 25 MiB.
            (process_docx if suffix == "docx" else process_pptx)(source)
    assert error.value.code == f"{suffix}_limits_exceeded"


@needs_bwrap
def test_a_file_past_the_given_size_is_refused():
    data = plain("docx") + b"\0" * (DEFAULT_POLICY.chunk_bytes + 1)
    with held(data) as source:
        with pytest.raises(StoragePolicyError) as error:
            process_docx(source, max_file_bytes=DEFAULT_POLICY.chunk_bytes)
    assert error.value.code == "docx_limits_exceeded"


# --- pictures ---------------------------------------------------------------------------------


@cache
def pictured(suffix, count=2, text=True):
    """A file of the suffix showing ``count`` different pictures, the first one twice."""
    output = io.BytesIO()
    shown = [io.BytesIO(noise_png(20, seed)) for seed in (*range(count), 0)]
    if suffix == "docx":
        from docx import Document

        document = Document()
        if text:
            document.add_paragraph("Có chữ")
        for picture in shown:
            document.add_picture(picture)
        document.save(output)
        return output.getvalue()
    if suffix == "pptx":
        from pptx import Presentation

        document = Presentation()
        slide = document.slides.add_slide(document.slide_layouts[6])
        if text:
            slide.shapes.add_textbox(0, 0, 99999, 99999).text_frame.text = "Có chữ"
        for picture in shown:
            slide.shapes.add_picture(picture, 0, 0)
        document.save(output)
        return output.getvalue()
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image

    book = Workbook()
    if text:
        book.active["A1"] = "Có chữ"
    for seed, cell in zip(range(count), ("C3", "H3", "M3")):
        book.active.add_image(Image(io.BytesIO(noise_png(20, seed))), cell)
    book.save(output)
    return output.getvalue()


def extracted(data, suffix):
    """Run the attachment route's own Office extraction over bytes."""

    async def run():
        with held(data) as source:
            return await attachments.extract_office(source, f"a.{suffix}", suffix, "x")

    return asyncio.run(run())


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_the_header_says_how_many_pictures_were_not_read(suffix):
    _, content = extracted(pictured(suffix), suffix)
    head, _, body = content.partition("\n\n")
    assert "Phần nội dung của tệp có 2 hình chưa được đọc" in head
    assert "Có chữ" in body and "hình" not in body


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_a_file_without_pictures_keeps_its_header(suffix):
    assert "hình" not in extracted(plain(suffix), suffix)[1]


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_a_file_of_pictures_only_is_not_called_empty(suffix):
    with pytest.raises(HarnessError) as error:
        extracted(pictured(suffix, text=False), suffix)
    assert (error.value.code, error.value.status) == ("attachment_pictures_only", 422)


@needs_bwrap
def test_a_file_with_nothing_in_it_is_still_empty():
    with pytest.raises(HarnessError) as error:
        extracted(docx_bytes([""]), "docx")
    assert error.value.code == "attachment_empty"


@needs_bwrap
def test_an_svg_beside_its_png_is_one_picture():
    """PowerPoint stores both forms of one icon."""
    entry = (
        f'<Relationship Id="rSvg" Type="{DOC}image" Target="../media/a.svg"/>'
        "</Relationships>"
    )
    data = changed(
        pictured("pptx"),
        {
            "ppt/media/a.svg": b'<svg xmlns="http://www.w3.org/2000/svg"/>',
            RELS["pptx"]: lambda body: body.replace(
                b"</Relationships>", entry.encode()
            ),
        },
    )
    assert "của tệp có 2 hình" in extracted(data, "pptx")[1]


@needs_bwrap
def test_an_unmarked_view_has_no_picture_count():
    """The view of the /files API stays byte-identical."""
    with held(pictured("docx")) as source:
        assert "pictures" not in process_docx(source, **READS)
        source.seek(0)
        assert process_docx(source, mark_hidden=True, **READS)["pictures"] == 2


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx"])
def test_a_logo_of_the_page_frame_does_not_alarm(suffix):
    """A letterhead or slide layout picture is on every page and holds no content."""
    logo, output = io.BytesIO(noise_png(20, 5)), io.BytesIO()
    if suffix == "docx":
        from docx import Document

        document = Document()
        document.add_paragraph("Có chữ")
        section = document.sections[0]
        section.header.paragraphs[0].add_run().add_picture(logo)
        section.footer.paragraphs[0].add_run().add_picture(logo)
    else:
        from pptx import Presentation

        document = Presentation()
        layout = document.slide_layouts[5]
        _, key = layout.part.get_or_add_image_part(logo)
        assert layout.part.rels[key].reltype.endswith("/image")
        document.slides.add_slide(layout).shapes.title.text = "Có chữ"
    document.save(output)
    assert "/media/" in str(zipfile.ZipFile(output).namelist())
    _, content = extracted(output.getvalue(), suffix)
    assert "Có chữ" in content and "hình" not in content


def test_a_view_without_a_count_says_nothing():
    assert office_text.picture_total("view") == office_text.picture_total({}) == 0
    assert office_text.picture_note(0) == ""


@needs_bwrap
@pytest.mark.parametrize("suffix", ["docx", "pptx", "xlsx"])
def test_the_file_tools_say_it_too(suffix):
    """A kept file read again later: the agent's file.read_range and the /read reader."""
    from apps.harness import chat_tools
    from src.application.services.harness_file_tools import HarnessFileTools

    row = {"id": str(uuid4()), "name": f"a.{suffix}", "sha256": "0" * 64}
    store = SimpleNamespace(
        open=lambda owner, identifier, kind: (row, held(pictured(suffix)))
    )
    tools = HarnessFileTools(store, uuid4())
    tools._resolve = lambda reference: ("files", row)
    text = tools.read_range(row["id"]).text
    assert "Có chữ" in text and "[Phần nội dung của tệp có 2 hình chưa được đọc" in text
    found = chat_tools.read_stored(store, uuid4(), "files", row, 1, None, 8192)
    assert found["pictures"] == 2


@pytest.mark.asyncio
async def test_cancelling_the_read_waits_for_the_reader_and_returns_nothing(
    monkeypatch,
):
    import threading

    started, release, ended = threading.Event(), threading.Event(), threading.Event()

    def reader(source):
        started.set()
        release.wait(10)
        ended.set()
        return {"pictures": 3}

    monkeypatch.setitem(
        attachments.MARKED_READERS, "docx", (reader, lambda view: [(1, None, [])])
    )
    task = asyncio.create_task(
        attachments.extract_office(io.BytesIO(b"x"), "a.docx", "docx", "x")
    )
    await asyncio.to_thread(started.wait, 10)
    task.cancel()
    await asyncio.sleep(0)
    assert not ended.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ended.is_set()


# --- editing ----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suffix,data",
    [
        ("docx", plain("docx")),
        ("docx", related("docx", "https://aevra.test/")),
        ("xlsx", related("xlsx", "mailto:a@aevra.test")),
        ("pptx", deck()),
    ],
    ids=["plain", "word-link", "excel-link", "chart"],
)
async def test_an_edit_takes_a_linked_or_charted_file(monkeypatch, suffix, data):
    """What the copy keeps of them: tests/test_office_edit_keeps_parts.py."""
    monkeypatch.setattr("apps.harness.code_tool.read_input", lambda *_: data)
    chosen = SimpleNamespace(name=f"a.{suffix}", file_id=uuid4(), kind="files")
    resolved = await edit_plan_tool.resolve_source(None, None, chosen)
    assert resolved["bytes"] == data


def test_a_refused_word_source_names_its_reason():
    for code, expected in (
        ("office_external_link", "office_external_link"),
        ("office_embedded_object", "office_embedded_object"),
        ("office_macro", "office_macro"),
        ("invalid_docx_content", "edit_source_invalid"),
    ):
        assert docx_edit_tool.source_failure(StoragePolicyError(code, 415)) == expected


def test_a_saved_copy_with_a_link_or_chart_data_says_so():
    for code in ("office_macro", "office_embedded_object", "office_external_link"):
        assert SNIFF_REASONS[code] == "active_content"
        assert file_verifier.VERDICT_ERRORS[code] == 415


# --- PDF --------------------------------------------------------------------------------------


def linked_pdf(uri, **more):
    """A one-page PDF with one annotation running a URI action."""
    from pypdf import PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject
    from pypdf.generic import TextStringObject

    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    action = {
        NameObject("/S"): NameObject("/URI"),
        NameObject("/URI"): TextStringObject(uri),
        **{
            NameObject("/" + key): TextStringObject(value)
            for key, value in more.items()
        },
    }
    writer.add_annotation(
        0,
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Link"),
                NameObject("/Rect"): ArrayObject([NumberObject(0)] * 4),
                NameObject("/A"): DictionaryObject(action),
            }
        ),
    )
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def test_a_converted_pdf_keeps_links_and_nothing_else():
    check = office_output_checks.verify_pdf_output
    for uri in ("https://aevra.test/", "mailto:a@aevra.test", "tel:1", "file:///a.pdf"):
        assert check(linked_pdf(uri), True) == {"pages": 1}
        with pytest.raises(office_output_checks.OutputRejected):
            check(linked_pdf(uri))
    for hostile in (
        linked_pdf("javascript:x"),
        linked_pdf("https://aevra.test/", JS="app.alert(1)"),
    ):
        with pytest.raises(office_output_checks.OutputRejected):
            check(hostile, True)


@needs_office
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suffix,data",
    [
        ("pptx", deck(link="https://aevra.test/a?b=1&c=2")),
        ("docx", related("docx", "https://aevra.test/")),
        ("xlsx", related("xlsx", "https://aevra.test/")),
    ],
    ids=["pptx", "docx", "xlsx"],
)
async def test_a_linked_or_charted_file_converts_to_pdf(suffix, data):
    """Preview and PDF export; the worker reports that its sandbox had no network."""
    from src.infrastructure.office_create import OfficeWorker

    with held(data) as source:
        content, checks = await OfficeWorker().convert(source, suffix, "pdf")
    assert content.startswith(b"%PDF-") and checks["pages"] >= 1


def linked_document(targets):
    """A Word file with one clickable link to each target."""
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    document = Document()
    for target in targets:
        paragraph = document.add_paragraph()
        link = OxmlElement("w:hyperlink")
        link.set(qn("r:id"), document.part.relate_to(target, LINK, is_external=True))
        run, text = OxmlElement("w:r"), OxmlElement("w:t")
        text.text = "Xem"
        run.append(text)
        link.append(run)
        paragraph._p.append(link)
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


@needs_office
@pytest.mark.asyncio
async def test_libreoffice_copies_a_target_and_reads_nothing(tmp_path):
    """A file the links name is bound into the sandbox: its access time says it is not read.

    The addresses reach the PDF as they were, a neighbour file without the sandbox's path.
    """
    from pypdf import PdfReader

    from src.infrastructure.office_create import OfficeWorker, worker_command

    named = tmp_path / "named"
    named.mkdir()
    (named / "a.txt").write_text("canary")
    os.utime(named / "a.txt", (1, 2))

    def command(arguments):
        found = worker_command(arguments)
        index = found.index("--remount-ro")
        return [*found[:index], "--bind", str(named), "/named", *found[index:]]

    targets = [
        "file:///named/a.txt",
        "tel:0900000000",
        "ftp://aevra.test/a",
        "file:///etc/passwd",
        "ban-khac.docx",
        "../khac/b.pdf#trang2",
        "https://aevra.test/a",
    ]
    with held(linked_document(targets)) as source:
        content, _ = await OfficeWorker(command).convert(source, "docx", "pdf")
    assert os.stat(named / "a.txt").st_atime == 1
    assert os.listdir(named) == ["a.txt"]
    found = [
        note.get_object()["/A"]["/URI"]
        for page in PdfReader(io.BytesIO(content)).pages
        for note in page["/Annots"]
    ]
    assert sorted(found) == sorted(targets)
    # The check itself works here: a read does move the access time.
    assert (named / "a.txt").read_text() == "canary"
    if os.stat(named / "a.txt").st_atime == 1:
        pytest.skip("this file system keeps no access times")


# --- texts ------------------------------------------------------------------------------------


def test_every_new_code_has_a_vietnamese_text():
    """The web shows the code's own text, and both places name the same refusal reason."""
    texts = (ROOT / "apps/harness/static/aevra/api.js").read_text()
    for code in (
        "office_macro",
        "office_embedded_object",
        "office_external_link",
        "attachment_pictures_only",
    ):
        assert re.search(rf'^  {code}: "[^"]+[ạ-ỹ][^"]*"', texts, re.MULTILINE), code
    reasons = (ROOT / "apps/harness/static/aevra/codes.js").read_text()
    assert file_claim_guard.REASON_TEXT["active_content"] in reasons
