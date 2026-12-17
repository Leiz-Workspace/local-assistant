"""sheets.read_range takes the ranges Google takes (live TPE-2 round 3, 2026-12-17).

vi-ge-003 read "A:Z"; the host refused it because the path slot took only a bounded A1
range, the read never ran and the model answered without the sheet. Whole columns, open
ends, lower case, bare and quoted sheet names are now bounded to MAX_SHEET_ROWS rows.
"""

from urllib.parse import quote

import pytest
from pydantic import ValidationError

from src.application.services.connectors import ConnectorError
from src.infrastructure.google_connectors import policy
from src.infrastructure.google_connectors.runtime import (
    MAX_SHEET_ROWS,
    SheetsReadArgs,
    SheetsUpdateArgs,
)
from tests.test_google_tools import FakeGoogle, ok, run, runtime_for

SHEET_ID = "1VendorList2026_sheetK8"
N = MAX_SHEET_ROWS


@pytest.mark.parametrize(
    "written, read",
    [
        ("A:Z", f"A1:Z{N}"),
        ("Sheet1!A:C", f"Sheet1!A1:C{N}"),
        ("C:C", f"C1:C{N}"),
        ("A", f"A1:A{N}"),
        ("A2:C", f"A2:C{N + 1}"),
        ("A1:C", f"A1:C{N}"),
        ("A:C10", "A1:C10"),
        ("a1:c4", "A1:C4"),
        (" A:Z ", f"A1:Z{N}"),
        ("Sheet1", f"Sheet1!A1:Z{N}"),
        # Not a cell (Google stops at column ZZZ), so Google reads it as a sheet name too.
        ("AAAA1", f"AAAA1!A1:Z{N}"),
        ("'Trang tính1'!A1:C5", "'Trang tính1'!A1:C5"),
        ("'Trang tính1'!A:C", f"'Trang tính1'!A1:C{N}"),
        ("'O''Neil'!A:B", f"'O''Neil'!A1:B{N}"),
        # Unchanged: what was accepted before reads exactly as before.
        ("A1:Z100", "A1:Z100"),
        ("Sheet1!A1:B2", "Sheet1!A1:B2"),
        ("B3", "B3"),
    ],
)
def test_a_read_range_is_bounded_like_google_reads_it(written, read):
    args = SheetsReadArgs(spreadsheet_id=SHEET_ID, range=written)
    assert args.range == read
    assert policy.SLOT_PATTERNS["a1_range"].fullmatch(args.range)


@pytest.mark.parametrize(
    "written",
    [
        "",
        "../x",
        "A1:B2/../../x",
        "Sheet 1!A1",
        "'unterminated!A1",
        "'a\nb'!A1",
        "A1:B2?x=1",
        "A1:B2:C3",
        "'" + "x" * 65 + "'!A1",
    ],
)
def test_other_shapes_are_still_refused(written):
    with pytest.raises(ValidationError):
        SheetsReadArgs(spreadsheet_id=SHEET_ID, range=written)


@pytest.mark.parametrize("written", ["A:Z", "'Trang tính1'!A1:B2", "B3"])
def test_a_write_still_needs_a_bounded_plain_range(written):
    """Only reads widen; an update keeps its exact bounded box (ADR-213 §19)."""
    with pytest.raises(ValidationError):
        SheetsUpdateArgs(spreadsheet_id=SHEET_ID, range=written, values_csv="1,2")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "written, sent",
    [
        ("A:Z", f"A1:Z{N}"),
        ("'Trang tính1'!A:C", f"'Trang tính1'!A1:C{N}"),
        ("'a/b?c'!A1", "'a/b?c'!A1"),
    ],
)
async def test_the_read_sends_one_encoded_path_segment(written, sent):
    path = f"/v4/spreadsheets/{SHEET_ID}/values/{quote(sent, safe='')}"
    google = FakeGoogle().on(
        "GET", path, ok({"range": sent, "values": [["Vendor", "Status"]]})
    )
    result = await run(
        runtime_for(google),
        "google.sheets.read_range",
        {"spreadsheet_id": SHEET_ID, "range": written},
    )
    (request,) = google.requests
    raw_path = request.url.raw_path.decode("ascii").split("?", 1)[0]
    assert raw_path == path and raw_path.count("/") == 5
    assert "Vendor,Status" in result.text


@pytest.mark.asyncio
async def test_a_refused_range_makes_no_request():
    google = FakeGoogle()
    with pytest.raises(ConnectorError) as refused:
        await run(
            runtime_for(google),
            "google.sheets.read_range",
            {"spreadsheet_id": SHEET_ID, "range": "../x"},
        )
    assert refused.value.code == "connector_arguments_invalid"
    assert google.requests == []
