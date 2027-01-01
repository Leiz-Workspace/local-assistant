"""The host counts, adds and compares the entries of a list, or says why it does not."""

import json
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

from src.application.services.note_table import (
    area_of,
    TABLE_BYTES,
    Entry,
    answer_table,
    chapters_said,
    compute,
    day_of,
    figures_request,
    table_text,
    with_chapter,
    without_mentions,
)
from src.application.services.whole_notes import CHAPTER, Reading

TODAY = date(2026, 12, 31)
LETTERS = Reading(
    "list",
    "công văn",
    (("Số công văn", "text"), ("Hạn trả lời", "date"), ("Tình trạng", "text")),
)
COSTS = Reading(
    "list",
    "khoản chi",
    (("Nội dung", "text"), ("Số tiền", "number"), ("đã duyệt", "yes_no")),
)
WHOLE = {0: ("“a.pdf” (9 trang)", True)}


def answer(conditions=(), figures=(), by="none", count=True, show="không"):
    """What CORE answers to the question."""
    counted = [{"what": "count"}] if count else []
    return {
        "read_as": "",
        "conditions": [
            {"column": column, "is": how, "values": values}
            for column, how, values in conditions
        ],
        "figures": counted + [{"what": w, "column": column} for w, column in figures],
        "by": by,
        "show_all": show,
    }


def costs(*amounts):
    """One expense for each amount."""
    return [Entry(0, n, (f"Mục {n}", a, "có")) for n, a in enumerate(amounts, 1)]


@pytest.mark.parametrize(
    "text, day",
    [
        ("ngày 05 tháng 3 năm 2026", date(2026, 3, 5)),
        ("5/3/2026", date(2026, 3, 5)),
        ("05-03-26", date(2026, 3, 5)),
        ("5.3.2026", date(2026, 3, 5)),
        ("5/3/98", date(1998, 3, 5)),
        ("2026-03-05", date(2026, 3, 5)),
        ("17h ngày 5/3/2026", date(2026, 3, 5)),
        ("5/3", None),
        ("tháng 3 năm 2026", None),
        ("31/2/2026", None),
        ("từ 5/3/2026 đến 7/3/2026", None),
        ("1.250.000", None),
    ],
)
def test_the_day_a_cell_gives(text, day):
    assert day_of(text, TODAY) == day


def test_overdue_letters_are_counted_and_the_others_named():
    entries = [
        Entry(0, 3, ("45/UBND", "20/12/2026", "")),
        Entry(0, 5, ("46/UBND", "31/12/2026", "")),
        Entry(0, 6, ("47/UBND", "", "")),
        Entry(0, 7, ("48/UBND", "ngày 5/1", "")),
        Entry(0, 8, ("49/UBND", "1/12/2026", ""), frozenset({1})),
        Entry(0, 9, ("50/UBND", "1/12/2026", ""), frozenset({0})),
    ]
    asked = answer([("Hạn trả lời", "before", ["today"])])
    found = compute(LETTERS, entries, asked, TODAY, WHOLE)
    assert [entry.at for entry in found.chosen] == [3]
    assert (found.left_out, found.unsure) == (2, 2)
    assert found.lines == (
        "Aevra đếm trong “a.pdf” (9 trang): 5 công văn, trong đó 1 có Hạn trả lời trước "
        "31/12/2026 (trang 3).",
        "1 công văn không ghi Hạn trả lời nên không tính (trang 6).",
        "1 công văn không rõ Hạn trả lời nên không tính (trang 7).",
        "2 dòng có chữ không khớp với tệp nên không tính; bạn xem lại trang 8–9.",
    )


def test_a_value_is_not_taken_for_a_longer_one():
    def chosen(*states):
        """The states that count as "trả lời", and what the host says of them."""
        entries = [
            Entry(0, n, (f"{n}/VP", "", state)) for n, state in enumerate(states)
        ]
        asked = answer([("Tình trạng", "has", ["tra loi"])])
        found = compute(LETTERS, entries, asked, TODAY, WHOLE)
        return [entry.cells[2] for entry in found.chosen], found.lines[1:]

    assert chosen("Trả lời", "Chưa trả lời") == (
        ["Trả lời"],
        ("Không tính 1 công văn có Tình trạng “Chưa trả lời”.",),
    )
    assert chosen("Trả lời", "Đang xem") == (["Trả lời"], ())
    states, lines = chosen("Đã trả lời", "Chưa trả lời", "Đang xem")
    assert states == ["Đã trả lời", "Chưa trả lời"]
    assert "“Đã trả lời”" in lines[0] and "“Chưa trả lời”" in lines[0]


