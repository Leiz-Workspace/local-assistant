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
    MAX_RESULT_BYTES,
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
        # Review 3 (2026-12-17): reversed ranges read in order, as Google reads them.
        ("A300:B1", "A1:B300"),
        ("C9:A1", "A1:C9"),
        ("C5:A", f"A5:C{N + 5}"),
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
        # Re-review 2026-12-17: Arabic letter mark, soft hyphen, tag block, selectors.
        "'a\u061cb'!A1",
        "'a\xadb'!A1",
        "'a\U000e0041b'!A1",
        "'a\ufe0fb'!A1",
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


def rows_of(count, width=2, cell="x"):
    return [[f"v{n}"] + [cell] * (width - 1) for n in range(1, count + 1)]


async def read(written, sent, rows):
    path = f"/v4/spreadsheets/{SHEET_ID}/values/{quote(sent, safe='')}"
    google = FakeGoogle().on(
        "GET", path, ok({"range": f"Sheet1!{sent}", "values": rows})
    )
    return await run(
        runtime_for(google),
        "google.sheets.read_range",
        {"spreadsheet_id": SHEET_ID, "range": written},
    )


@pytest.mark.asyncio
async def test_an_open_range_says_the_sheet_goes_on():
    """Review 2026-12-17: capping "A:Z" at exactly N rows hid that rows were cut off."""
    result = await read("A:B", f"A1:B{M}", rows_of(M))
    assert f"[Host: rows 1-{N} shown; at least 1 more row(s) not shown; " in result.text
    assert f"read again from row {M} to see them]" in result.text
    assert f"v{N},x" in result.text and f"v{M},x" not in result.text


@pytest.mark.asyncio
async def test_a_blank_probe_row_still_says_the_sheet_may_go_on():
    """Re-review 2026-12-17: Google drops a blank row 201, so 200 rows came back."""
    result = await read("A:B", f"A1:B{M}", rows_of(N))
    assert f"{N} row(s)." in result.text
    assert f"the sheet may go on; read again from row {M} to check]" in result.text


@pytest.mark.asyncio
async def test_an_open_range_that_fits_reads_as_before():
    result = await read("A:B", f"A1:B{M}", rows_of(3))
    assert "3 row(s)." in result.text and "[Host:" not in result.text


@pytest.mark.asyncio
async def test_an_explicit_range_keeps_its_exact_count():
    result = await read("A1:B1000", "A1:B1000", rows_of(500))
    assert "500 row(s)." in result.text
    assert f"rows 1-{N} shown; {500 - N} more row(s) not shown" in result.text
    assert f"read again from row {M} to see them]" in result.text


@pytest.mark.asyncio
async def test_wide_rows_stop_on_a_row_boundary_and_keep_the_host_line():
    """Re-review 2026-12-17: capped() cut the CSV mid-way and dropped the resume line."""
    result = await read(
        "A:E", f"A1:E{M}", rows_of(M, width=5, cell="Active Hanoi 2026")
    )
    text = result.text
    assert "[Host: truncated" not in text
    assert len(text.encode("utf-8")) <= MAX_RESULT_BYTES
    note = next(line for line in text.splitlines() if line.startswith("[Host: rows 1-"))
    last = int(note.split("rows 1-", 1)[1].split(" ", 1)[0])
    assert last < N
    assert f"v{last},Active" in text and f"v{last + 1},Active" not in text
    assert f"read again from row {last + 1} to see them]" in note


@pytest.mark.asyncio
async def test_a_filled_column_z_says_there_may_be_more_columns():
    """Re-review 2026-12-17: a bare sheet name reads A:Z, and wider sheets lost columns."""
    result = await read("Sheet1", f"Sheet1!A1:Z{M}", rows_of(2, width=26))
    assert (
        "column Z is filled" in result.text and "read Sheet1!AA1:AZ201" in result.text
    )
    narrow = await read("Sheet1", f"Sheet1!A1:Z{M}", rows_of(2, width=3))
    assert "column Z" not in narrow.text


@pytest.mark.asyncio
async def test_the_registry_path_keeps_the_resume_line():
    """Re-review 2026-12-17: the registry validates and dumps the args before the turn
    validates them again; the bounded range alone must carry the note."""
    from src.application.services.tool_registry import ToolRegistry
    from tests.test_agent_create_tools import ReadyTools

    sent = f"A1:B{M}"
    path = f"/v4/spreadsheets/{SHEET_ID}/values/{quote(sent, safe='')}"
    google = FakeGoogle().on(
        "GET", path, ok({"range": f"Sheet1!{sent}", "values": rows_of(M)})
    )
    runtime = runtime_for(google)
    turn = runtime.turn(runtime.owner)
    try:
        registry = ToolRegistry(
            ReadyTools(),
            runtime.owner,
            connectors=turn,
            connector_names=("google.sheets.read_range",),
        )
        result = await registry.execute(
            "google.sheets.read_range", {"spreadsheet_id": SHEET_ID, "range": "A:B"}
        )
    finally:
        await turn.close()
    assert f"read again from row {M} to see them]" in result.text


def test_the_fake_backend_reads_a_quoted_sheet_name_with_a_bang():
    from benchmarks.tool_policy.google_backend import A1

    box = A1.fullmatch("'Q1!Plan'!A1:C201")
    assert box is not None and box.groups() == ("A", "1", "C", "201")
    assert A1.fullmatch("Sheet1!A1:B2").groups() == ("A", "1", "B", "2")


