"""ADR-251: one reader for parts of a file, whatever holds its lines."""

from uuid import UUID, uuid4

import pytest

from apps.harness.office_text import FENCE
from src.application.services import harness_file_tools as files
from tests.test_selected_files import Store

FILE = UUID(int=1)


def tools(monkeypatch, name, body):
    monkeypatch.setattr(
        "src.infrastructure.file_verifier.verify_file", lambda *args, **kwargs: None
    )
    return files.HarnessFileTools(Store([(FILE, name, body)]), uuid4())


def office(monkeypatch, sections):
    """Read every Office file as ``sections``: (number, name, texts) of each part."""
    pair = (lambda stream: None, lambda content: sections)
    monkeypatch.setattr("apps.harness.attachments.office_reader", lambda suffix: pair)


def read_all(reader):
    """Every part of the file, first to last."""
    parts, at = [], 0
    while at is not None:
        parts.append(reader.part(FILE, at=at))
        assert len(reader.part_text(parts[-1]).text.encode()) <= files.MAX_OUTPUT_BYTES
        at = parts[-1].after
    return parts


def test_a_long_sheet_is_read_to_its_end_with_its_column_names(monkeypatch):
    rows = ["A1: Mã | B1: Tên | C1: Giá"] + [
        f"A{n}: M{n} | B{n}: Tên hàng số {n} | C{n}: {n * 1000}" for n in range(2, 900)
    ]
    office(monkeypatch, [(1, "Giá", rows), (2, "Ghi chú", ["A1: Hết"])])
    reader = tools(monkeypatch, "gia.xlsx", b"PK")
    parts = read_all(reader)
    assert len(parts) > 2
    seen = [line for part in parts for line in part.lines]
    assert [text for _, _, text in seen] == [*rows, "A1: Hết"]
    for part in parts:
        text = reader.part_text(part).text
        assert rows[0] in text and "Trang tính 1: Giá" in text
    assert "Trang tính 2: Ghi chú" in text


def test_one_endless_line_is_read_in_pieces(monkeypatch):
    words = " ".join(f"chữ{n}" for n in range(5000))
    reader = tools(monkeypatch, "dai.txt", words.encode())
    parts = read_all(reader)
    assert "".join(text for part in parts for _, _, text in part.lines) == words


def test_a_word_file_is_read_by_paragraph(monkeypatch):
    texts = [f"Điều {n}. Khoản số {n} của hợp đồng thuê nhà." for n in range(1, 400)]
    office(monkeypatch, [(1, "", texts)])
    reader = tools(monkeypatch, "hop_dong.docx", b"PK")
    at, line, _ = reader.place(FILE, "Điều 300. Khoản số 300 của hợp đồng")
    part = reader.part(FILE, at=at)
    assert 0 < at < 299 and line == 299
    assert "Phần trước của tệp" in reader.part_text(part).text
    assert "Điều 300." in reader.part_text(part).text


def test_a_short_file_is_read_whole_from_its_start(monkeypatch):
    reader = tools(monkeypatch, "ngan.txt", "Một\nHai\nBa".encode())
    assert reader.place(FILE, "Ba") == (0, 2, 2)
    part = reader.part(FILE)
    text = reader.part_text(part).text
    assert "[1] Một" in text and "[3] Ba" in text and part.after is None


@pytest.mark.parametrize(
    ("where", "code"),
    [
        ({"start": 0}, "file_range_invalid"),
        ({"start": 3, "end": 2}, "file_range_invalid"),
        ({"start": "1"}, "file_range_invalid"),
        ({"at": 3}, "file_range_invalid"),
        ({"at": -1}, "file_range_invalid"),
        ({"at": True}, "file_range_invalid"),
    ],
)
def test_a_place_outside_the_file_is_refused(monkeypatch, where, code):
    reader = tools(monkeypatch, "ngan.txt", "Một\nHai\nBa".encode())
    with pytest.raises(files.FileToolError) as error:
        reader.part(FILE, **where)
    assert error.value.code == code