def test_money_is_added_and_the_largest_named():
    asked = answer(figures=[("sum", "Số tiền"), ("largest", "Số tiền")])
    entries = costs("50.000 đồng", "Tổng: 1.250.000đ", "70.000", "miễn phí")
    (line,) = compute(COSTS, entries, asked, TODAY, WHOLE).lines
    assert "Tổng Số tiền: 1.370.000 đồng, không kể 1 khoản chi" in line
    assert "Số tiền lớn nhất: 1.250.000 đồng (“Mục 2”, trang 2)" in line


@pytest.mark.parametrize(
    "name, amounts, why",
    [
        ("Số tiền", ("1,5 triệu", "200.000 đồng"), "khác đơn vị"),
        ("Số tiền", ("100 USD", "200.000 đồng"), "khác đơn vị"),
        ("Khối lượng", ("1.250", "3.500"), "hai cách"),
        ("Số tiền", ("50.000", "12.5"), "hai cách"),
    ],
)
def test_a_column_that_can_be_read_in_two_ways_is_not_added(name, amounts, why):
    reading = Reading(
        "list", "khoản", (("Nội dung", "text"), (name, "number"), ("x", "yes_no"))
    )
    asked = answer(figures=[("sum", name)])
    found = compute(reading, costs(*amounts), asked, TODAY, WHOLE)
    assert found.lines[0] == "Aevra đếm trong “a.pdf” (9 trang): 2 khoản."
    assert found.lines[1].startswith(f"Aevra không cộng cột {name} vì ")
    assert why in found.lines[1]
    # Nor does a condition on it leave out what nobody could compare.
    asked = answer([(name, "more_than", ["x"])])
    found = compute(reading, costs(*amounts), asked, TODAY, WHOLE)
    assert len(found.chosen) == 2 and "không lọc được" in found.known[1]
    # A count and a table of all of them would look like the answer.
    assert len(found.lines) == 1 and "không lọc được" in found.lines[0]
    assert "2 khoản" not in found.lines[0] and not found.table


def test_a_count_over_a_part_of_a_file_says_so():
    covered = {0: ("trang 1–310 của “a.pdf” (tệp có 420 trang)", False)}
    asked = answer(
        [("Số tiền", "at_least", ["60000"])],
        [("average", "Số tiền"), ("sum", "Số tiền")],
    )
    found = compute(COSTS, costs("50.000", "70.000"), asked, TODAY, covered)
    assert (
        "tệp có 420 trang): ít nhất 2 khoản chi, trong đó ít nhất 1 có"
        in found.lines[0]
    )
    assert "Tổng Số tiền trong phần đã đọc: 70.000 của" in found.lines[0]
    assert "không tính trung bình" in found.lines[1]
    empty = compute(COSTS, [], asked, TODAY, covered)
    assert empty.lines == (
        "Aevra chưa thấy khoản chi nào trong trang 1–310 của “a.pdf” (tệp có 420 trang).",
    )


def test_figures_by_the_values_of_a_column_over_two_files():
    covered = {**WHOLE, 1: ("“b.docx”", True)}
    rows = [(0, 1, "Taxi", "50.000"), (0, 1, "Taxi", "50.000"), (1, 4, "taxi", "1.000")]
    entries = [Entry(file, at, (what, much, "có")) for file, at, what, much in rows] + [
        Entry(1, 9, ("Ăn trưa", "900", "không rõ"), frozenset({2}))
    ]
    asked = answer(figures=[("sum", "Số tiền")], by="Nội dung")
    found = compute(COSTS, entries, asked, TODAY, covered, {0: "trang", 1: ""})
    assert found.lines == (
        "Aevra đếm được 4 khoản chi: 2 trong “a.pdf” (9 trang) và 2 trong “b.docx”. Tổng Số "
        "tiền: 101.900. Theo Nội dung: Taxi: 3 khoản chi, tổng Số tiền: 101.000; Ăn trưa: 1 "
        "khoản chi, tổng Số tiền: 900.",
    )
    asked = answer([("đã duyệt", "has", ["có"])])
    found = compute(COSTS, entries, asked, TODAY, covered, {0: "trang", 1: ""})
    # A passage of a Word file has a number nobody can look up.
    assert (
        "trong đó 3 có “đã duyệt” là “có” (“a.pdf” trang 1; “b.docx”)."
        in found.lines[0]
    )
    assert (
        "tự xét “đã duyệt”" in found.lines[1]
        and "1 khoản chi không rõ" in found.lines[2]
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        answer([("Cột lạ", "has", ["a"])]),
        answer([("Nội dung", "before", ["today"])]),
        answer(figures=[("sum", "none")]),
    ],
)
def test_without_a_usable_answer_the_entries_are_only_counted(bad):
    found = compute(COSTS, costs("50.000", "70.000"), bad, TODAY, WHOLE)
    assert found.lines == ("Aevra đếm trong “a.pdf” (9 trang): 2 khoản chi.",)
    assert len(found.chosen) == 2


