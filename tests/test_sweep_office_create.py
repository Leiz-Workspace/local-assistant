"""Regression tests for the office creation sweep: Markdown "<", prose fences, scatter charts,
default chart anchors, EXIF orientation and formatted numbers in converted CSV."""

import io
import os
import tempfile
import zipfile
from uuid import uuid4

import pytest
from docx import Document
from PIL import Image

from src.application.services.office_plan_contract import (
    validate_plan,
    validate_workbook_plan,
)
from src.infrastructure import office_output_checks as checks
from src.infrastructure.office_create import OfficeWorker
from src.infrastructure.office_create_worker import (
    build_docx,
    build_xlsx,
    guard_csv,
    guard_cell,
    png_bytes,
    render_markdown,
)

needs_office = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap") or not os.path.exists("/usr/bin/libreoffice"),
    reason="needs /usr/bin/bwrap and /usr/bin/libreoffice",
)
needs_sandbox = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)


def rejected(data):
    """Report whether the Markdown verifier refuses the text."""
    try:
        checks.verify_markdown_output(data.encode())
    except checks.OutputRejected:
        return True
    return False


def markdown(*blocks):
    """Render a /md plan of the given blocks and verify it like the worker does."""
    output = render_markdown(
        validate_plan("md", {"title": "t", "blocks": list(blocks)})
    )
    assert checks.verify_markdown_output(output)
    return output.decode()


# --- [11] "<" in created Markdown ----------------------------------------------------------------


def test_markdown_less_than_is_no_entity_and_code_spans_stay_raw():
    """A "<" before a space stays as typed, one that could open a tag gets a backslash, and a
    code span keeps "Vec<T>" raw; no "&lt;" entity is written anywhere."""
    text = markdown(
        {"type": "heading", "level": 1, "text": "So sánh giá < 5 triệu"},
        {
            "type": "paragraph",
            "text": "Dùng `Vec<T>` khi n < 10, giá <5 và <script>x</script>.",
        },
        {"type": "list", "ordered": False, "items": ["a < b", "`x<y>`"]},
    )
    assert "&lt;" not in text
    assert text.startswith("# So sánh giá < 5 triệu\n")
    assert "Dùng `Vec<T>` khi n < 10, giá \\<5 và \\<script>x\\</script>." in text
    assert "- a < b\n- `x<y>`" in text


def test_markdown_code_spans_in_table_cells_and_beside_links_stay_raw():
    """A span that pairs inside its own table cell, or sits beside a plain http link, keeps
    "Vec<T>" raw."""
    text = markdown(
        {"type": "table", "header": ["Kiểu", "Giá"], "rows": [["`Vec<T>`", "x < 1"]]},
        {"type": "paragraph", "text": "[docs](https://example.org)\n`Vec<T>`"},
        {"type": "paragraph", "text": "Xem [link](https://a.b) và `Vec<T>`"},
    )
    assert "| `Vec<T>` | x < 1 |" in text
    assert "[docs](https://example.org)\n`Vec<T>`" in text
    assert "Xem [link](https://a.b) và `Vec<T>`" in text


def test_markdown_spans_split_by_a_cell_or_beside_a_hiding_link_are_escaped():
    """A span cut by a table pipe, a cell with an unpaired backtick, or a link whose title or
    destination could swallow a backtick still stops the trust (the backslash shows)."""
    text = markdown(
        {"type": "table", "header": ["A"], "rows": [["`Vec<T>` x`"], ["`a|b<c>`"]]},
        {"type": "paragraph", "text": '[t](https://e.org "x") và `Vec<T>`'},
        {"type": "paragraph", "text": "[t](https://e.org/a(b)) và `Vec<T>`"},
    )
    assert "| `Vec\\<T>` x` |" in text
    assert "| `a\\|b\\<c>` |" in text
    assert '[t](https://e.org "x") và `Vec\\<T>`' in text
    assert "[t](https://e.org/a(b)) và `Vec\\<T>`" in text


def test_markdown_user_backslash_before_less_than_stays_one_escape():
    """An already escaped "<" is not escaped twice; an escaped backslash before it is."""
    text = markdown({"type": "paragraph", "text": "a \\<b> c \\\\<d>"})
    assert "a \\<b> c \\\\\\<d>" in text


