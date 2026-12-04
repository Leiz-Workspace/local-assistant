"""The creation summary shows a table's column titles and first-column labels (ADR-203 §19).

The answer is told to name the created file's main content. With only sheet names and row
counts it guessed: a live run described the columns "Tên, RAM, Bộ nhớ, Camera, Pin" for a
sheet whose columns were "Tên mẫu, Giá tham khảo, Điểm nổi bật, Nguồn thông tin".
"""

import unicodedata

from apps.harness import document_tools
from apps.harness.document_tools import (
    PREVIEW_BYTES,
    PREVIEW_CHARS,
    PREVIEW_COLUMNS,
    PREVIEW_ROWS,
    PREVIEW_SHEETS,
    describe_plan,
)
from src.application.services.office_plan_contract import validate_plan


def workbook(sheets):
    return validate_plan("xlsx", {"title": "So sánh", "sheets": sheets})


def phone_sheet(name="Danh_sach", header=True):
    return {
        "name": name,
        "header": header,
        "rows": [
            ["Tên mẫu", "Giá tham khảo (VNĐ)", "Điểm nổi bật", "Nguồn thông tin"],
            ["Samsung Galaxy S25 Ultra", None, "Camera 200MP", "https://example.com/a"],
            ["POCO F7 Pro", 9990000, "Màn hình 120Hz", "https://example.com/b"],
        ],
    }


def test_the_xlsx_summary_names_the_real_columns_and_rows():
    lines, stats = describe_plan("xlsx", workbook([phone_sheet()]))
    text = "\n".join(lines)
    assert (
        "Tiêu đề cột (4 cột): Tên mẫu | Giá tham khảo (VNĐ) | Điểm nổi bật | Nguồn thông tin"
        in text
    )
    assert (
        "Nhãn các dòng (ô đầu mỗi dòng, không phải tên cột): Samsung Galaxy S25 Ultra | POCO F7 Pro"
        in text
    )
    assert "Cột chưa có dữ liệu" not in text
    assert stats["sheets"] == 1


def test_a_titled_column_with_no_data_is_named_as_empty():
    """A live reply called the empty price column estimated prices."""
    sheet = phone_sheet()
    for row in sheet["rows"][1:]:
        row[1] = None
    sheet["rows"][0].append(None)
    sheet["rows"][1].append("")
    text = "\n".join(describe_plan("xlsx", workbook([sheet]))[0])
    assert "Cột chưa có dữ liệu: Giá tham khảo (VNĐ) | cột 5" in text
    headless = phone_sheet(header=False)
    assert "Cột chưa có dữ liệu" not in "\n".join(
        describe_plan("xlsx", workbook([headless]))[0]
    )


def test_a_sheet_without_a_header_shows_its_first_row_and_every_label():
    lines, _ = describe_plan("xlsx", workbook([phone_sheet(header=False)]))
    text = "\n".join(lines)
    assert "Dòng 1 (4 cột): Tên mẫu |" in text
    assert (
        "Nhãn các dòng (ô đầu mỗi dòng, không phải tên cột): Tên mẫu | Samsung Galaxy S25 Ultra | POCO F7 Pro"
        in text
    )


def test_previews_are_bounded_single_line_and_marked_when_cut():
    long = "x" * 100
    header = [f"C{i}\nmore" for i in range(PREVIEW_COLUMNS + 3)]
    rows = [header] + [[f"row {i} " + long] for i in range(PREVIEW_ROWS + 5)]
    sheets = [{"name": f"S{i}", "header": True, "rows": rows} for i in range(6)]
    rows = [header] + [[f"r{i} " + long] for i in range(PREVIEW_ROWS + 5)]
    sheets = [{"name": f"S{i}", "header": True, "rows": rows} for i in range(6)]
    lines, _ = describe_plan("xlsx", workbook(sheets))
    titles = [line for line in lines if "Tiêu đề cột" in line]
    labels = [line for line in lines if "Nhãn các dòng" in line]
    assert len(titles) == len(labels) == PREVIEW_SHEETS
    assert "C0 more | C1 more" in titles[0]
    assert f"({PREVIEW_COLUMNS + 3} cột)" in titles[0] and titles[0].endswith(" | …")
    assert "(+5 dòng)" in labels[0]
    cells = labels[0].split(": ", 1)[1].split(" | ")[:PREVIEW_ROWS]
    assert all(len(cell) == PREVIEW_CHARS and cell.endswith("…") for cell in cells)
    assert all("\n" not in line for line in lines)