def test_the_question_offers_what_fits_each_column():
    reading = Reading("list", "x", (("Tên", "text"), ("Tên", "date"), ("none", "text")))
    entries = [Entry(0, 1, (f"tên {n}", "", "b")) for n in range(20)]
    _, schema, data = figures_request(reading, entries, TODAY)
    assert list(data["columns"]) == ["Tên", "Tên 2", "none 3"]
    assert len(data["columns"]["Tên"]["values"]) == 12
    assert data["columns"]["Tên"]["values_not_listed"] == 8
    offered = schema["properties"]["conditions"]["items"]["anyOf"]
    assert "before" not in offered[0]["properties"]["is"]["enum"]
    assert offered[1]["properties"]["column"]["enum"] == ["Tên 2"]


def test_the_table_keeps_to_its_room_with_the_chosen_first():
    entries = [
        Entry(
            0,
            n,
            (f"{n}/VP | [x]\nlạ", "20/12/2026", ""),
            frozenset({1} if n == 2 else ()),
        )
        for n in range(1, 101)
    ]
    chosen = entries[59:61]
    text = table_text(LETTERS, entries, chosen, 1500)
    lines = text.split("\n")
    assert len(text.encode()) <= 1500
    assert lines[1] == "trang | Số công văn | Hạn trả lời | Tình trạng"
    assert lines[2].startswith("60 | 60/VP (x) lạ | 20/12/2026")
    assert lines[4].startswith("[98 dòng dưới đây không thuộc")
    shown = sum(line[0].isdigit() for line in lines)
    assert lines[-1].startswith(f"[Còn {100 - shown} dòng không hiện")
    whole = table_text(LETTERS, entries, entries, 100_000)
    assert "2 | 2/VP (x) lạ | 20/12/2026 (?)" in whole and "[Còn" not in whole


QUOTES = Reading("list", "báo giá", (("Nhà cung cấp", "text"), ("Tổng tiền", "number")))


def test_an_entry_without_a_name_is_told_and_not_counted():
    """The last page of a quotation repeats its total: that is no third quotation."""
    rows = [("An Phát", "63.500.000"), ("", "63.500.000"), ("Bình Minh", "70.000.000")]
    entries = [Entry(0, n, cells) for n, cells in enumerate(rows, 1)]
    asked = answer(figures=[("sum", "Tổng tiền")])
    found = compute(QUOTES, entries, asked, TODAY, {0: ("“a.pdf” (3 trang)", True)})
    assert found.lines == (
        "Aevra đếm trong “a.pdf” (3 trang): 2 báo giá. Tổng tiền: 133.500.000.",
        "1 dòng không ghi Nhà cung cấp nên không tính, có thể là phần tiếp của mục trước "
        "(trang 2).",
    )
    assert found.left_out == 1 and entries[1] not in found.chosen
    # Asked for by that, it counts.
    asked = answer([("Nhà cung cấp", "empty", [])])
    found = compute(QUOTES, entries, asked, TODAY, WHOLE)
    assert "3 báo giá, trong đó 1 không ghi Nhà cung cấp (trang 2)." in found.lines[0]


def test_entries_that_all_lack_a_name_count_with_a_doubt():
    """The files may simply not have what CORE chose to name the entries by."""
    entries = [Entry(0, n, ("", f"{n}0.000")) for n in (1, 2)]
    found = compute(QUOTES, entries, answer(), TODAY, WHOLE)
    assert found.lines == (
        "Aevra đếm trong “a.pdf” (9 trang): 2 báo giá.",
        "Có dòng không ghi Nhà cung cấp, nên một báo giá có thể bị tính hai lần.",
    )


def test_the_table_says_where_a_passage_stands():
    entries = [Entry(0, 45, ("23/UB", "", ""))]
    text = table_text(LETTERS, entries, entries, 1000, "lúc", {45: "1:06:00"})
    assert text.split("\n")[0].startswith("lúc | ")
    assert text.split("\n")[1].startswith("1:06:00 | 23/UB")


OFFERS = Reading(
    "list",
    "báo giá",
    (("Bên bán", "text"), ("Giá", "number"), ("Giao hàng", "text"), ("Hạn", "date")),
)
TWO = {n: (f"“{n}.docx”", True) for n in range(5)}


def offers():
    """Five offers, one in each file; how long they take was noted as a text."""
    rows = [
        ("Công ty Minh Long", "201.500.000 đồng", "30 ngày kể từ ngày đặt cọc"),
        ("Công ty An Phát", "143.500.000 đồng", "Trong vòng 05 (năm) ngày"),
        ("Công ty Phú Cường", "264.000.000 đồng", "2 tuần"),
        ("Công ty Lộc Tiến", "322.000.000 đồng", "13 ngày"),
        ("Công ty Việt Hưng", "137.000.000 đồng", "45 ngày"),
    ]
    return [Entry(n, 1, (*cells, "5/1/2027")) for n, cells in enumerate(rows)]