@pytest.mark.parametrize(
    "accepted",
    [
        "Dùng `Vec<T>` ở đây.\n",
        "n < 10 và a \\<b>\n",
        "cuối dòng <\n",
        "`` a`<b>`b ``\n",
        "```a```\n`<b>`\n",
        "# A\n\n```\n<b>\n```\n",
        "x `\n\n`<b>`\n",
        "| `<b>` | y |\n| --- | --- |\n",
        "Xem [link](https://a.b) và `Vec<T>`\n",
        # A line indented four spaces is code, not the closing fence.
        "```\n    ```\n<b>\n```\n",
    ],
)
def test_markdown_verifier_accepts_escaped_or_spanned_less_than(accepted):
    """Backslash escapes, a following space and trusted code spans pass the verifier."""
    assert not rejected(accepted)


@pytest.mark.parametrize(
    "hostile",
    [
        "<b>x</b>\n",
        "a \\\\<b>\n",
        "<http://example.org>\n",
        "<x@example.org>\n",
        "[`<b>`\nx ``\n",
        "`<b>` ``\n",
        "x \\``<b>`\n",
        "| `x | y` `<b>` |\n",
        "| a | b |\n| - | - |\n| `x` | y` `<b>` |\n",
        "| `a\\|b` `<c>` |\n| - |\n",
        "[a](https://e.org/`) `<b>`\n",
        '[a](https://e.org "t\n`") `<b>`\n',
        "[a](http://a\\)`) <b>`\n",
        "[a](http://x(`)) <b>`\n",
        "[a](<http://x`>) `<b>`\n",
        "[a](http://x\n`) <b>`\n",
        "`a\r\r<b>`\n",
        "```a```\n<b>\n```\n",
        # An indented fence may sit in a list item that ends before its closing fence.
        "- item\n  ```\n<script>alert(1)</script>\n```\n",
        "1. item\n   ```\n<img src=x onerror=alert(1)>\n   ```\n",
        " ```\n```\n<script>\n```\n",
        # Only a CommonMark closer (at most three spaces) ends a fence.
        "```\n    ```\n```\n<script>\n```\n",
        "```\n  ```\n<b>\n```\n",
    ],
)
def test_markdown_verifier_still_refuses_raw_html(hostile):
    """Raw tags, autolinks, an even backslash run, and "<" in spans CommonMark (or a common
    parser) may read differently all stay refused."""
    assert rejected(hostile)


# --- [16] prose lines that would open a fence ------------------------------------------------


@pytest.mark.parametrize(
    "block,expected",
    [
        (
            {"type": "paragraph", "text": "```python\nprint(1)"},
            "\\```python\nprint(1)",
        ),
        ({"type": "paragraph", "text": "~~~"}, "\\~\\~\\~"),
        (
            {"type": "paragraph", "text": "Ví dụ:\n```bash\nls"},
            "Ví dụ:\n\\```bash\nls",
        ),
        (
            {"type": "list", "ordered": False, "items": ["Bước 1\n```\nx <b>"]},
            "- Bước 1\n  \\```\n  x \\<b>",
        ),
        (
            {"type": "paragraph", "text": "```python\nprint(a<b)\n```"},
            "\\```python\nprint(a\\<b)\n\\```",
        ),
        ({"type": "paragraph", "text": "> ~~~x", "style": "quote"}, "> > \\~\\~\\~x"),
    ],
)
def test_prose_fence_lines_are_escaped_and_pass(block, expected):
    """A prose line opening with ``` or ~~~ is written as escaped text instead of failing."""
    assert expected in markdown(block)


# The exact text tests/test_sweep_office_preview.mjs renders in Aevra's preview.
PREVIEW_FENCE_TEXT = "Ví dụ:\n\\```python\nprint(1)\n\n\\~\\~\\~\n\n- Bước 1\n  \\```\n"


