"""The creation summary shows a table's column titles and first-column labels (ADR-203 §19).

The answer is told to name the created file's main content. With only sheet names and row
counts it guessed: a live run described the columns "Tên, RAM, Bộ nhớ, Camera, Pin" for a
sheet whose columns were "Tên mẫu, Giá tham khảo, Điểm nổi bật, Nguồn thông tin".
"""

import unicodedata

import pytest

from apps.harness import document_tools
from apps.harness.document_tools import (
    PREVIEW_BYTES,
    PREVIEW_CHARS,
    PREVIEW_COLUMNS,
    PREVIEW_ROW_CELLS,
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


def test_the_xlsx_summary_shows_the_first_rows_as_rows():
    lines, stats = describe_plan("xlsx", workbook([phone_sheet()]))
    text = "\n".join(lines)
    assert (
        "Dòng 1, tiêu đề cột (bảng rộng 4 cột): A: Tên mẫu | B: Giá tham khảo (VNĐ) | "
        "C: Điểm nổi bật | D: Nguồn thông tin" in text
    )
    assert "Dòng 2: Samsung Galaxy S25 Ultra | (trống) | Camera 200MP | https" in text
    assert "Dòng 3: POCO F7 Pro | 9990000 | Màn hình 120Hz |" in text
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
    assert "Cột chưa có dữ liệu: B: Giá tham khảo (VNĐ) | E: (trống)" in text
    headless = phone_sheet(header=False)
    assert "Cột chưa có dữ liệu" not in "\n".join(
        describe_plan("xlsx", workbook([headless]))[0]
    )


def test_a_sheet_without_a_header_shows_its_first_row_and_then_data_rows():
    lines, _ = describe_plan("xlsx", workbook([phone_sheet(header=False)]))
    text = "\n".join(lines)
    assert "Dòng 1 (bảng rộng 4 cột): Tên mẫu |" in text
    assert "Dòng 2: Samsung Galaxy S25 Ultra |" in text


def test_a_user_given_table_reads_as_two_columns_with_one_row_per_item():
    """Live replies counted 'Ăn uống, Xăng, ...' as five columns of a two-column table."""
    plan = workbook(
        [
            {
                "name": "Chi_tieu",
                "header": True,
                "rows": [
                    ["Hạng mục", "Số tiền (VNĐ)"],
                    ["Ăn uống", 3200000],
                    ["Xăng", 650000],
                    ["Điện", 820000],
                    ["Nước", 140000],
                    ["Tổng cộng", {"formula": "=SUM(B2:B5)"}],
                ],
            }
        ]
    )
    lines = describe_plan("xlsx", plan)[0]
    assert (
        "  Dòng 1, tiêu đề cột (bảng rộng 2 cột): A: Hạng mục | B: Số tiền (VNĐ)"
        in lines
    )
    assert "  Dòng 2: Ăn uống | 3200000" in lines
    assert "  Dòng 6: Tổng cộng | =SUM(B2:B5)" in lines


def test_previews_are_bounded_single_line_and_marked_when_cut():
    long = "x" * 100
    header = [f"C{i}\nmore" for i in range(PREVIEW_COLUMNS + 3)]
    rows = [header] + [
        [f"r{i} " + long, 1, 2, 3, 4, 5] for i in range(PREVIEW_ROWS + 5)
    ]
    sheets = [{"name": f"S{i}", "header": True, "rows": rows} for i in range(6)]
    lines, _ = describe_plan("xlsx", workbook(sheets))
    titles = [line for line in lines if line.startswith("  Dòng 1, tiêu đề cột")]
    data = [line for line in lines if line.startswith("  Dòng 2:")]
    more = [line for line in lines if line == "  … (+5 dòng nữa)"]
    assert len(titles) == len(data) == len(more) == PREVIEW_SHEETS
    assert "A: C0 more | B: C1 more" in titles[0]
    assert f"(bảng rộng {PREVIEW_COLUMNS + 3} cột)" in titles[0]
    assert titles[0].endswith(" | …")
    first = data[0].split(": ", 1)[1].split(" | ")
    assert len(first) == PREVIEW_ROW_CELLS + 1 and first[-1] == "…"
    assert len(first[0]) == PREVIEW_CHARS and first[0].endswith("…")
    rows_shown = [line for line in lines if line.startswith("  Dòng ")]
    assert len(rows_shown) == PREVIEW_SHEETS * (1 + PREVIEW_ROWS)
    assert all("\n" not in line for line in lines)


def test_formula_cells_show_their_formula_and_blank_cells_are_marked():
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
    lines = describe_plan("xlsx", plan)[0]
    assert "  Dòng 3: (trống) | 5" in lines
    assert "  Dòng 4: =B2+B3 | =SUM(B2:B3)" in lines


def test_the_csv_summary_shows_its_header_and_rows():
    plan = validate_plan(
        "csv",
        {
            "title": "Lớp",
            "header": ["Họ tên", "Điểm"],
            "rows": [["Lan", 9], ["Minh", 8.5]],
        },
    )
    lines = describe_plan("csv", plan)[0]
    assert "  Dòng 1, tiêu đề cột (bảng rộng 2 cột): A: Họ tên | B: Điểm" in lines
    assert "  Dòng 2: Lan | 9" in lines and "  Dòng 3: Minh | 8.5" in lines
    headless = validate_plan("csv", {"title": "Lớp", "rows": [["Lan", 9]]})
    assert "  Dòng 1 (bảng rộng 2 cột): Lan | 9" in describe_plan("csv", headless)[0]


def test_an_empty_sheet_adds_no_preview():
    plan = workbook([{"name": "Trống", "rows": []}, {"name": "Có", "rows": [["a", 1]]}])
    lines, _ = describe_plan("xlsx", plan)
    assert sum("Dòng 1" in line for line in lines) == 1
    assert document_tools.preview_lines([], True) == []


def test_data_rows_wider_than_the_header_are_reported():
    """A two-cell header over 50-cell rows must not read as a two-column table."""
    plan = workbook([{"name": "A", "header": True, "rows": [["h1", "h2"], ["a"] * 50]}])
    text = "\n".join(describe_plan("xlsx", plan)[0])
    assert "Dòng 1, tiêu đề cột (bảng rộng 50 cột): A: h1 | B: h2\n" in text
    csv = validate_plan(
        "csv", {"title": "t", "header": ["a", "b"], "rows": [[1, 2, 3, 4]]}
    )
    assert "tiêu đề cột (bảng rộng 4 cột): A: a | B: b\n" in "\n".join(
        describe_plan("csv", csv)[0]
    )


def test_blank_title_cells_and_an_empty_first_row_are_marked():
    plan = workbook(
        [
            {"name": "A", "header": True, "rows": [[None, "x"], ["a", 1]]},
            {"name": "B", "rows": [[], ["b"]]},
        ]
    )
    text = "\n".join(describe_plan("xlsx", plan)[0])
    assert "tiêu đề cột (bảng rộng 2 cột): A: (trống) | B: x" in text
    assert "  Dòng 1 (bảng rộng 1 cột): (trống)" in text.split("\n")
    assert "  Dòng 2: b" in text.split("\n")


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
    assert document_tools.PREVIEW_CUT in preview
    assert all(f"- Bai_{i}:" in "\n".join(lines) for i in range(6))
    assert len("\n".join(lines).encode()) < 8192 - 1024


def test_every_creation_plan_forbids_invented_sourced_figures():
    """A live workbook filled a 'Giá tham khảo' column with made-up prices and no note."""
    for kind in document_tools.INSTRUCTIONS:
        task = document_tools.INSTRUCTIONS[kind] + document_tools.COMMON
        assert "Never invent figures that must come from a source" in task
        assert "leave those cells or values empty" in task


def test_creation_and_edit_answers_report_gaps_only_when_real():
    """'Say what was not done' made live replies invent gaps and a wrong formula total."""
    import inspect

    from apps.harness import docx_edit_tool

    create = inspect.getsource(document_tools.summary_text)
    assert "Chỉ nói phần nào của yêu cầu chưa làm" in create
    assert "đừng tự tính kết quả của công thức" in create
    assert "nêu nội dung chính đúng như mô tả ở trên" in create
    assert "nói rõ phần nào" not in create
    edit = inspect.getsource(docx_edit_tool)
    assert "nói rõ phần nào của yêu cầu chưa làm được" not in edit
    assert "Chỉ nói phần nào của yêu cầu chưa làm được khi" in edit
    assert "readable file name in the language of the request" in document_tools.COMMON


def test_each_sheet_line_states_its_rows_and_columns_before_any_list():
    """A live reply wrote "Có 7 cột" before listing all 8 titles of a sheet.

    The sheet line states the size with its letter range, and each title carries its
    letter. Rows after the title row are "nội dung", not data rows, since a total row is a row.
    """
    titles = [
        "Tên mẫu",
        "Thương hiệu",
        "Giá",
        "RAM",
        "Bộ nhớ",
        "Camera",
        "Pin",
        "Ghi chú",
    ]
    rows = [titles] + [
        [f"Mẫu {n}", "Hãng", None, None, None, None, None, "x"] for n in range(5)
    ]
    note = {
        "name": "Ghi_chu",
        "header": True,
        "rows": [["Lưu ý", "Dữ liệu"], ["a", "b"]],
    }
    plan = workbook([{"name": "Danh_sach", "header": True, "rows": rows}, note])
    lines = describe_plan("xlsx", plan)[0]
    assert (
        "- Danh_sach: 6 dòng × 8 cột (cột A–H), dòng 1 là tiêu đề cột, dòng 2–6 là 5 "
        "dòng nội dung, 0 công thức, 0 biểu đồ" in lines
    )
    assert (
        "  Dòng 1, tiêu đề cột (bảng rộng 8 cột): A: Tên mẫu | B: Thương hiệu | C: Giá | "
        "D: RAM | E: Bộ nhớ | F: Camera | G: Pin | H: Ghi chú" in lines
    )
    assert (
        "  Cột chưa có dữ liệu: C: Giá | D: RAM | E: Bộ nhớ | F: Camera | G: Pin"
        in lines
    )
    assert (
        "- Ghi_chu: 2 dòng × 2 cột (cột A–B), dòng 1 là tiêu đề cột, dòng 2 là 1 dòng nội"
        in ("\n".join(lines))
    )
    plain = workbook([{"name": "B", "header": False, "rows": [["a", 1, 2], ["b"]]}])
    plain_lines = describe_plan("xlsx", plain)[0]
    assert "- B: 2 dòng × 3 cột (cột A–C), 0 công thức, 0 biểu đồ" in plain_lines
    assert "  Dòng 1 (bảng rộng 3 cột): a | 1 | 2" in plain_lines
    one = workbook(
        [{"name": "Trống", "header": True, "rows": []}, {"name": "C", "rows": [["a"]]}]
    )
    one_lines = describe_plan("xlsx", one)[0]
    assert "- Trống: 0 dòng × 0 cột, 0 công thức, 0 biểu đồ" in one_lines
    assert "- C: 1 dòng × 1 cột, 0 công thức, 0 biểu đồ" in one_lines
    titled = workbook([{"name": "T", "header": True, "rows": [["a", "b"]]}])
    assert "- T: 1 dòng × 2 cột (cột A–B), dòng 1 là tiêu đề cột, 0 công thức, " in (
        "\n".join(describe_plan("xlsx", titled)[0])
    )


def test_column_letters_follow_spreadsheet_order():
    letters = document_tools.column_letter
    assert [letters(n) for n in (1, 2, 26, 27, 28, 50, 52, 53, 702, 703)] == [
        "A",
        "B",
        "Z",
        "AA",
        "AB",
        "AX",
        "AZ",
        "BA",
        "ZZ",
        "AAA",
    ]


def test_sheets_past_the_preview_limit_keep_a_short_size_line():
    """Only previewed sheets get the letter range, so many sheets stay under the budget."""
    sheets = [
        {"name": f"S{i}", "header": True, "rows": [["a", "b", "c"], [1, 2, 3]]}
        for i in range(PREVIEW_SHEETS + 2)
    ]
    lines = describe_plan("xlsx", workbook(sheets))[0]
    sizes = [line for line in lines if line.startswith("- S")]
    assert sizes[0].startswith("- S0: 2 dòng × 3 cột (cột A–C), dòng 1 là tiêu đề cột")
    assert sizes[PREVIEW_SHEETS - 1].startswith(
        f"- S{PREVIEW_SHEETS - 1}: 2 dòng × 3 cột ("
    )
    assert (
        sizes[PREVIEW_SHEETS]
        == f"- S{PREVIEW_SHEETS}: 2 dòng × 3 cột, 0 công thức, 0 biểu đồ"
    )


def document(kind, blocks):
    return validate_plan(kind, {"title": "So sánh điện thoại", "blocks": blocks})


def phone_table(header=True):
    titles = ["Tên mẫu", "Giá tham khảo (VNĐ)", "Điểm nổi bật", "Nguồn"]
    rows = [["iPhone 16", "", "Chip A18", ""], ["Galaxy S25", " ", "Camera", ""]]
    if header:
        return {"type": "table", "header": titles, "rows": rows}
    return {"type": "table", "rows": [titles, *rows]}


def test_a_word_or_markdown_table_shows_its_titles_and_empty_columns():
    """Audit r13 #7: "Tạo file Word so sánh giá 5 mẫu điện thoại" summarized as a bare count.

    The reply then had to invent the columns and could describe prices the file left empty.
    """
    blocks = [
        {"type": "paragraph", "text": "Bảng so sánh 5 mẫu điện thoại."},
        phone_table(),
    ]
    for kind in ("docx", "md"):
        lines, stats = describe_plan(kind, document(kind, blocks))
        assert lines[-1] == "  - Bảng so sánh 5 mẫu điện thoại."
        assert lines[1:-3] == [
            "Bảng:",
            "- Bảng 1: 2 dòng nội dung × 4 cột (cột A–D), chưa kể dòng tiêu đề cột",
            "  Tiêu đề cột (bảng rộng 4 cột): A: Tên mẫu | "
            "B: Giá tham khảo (VNĐ) | C: Điểm nổi bật | D: Nguồn",
            "  Cột chưa có dữ liệu: B: Giá tham khảo (VNĐ) | D: Nguồn",
            "  Dòng 1: iPhone 16 | (trống) | Chip A18 | (trống)",
            "  Dòng 2: Galaxy S25 | (trống) | Camera | (trống)",
        ]
        assert stats == {"blocks": 2, "tables": 1, "images": 0}


def test_a_table_without_titles_is_shown_as_the_file_renders_it():
    """Audit r13 #7: Word keeps a title-less table plain; Markdown makes row 1 the title row."""
    blocks = [phone_table(header=False)]
    word = describe_plan("docx", document("docx", blocks))[0]
    assert "- Bảng 1: 3 dòng × 4 cột (cột A–D)" in word
    assert (
        "  Dòng 1 (bảng rộng 4 cột): Tên mẫu | Giá tham khảo (VNĐ) | Điểm nổi bật | Nguồn"
        in word
    )
    assert not any("Cột chưa có dữ liệu" in line for line in word)
    markdown = describe_plan("md", document("md", blocks))[0]
    assert (
        "- Bảng 1: 2 dòng nội dung × 4 cột (cột A–D), chưa kể dòng tiêu đề cột"
        in markdown
    )
    assert "  Cột chưa có dữ liệu: B: Giá tham khảo (VNĐ) | D: Nguồn" in markdown
    titles_only = [{"type": "table", "header": ["Tên"], "rows": []}]
    assert describe_plan("docx", document("docx", titles_only))[0][1:] == [
        "Bảng:",
        "- Bảng 1: 0 dòng nội dung × 1 cột, chưa kể dòng tiêu đề cột",
        "  Tiêu đề cột (bảng rộng 1 cột): A: Tên",
    ]


def test_a_plan_without_tables_adds_no_table_section():
    blocks = [
        {"type": "heading", "level": 1, "text": "Mở đầu"},
        {"type": "paragraph", "text": "x"},
    ]
    for kind in ("docx", "md"):
        lines = describe_plan(kind, document(kind, blocks))[0]
        assert "Bảng:" not in lines and not any("Dòng 1" in line for line in lines)


def test_only_the_first_tables_are_previewed_within_one_byte_budget():
    """Audit r13 #7: many dense tables stay under the observation compaction limit."""
    cell = "中文词汇表" * 9
    dense = {"type": "table", "header": [cell] * 10, "rows": [[cell] * 10] * 8}
    extra = 3
    lines = describe_plan("docx", document("docx", [dense] * (PREVIEW_SHEETS + extra)))[
        0
    ]
    sizes = [line for line in lines if line.startswith("- Bảng ")]
    assert [line.split(":")[0] for line in sizes] == [
        f"- Bảng {n}" for n in range(1, PREVIEW_SHEETS + 1)
    ]
    assert lines[-1] == f"- … (+{extra} bảng nữa, không xem trước)"
    preview = [line for line in lines if line.startswith("  ")]
    assert sum(len(line.encode()) + 1 for line in preview) <= PREVIEW_BYTES + 200
    assert preview.count(document_tools.PREVIEW_CUT) == 1
    assert len("\n".join(lines).encode()) < 8192 - 1024
    small = describe_plan("md", document("md", [phone_table()] * PREVIEW_SHEETS))[0]
    assert not any("bảng nữa" in line for line in small)
    assert sum(line.startswith("  Tiêu đề cột") for line in small) == (PREVIEW_SHEETS)


def test_code_blocks_are_counted_and_a_markdown_rule_is_not_a_page_break():
    """Audit r13 #8: an install guide's three command examples vanished from the summary.

    The breakdown added up to 5 of 8 blocks, and Markdown's "---" was called a page break.
    """
    blocks = [
        {"type": "heading", "level": 1, "text": "Cài đặt"},
        {"type": "paragraph", "text": "Chạy lệnh sau."},
        {"type": "code", "language": "bash", "text": "pip install x"},
        {"type": "paragraph", "text": "Rồi chạy."},
        {"type": "code", "language": "bash", "text": "x --run"},
        {"type": "page_break"},
        {"type": "heading", "level": 1, "text": "Ví dụ"},
        {"type": "code", "language": "python", "text": "import x"},
    ]
    word = describe_plan("docx", document("docx", blocks))[0][0]
    assert word == (
        "Nội dung: 8 khối (2 đề mục, 2 đoạn, 0 danh sách, 0 bảng, 3 khối mã, 0 ảnh, "
        "1 ngắt trang)."
    )
    markdown = describe_plan("md", document("md", blocks))[0][0]
    assert markdown == (
        "Nội dung: 8 khối (2 đề mục, 2 đoạn, 0 danh sách, 0 bảng, 3 khối mã, 0 ảnh, "
        "1 đường kẻ ngang)."
    )
    breakdown = word.split("(", 1)[1].split(", ")
    assert sum(int(part.split()[0]) for part in breakdown) == 8
    short = describe_plan("md", document("md", blocks[:2]))[0][0]
    assert short.endswith("0 bảng, 0 khối mã, 0 ảnh, 0 đường kẻ ngang).")


def test_each_chart_states_its_kind_place_and_ranges():
    """Live 2026-12-05: with only "1 biểu đồ" CORE said the column chart was not shown."""
    sheet = {
        "name": "Dữ liệu",
        "header": True,
        "rows": [["Tháng", "Doanh thu"], ["Tháng 1", 120], ["Tháng 2", 150]],
        "charts": [
            {
                "type": "column",
                "title": "Doanh thu Q1",
                "data": "B1:B3",
                "categories": "A2:A3",
            }
        ],
    }
    lines, stats = describe_plan("xlsx", workbook([sheet]))
    text = "\n".join(lines)
    assert stats["charts"] == 1
    assert (
        "  Biểu đồ cột “Doanh thu Q1” đặt tại ô D2: số liệu Dữ liệu!B1:B3, "
        "nhãn Dữ liệu!A2:A3, tên chuỗi lấy từ dòng đầu của số liệu" in text
    )
    assert "Biểu đồ là biểu đồ gốc của Excel" in text


def test_a_workbook_without_charts_makes_no_chart_claim():
    lines, _ = describe_plan("xlsx", workbook([phone_sheet()]))
    text = "\n".join(lines)
    assert "Biểu đồ là biểu đồ gốc" not in text and "  Biểu đồ " not in text


def test_chart_lines_are_bounded_per_sheet():
    rows = [["Tháng", "A"], ["T1", 1], ["T2", 2]]
    charts = [
        {"type": "line", "data": "B1:B3", "categories": "A2:A3"} for _ in range(6)
    ]
    sheet = {"name": "S", "header": True, "rows": rows, "charts": charts}
    lines, _ = describe_plan("xlsx", workbook([sheet]))
    assert sum(line.startswith("  Biểu đồ đường") for line in lines) == 4
    assert "  … và 2 biểu đồ khác" in lines


def maximal_workbook():
    """Twelve sheets, 31-character CJK names, dense cells, text "=" cells and eight charts."""
    names = [f"{'表' * 29}{index:02d}" for index in range(12)]
    long = "中文词汇" * 30
    rows = [["名称", "数值"] + [long] * 8]
    rows += [[f"项目{n}", n, *[long] * 7, f"=NOTAFUNCTION({n})"] for n in range(1, 9)]
    sheets = [
        {"name": name, "header": True, "rows": rows, "charts": []} for name in names
    ]
    for index in range(8):
        other = names[(index + 1) % 12]
        sheets[index]["charts"].append(
            {
                "type": "column",
                "title": "图表标题" * 30,
                "data": f"'{other}'!B1:B9",
                "categories": f"'{other}'!A2:A9",
            }
        )
    return validate_plan("xlsx", {"title": "大" * 120, "sheets": sheets})


def test_a_maximal_workbook_summary_is_never_compacted():
    """Review of 15e6235: unbudgeted chart lines pushed the summary past 8 KiB."""
    from src.application.services.agent_loop import (
        bound_observation,
        compact_tool_result,
    )

    plan = maximal_workbook()
    row = {
        "id": "00000000-0000-0000-0000-000000000001",
        "name": "大" * 120 + ".xlsx",
        "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "size": 10**8,
        "sha256": "0" * 64,
    }
    text, result, _ = document_tools.creation_text("xlsx", row, plan)
    assert result["charts"] == 8
    bounded, cut = bound_observation(text)
    framed, compacted = compact_tool_result(bounded)
    assert not cut and not compacted
    assert all(f"- {sheet['name']}:" in framed for sheet in plan["sheets"])
    assert "  Biểu đồ cột “" in framed and "Hãy báo ngắn gọn" in framed
    chart_bytes = sum(
        len(line.encode()) + 1
        for line in text.splitlines()
        if line.startswith("  Biểu đồ") or line == document_tools.CHART_CUT
    )
    assert (
        chart_bytes
        <= document_tools.CHART_BYTES + len(document_tools.CHART_CUT.encode()) + 1
    )


def test_a_long_chart_title_is_cut_on_a_whole_character():
    rows = [["Tháng", "A"], ["T1", 1], ["T2", 2]]
    title = "Doanh thu theo tháng của chi nhánh " * 4
    chart = {
        "type": "line",
        "title": title[:120],
        "data": "B1:B3",
        "categories": "A2:A3",
    }
    sheet = {"name": "S", "header": True, "rows": rows, "charts": [chart]}
    line = next(
        line
        for line in describe_plan("xlsx", workbook([sheet]))[0]
        if line.startswith("  Biểu đồ")
    )
    shown = line.split("“", 1)[1].split("”", 1)[0]
    assert len(shown) == document_tools.CHART_TITLE_CHARS and shown.endswith("…")


def test_a_maximal_document_summary_is_never_compacted():
    """24 long headings and dense tables once summed past the 8 KiB compaction limit."""
    from src.application.services.agent_loop import compact_tool_result

    heading = {"type": "heading", "level": 3, "text": "标题文字" * 30}
    dense = {
        "type": "table",
        "header": ["中文词汇" * 30] * 10,
        "rows": [["中文词汇" * 30] * 10] * 8,
    }
    for kind in ("docx", "md"):
        plan = document(kind, [heading] * 40 + [dense] * 6)
        row = {
            "id": "00000000-0000-0000-0000-000000000002",
            "name": "大" * 120 + "." + kind,
            "media_type": "text/markdown",
            "size": 10**8,
            "sha256": "0" * 64,
        }
        text, _, _ = document_tools.creation_text(kind, plan=plan, row=row)
        framed, compacted = compact_tool_result(text)
        assert not compacted and "Hãy báo ngắn gọn" in framed
        # Each of the 40 headings is named, clipped to share the room.
        assert text.count("标题") >= 40 and "- Bảng 4:" in text
        assert document_tools.WHOLE_FILE in text


def test_a_small_plan_keeps_its_whole_preview_budget():
    plan = workbook([phone_sheet()])
    row = {
        "id": "i",
        "name": "a.xlsx",
        "media_type": "m",
        "size": 1,
        "sha256": "0" * 64,
    }
    text, _, _ = document_tools.creation_text("xlsx", row, plan)
    assert "\n".join(describe_plan("xlsx", plan)[0]) in text


def emoji_workbook(dense):
    """Review of 7e788d5: 4-byte sheet names, a long text-formula note and eight charts."""
    names = [chr(0x1F600 + index) * 31 for index in range(12)]
    sheets = []
    for index, name in enumerate(names):
        if index < 4:
            cell = "中文词汇" * 30 if dense else "1"
            rows = [["a"] * 50] + [[cell] * (10 if dense else 1) for _ in range(40)]
        else:
            rows = [["x"]] + [[f"=NOTAFUNCTION({n})"] for n in range(1, 4)]
        sheets.append({"name": name, "header": True, "rows": rows, "charts": []})
    for index in range(8):
        other = names[(index + 1) % 12]
        sheets[index]["charts"].append(
            {"type": "column", "title": "\U0001f680" * 120, "data": f"'{other}'!A1:A2"}
        )
    return names, validate_plan("xlsx", {"title": "Đ" * 120, "sheets": sheets})


@pytest.mark.parametrize("dense", [False, True])
def test_short_previews_still_give_way_when_the_rest_is_long(dense):
    """The retry budget once came from the overflow, not the bytes previews really used."""
    from src.application.services.agent_loop import (
        bound_observation,
        compact_tool_result,
    )
    from src.application.services.office_plan_contract import file_name

    names, plan = emoji_workbook(dense)
    row = {
        "id": "00000000-0000-0000-0000-000000000003",
        "name": file_name(plan["title"], "xlsx"),
        "media_type": "m",
        "size": 10**8,
        "sha256": "0" * 64,
    }
    text, _, _ = document_tools.creation_text("xlsx", row, plan)
    assert len(text.encode()) <= document_tools.SUMMARY_BYTES
    framed, compacted = compact_tool_result(bound_observation(text)[0])
    assert not compacted
    assert all(f"- {name}:" in framed for name in names)
    assert "Lưu ý:" in framed and "Hãy báo ngắn gọn" in framed