def test_the_shortest_time_is_found_although_it_was_noted_as_a_text():
    asked = answer(figures=[("smallest", "Giao hàng")], count=False)
    found = compute(OFFERS, offers(), asked, TODAY, TWO)
    assert found.lines == (
        "Aevra so báo giá trong 5 tệp. Giao hàng ngắn nhất: 5 ngày (“Công ty An Phát”, "
        "“1.docx” trang 1).",
    )
    assert not found.table
    _, _, data = figures_request(OFFERS, offers(), TODAY)
    assert data["columns"]["Giao hàng"] == {"kind": "number", "unit": "ngày"}


def test_months_and_days_are_not_compared():
    rows = ["6 tháng", "45 ngày", "24 tháng"]
    entries = [Entry(0, n, (f"Bên {n}", "", x, "")) for n, x in enumerate(rows)]
    asked = answer(figures=[("largest", "Giao hàng")], count=False)
    found = compute(OFFERS, entries, asked, TODAY, WHOLE)
    assert not any("dài nhất" in line for line in found.lines)


def test_names_nobody_said_are_no_condition():
    """Asked for all ten, CORE put the names it had seen among the conditions."""
    entries = offers()
    names = [entry.cells[0] for entry in entries[:3]]
    asked = answer(
        [("Bên bán", "has", names)], [("smallest", "Giá")], count=False, show="có"
    )
    found = compute(
        OFFERS, entries, asked, TODAY, TWO, message="So sánh giá các công ty này"
    )
    assert len(found.chosen) == 5 and "“Công ty Việt Hưng”" in found.lines[0]
    found = compute(OFFERS, entries, asked, TODAY, TWO, message="gia cua an phat")
    assert [entry.file for entry in found.chosen] == [1]


def test_the_cheapest_is_no_condition_on_the_price():
    asked = answer(
        [("Giá", "at_most", ["nhỏ nhất"])], [("smallest", "Giá")], count=False
    )
    found = compute(OFFERS, offers(), asked, TODAY, TWO)
    assert len(found.lines) == 1 and "không lọc được" not in found.lines[0]
    assert "137.000.000 đồng" in found.lines[0]


def test_how_many_there_are_is_told_when_it_is_asked_for():
    def told(**asked):
        """What the user reads under the answer."""
        found = compute(OFFERS, offers(), answer(**asked), TODAY, TWO)
        assert "đếm được 5 báo giá" in found.known[0]
        return "\n".join(found.lines), found.table

    assert told(count=True) == (
        "Aevra đếm được 5 báo giá trong 5 tệp, mỗi tệp 1.",
        True,
    )
    lines, table = told(figures=[("sum", "Giá")], count=False)
    assert "5 báo giá" in lines and "1.068.000.000 đồng" in lines and table
    assert told(count=False, show="có") == ("", True)
    lines, table = told(figures=[("smallest", "Giá")], count=False)
    assert "đếm" not in lines and not table


def test_the_table_of_the_answer_holds_the_words_of_the_file():
    reading = Reading("list", "khoản", (("nội dung", "text"), ("Số tiền", "number")))
    cells = [
        ("thuê *xe* | 7_chỗ", "1.250.000đ"),
        ("Ăn trưa", "70.000"),
        ("Taxi", "50.000"),
    ]
    entries = [
        Entry(0, n, x, frozenset({1} if n == 2 else ())) for n, x in enumerate(cells, 1)
    ]
    result = compute(reading, entries, answer(), TODAY, WHOLE)
    text, more = answer_table(reading, entries, result, [("trang", {})])
    assert text.split("\n") == [
        "| Nội dung | Số tiền | Chỗ trong tệp |",
        "| --- | --- | --- |",
        "| thuê \\*xe\\* 7\\_chỗ | 1.250.000đ | trang 1 |",
        "| Ăn trưa | 70.000 (?) | trang 2 |",
        "| Taxi | 50.000 | trang 3 |",
    ]
    assert more == 0


def test_a_long_table_says_what_is_not_in_it():
    entries = costs(*["50.000"] * 70)
    result = compute(COSTS, entries, answer(), TODAY, WHOLE)
    text, more = answer_table(COSTS, entries, result, files=["a.pdf"])
    assert more == 20 and len(text.split("\n")) == 52
    assert text.split("\n")[2] == "| a.pdf | Mục 1 | 50.000 | có |"
    # Only what counts is in it.
    asked = answer([("Nội dung", "has", ["Mục 7"])])
    result = compute(COSTS, entries, asked, TODAY, WHOLE, message="mục 7")
    text, more = answer_table(COSTS, entries, result)
    assert more == 0 and text.split("\n")[2:] == ["| Mục 7 | 50.000 | có |"]


