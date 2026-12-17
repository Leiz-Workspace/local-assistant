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


# Open ends read one row past MAX_SHEET_ROWS, so the read can tell the sheet goes on.
M = N + 1


@pytest.mark.parametrize(
    "written, read",
    [
        ("A:Z", f"A1:Z{M}"),
        ("Sheet1!A:C", f"Sheet1!A1:C{M}"),
        ("C:C", f"C1:C{M}"),
        ("A2:C", f"A2:C{N + 2}"),
        ("A1:C", f"A1:C{M}"),
        ("A:C10", "A1:C10"),
        ("a1:c4", "A1:C4"),
        (" A:Z ", f"A1:Z{M}"),
        # Review 2026-12-17: bare letters are a sheet name to Google (a column needs A:A).
        ("Jan", f"Jan!A1:Z{M}"),
        ("KPI", f"KPI!A1:Z{M}"),
        ("A", f"A!A1:Z{M}"),
        ("Sheet1", f"Sheet1!A1:Z{M}"),
        # Not a cell (Google stops at column ZZZ), so Google reads it as a sheet name too.
        ("AAAA1", f"AAAA1!A1:Z{M}"),
        ("'Trang tính1'!A1:C5", "'Trang tính1'!A1:C5"),
        ("'Trang tính1'!A:C", f"'Trang tính1'!A1:C{M}"),
        ("'O''Neil'!A:B", f"'O''Neil'!A1:B{M}"),
        # Near the last row the end stays inside the 7-digit slot.
        ("A9999901:C", "A9999901:C9999999"),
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
        # Row 0 does not exist.
        "A0:C",
        "A1:B0",
        "A0",
        # Review 2026-12-17: controls, bidi, zero-width, separators and BOM in a quoted name.
        "'a\x85b'!A1",
        "'a\x9bb'!A1",
        "'a\u200bb'!A1",
        "'a\u202eb'!A1",
        "'a\u2028b'!A1",
        "'a\u2066b'!A1",
        "'a\ufeffb'!A1",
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
        ("A:Z", f"A1:Z{M}"),
        ("'Trang tính1'!A:C", f"'Trang tính1'!A1:C{M}"),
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


def test_a_lone_surrogate_is_refused_by_the_slot_not_by_an_encoder_crash():
    """Review 2026-12-17: the policy layer raises only its own finite code."""
    with pytest.raises(policy.GoogleApiError) as refused:
        policy.slot_value("a1_range", "'a\ud800'!A1")
    assert refused.value.code == "google_arguments_invalid"


def rows_of(count):
    return [[f"v{n}", "x"] for n in range(1, count + 1)]


@pytest.mark.asyncio
async def test_an_open_range_says_the_sheet_goes_on():
    """Review 2026-12-17: capping "A:Z" at exactly N rows hid that rows were cut off."""
    sent = f"A1:Z{M}"
    path = f"/v4/spreadsheets/{SHEET_ID}/values/{quote(sent, safe='')}"
    google = FakeGoogle().on(
        "GET", path, ok({"range": f"Sheet1!{sent}", "values": rows_of(M)})
    )
    result = await run(
        runtime_for(google),
        "google.sheets.read_range",
        {"spreadsheet_id": SHEET_ID, "range": "A:Z"},
    )
    assert f"the first {N} row(s); the sheet goes on" in result.text
    assert f"read again from row {M}" in result.text
    assert f"v{N}," in result.text and f"v{M}," not in result.text


@pytest.mark.asyncio
async def test_an_open_range_that_fits_reads_as_before():
    sent = f"A1:Z{M}"
    path = f"/v4/spreadsheets/{SHEET_ID}/values/{quote(sent, safe='')}"
    google = FakeGoogle().on(
        "GET", path, ok({"range": f"Sheet1!{sent}", "values": rows_of(3)})
    )
    result = await run(
        runtime_for(google),
        "google.sheets.read_range",
        {"spreadsheet_id": SHEET_ID, "range": "A:Z"},
    )
    assert "3 row(s)." in result.text and "[Host:" not in result.text


@pytest.mark.asyncio
async def test_an_explicit_range_keeps_its_exact_count():
    sent = "A1:Z1000"
    path = f"/v4/spreadsheets/{SHEET_ID}/values/{quote(sent, safe='')}"
    google = FakeGoogle().on(
        "GET", path, ok({"range": f"Sheet1!{sent}", "values": rows_of(500)})
    )
    result = await run(
        runtime_for(google),
        "google.sheets.read_range",
        {"spreadsheet_id": SHEET_ID, "range": sent},
    )
    assert "500 row(s)." in result.text
    assert f"[Host: {500 - N} more row(s) not shown]" in result.text


def test_the_model_is_told_which_ranges_it_may_read():
    from src.infrastructure.google_connectors.runtime import TOOLS

    (tool,) = [t for t in TOOLS if t.name == "google.sheets.read_range"]
    text = tool.description
    assert "without spaces" not in text
    assert "A:D" in text and "'Trang tính1'!A:D" in text and str(N) in text
