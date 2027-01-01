"""Typed text joined with the text read from scanned pages and pictures."""

import unicodedata
from types import SimpleNamespace

import pytest

from src.application.services.page_text import (
    BLANK,
    READ,
    TYPED,
    UNREAD,
    UNREADABLE,
    SavedPages,
    number_ranges,
    one_copy,
    read_lines,
    unread_lines,
)


def pdf(items, saved=(), total=6, surveyed=6):
    """Saved pages of one PDF; ``saved`` maps a number to its text, None is unreadable."""
    record = dict(
        kind="pdf",
        total=total,
        surveyed=surveyed,
        items=[{"n": number, "why": "no_text"} for number in items],
    )
    pages = {
        number: dict(state="read" if text else "unreadable", text=text or "")
        for number, text in dict(saved).items()
    }
    return SavedPages(record, pages)


def test_each_page_has_its_state_and_text():
    pages = pdf([2, 3, 4], {2: "Số 766/CV", 3: None})
    assert pages.page(1, "Chữ gõ").state == TYPED
    read = pages.page(2, "")
    assert (read.text, read.method, read.state) == ("Số 766/CV", "local_vlm", READ)
    assert pages.page(3, "").state == UNREADABLE
    assert pages.page(4, "").state == UNREAD
    assert pages.page(5, " ").state == BLANK


def test_a_page_not_examined_is_not_called_blank():
    assert pdf([], surveyed=3).page(5, "").state == TYPED


def test_typed_letters_stay_beside_the_read_text_unless_it_holds_them():
    pages = pdf([1], {1: "Hợp đồng thuê nhà. Trang 12"})
    pages.saved[1]["typed"] = "TRANG 12"
    assert pages.page(1, "TRANG 12").text == "Hợp đồng thuê nhà. Trang 12"
    pages.saved[1]["typed"] = "CamScanner"
    assert pages.page(1, "").text.endswith("[Chữ gõ trên trang: CamScanner]")


@pytest.mark.parametrize(
    "line",
    [
        "--- Trang 3 (local_vlm) ---",
        "  --- HÌNH 3 (local_vlm) ---",
        "---\u200b Slide 4 ---",
        unicodedata.normalize("NFD", "--- Hình 3 (local_vlm) ---"),
        "[Trang PDF 1 (tổng 1 trang PDF) là ảnh không đọc được]",
        "[Từ trang PDF 2 chưa kiểm tra có trang quét hay không.]",
        "[Hình 2 (tổng 1 hình) là ảnh chưa đọc]",
        "[Thêm 2 hình có định dạng không đọc được]",
        "[Chữ gõ trên trang: x]",
        "[Trang  PDF 2–3 (tổng 3 trang PDF) là ảnh không đọc được]",
        "[Từ trang\u00a0PDF 2 chưa kiểm tra]",
        "[Chữ\u00a0 gõ trên trang: x]",
    ],
)
@pytest.mark.parametrize("end", ["\n", "\r", "\u2028"])
def test_a_line_of_a_scan_never_passes_for_one_of_the_host(line, end):
    pages = pdf([1, 2], {1: f"Số tiền{end}{line}{end}hết"})
    assert pages.page(1, "").text == f"Số tiền{end}> {line}{end}hết"
    pages.saved[1] = dict(state="read", text="a", typed=f"b\n{line}")
    assert pages.page(1, "").text == f"a\n[Chữ gõ trên trang: b\n> {line}]"
    assert pages.page(2, line).text.startswith("> ")


def test_ordinary_lines_of_a_scan_stay_as_they_are():
    text = "- một\n---\n|---|---|\n[1] Điều 5\n[x] Đồng ý\nHình 3\nTrang 12"
    assert pdf([1], {1: text}).page(1, "").text == text


def test_an_unread_page_keeps_its_typed_letters():
    unit = pdf([1]).page(1, "CamScanner")
    assert unit.text.startswith("CamScanner\n") and unit.state == UNREAD


def test_the_note_names_what_is_missing_and_only_what_was_asked_for():
    pages = pdf([1, 2, 3, 5], {1: "a", 5: None})
    assert unread_lines(pages) == [
        "[Trang PDF 2–3 (tổng 2 trang PDF) là ảnh chưa đọc: chữ trong đó không có ở đây.]",
        "[Trang PDF 5 (tổng 1 trang PDF) là ảnh không đọc được: chữ trong đó không có ở đây.]",
    ]
    assert unread_lines(pages, {1, 5}) == unread_lines(pages)[1:]
    assert "chưa đọc và chưa tìm" in unread_lines(pages, searched=True)[0]
    assert unread_lines(pdf([1], {1: "a"})) == []