def test_what_no_file_gives_is_said_and_not_left_out():
    entries = [Entry(n, 1, (f"Bên {n}", f"{n}0.000 đồng", "", "")) for n in range(5)]
    asked = answer(figures=[("smallest", "Giao hàng")], count=False)
    kinds = tuple((n, "number" if n == "Giao hàng" else k) for n, k in OFFERS.columns)
    reading = Reading("list", "báo giá", kinds)
    found = compute(reading, entries, asked, TODAY, TWO)
    assert found.lines == ("Aevra không so sánh được Giao hàng vì không thấy tệp ghi.",)


PAPERS = Reading(
    "list",
    "báo giá",
    (
        ("Tiêu đề", "text"),
        ("Bên bán", "text"),
        ("Giao hàng", "date"),
        ("Giá", "number"),
        ("Bảo hành", "text"),
    ),
)
PAPER = (
    "BÁO GIÁ MÁY BƠM",
    "Công ty TNHH Việt Hưng",
    "",
    "137.000.000 đồng",
    "24 tháng",
)


def kept_of(*rows, reading=PAPERS):
    """The entries of one file that stay, of (cells, places of the unsure ones)."""
    entries = [Entry(0, n, *row) for n, row in enumerate(rows, 1)]
    return [entry.at for entry in without_mentions(reading, entries)]


@pytest.mark.parametrize(
    "cells, unsure, stays",
    [
        (("", "", "", "137.000.000 đồng", ""), (), False),
        (("", "", "", "137.000.000", "24 tháng"), (), False),
        # A value of its own, although it would fill a cell that is empty.
        (("", "", "", "140.000.000 đồng", ""), (), True),
        (("", "", "5/1/2027", "137.000.000 đồng", ""), (), True),
        # A name, even the same one, is an entry.
        (PAPER, (), True),
        (("", "Công ty TNHH Việt Hưng", "", "", ""), (), True),
        # The other place bears out what the first did not.
        (("", "", "", "137.000.000 đồng", ""), (3,), True),
    ],
)
def test_the_price_told_again_is_no_second_quotation(cells, unsure, stays):
    """``unsure`` are the cells of the entry with the name."""
    first = PAPER, frozenset(unsure)
    assert kept_of(first, (cells,)) == ([1, 2] if stays else [1])
    # Beside a second quotation nobody knows of which it is, or whether it is a third.
    other = ("BÁO GIÁ TỦ ĐIỆN", "Công ty An Phát", "", "90.000.000 đồng", "")
    assert kept_of(first, (cells,), (other,)) == [1, 2, 3]


def test_entries_without_any_name_are_never_taken_for_one():
    assert kept_of((("", "", "", "50.000", ""),), (("", "", "", "50.000", ""),)) == [
        1,
        2,
    ]
    reading = Reading("list", "khoản chi", COSTS.columns)
    ride = ("Taxi", "50.000", "có")
    assert kept_of((ride,), (ride,), reading=reading) == [1, 2]
    # Approved or not is a fact of its own as well.
    assert kept_of((ride,), (("", "50.000", "không"),), reading=reading) == [1, 2]
    asked = ("", "50.000", "không rõ"), frozenset({2})
    assert kept_of((ride,), asked, reading=reading) == [1]


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_page_shows_every_cell_of_the_widest_table():
    """Six facts, the file and the place, of texts with every sign a table is made of."""
    names = [(f"điều *{n}* | cần", "text") for n in range(6)]
    reading = Reading("list", "mục", tuple(names))
    cells = tuple(f"a|b <b>{n}</b> $x_{n}$ *k* " + "dài " * 40 for n in range(6))
    entries = [Entry(0, n, cells) for n in range(1, 80)]
    result = compute(reading, entries, answer(), TODAY, WHOLE)
    text, more = answer_table(
        reading, entries, result, [("trang", {})], ["bao_gia_*1*.docx"]
    )
    assert len(text.encode()) <= TABLE_BYTES and more > 0
    page = Path(__file__).parents[1] / "apps/harness/static/aevra"
    script = (
        f"import {{ renderMarkdown }} from {json.dumps((page / 'markdown.js').as_uri())};"
        "import fs from 'node:fs';"
        "process.stdout.write(renderMarkdown(fs.readFileSync(0, 'utf8')));"
    )
    shown = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=f"> Aevra đếm.\n\n{text}\n\nBảng còn {more} dòng.",
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    box = shown.partition('<div class="table-wrap"><table>')[2].partition("</table>")[0]
    rows = box.split("<tr>")[1:]
    assert len(rows) == 1 + len(entries) - more
    assert {row.count("<th>") + row.count("<td>") for row in rows} == {8}
    assert not re.search("<(?:b|em|strong|code)>", box)
    assert ".table-wrap { overflow-x: auto;" in (page / "app.css").read_text()


IN_CHAPTERS = Reading("list", "hợp đồng", (("Số", "text"), CHAPTER))


def in_chapters():
    """Three contracts under two headings."""
    under = ["Chương 1. Kho", "Chương 7. Dự án", "Chương 7. Dự án"]
    return [Entry(0, n, (f"HĐ-{n}", words)) for n, words in enumerate(under, 1)]


