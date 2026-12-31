"""Regression tests for the preview panel's XLSX dates and CSV row totals, and for cutting an
over-long first text line that follows blank lines."""

import asyncio
import io
import tempfile
from datetime import date, datetime

import pytest
from openpyxl import Workbook

from apps.harness import artifact_preview, attachments, office_text
from apps.harness.attachments import sandbox_ready
from apps.harness.service import HarnessError

needs_sandbox = pytest.mark.skipif(
    not sandbox_ready(), reason="needs /usr/bin/bwrap and /usr/bin/pdftoppm"
)


def dated_workbook():
    """A workbook with a date, a date-time, a plain number and a text header row."""
    book = Workbook()
    sheet = book.active
    sheet.append(["Ngày", "Hạn", "Số tiền"])
    sheet.append([date(2026, 12, 1), datetime(2026, 12, 24, 9, 30), 1500000])
    sheet["A2"].number_format = "dd/mm/yyyy"
    sheet["B2"].number_format = "yyyy-mm-dd h:mm"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


# --- XLSX dates -------------------------------------------------------------------------------


def test_xlsx_preview_asks_for_the_display_view(monkeypatch):
    """The preview reads the same view as the chat attachment, so display dates are used."""
    from src.infrastructure import xlsx_processor

    modes = []
    cell = dict(
        cell="A1",
        kind="n",
        value="46357",
        formula=None,
        cached_value=None,
        display="2026-12-01",
    )

    def fake(stream, operation="read", plan=None, **_):
        modes.append(operation)
        return dict(sheets=[dict(name="Sheet", cells=[cell])])

    monkeypatch.setattr(xlsx_processor, "process_xlsx", fake)
    body = artifact_preview.xlsx_table(io.BytesIO(b"x"))
    assert modes == ["display"]
    assert body["sheets"][0]["rows"] == [
        dict(number=1, cells=[office_text.cell_text(cell)])
    ]
    assert body["sheets"][0]["rows"][0]["cells"][0].startswith("2026-12-01")


@needs_sandbox
def test_xlsx_preview_shows_dates_like_the_attachment():
    """Date-styled cells read as ISO dates in the preview, the same as the chat attachment text."""
    from src.infrastructure.xlsx_processor import process_xlsx

    with tempfile.TemporaryFile() as source:
        source.write(dated_workbook())
        source.seek(0)
        body = artifact_preview.xlsx_table(source)
        source.seek(0)
        view = process_xlsx(source, "display")
    rows = body["sheets"][0]["rows"]
    assert rows[0]["cells"] == ["Ngày", "Hạn", "Số tiền"]
    first, second, amount = rows[1]["cells"]
    assert first.startswith("2026-12-01") and first != "46357"
    assert second == "2026-12-24 09:30"
    # A plain number is not styled as a date and stays as it was stored.
    assert amount == "1500000"
    [(_, _, lines)] = office_text.xlsx_sections(view)
    assert f"A2: {first}" in lines[1] and f"B2: {second}" in lines[1]


# --- CSV row totals ---------------------------------------------------------------------------


def csv_bytes(rows):
    """A header plus numbered data rows."""
    lines = ["id,name,amount"] + [
        f"{index},row {index},{index * 7}" for index in range(rows)
    ]
    return ("\n".join(lines) + "\n").encode()


def test_csv_cut_at_the_prefix_marks_its_row_count_partial():
    """A CSV past the read prefix reports its count as a lower bound, never as the total."""
    data = csv_bytes(100000)
    assert len(data) > artifact_preview.CSV_BYTES
    body = artifact_preview.csv_table(io.BytesIO(data))
    [sheet] = body["sheets"]
    assert sheet["rows_partial"] is True
    assert sheet["truncated"] is True and body["truncated"] is True
    assert len(sheet["rows"]) == artifact_preview.PREVIEW_ROWS
    assert artifact_preview.PREVIEW_ROWS < sheet["total_rows"] < 100001


def test_csv_read_whole_reports_an_exact_total():
    """A CSV read to its end keeps an exact total, even when only 50 rows are shown."""
    body = artifact_preview.csv_table(io.BytesIO(csv_bytes(4999)))
    [sheet] = body["sheets"]
    assert sheet["rows_partial"] is False
    assert sheet["total_rows"] == 5000 and sheet["truncated"] is True


def test_csv_of_exactly_the_prefix_size_is_complete():
    """Boundary: a file of exactly CSV_BYTES is read whole, so its total is exact."""
    line = b"a,b,c\n"
    data = line * (artifact_preview.CSV_BYTES // len(line))
    data += b"x" * (artifact_preview.CSV_BYTES - len(data))
    assert len(data) == artifact_preview.CSV_BYTES
    [sheet] = artifact_preview.csv_table(io.BytesIO(data))["sheets"]
    assert sheet["rows_partial"] is False
    assert sheet["total_rows"] == artifact_preview.CSV_BYTES // len(line) + 1
    [sheet] = artifact_preview.csv_table(io.BytesIO(data + b"\n"))["sheets"]
    assert sheet["rows_partial"] is True


# --- over-long first text line after blank lines ----------------------------------------------


@pytest.mark.parametrize("lead", [[], [""], ["   "], ["", "\t", ""]])
def test_over_long_first_text_line_is_cut_after_blank_lines(lead):
    """Leading blank lines do not stop the start of an over-long first text line being kept."""
    lines = lead + ["x" * 70000, "tail"]
    body, included, truncated, partial = office_text.fit_sections_detail(
        "txt", [(1, None, lines)], 60000
    )
    assert body.strip() == "x" * len(body.strip()) and len(body.strip()) > 50000
    assert len(body.encode("utf-8")) <= 60000
    assert included == [1] and truncated is True and partial is True


def test_over_long_first_paragraph_is_cut_after_a_blank_one_under_a_title():
    """The same holds in a framed section such as a slide."""
    body, included, truncated, partial = office_text.fit_sections_detail(
        "pptx", [(1, None, ["", "y" * 70000]), (2, None, ["sau"])], 60000
    )
    assert body.startswith("--- Slide 1 ---\n") and "y" * 50000 in body
    assert len(body.encode("utf-8")) <= 60000
    assert included == [1] and truncated is True and partial is True


def test_short_text_line_before_an_over_long_one_is_kept_whole():
    """Negative case: once text fits, an over-long later line is left out, not cut."""
    body, included, truncated, partial = office_text.fit_sections_detail(
        "txt", [(1, None, ["", "đầu", "x" * 70000])], 60000
    )
    assert body == "\nđầu"
    assert included == [1] and truncated is True and partial is True


def test_blank_only_text_still_has_no_body():
    """Negative case: a body of blank lines only stays empty."""
    body, included, truncated, _ = office_text.fit_sections_detail(
        "txt", [(1, None, ["", "   ", " " * 70000])], 60000
    )
    assert body.strip() == "" and included == [] and truncated is True


def extract(data):
    """Run the attachment reader on plain-text bytes."""
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        return asyncio.run(
            attachments.extract_office(source, "notes.txt", "txt", "text/plain")
        )


@pytest.mark.parametrize("lead", [b"", b"\n", b"\r\n\r\n"])
def test_text_upload_starting_with_blank_lines_is_not_empty(lead):
    """A long text upload that opens with blank lines is cut, not refused as empty."""
    result = extract(lead + b"A" * 70000)
    assert "A" * 1000 in str(result)


def test_text_upload_of_blank_lines_is_still_empty():
    """Negative case: blank lines only are still refused as an empty file."""
    with pytest.raises(HarnessError) as error:
        extract(b"\n" * 10 + b" " * 70000)
    assert error.value.code == "attachment_empty"