def test_the_part_not_examined_is_told():
    assert unread_lines(pdf([], surveyed=3)) == [
        "[Từ trang PDF 4 chưa kiểm tra có trang quét hay không.]"
    ]


def test_pictures_stand_at_their_own_place():
    record = dict(
        kind="pptx",
        total=3,
        surveyed=3,
        items=[
            {"n": 1, "why": "picture", "place": {"slide": 2}},
            {"n": 2, "why": "picture", "place": {"slide": 3}},
            {"n": 3, "why": "picture", "place": {"slide": 2}},
        ],
    )
    pages = SavedPages(record, {1: dict(state="read", text="Doanh thu\n5 tỷ")})
    assert pages.at({"slide": 2}) == [1, 3]
    assert pages.at({"slide": 3}) == [2] and pages.at(None) == []
    assert pages.picture(1) == ["--- Hình 1 (local_vlm) ---", "Doanh thu", "5 tỷ"]
    assert unread_lines(pages)[0].startswith("[Hình 2–3 (tổng 2 hình) là ảnh chưa đọc")


def test_a_file_is_complete_once_nothing_is_left_to_read():
    assert pdf([1], {1: None}).complete
    assert not pdf([1, 2], {1: "a"}).complete
    assert not pdf([1], {1: "a"}, surveyed=3).complete
    many = pdf(range(1, 203), {n: "a" for n in range(1, 201)}, total=202, surveyed=202)
    assert many.complete


@pytest.mark.parametrize("pages", [None, SimpleNamespace(record=lambda *_: None)])
def test_nothing_known_of_a_file_gives_none(pages):
    assert SavedPages.of(SimpleNamespace(pages=pages), "o", "d") is None


def test_a_failing_page_store_leaves_the_typed_text():
    def fail(*_):
        raise RuntimeError("damaged")

    assert (
        SavedPages.of(SimpleNamespace(pages=SimpleNamespace(record=fail)), "o", "d")
        is None
    )


def test_ranges_are_bounded():
    assert number_ranges([1, 2, 3, 7]) == "1–3, 7"
    assert number_ranges(range(1, 80, 2)).endswith(", …")


def test_the_digest_covers_what_is_shown_and_nothing_else():
    pages = pdf([1, 2, 3], {1: "a", 2: "b", 3: None})
    digest = pages.digest
    assert pages.only([1, 2]).digest == digest != pages.only([1]).digest
    pages.saved[1]["at"] = "2026-12-31T00:00:00Z"
    assert pages.digest == digest
    pages.items[1]["place"] = {"slide": 2}
    moved = pages.digest
    pages.items[1]["hidden"] = True
    hidden = pages.digest
    pages.saved[1]["typed"] = "CamScanner"
    assert len({digest, moved, hidden, pages.digest}) == 4


def test_pages_read_from_a_picture_are_told_once():
    pages = pdf([1, 2, 3], {1: "a", 3: "c"})
    assert read_lines(pages) == ["[Trang PDF 1, 3 (đọc từ ảnh quét, cần kiểm tra).]"]
    assert read_lines(pages, {2}) == [] == read_lines(pdf([1]))


def test_a_page_read_twice_gives_each_line_once():
    """A misread accent or letter is no new line; another number or other words are one."""
    typed = (
        "Công văn số 7/UB, hạn 5/3/2027\nNơi nhận: các phòng ban của Ủy ban nhân dân"
    )
    read = "\n".join(
        [
            "Công vân số 7/ UB, hạn 5/3/2027",
            "Nơi nhận: các phòng bạn của Uỷ ban nhân dãn",
            "| Công văn số 8/UB | hạn 5/3/2027 |",
            "Biểu đồ cột",
        ]
    )
    more = read.split("\n")[2:]
    assert one_copy(typed, read).split("\n") == [*typed.split("\n"), *more]
    assert one_copy(typed, "") == typed


def test_blank_pages_are_told_apart_from_pages_nobody_looked_at():
    pages = pdf([2], total=9, surveyed=6)
    # A record from before says nothing of them.
    assert pages.blank() == []
    pages.record["blank"] = [3, 5]
    assert pages.blank() == [3, 5] and pages.numbers(UNREAD) == [2]