def test_prose_fence_escape_is_one_backslash_before_a_backtick_run():
    """Only the first backtick of the run gets a backslash, so Aevra's preview, which reads
    code spans before escapes, shows the run as typed (checked in the .mjs test)."""
    text = markdown(
        {"type": "paragraph", "text": "Ví dụ:\n```python\nprint(1)"},
        {"type": "paragraph", "text": "~~~"},
        {"type": "list", "ordered": False, "items": ["Bước 1\n```"]},
    )
    assert text == PREVIEW_FENCE_TEXT
    assert "\\`\\`" not in text


def test_inline_triple_backtick_span_and_code_block_are_left_alone():
    """A run with a closer on its line is a code span, not a fence; code blocks keep fences."""
    text = markdown(
        {"type": "paragraph", "text": "```a<b>```"},
        {"type": "code", "text": "x = '<b>'\n~~~", "language": "python"},
    )
    assert "```a<b>```" in text and "```python\nx = '<b>'\n~~~\n```" in text


# --- [12] scatter charts -----------------------------------------------------------------------


def chart_xml(plan):
    """Build the workbook and return its chart parts."""
    content, _, _ = build_xlsx(validate_workbook_plan(plan))
    with zipfile.ZipFile(io.BytesIO(content)) as package:
        return [
            package.read(name).decode()
            for name in sorted(package.namelist())
            if name.startswith("xl/charts/chart")
        ]


def sheet(charts, rows=None):
    """Return a one-sheet workbook plan with the given charts."""
    rows = rows or [
        ["Chiều cao", "Cân nặng", "Tuổi"],
        [150, 50, 20],
        [180, 60, 30],
        [160, 72, 25],
    ]
    return {"title": "t", "sheets": [{"name": "S", "rows": rows, "charts": charts}]}


def test_scatter_series_draw_point_markers_without_a_line():
    """Every scatter series has filled circle markers, no line and no smoothing."""
    (xml,) = chart_xml(
        sheet([{"type": "scatter", "data": "B1:C4", "categories": "A2:A4"}])
    )
    assert '<scatterStyle val="lineMarker"/>' in xml
    assert xml.count('<symbol val="circle"/>') == 2
    assert xml.count('<smooth val="0"/>') == 2
    assert '<symbol val="none"/>' not in xml
    series = xml.split("<ser>")[1:]
    assert len(series) == 2
    assert all("<a:noFill/>" in part.split("<marker>")[0] for part in series)
    # Each marker has its own fill (LibreOffice draws an unfilled one white), per series.
    markers = [part.split("<marker>")[1].split("</marker>")[0] for part in series]
    assert '<a:srgbClr val="4472C4"/>' in markers[0]
    assert '<a:srgbClr val="ED7D31"/>' in markers[1]


def test_other_chart_types_keep_their_defaults():
    """A line chart is unchanged: no scatter markers are forced on it."""
    (xml,) = chart_xml(
        sheet([{"type": "line", "data": "B1:B4", "categories": "A2:A4"}])
    )
    assert "circle" not in xml and "scatterStyle" not in xml


# --- [13] default chart anchors ----------------------------------------------------------------


def test_charts_without_anchor_are_stacked_not_overlapping():
    """Default anchors move down one chart height per earlier chart on the sheet."""
    plan = validate_workbook_plan(
        sheet(
            [
                {"type": "column", "data": "B1:B4", "categories": "A2:A4"},
                {"type": "pie", "data": "B1:B4", "categories": "A2:A4"},
                {"type": "line", "data": "B1:B4", "categories": "A2:A4"},
            ]
        )
    )
    assert [chart["anchor"] for chart in plan["sheets"][0]["charts"]] == [
        "E2",
        "E18",
        "E34",
    ]


def test_explicit_anchor_is_kept_and_counts_for_the_next_default():
    """An explicit anchor stays as given; a later default still skips its slot."""
    plan = validate_workbook_plan(
        sheet(
            [
                {"type": "column", "data": "B1:B4", "anchor": "E2"},
                {"type": "pie", "data": "B1:B4"},
            ]
        )
    )
    assert [chart["anchor"] for chart in plan["sheets"][0]["charts"]] == ["E2", "E18"]


