"""Regression tests for the in-sandbox content checks: openpyxl workbooks, text encodings and dates."""

import io
import tempfile
import zipfile
from datetime import date, datetime, time

import pytest
from openpyxl import Workbook

from apps.harness.office_text import xlsx_sections
from src.application.services.file_storage_policy import (
    StoragePolicy,
    StoragePolicyError,
)
from src.infrastructure.file_content_verifier import detect_content, resolve_target
from src.infrastructure.xlsx_content import (
    date_styles,
    inspect_workbook,
    serial_text,
    uses_1904,
    workbook_parts,
)


def check(data, suffix):
    """Run the verifier on a real file descriptor, as the sandbox worker does."""
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.flush()
        return detect_content(source, suffix, StoragePolicy())


def openpyxl_bytes(fill):
    workbook = Workbook()
    fill(workbook.active)
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def rewrite_member(data, name, transform):
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
            for info in source.infolist():
                body = source.read(info.filename)
                if info.filename == name:
                    body = transform(body)
                target.writestr(info.filename, body)
    return output.getvalue()


def read_view(data):
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return inspect_workbook(package, workbook_parts(package))


def test_openpyxl_workbook_with_absolute_targets_is_accepted_and_read():
    """openpyxl (and pandas.to_excel) writes Target="/xl/worksheets/sheet1.xml" (live audit)."""

    def fill(sheet):
        sheet.title = "Doanh thu"
        sheet.append(["Tháng", "Số tiền"])
        sheet.append(["Một", 1200000])

    data = openpyxl_bytes(fill)
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert b'Target="/xl/' in package.read("xl/_rels/workbook.xml.rels")
    assert check(data, "xlsx").endswith("spreadsheetml.sheet")
    lines = xlsx_sections(read_view(data))[0][2]
    assert lines == ["A1: Tháng | B1: Số tiền", "A2: Một | B2: 1200000"]


@pytest.mark.parametrize(
    "target",
    [
        "/escape.xml",
        "//xl/worksheets/sheet1.xml",
        "/../xl/worksheets/sheet1.xml",
        "/xl/../../xl/worksheets/sheet1.xml",
        "/xl\\worksheets\\sheet1.xml",
        "/xl/worksheets/sheet1.xml%00",
        "file:///xl/worksheets/sheet1.xml",
        "/",
    ],
)
def test_absolute_targets_still_refuse_escape_missing_and_uri_forms(target):
    data = openpyxl_bytes(lambda sheet: sheet.append(["a"]))
    broken = rewrite_member(
        data,
        "xl/_rels/workbook.xml.rels",
        lambda body: body.replace(
            b'Target="/xl/worksheets/sheet1.xml"', f'Target="{target}"'.encode()
        ),
    )
    with pytest.raises(StoragePolicyError) as error:
        check(broken, "xlsx")
    assert error.value.code == "invalid_file_content"


def test_resolve_target_maps_absolute_names_to_the_package_root():
    assert (
        resolve_target("xl", "/xl/worksheets/sheet1.xml") == "xl/worksheets/sheet1.xml"
    )
    assert resolve_target("xl", "worksheets/sheet1.xml") == "xl/worksheets/sheet1.xml"
    assert resolve_target("", "/../x.xml") is None
    assert resolve_target("xl", "../../x.xml") is None
    assert resolve_target("xl", "") is None


def test_external_relationship_mode_is_still_refused():
    data = openpyxl_bytes(lambda sheet: sheet.append(["a"]))
    broken = rewrite_member(
        data,
        "xl/_rels/workbook.xml.rels",
        lambda body: body.replace(
            b'Target="/xl/worksheets/sheet1.xml"',
            b'Target="/xl/worksheets/sheet1.xml" TargetMode="External"',
        ),
    )
    with pytest.raises(StoragePolicyError):
        check(broken, "xlsx")


TEXT = "Họ tên,Lương\nNguyễn Văn An,12000000\n"