def test_formula_cells_show_their_formula_and_empty_labels_are_skipped():
    plan = workbook(
        [
            {
                "name": "Lương",
                "header": True,
                "rows": [
                    ["Tên", "Lương"],
                    ["An", 100],
                    [None, 5],
                    [{"formula": "=B2+B3"}, "=SUM(B2:B3)"],
                ],
            }
        ]
    )
    text = "\n".join(describe_plan("xlsx", plan)[0])
    assert "Nhãn các dòng (ô đầu mỗi dòng, không phải tên cột): An | =B2+B3" in text


def test_the_csv_summary_names_its_header_and_labels():
    plan = validate_plan(
        "csv",
        {
            "title": "Lớp",
            "header": ["Họ tên", "Điểm"],
            "rows": [["Lan", 9], ["Minh", 8.5]],
        },
    )
    text = "\n".join(describe_plan("csv", plan)[0])
    assert "Tiêu đề cột (2 cột): Họ tên | Điểm" in text
    assert "Nhãn các dòng (ô đầu mỗi dòng, không phải tên cột): Lan | Minh" in text
    headless = validate_plan("csv", {"title": "Lớp", "rows": [["Lan", 9]]})
    assert "Dòng 1 (2 cột): Lan | 9" in "\n".join(describe_plan("csv", headless)[0])


def test_an_empty_sheet_adds_no_preview():
    plan = workbook([{"name": "Trống", "rows": []}, {"name": "Có", "rows": [["a", 1]]}])
    lines, _ = describe_plan("xlsx", plan)
    assert sum("Dòng 1" in line for line in lines) == 1
    assert document_tools.preview_lines([], True) == []


def test_data_rows_wider_than_the_header_are_reported():
    """A two-cell header over 50-cell rows must not read as a two-column table."""
    plan = workbook([{"name": "A", "header": True, "rows": [["h1", "h2"], ["a"] * 50]}])
    text = "\n".join(describe_plan("xlsx", plan)[0])
    assert "Tiêu đề cột (50 cột): h1 | h2 | …" in text
    csv = validate_plan(
        "csv", {"title": "t", "header": ["a", "b"], "rows": [[1, 2, 3, 4]]}
    )
    assert "Tiêu đề cột (4 cột): a | b | …" in "\n".join(describe_plan("csv", csv)[0])


def test_blank_title_cells_and_an_empty_first_row_are_marked():
    plan = workbook(
        [
            {"name": "A", "header": True, "rows": [[None, "x"], ["a", 1]]},
            {"name": "B", "rows": [[], ["b"]]},
        ]
    )
    text = "\n".join(describe_plan("xlsx", plan)[0])
    assert "Tiêu đề cột (2 cột): (trống) | x" in text
    assert "Dòng 1 (1 cột): (trống) | …" in text


def test_a_cut_never_drops_a_vietnamese_mark_or_ends_in_a_joiner():
    decomposed = "a" * 38 + unicodedata.normalize("NFD", "ệ") + "b" * 5
    cut = document_tools.preview_cell(decomposed)
    assert cut == "a" * 38 + "ệ…"
    marks = "a" * 38 + "e" + "\u0323\u0302" * 2 + "b" * 5
    cut = document_tools.preview_cell(marks)
    kept = len(cut) - 1
    assert not unicodedata.combining(unicodedata.normalize("NFC", marks)[kept])
    family = "a" * 37 + "\U0001f468\u200d\U0001f469\u200d\U0001f467" + "b" * 5
    cut = document_tools.preview_cell(family)
    assert "\u200d…" not in cut and cut.endswith("…")


def test_dense_multibyte_previews_stay_within_the_byte_budget():
    """Dense CJK cells once pushed the agent-loop observation past its 8 KiB compaction."""
    cell = "中文词汇表" * 9
    sheets = [
        {
            "name": f"Bai_{i}",
            "header": True,
            "rows": [[cell] * 10] + [[cell] + [1] * 9] * 8,
        }
        for i in range(6)
    ]
    lines, _ = describe_plan("xlsx", workbook(sheets))
    preview = [line for line in lines if line.startswith("  ")]
    assert sum(len(line.encode()) + 1 for line in preview) <= PREVIEW_BYTES + 200
    assert any("được lược" in line for line in preview)
    assert all(f"- Bai_{i}:" in "\n".join(lines) for i in range(6))
    assert len("\n".join(lines).encode()) < 8192 - 1024


def test_every_creation_plan_forbids_invented_sourced_figures():
    """A live workbook filled a 'Giá tham khảo' column with made-up prices and no note."""
    for kind in document_tools.INSTRUCTIONS:
        task = document_tools.INSTRUCTIONS[kind] + document_tools.COMMON
        assert "Never invent figures that must come from a source" in task
        assert "leave those cells or values empty" in task