@pytest.mark.parametrize(
    "message, headings",
    [
        ("Hợp đồng của mảng Dự án", ["Chương 7. Dự án"]),
        ("hop dong mang du an", ["Chương 7. Dự án"]),
        ("Khoản nào của kho?", ["Chương 1. Kho"]),
        ("So kho với dự án", ["Chương 1. Kho", "Chương 7. Dự án"]),
        ("Có mấy hợp đồng?", []),
        ("Ở chương 7", []),
    ],
)
def test_a_message_names_a_chapter_by_its_title(message, headings):
    assert chapters_said(message, in_chapters()) == headings


def test_a_chapter_is_one_more_condition():
    asked = with_chapter(answer(), "Chương 7. Dự án")
    found = compute(IN_CHAPTERS, in_chapters(), asked, TODAY, WHOLE)
    assert [entry.cells[0] for entry in found.chosen] == ["HĐ-2", "HĐ-3"]


def test_the_model_is_told_the_ends_of_every_column_of_figures():
    """Asked to compare ten offers, CORE looked for the longest time aloud and named 55 days."""
    offers = Reading(
        "list", "báo giá", (("Bên", "text"), ("Giao", "text")), single=True
    )
    entries = [Entry(n, 1, (f"Bên {n}", f"{n * 5} ngày")) for n in range(1, 4)]
    covered = {n: (f"“{n}.docx”", True) for n in range(1, 4)}
    found = compute(offers, entries, answer(count=False, show="có"), TODAY, covered)
    assert "Giao ngắn nhất: 5 ngày" in found.known[-1]
    assert "Giao dài nhất: 15 ngày" in found.known[-1]
    assert not any("nhất" in line for line in found.lines)


DEALS = Reading(
    "list",
    "hợp đồng",
    (("Số", "text"), ("Đối tác", "text"), ("Giá trị", "number")),
)


def deals(*rows, reading=DEALS, **asked):
    """What the host says of contracts of (partner, amount), each on a page of its own."""
    entries = [Entry(0, n, (f"HĐ-{n}", *row)) for n, row in enumerate(rows, 1)]
    return compute(reading, entries, answer(**asked), TODAY, WHOLE)


HUNG, HUNG_2, HUWNG = "Nguyễn Văn Hùng", "NGUYỄN VĂN HÙNG", "Nguyễn Văn Hưng"


def test_names_that_differ_in_an_accent_are_two():
    rows = [(HUNG, "100 đồng"), (HUWNG, "50 đồng"), (HUNG_2, "200 đồng")]

    def told(name):
        """The lines on the contracts of one person."""
        asked = [("Đối tác", "has", [name])]
        return deals(*rows, conditions=asked, figures=[("sum", "Giá trị")]).lines

    lines = told(HUNG)
    assert "trong đó 2 có" in lines[0] and "Giá trị: 300 đồng" in lines[0]
    assert lines[1:] == (f"Không tính 1 hợp đồng có Đối tác “{HUWNG}”.",)
    # Without accents nobody knows who is meant, and with others it is somebody else.
    for name in ("Nguyen Van Hung", "Nguyễn Văn Hừng"):
        lines = told(name)
        assert "trong đó 3 có" in lines[0] and len(lines) == 2
        assert f"“{HUNG}”" in lines[1] and f"“{HUWNG}”" in lines[1]
    (line,) = deals(*rows, figures=[("sum", "Giá trị")], by="Đối tác").lines
    assert f"{HUNG}: 2 hợp đồng, tổng Giá trị: 300 đồng; {HUWNG}: 1 hợp đồng" in line
    entries = [Entry(0, n, (f"HĐ-{n}", *row)) for n, row in enumerate(rows)]
    _, _, data = figures_request(DEALS, entries, TODAY)
    assert data["columns"]["Đối tác"]["values"] == [HUNG, HUWNG]


def test_a_name_holds_the_accents_that_were_asked_for():
    rows = [("Ông Hùng", "1"), ("Ông Hưng", "2")]
    found = deals(*rows, conditions=[("Đối tác", "has", ["Hùng"])])
    assert [entry.cells[1] for entry in found.chosen] == ["Ông Hùng"]
    assert "Không tính 1 hợp đồng có Đối tác “Ông Hưng”." in found.lines


@pytest.mark.parametrize("one, other", [("Hoà", "Hòa"), ("Lê Thuỷ", "lê thủy")])
def test_the_place_of_a_tone_makes_no_other_name(one, other):
    found = deals((one, "1"), (other, "2"), conditions=[("Đối tác", "has", [one])])
    assert len(found.chosen) == 2 and len(found.lines) == 1