@pytest.mark.parametrize(
    "data",
    [
        TEXT.encode("utf-16"),
        TEXT.encode("utf-16-be").join([b"\xfe\xff", b""]),
        TEXT.encode("utf-32"),
        b"\xfe\xff\x00\x00" + "Họ tên".encode("utf-32-be"),
        # cp1258 bytes: 0xF4 is "ô", 0xFD is "ư" there and both are invalid UTF-8.
        b"H\xf4 t\xean,L\xfd\xf5ng\nNguy\xean V\xe3n An,12000000\n",
    ],
    ids=["utf16-le-bom", "utf16-be-bom", "utf32-bom", "utf32-be-bom", "cp1258"],
)
@pytest.mark.parametrize("suffix", ["csv", "txt", "md"])
def test_non_utf8_text_gets_its_own_finite_code(data, suffix):
    """Excel 'Unicode Text' (UTF-16) and ANSI 'CSV' (cp1258) exports are named, not generic."""
    with pytest.raises(StoragePolicyError) as error:
        check(data, suffix)
    assert (error.value.code, error.value.status_code) == (
        "text_encoding_unsupported",
        415,
    )


def test_utf8_text_with_or_without_a_mark_is_accepted():
    assert check(TEXT.encode("utf-8"), "csv") == "text/plain"
    assert check(TEXT.encode("utf-8-sig"), "csv") == "text/plain"


def test_binary_disguised_as_text_stays_invalid_content():
    with pytest.raises(StoragePolicyError) as error:
        check(b"abc\x00\x01def", "txt")
    assert error.value.code == "invalid_file_content"


def date_texts(data):
    """Render each date-styled numeric cell the way the date helpers would show it."""
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        view = inspect_workbook(package, workbook_parts(package))
        _, shapes = date_styles(package)
        epoch = uses_1904(package)
    texts = {}
    for cell in view["sheets"][0]["cells"]:
        shape = shapes.get(cell["style_index"])
        raw = cell["value"] if cell["formula"] is None else cell["cached_value"]
        if shape is not None and cell["kind"] == "n":
            texts[cell["cell"]] = serial_text(raw, shape, epoch)
    return view, texts


def date_workbook():
    def fill(sheet):
        sheet.append(["Ngày", "Giờ", "Số tiền"])
        sheet.append([date(2025, 1, 15), time(8, 30), 1200000])
        sheet.append([datetime(2025, 2, 1, 8, 30), None, 3.5])
        sheet["D2"] = 45672
        sheet["D2"].number_format = "dd/mm/yyyy"
        sheet["E2"] = 1.5
        sheet["E2"].number_format = "[h]:mm"
        sheet["F2"] = 45672
        sheet["F2"].number_format = '#,##0 "ngày"'
        sheet["G2"] = 45672.25
        sheet["G2"].number_format = "[$-42A]d mmmm yyyy h:mm"
        sheet["H2"] = 0.75
        sheet["H2"].number_format = "0.00%"
        sheet["A4"] = datetime(2025, 2, 1, 8, 30)
        sheet["A4"].number_format = "yyyy-mm-dd"
        sheet["B4"] = time(8, 30, 45)
        sheet["B4"].number_format = "h:mm"

    return openpyxl_bytes(fill)


def test_native_xlsx_view_keeps_date_serials_lexical():
    """ADR-028: the API/chunk view keeps the stored serial, kind 'n', and its time of day.

    Round 1 rewrote date-styled numbers to kind 'd' display text in the native view, which lost
    08:30 under a 'yyyy-mm-dd' style and 08:30:45 under 'h:mm' without a processor-version bump.
    """
    view = read_view(date_workbook())
    cells = {cell["cell"]: cell for cell in view["sheets"][0]["cells"]}
    assert all(cell["kind"] != "d" for cell in cells.values())
    assert cells["A4"]["kind"] == "n"
    assert float(cells["A4"]["value"]) == pytest.approx(45689 + 8.5 / 24)
    assert float(cells["B4"]["value"]) == pytest.approx(
        (8 * 3600 + 30 * 60 + 45) / 86400
    )
    assert cells["D2"]["value"] == "45672" and cells["D2"]["editable"] is True
    lines = xlsx_sections(view)[0][2]
    assert "D2: 45672" in lines[1]


def test_date_helpers_render_iso_text_from_number_formats():
    """The helpers name dates as ISO text without touching the native view."""
    _, texts = date_texts(date_workbook())
    assert texts["A2"] == "2025-01-15"
    assert texts["B2"] == "08:30:00"
    assert texts["A3"] == "2025-02-01 08:30:00"
    assert "C2" not in texts
    assert texts["D2"] == "2025-01-15"
    assert texts["E2"] == "36:00"
    assert "F2" not in texts, "a quoted 'ngày' is not a date token"
    assert texts["G2"] == "2025-01-15 06:00"
    assert "H2" not in texts