@pytest.mark.parametrize(
    "anchors,expected",
    [
        (["E18", None], ["E18", "E2"]),
        ([None, "E2"], ["E18", "E2"]),
        (["E5", None], ["E5", "E21"]),
        (["E10", None, None], ["E10", "E26", "E42"]),
        ([None, "E40", None], ["E2", "E40", "E18"]),
        (["A30", None], ["A30", "E2"]),
    ],
)
def test_default_anchor_skips_the_rows_of_every_explicit_chart(anchors, expected):
    """A default chart takes the first CHART_ROWS free rows, explicit charts included."""
    charts = [{"type": "column", "data": "B1:B4"} for _ in anchors]
    for chart, anchor in zip(charts, anchors, strict=True):
        if anchor is not None:
            chart["anchor"] = anchor
    plan = validate_workbook_plan(sheet(charts))
    assert [chart["anchor"] for chart in plan["sheets"][0]["charts"]] == expected


def test_explicit_anchor_on_another_sheet_takes_the_default_place():
    """Live 2026-12-05: a chart anchored on another sheet failed the whole workbook. The
    anchor only places the chart, so the chart keeps its own sheet and the default place."""
    plan = sheet(
        [
            {"type": "column", "data": "B1:B4", "anchor": "X!E2"},
            {"type": "pie", "data": "B1:B4"},
        ]
    )
    plan["sheets"].append({"name": "X", "rows": [[1]]})
    clean = validate_workbook_plan(plan)
    assert [chart["anchor"] for chart in clean["sheets"][0]["charts"]] == ["E2", "E18"]
    assert "charts" not in clean["sheets"][1] or clean["sheets"][1]["charts"] == []


def test_an_anchor_on_an_unknown_sheet_is_still_refused():
    from src.application.services.office_plan_contract import OfficePlanError

    plan = sheet([{"type": "column", "data": "B1:B4", "anchor": "Missing!E2"}])
    with pytest.raises(OfficePlanError):
        validate_workbook_plan(plan)


def test_stacked_default_anchors_reach_the_drawing():
    """The drawing part holds two different anchor rows for two default charts."""
    content, _, charts = build_xlsx(
        validate_workbook_plan(
            sheet(
                [
                    {"type": "column", "data": "B1:B4"},
                    {"type": "pie", "data": "B1:B4"},
                ]
            )
        )
    )
    with zipfile.ZipFile(io.BytesIO(content)) as package:
        drawing = package.read("xl/drawings/drawing1.xml").decode()
    assert charts == 2
    assert "<row>1</row>" in drawing and "<row>17</row>" in drawing


# --- [14] EXIF orientation ---------------------------------------------------------------------