def test_longer_names_that_are_not_counted_are_told():
    rows = [("Viettel", "100 đồng"), *[("Tập đoàn Viettel", "200 đồng")] * 4]
    found = deals(*rows, conditions=[("Đối tác", "has", ["Viettel"])])
    assert len(found.chosen) == 1
    assert found.lines[1:] == ("Không tính 4 hợp đồng có Đối tác “Tập đoàn Viettel”.",)
    # Only what meets the other conditions was near, and what was asked for is not left out.
    dear = ("Giá trị", "more_than", ["500"])
    found = deals(*rows, conditions=[("Đối tác", "has", ["Viettel"]), dear])
    assert len(found.lines) == 1
    both = ["Viettel", "Tập đoàn Viettel"]
    assert len(deals(*rows, conditions=[("Đối tác", "has", both)]).lines) == 1
    found = deals(*rows, conditions=[("Đối tác", "has_not", ["Viettel"])])
    assert "Vẫn tính 4 hợp đồng có Đối tác “Tập đoàn Viettel”." in found.lines
    many = [("Viettel", "1"), *[(f"Viettel {n}", "1") for n in range(10)]]
    found = deals(*many, conditions=[("Đối tác", "has", ["Viettel"])])
    assert len(found.lines) == 2 and found.lines[1].endswith("và 4 giá trị khác.")


def test_a_name_the_message_spells_otherwise_stays_a_condition():
    rows = [("Mua cà phê", "500.000"), ("Tiền điện", "2.000.000"), ("Thuê xe", "1.000")]
    entries = [Entry(0, n, (*row, "có")) for n, row in enumerate(rows, 1)]
    asked = answer([("Nội dung", "has", ["cà phê"])], [("sum", "Số tiền")])
    found = compute(
        COSTS, entries, asked, TODAY, WHOLE, message="Tiền cafe hết bao nhiêu?"
    )
    assert "1 có Nội dung là “cà phê”" in found.lines[0]
    assert "500.000 của 1" in found.lines[0] and "“Mua cà phê”" in found.lines[1]


@pytest.mark.parametrize(
    "name, amounts, told",
    [
        ("Doanh thu (tỷ đồng)", ("36,125", "104,250"), None),
        ("Doanh thu (tỷ đồng)", ("36,125", "104,2"), "140,325"),
        ("Doanh thu (triệu đồng)", ("36.125", "104.250"), None),
        ("Doanh thu", ("36,125", "104,250"), None),
        ("Doanh thu", ("5,000,000", "104,250"), "5.104.250"),
        ("Doanh thu", ("50.000", "1.000"), "51.000"),
        ("Doanh thu", ("36,125 đồng", "104,250"), "140.375 đồng"),
        ("Tiền công ty trả", ("50.000", "1.000"), "51.000"),
    ],
)
def test_a_comma_in_money_without_its_unit_is_not_taken_for_thousands(
    name, amounts, told
):
    reading = Reading("list", "tháng", (("Tháng", "text"), (name, "number")))
    entries = [Entry(0, n, (f"Tháng {n}", x)) for n, x in enumerate(amounts, 1)]
    asked = answer(figures=[("sum", name)])
    lines = compute(reading, entries, asked, TODAY, WHOLE).lines
    if told is None:
        assert "đọc được hai cách" in lines[1] and "ổng" not in lines[0]
    else:
        assert lines[0].endswith(f"{name}: {told}.") and len(lines) == 1


def test_the_same_code_on_two_pages_is_one_entry():
    reading = Reading("list", "hợp đồng", (*DEALS.columns, CHAPTER))
    work, annex = "Chương 7. Dự án", "Phụ lục 2. Danh sách"
    entries = [
        Entry(0, 1, ("HĐ-101/2026", "", "5.000.000 đồng", work)),
        Entry(0, 2, ("HĐ-102/2026", "An Phát", "7.000.000 đồng", work)),
        Entry(0, 9, ("HĐ - 101/2026", "Bình Minh", "5.000.000", annex)),
        Entry(0, 9, ("HĐ-102/2026", "An Phát", "9.000.000 đồng", annex)),
    ]
    entries = without_mentions(reading, entries)
    assert [entry.at for entry in entries] == [1, 2, 9]
    assert entries[0].cells == ("HĐ-101/2026", "Bình Minh", "5.000.000 đồng", work)
    asked = answer(figures=[("sum", "Giá trị")])
    found = compute(reading, entries, asked, TODAY, WHOLE)
    assert found.lines == (
        "Aevra đếm trong “a.pdf” (9 trang): 3 hợp đồng. Tổng Giá trị: 21.000.000 đồng.",
        "1 hợp đồng có mã đứng ở nhiều chỗ, mỗi mã chỉ tính một lần.",
        "1 mã đứng ở nhiều dòng, nên một hợp đồng có thể bị tính hai lần: “HĐ-102/2026”.",
    )
    # It stands under both headings, whichever is asked for.
    assert chapters_said("Hợp đồng trong danh sách", entries) == [annex]
    for heading, numbers in ((work, [1, 2]), (annex, [1, 9])):
        asked = with_chapter(answer(), heading)
        found = compute(reading, entries, asked, TODAY, WHOLE)
        assert [entry.at for entry in found.chosen] == numbers
        assert any("theo chương của chỗ đầu tiên" in line for line in found.lines)