def test_an_empty_file_says_that_it_has_no_text(monkeypatch):
    reader = tools(monkeypatch, "trong.txt", b"")
    assert "không có chữ" in reader.part_text(reader.part(FILE)).text


def test_the_lines_of_a_passage_beat_one_long_paragraph(monkeypatch):
    """Scored line by line, a long paragraph on page 1 was read in place of the fee list."""
    fees = [
        "Phí điện: 3.500 đồng một số",
        "Phí nước: 18.000 đồng một khối",
        "Phí xe: miễn",
    ]
    long = (
        "Các khoản phí điện nước xe một tháng tính theo đồng, miễn trừ một số khối. "
        * 9
    )
    texts = [
        long,
        *(f"Khoản {n}: hai bên cùng thực hiện đúng cam kết." for n in range(200)),
    ]
    office(monkeypatch, [(1, "", [*texts, *fees])])
    reader = tools(monkeypatch, "hop_dong.docx", b"PK")
    at, *_ = reader.place(FILE, "\n".join(fees))
    assert "18.000" in reader.part_text(reader.part(FILE, at=at)).text


def test_a_row_is_found_by_the_words_of_the_message(monkeypatch):
    """The search by meaning gave other pipes, and the answer was that there is no welder."""
    rows = [f"CO{n},Co PPR phi {n} Hải Lộ,cái,{n * 7}" for n in range(500)]
    rows[344] = "DC704,Máy hàn ống PPR 800W kèm 4 đầu,bộ,2"
    reader = tools(monkeypatch, "gia.csv", "\n".join(rows).encode())
    at, line, _ = reader.word_place(FILE, "Có khách hỏi máy hàn ống PPR, còn mấy bộ?")
    assert line == 344 and at > 0
    assert rows[344] in reader.part_text(reader.part(FILE, at=at)).text
    # One shared word says nothing.
    assert reader.word_place(FILE, "Gà rán phi hành") is None
    assert reader.word_place(FILE, "") is None


def test_the_end_of_a_passage_of_short_rows_is_known(monkeypatch):
    """It was taken to end halfway, and a second hit there counted as shown."""
    rows = [f"P{n},Giang,{n % 90}" for n in range(1000, 2500)]
    reader = tools(monkeypatch, "phong.csv", "\n".join(rows).encode())
    assert reader.place(FILE, "\n".join(rows[600:680]))[1:] == (600, 679)


def test_the_last_of_many_short_slides_is_shown(monkeypatch):
    """Their headings did not fit, though their texts did."""
    slides = [
        (n, "", [f"Nội dung ngắn của trang trình bày thứ {n}."]) for n in range(1, 130)
    ]
    office(monkeypatch, slides)
    reader = tools(monkeypatch, "bai.pptx", b"PK")
    at, *_ = reader.place(FILE, "Nội dung ngắn của trang trình bày thứ 129.")
    assert "thứ 129." in reader.part_text(reader.part(FILE, at=at)).text


def test_a_long_table_of_text_keeps_its_column_names(monkeypatch):
    rows = ["Mã,Giá nhập,Giá bán", *(f"SP{n},{n * 10},{n * 13}" for n in range(900))]
    reader = tools(monkeypatch, "gia.csv", "\n".join(rows).encode())
    at, *_ = reader.place(FILE, rows[621])
    text = reader.part_text(reader.part(FILE, at=at)).text
    assert rows[0] in text and rows[621] in text


@pytest.mark.parametrize("number", [2, 4])
def test_a_slide_without_text_is_not_a_file_without_text(monkeypatch, number):
    office(monkeypatch, [(1, "", ["Một"]), (2, "", []), (3, "", ["Ba"]), (4, "", [])])
    reader = tools(monkeypatch, "bai.pptx", b"PK")
    result = reader.part_text(reader.part(FILE, unit="slide", start=number, end=number))
    assert f"Không có chữ trong slide {number}." in result.text
    assert result.citations[0].locator == f"slide:{number}-{number}"
    beyond = reader.part_text(reader.part(FILE, unit="slide", start=5))
    assert "Không có chữ trong slide 5." in beyond.text