def jpeg(orientation=None, size=(400, 200)):
    """Return a JPEG with an optional EXIF orientation tag."""
    image = Image.new("RGB", size, (200, 30, 30))
    image.paste((20, 20, 220), (0, 0, size[0] // 4, size[1]))
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    output = io.BytesIO()
    image.save(output, format="JPEG", exif=exif.tobytes())
    return output.getvalue()


@pytest.mark.parametrize(
    "orientation,size",
    [(6, (200, 400)), (8, (200, 400)), (3, (400, 200)), (1, (400, 200))],
)
def test_png_bytes_applies_exif_orientation(orientation, size):
    """A phone photo is re-encoded upright, with the turned width and height."""
    data, width, height = png_bytes(jpeg(orientation))
    with Image.open(io.BytesIO(data)) as image:
        assert image.size == size == (width, height)
        assert image.getexif().get(0x0112) is None


def test_png_bytes_without_exif_keeps_its_size():
    """An image with no EXIF data is unchanged in size."""
    assert png_bytes(jpeg())[1:] == (400, 200)


def test_docx_places_a_turned_photo_in_portrait():
    """The Word image extent follows the upright aspect ratio."""
    identifier = str(uuid4())
    plan = validate_plan(
        "docx",
        {
            "title": "t",
            "blocks": [{"type": "image", "artifact_id": identifier, "width_cm": 6}],
        },
        allow_images=True,
    )
    content = build_docx(plan, {identifier: jpeg(6)})[0]
    document = Document(io.BytesIO(content))
    (shape,) = document.inline_shapes
    assert shape.height > shape.width


# --- [15] formatted numbers in converted CSV --------------------------------------------------


@pytest.mark.parametrize(
    "cell",
    [
        "-1,234,567",
        "-5%",
        "-12.3%",
        "-1,500 ₫",
        "-1,500\u00a0₫",
        "-1,500 đ",
        "-1,500đ",
        "-1,500\u00a0đ",
        "-$1,234.56",
        "+5%",
        "-3.50",
    ],
)
def test_formatted_numbers_are_not_guarded(cell):
    """The shown form of a numeric cell carries no formula and keeps its value."""
    assert checks.numeric(cell) and guard_cell(cell) == cell


@pytest.mark.parametrize(
    "cell",
    [
        "-1+1",
        "=1",
        "@SUM(1)",
        "-1,23",
        "-5%%",
        "-1,234,567+1",
        "-5 VND",
        "-đ1,500",
        "-1 đđ",
        "-1 đ+1",
        "-1 Đ",
        "-",
        "+",
        "-1,234,5678",
    ],
)
def test_formula_like_text_is_still_guarded(cell):
    """Text that is not exactly a formatted number is still prefixed."""
    assert not checks.numeric(cell) and guard_cell(cell) == "'" + cell


def test_guard_csv_keeps_libreoffice_formatted_negatives():
    """A LibreOffice "as shown" export of negative amounts passes unguarded and verified."""
    data, guarded = guard_csv('"Lỗ","-1,234,567",-5%,"=1+1"\n'.encode())
    assert data.decode("utf-8-sig") == 'Lỗ,"-1,234,567",-5%,\'=1+1\r\n'
    assert guarded == 1 and checks.verify_csv_output(data) == dict(rows=1)


def formatted_workbook():
    """Return an XLSX with negative numbers shown with thousands, percent and currency formats."""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Khoản", "Số tiền", "Tỷ lệ", "Đồng", "Chữ", "VNĐ"])
    sheet.append(["Lỗ", -1234567, -0.05, -1500, "-x", -2500])
    sheet["B2"].number_format = "#,##0"
    sheet["C2"].number_format = "0%"
    sheet["D2"].number_format = '#,##0" ₫"'
    sheet["F2"].number_format = '#,##0 "đ"'
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


@needs_office
@pytest.mark.asyncio
async def test_convert_xlsx_to_csv_keeps_formatted_negatives_as_numbers():
    """The real sandboxed conversion keeps formatted negative numbers and guards only text."""
    with tempfile.TemporaryFile() as stream:
        stream.write(formatted_workbook())
        stream.seek(0)
        table, result = await OfficeWorker().convert(stream, "xlsx", "csv")
    lines = table.decode("utf-8-sig").splitlines()
    assert lines[1] == 'Lỗ,"-1,234,567",-5%,"-1,500 ₫",\'-x,"-2,500 đ"'
    assert result["guarded_cells"] == 1


@needs_sandbox
@pytest.mark.asyncio
async def test_convert_reply_reports_the_guarded_cell_count(tmp_path):
    """The /convert reply tells CORE how many CSV cells got an apostrophe."""
    from test_document_tools import FakeOffice, run_turn, tools_for

    from src.infrastructure.artifact_store import ArtifactStore

    class GuardingOffice(FakeOffice):
        """Answer a conversion with a guarded CSV and its check counts."""

        def __init__(self, guarded):
            super().__init__("\ufeffa,'=1\r\n".encode())
            self.guarded = guarded

        async def convert(self, source, suffix, target):
            return self.content, dict(rows=1, guarded_cells=self.guarded)

    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root)
    try:
        owner = uuid4()
        store.put(
            owner,
            formatted_workbook(),
            name="so lieu.xlsx",
            kind="files",
            source="upload",
        )
        replies = []
        for guarded in (2, 0):
            outcome = await run_turn(
                tools_for(store, office=GuardingOffice(guarded)),
                "/convert so lieu.xlsx csv",
                owner=owner,
            )
            assert outcome.state == "done", outcome.code
            replies.append(outcome.evidence.decode())
    finally:
        store.close()
    assert "Có 2 ô được thêm dấu ' như vậy." in replies[0]
    assert "được thêm dấu ' như vậy" not in replies[1]