def test_only_a_code_alone_makes_entries_one():
    ride = ("Thuê xe 7 chỗ", "An Phát", "50.000 đồng")
    assert kept_of((ride,), (ride,), reading=DEALS) == [1, 2]
    number = ("12345", "An Phát", "50.000 đồng")
    assert kept_of((number,), (number,), reading=DEALS) == [1, 2]
    code = ("HĐ-1", "An Phát", "50.000 đồng")
    assert kept_of((code,), (code,), reading=DEALS) == [1]
    # Nobody knows whether the text has a code that it does not bear out.
    assert kept_of((code,), (code, frozenset({0})), reading=DEALS) == [1, 2]
    # What the first place got wrong comes from the second.
    first = Entry(0, 1, ("HĐ-1", "An Phát", "90.000 đồng"), frozenset({2}))
    (one,) = without_mentions(DEALS, [first, Entry(0, 2, code)])
    assert one.cells == code and one.unsure == frozenset()


def test_overdue_or_without_a_deadline_are_both_counted():
    days = ["01/12/2026", "05/3/2027", "", "02/12/2026"]
    entries = [Entry(0, n, (f"{n}/A", day, "")) for n, day in enumerate(days, 1)]
    entries.append(Entry(0, 5, ("5/A", "1/1/2020", ""), frozenset({1})))
    either = [("Hạn trả lời", "before", ["today"]), ("Hạn trả lời", "empty", [])]
    found = compute(LETTERS, entries, answer(either), TODAY, WHOLE)
    assert [entry.at for entry in found.chosen] == [1, 3, 4] and found.used == {1}
    assert (
        "trong đó 3 có Hạn trả lời trước 31/12/2026 hoặc không ghi Hạn trả lời (trang 1, "
        "3–4)" in found.lines[0]
    )
    # A month takes two conditions, and one on another column stands after them.
    month = [
        ("Hạn trả lời", "on_or_after", ["2/12/2026"]),
        ("Hạn trả lời", "on_or_before", ["31/12/2026"]),
        ("Hạn trả lời", "empty", []),
        ("Tình trạng", "empty", []),
    ]
    found = compute(LETTERS, entries, answer(month), TODAY, WHOLE)
    assert [entry.at for entry in found.chosen] == [3, 4]
    assert (
        "từ 02/12/2026 đến 31/12/2026 hoặc không ghi Hạn trả lời và không ghi Tình trạng"
        in found.lines[0]
    )


@pytest.mark.parametrize("more", [(), (("Hạn trả lời", "after", ["muộn nhất"]),)])
def test_the_latest_date_is_told_beside_those_without_one(more):
    days = ["01/12/2026", "05/3/2027", ""]
    entries = [Entry(0, n, (f"{n}/A", day, "")) for n, day in enumerate(days, 1)]
    asked = answer(
        [*more, ("Hạn trả lời", "empty", [])],
        [("largest", "Hạn trả lời")],
        count=False,
    )
    (line,) = compute(LETTERS, entries, asked, TODAY, WHOLE).lines
    assert "Hạn trả lời muộn nhất: 05/03/2027 (“2/A”, trang 2)" in line
    assert "không kể 1 công văn không rõ Hạn trả lời" in line


def test_the_chapter_counts_beside_four_other_conditions():
    chapters = ["Chương 7. Dự án", "Chương 5. Dự án", "Chương 1. Kho"]
    reading = Reading("list", "hợp đồng", (*DEALS.columns, CHAPTER))
    entries = [
        Entry(0, n, (f"HĐ-{n}", "An Phát", "7 đồng", words))
        for n, words in enumerate(chapters, 1)
    ]
    four = [
        ("Đối tác", "has", ["An Phát"]),
        ("Giá trị", "more_than", ["1"]),
        ("Giá trị", "less_than", ["9"]),
        ("Số", "has_not", ["HĐ-9"]),
    ]
    for headings, numbers in (
        (chapters[0], [1]),
        (chapters[:2], [1, 2]),
        (tuple(chapters[1:]), [2, 3]),
    ):
        asked = with_chapter(answer(four), headings)
        found = compute(reading, entries, asked, TODAY, WHOLE)
        assert [entry.at for entry in found.chosen] == numbers


@pytest.mark.parametrize(
    "heading", ["Chương 7. Dự án", "Phần II. Dự án", "Mục 3) Dự án", "Dự án"]
)
def test_an_area_is_known_without_its_number(heading):
    """Files of two years number the same area differently."""
    assert area_of(heading) == "Dự án"