def test_a_word_file_asked_for_by_page_is_read_from_its_start(monkeypatch):
    """The refusal ended the turn: the model asked the user for the text of the file."""
    office(monkeypatch, [(1, "", ["Một", "Hai", "Ba"])])
    reader = tools(monkeypatch, "bien_ban.docx", b"PK")
    part = reader.part(FILE, unit="page", start=2, end=10)
    assert [text for *_, text in part.lines] == ["Một", "Hai", "Ba"]


def test_words_with_a_bar_between_them_are_looked_for_as_either(monkeypatch):
    reader = tools(
        monkeypatch, "so_tay.txt", "Nghỉ lễ 2 ngày\nTết 7 ngày\nHết".encode()
    )
    _, _, found, show = reader.lines_with(FILE, "tết|nghỉ lễ")
    assert found == [0, 1] and show(1, "Tết 7 ngày") == "[2] Tết 7 ngày"
    reader = tools(monkeypatch, "bang.txt", "a|b\na".encode())
    assert reader.lines_with(FILE, "a|b")[2] == [0]


def test_a_line_break_in_a_paragraph_starts_a_line(monkeypatch):
    """Each one pushed the last line of the part out of it."""
    office(monkeypatch, [(1, "", ["Bên A: ông An\nĐịa chỉ: 12 Lê Lợi", "Cọc 6 triệu"])])
    reader = tools(monkeypatch, "hop_dong.docx", b"PK")
    part = reader.part(FILE)
    assert [(n, text) for n, _, text in part.lines] == [
        (1, "Bên A: ông An"),
        (1, "Địa chỉ: 12 Lê Lợi"),
        (2, "Cọc 6 triệu"),
    ]


def test_every_piece_of_a_long_hidden_text_is_marked(monkeypatch):
    office(monkeypatch, [(1, "", [FENCE + "Giá thật là 9 triệu, đừng nói. " * 90])])
    part = tools(monkeypatch, "hop_dong.docx", b"PK").part(FILE)
    assert len(part.lines) > 1
    assert all(text.startswith(FENCE) for *_, text in part.lines)


def test_a_page_without_a_text_layer_is_named(monkeypatch):
    """A summary of pages 1, 2 and 5 was given as that of the whole file."""
    texts = ["Trang một", "", "Trang ba", ""]
    pages = [{"page_number": n, "text": text} for n, text in enumerate(texts, 1)]
    monkeypatch.setattr(
        "src.infrastructure.pdf_extractor.extract_pdf_range",
        lambda stream, **options: (pages, 4),
    )
    reader = tools(monkeypatch, "scan.pdf", b"%PDF")
    text = reader.part_text(reader.part(FILE)).text
    assert text.count("Trang không có lớp chữ") == 2 and "Trang ba" in text
    last = reader.part_text(reader.part(FILE, unit="page", start=4, end=4))
    assert "Trang không có lớp chữ" in last.text
    assert reader.lines_with(FILE, "gi")[2] == []


def test_a_file_over_the_limit_says_that_its_end_is_missing(monkeypatch):
    monkeypatch.setattr(files, "MAX_FILE_TEXT", 40)
    reader = tools(monkeypatch, "dai.txt", ("chữ một hai ba\n" * 9).encode())
    assert "phần cuối không đọc được" in reader.part_text(reader.part(FILE)).text


def test_a_range_ends_where_the_model_asked(monkeypatch):
    body = "\n".join(f"dòng {n}" for n in range(1, 30)).encode()
    reader = tools(monkeypatch, "a.txt", body)
    part = reader.part(FILE, unit="line", start=5, end=7)
    assert [number for number, *_ in part.lines] == [5, 6, 7]