def test_the_model_is_told_which_ranges_it_may_read():
    from src.infrastructure.google_connectors.runtime import TOOLS

    (tool,) = [t for t in TOOLS if t.name == "google.sheets.read_range"]
    text = tool.description
    assert "without spaces" not in text
    assert "A:D" in text and "'Trang tính1'!A:D" in text and str(N) in text


@pytest.mark.asyncio
async def test_the_column_z_note_keeps_a_quoted_sheet_name():
    """Review 3: without the sheet name the note pointed at the first sheet."""
    sent = f"'Trang tính1'!A1:Z{M}"
    result = await read("'Trang tính1'!A:Z", sent, rows_of(2, width=26))
    assert f"read 'Trang tính1'!AA1:AZ{M} to see them]" in result.text


@pytest.mark.asyncio
async def test_row_numbers_follow_the_range_google_read():
    """Review 3: Google reads A300:B1 as A1:B300; the note counts from row 1."""
    result = await read("A300:B1", "A1:B300", rows_of(300))
    assert f"[Host: rows 1-{N} shown; 100 more row(s) not shown; " in result.text
    assert f"read again from row {M} to see them]" in result.text


@pytest.mark.asyncio
async def test_a_first_row_over_the_budget_is_cut_on_a_cell_and_says_so():
    """Review 3: capped() cut row 1 while the note said it was shown."""
    wide = [["本" * 199] * 26, ["v2", "x"], ["v3", "x"]]
    result = await read("A1:Z5", "A1:Z5", wide)
    text = result.text
    assert "[Host: truncated" not in text
    assert len(text.encode("utf-8")) <= MAX_RESULT_BYTES
    note = next(line for line in text.splitlines() if "is cut after" in line)
    kept = int(note.split("cut after ", 1)[1].split(" ", 1)[0])
    assert 0 < kept < 26
    letter = chr(ord("A") + kept)
    assert f"read {letter}1:Z1 to see the rest]" in note
    # The short rows after it still fit, so they show and no row note is needed.
    assert "v2,x" in text and "v3,x" in text and "rows 1-" not in text


@pytest.mark.asyncio
async def test_a_byte_cut_on_an_open_read_keeps_the_may_go_on_wording():
    """Review 3: 200 rows back (blank probe row) and a byte cut gave an exact count."""
    result = await read(
        "A:E", f"A1:E{M}", rows_of(N, width=5, cell="Active Hanoi 2026")
    )
    assert "at least " in result.text and "more row(s) not shown" in result.text


@pytest.mark.parametrize(
    "written",
    [
        "'" + "a" * 64 + "'!A100000:Z",
        "'" + "a''" * 25 + "'",
        "x" * 64,
        "'" + "b" * 60 + "'!A:Z",
    ],
)
def test_a_dumped_range_validates_again_unchanged(written):
    """Review 3: the registry dumps and re-validates; the bounded form must survive."""
    try:
        args = SheetsReadArgs(spreadsheet_id=SHEET_ID, range=written)
    except ValidationError:
        return  # refused on the first validation is fine; never accepted-then-refused
    again = SheetsReadArgs.model_validate(args.model_dump())
    assert again.range == args.range


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["本" * 64, "\U0001f600" * 64, "x" * 64])
async def test_long_sheet_names_never_push_the_csv_into_the_generic_cut(name):
    """Review 4: the notes repeat the sheet name; the reserve is their real size."""
    quoted = f"'{name}'"
    sent = f"{quoted}!A1:Z{M}"
    wide_first = [f"c{n}" + "本" * 190 for n in range(26)]
    rows = [wide_first] + rows_of(N, width=26, cell="y")
    path = f"/v4/spreadsheets/{SHEET_ID}/values/{quote(sent, safe='')}"
    google = FakeGoogle().on("GET", path, ok({"range": sent, "values": rows}))
    result = await run(
        runtime_for(google),
        "google.sheets.read_range",
        {"spreadsheet_id": SHEET_ID, "range": f"{quoted}!A:Z"},
    )
    text = result.text
    assert "[Host: truncated" not in text
    assert len(text.encode("utf-8")) <= MAX_RESULT_BYTES
    assert "is cut after" in text and "column Z is filled" in text
    note = next(line for line in text.splitlines() if line.startswith("[Host: rows 1-"))
    last = int(note.split("rows 1-", 1)[1].split(" ", 1)[0])
    # Row 1 is the cut wide row; row n of the sheet is v(n-1) in rows_of.
    assert text.rstrip().endswith(f"v{last - 1}," + ",".join(["y"] * 25))
    assert f"read again from row {last + 1} to see them]" in note


@pytest.mark.asyncio
@pytest.mark.parametrize("written", ["T12", "Q1", "Jan2026"])
async def test_an_empty_cell_shaped_read_says_it_may_be_a_sheet(written):
    """Review 4: a sheet named T12 read as cell T12 looked like an empty sheet."""
    cell = written.upper()
    result = await read(written, cell, [])
    assert (
        f"[Host: cell {cell} is empty; if that was a sheet name, quote it as written"
        in (result.text)
    )
    # Review 5: the note never names the tab in its upper-cased form.
    assert "'JAN2026'" not in result.text
    quoted = await read(f"'{written}'", f"'{written}'!A1:Z{M}", rows_of(2))
    assert "is a sheet name" not in quoted.text


def test_the_description_says_to_quote_cell_shaped_sheet_names():
    from src.infrastructure.google_connectors.runtime import TOOLS

    (tool,) = [t for t in TOOLS if t.name == "google.sheets.read_range"]
    assert "'T12'!A:D" in tool.description