def test_date_helpers_handle_formula_caches_and_1904_workbooks():
    def fill(sheet):
        sheet["A1"] = "=DATE(2025,1,15)"
        sheet["A1"].number_format = "yyyy-mm-dd"
        sheet["B1"] = 0
        sheet["B1"].number_format = "yyyy-mm-dd"

    data = openpyxl_bytes(fill)
    # openpyxl leaves the cache empty; give the formula the value Excel would have saved.
    data = rewrite_member(
        data,
        "xl/worksheets/sheet1.xml",
        lambda body: body.replace(
            b"<f>DATE(2025,1,15)</f><v></v>", b"<f>DATE(2025,1,15)</f><v>45672</v>"
        ),
    )
    view, texts = date_texts(data)
    cells = {cell["cell"]: cell for cell in view["sheets"][0]["cells"]}
    assert cells["A1"]["cached_value"] == "45672", "the native cache stays lexical"
    assert texts["A1"] == "2025-01-15"
    # Serial 0 has no calendar date in the 1900 system: no date text is invented.
    assert texts["B1"] is None
    book_1904 = rewrite_member(
        data,
        "xl/workbook.xml",
        lambda body: body.replace(b"<workbookPr/>", b'<workbookPr date1904="1"/>'),
    )
    assert date_texts(book_1904)[1]["B1"] == "1904-01-01"


def run_verifier_worker(data, suffix):
    """Run the real verifier worker entry point in a child process, as verify_file does in bwrap."""
    import dataclasses
    import json
    import subprocess
    import sys
    from pathlib import Path

    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.flush()
        source.seek(0)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "src.infrastructure.file_verifier_worker",
                suffix,
                json.dumps(dataclasses.asdict(StoragePolicy())),
            ],
            stdin=source,
            capture_output=True,
            cwd=Path(__file__).resolve().parents[1],
            timeout=60,
            check=True,
        )
    return json.loads(result.stdout)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "file_verifier_worker.py maps every code except archive_limits_exceeded to "
        "invalid_file_content, and file_verifier.py only passes three codes through; both "
        "are outside the files group (round-2 open issue). Remove this marker once both "
        "allow text_encoding_unsupported."
    ),
)
def test_text_encoding_code_survives_the_real_verifier_worker():
    """The round-2 reviewer saw 415 invalid_file_content for a UTF-16 upload end to end."""
    assert run_verifier_worker(TEXT.encode("utf-16"), "csv") == {
        "error": "text_encoding_unsupported"
    }


def test_verifier_worker_still_accepts_utf8_text():
    assert run_verifier_worker(TEXT.encode("utf-8-sig"), "csv") == {
        "media_type": "text/plain"
    }


def absolute_pptx(target_for):
    from tests.office_builders import pptx_bytes

    data = pptx_bytes([["Xin chào"], ["Slide hai"]])
    return rewrite_member(
        data,
        "ppt/_rels/presentation.xml.rels",
        lambda body: body.replace(b'Target="slides/slide1.xml"', target_for(1)).replace(
            b'Target="slides/slide2.xml"', target_for(2)
        ),
    )


def test_pptx_with_absolute_slide_targets_passes_verifier_and_reader_alike():
    """The verifier accepts '/ppt/slides/slide1.xml'; the reader must then read it too."""
    from src.infrastructure.pptx_content import read_presentation

    data = absolute_pptx(lambda n: f'Target="/ppt/slides/slide{n}.xml"'.encode())
    assert check(data, "pptx").endswith("presentationml.presentation")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        view = read_presentation(package)
    assert [slide["paragraphs"] for slide in view["slides"]] == [
        ["Xin chào"],
        ["Slide hai"],
    ]


@pytest.mark.parametrize(
    "target",
    ["/docProps/app.xml", "/../ppt/slides/slide1.xml", "//ppt/slides/slide1.xml"],
)
def test_pptx_reader_refuses_slide_targets_outside_ppt(target):
    from src.infrastructure.pptx_content import read_presentation

    data = absolute_pptx(
        lambda n: (
            f'Target="{target}"'.encode() if n == 1 else b'Target="slides/slide2.xml"'
        )
    )
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        with pytest.raises(StoragePolicyError) as error:
            read_presentation(package)
    assert error.value.code == "invalid_pptx_content"
