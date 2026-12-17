"""Bounded parsing of untrusted OCR-model Markdown/HTML tables (ADR-225, shared by scorer and OCR-2)."""

from src.application.services import ocr_markup as om


def test_html_table_spans_and_headers():
    html = (
        "<table><tr><th rowspan='2'>Tổ</th><th colspan=\"2\">Điểm</th></tr>"
        "<tr><td>Toán</td><td>Văn<br>kỳ 1</td></tr></table>"
    )
    (table,) = om.parse_html_tables(html)
    assert table.rows[0][0] == om.Cell("Tổ", 2, 1, True)
    assert table.rows[0][1].colspan == 2
    assert table.rows[1][1].text == "Văn kỳ 1"
    assert om.expand_grid(table) == [["Tổ", "Điểm", ""], ["", "Toán", "Văn kỳ 1"]]


def test_invalid_or_huge_spans_are_clamped():
    html = '<table><tr><td rowspan="x">a</td><td colspan="-3">b</td><td colspan="99999">c</td></tr></table>'
    (table,) = om.parse_html_tables(html)
    assert [(c.rowspan, c.colspan) for c in table.rows[0]] == [(1, 1), (1, 1), (1, 1)]
    html = '<table><tr><td colspan="500">a</td></tr></table>'
    assert om.parse_html_tables(html)[0].rows[0][0].colspan == om.MAX_SPAN


def test_bounds_truncate_rows_columns_tables_and_cell_text():
    row = "<tr>" + "<td>x</td>" * (om.MAX_COLUMNS + 5) + "</tr>"
    html = "<table>" + row * (om.MAX_ROWS + 10) + "</table>"
    (table,) = om.parse_html_tables(html)
    assert len(table.rows) == om.MAX_ROWS and all(
        len(r) == om.MAX_COLUMNS for r in table.rows
    )
    many = "<table><tr><td>a</td></tr></table>" * (om.MAX_TABLES + 3)
    assert len(om.parse_html_tables(many)) == om.MAX_TABLES
    long_cell = (
        "<table><tr><td>" + "a" * (om.MAX_CELL_CHARS + 50) + "</td></tr></table>"
    )
    assert len(om.parse_html_tables(long_cell)[0].rows[0][0].text) == om.MAX_CELL_CHARS


def test_expand_grid_stays_bounded_for_hostile_spans():
    table = om.Table(
        rows=[[om.Cell("a", om.MAX_SPAN, om.MAX_SPAN)] for _ in range(om.MAX_ROWS)]
    )
    grid = om.expand_grid(table)
    assert len(grid) <= om.MAX_ROWS and all(len(row) <= om.MAX_COLUMNS for row in grid)


def test_nested_tables_become_cell_text_and_unclosed_markup_is_kept():
    html = (
        "<table><tr><td>a<table><tr><td>b</td></tr></table></td><td>c</td></tr></table>"
    )
    (table,) = om.parse_html_tables(html)
    assert [c.text for c in table.rows[0]] == ["ab", "c"]
    (unclosed,) = om.parse_html_tables("<table><tr><td>x<td>y")
    assert [c.text for c in unclosed.rows[0]] == ["x", "y"]
    assert om.parse_html_tables("<table></table>") == []
    assert om.parse_html_tables("no table") == []


def test_pipe_tables_drop_separator_rows():
    text = "trước\n| A | B |\n|:--|--:|\n| C | D |\n\nsau\n| E |"
    tables = om.parse_pipe_tables(text)
    assert [[[c.text for c in r] for r in t.rows] for t in tables] == [
        [["A", "B"], ["C", "D"]],
        [["E"]],
    ]


def test_markdown_to_text_flattens_markup_and_tables():
    markup = (
        "# Tiêu đề\n\n**Đậm** và __nghiêng__\n```\nmã\n```\n"
        '<img src="images/bbox_1_2_3_4.jpg" />\n'
        "<table><tr><td>A</td><td></td><td>B &amp; C</td></tr></table>\nCuối"
    )
    assert om.markdown_to_text(markup) == "Tiêu đề\nĐậm và nghiêng\nmã\nA B & C\nCuối"
    assert om.count_images(markup) == 1
    assert om.markdown_to_text("") == ""
