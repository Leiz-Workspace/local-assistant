"""The start of a workbook or Word file over the readers' bounds, read in the real sandbox."""

import io
import shutil
import tempfile
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook

from apps.harness.office_text import docx_sections, xlsx_sections
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.docx_processor import process_docx
from src.infrastructure.office_first_part import read_first_part, read_view
from src.infrastructure.xlsx_processor import process_xlsx

pytestmark = pytest.mark.skipif(
    not shutil.which("bwrap"), reason="bubblewrap is not installed"
)


def opened(content):
    """The bytes as an open anonymous file."""
    source = tempfile.TemporaryFile()
    source.write(content)
    source.flush()
    source.seek(0)
    return source


def with_shared_strings(content, rows):
    """The workbook with ``rows`` rows in its first sheet, as Excel writes them."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    cells = "".join(
        f'<row r="{r}"><c r="A{r}"><v>{r}</v></c><c r="B{r}" t="s"><v>{rows - r}</v></c>'
        + "".join(f'<c r="{c}{r}"><v>7</v></c>' for c in "CDEFGHI")
        + f'<c r="J{r}"><f>A{r}*2</f><v>{r * 2}</v></c></row>'
        for r in range(1, rows + 1)
    )
    new = {
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{main}"><dimension ref="A1:J{rows}"/>'
        f"<sheetData>{cells}</sheetData></worksheet>",
        # The strings of the first rows stand last in the table.
        "xl/sharedStrings.xml": f'<sst xmlns="{main}">'
        + "".join(f"<si><t>Khách {rows - n}</t></si>" for n in range(rows))
        + "</sst>",
    }
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as source:
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
            for name in source.namelist():
                data = source.read(name).decode()
                if name == "[Content_Types].xml":
                    part = "application/vnd.openxmlformats-officedocument.spreadsheetml"
                    data = data.replace(
                        "</Types>",
                        '<Override PartName="/xl/sharedStrings.xml" '
                        f'ContentType="{part}.sharedStrings+xml"/></Types>',
                    )
                elif name == "xl/_rels/workbook.xml.rels":
                    data = data.replace(
                        "</Relationships>",
                        f'<Relationship Id="s" Type="{office}/sharedStrings" '
                        'Target="sharedStrings.xml"/></Relationships>',
                    )
                target.writestr(name, new.pop(name, data))
            for name, data in new.items():
                target.writestr(name, data)
    return output.getvalue()


def test_a_large_workbook_gives_its_first_rows_and_says_how_many():
    book = Workbook()
    book.active.title = "Đơn hàng"
    book.active.append([1])
    small = book.create_sheet("Tổng hợp")
    small.append([None, 125])
    hidden = book.create_sheet("Riêng")
    hidden.append([5])
    hidden.sheet_state = "hidden"
    output = io.BytesIO()
    book.save(output)
    with opened(with_shared_strings(output.getvalue(), 7000)) as source:
        with pytest.raises(StoragePolicyError) as caught:
            process_xlsx(source, "display", reading=True)
        assert caught.value.code == "xlsx_limits_exceeded"
        view, note = read_first_part(source, "xlsx")
    first, second, third = xlsx_sections(view)
    assert first[2][0].startswith("A1: 1 | B1: Khách 1 |")
    assert first[2][0].endswith("J1: =A1*2 (giá trị lưu: 2)")
    rows = len(first[2])
    assert 500 < rows < 7000 and f"“Đơn hàng” đến dòng {rows} trên 7000" in note
    assert first[2][-1].startswith(f"A{rows}: {rows} | B{rows}: Khách {rows} |")
    assert "Tổng hợp" not in note
    assert second[2] == ["B1: 125"]
    assert "bị ẩn" in third[2][0]


def test_a_long_word_file_gives_its_start_and_the_share_that_was_read():
    document = Document()
    document.add_heading("Quy chế", 1)
    body = io.BytesIO()
    document.save(body)
    paragraphs = "".join(
        f"<w:p><w:r><w:t>Điều {number}</w:t></w:r></w:p>" for number in range(1, 15001)
    )
    output = io.BytesIO()
    with zipfile.ZipFile(body) as source, zipfile.ZipFile(output, "w", 8) as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "word/document.xml":
                text = data.decode().replace("<w:sectPr", paragraphs + "<w:sectPr", 1)
                data = text.encode()
            target.writestr(name, data)
    with opened(output.getvalue()) as source:
        with pytest.raises(StoragePolicyError) as caught:
            process_docx(source, reading=True)
        assert caught.value.code == "docx_limits_exceeded"
        view = read_view(lambda s: process_docx(s, reading=True), source, "docx")
    lines = docx_sections(view)[0][2]
    assert lines[1] == "Điều 1" and lines[4000] == "Điều 4000" and len(lines) < 10000
    share = int(view["part"].split("khoảng ")[1].split("%")[0])
    assert 30 < share < 60


def test_a_file_that_is_no_package_is_refused():
    with opened(b"PK\x03\x04 broken") as source:
        with pytest.raises(StoragePolicyError) as caught:
            read_first_part(source, "xlsx")
    assert caught.value.code == "file_damaged"


def test_only_a_file_over_the_bounds_is_read_in_part():
    book, output = Workbook(), io.BytesIO()
    book.save(output)
    with opened(output.getvalue()) as source:
        assert "part" not in read_view(process_xlsx, source, "xlsx")
    with opened(b"PK\x03\x04 broken") as source:
        with pytest.raises(StoragePolicyError) as caught:
            read_view(process_xlsx, source, "xlsx")
    assert caught.value.code == "invalid_xlsx_content"
