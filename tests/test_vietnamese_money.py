"""Amounts of money: read from the owner's words, written in figures and in words."""

import pytest

from src.application.services.vietnamese_money import amounts, in_words, money_text


@pytest.mark.parametrize(
    "text, value",
    [
        ("vay 15 triệu", 15_000_000),
        ("giá 1,5 tỷ đồng", 1_500_000_000),
        ("đặt cọc 2 triệu 500", 2_500_000),
        ("đặt cọc 2 triệu rưỡi", 2_500_000),
        ("15.000.000đ", 15_000_000),
        ("15,000,000 VND", 15_000_000),
        ("số tiền 15000000 đồng", 15_000_000),
        ("tạm ứng 500k", 500_000),
        ("vay 20tr", 20_000_000),
    ],
)
def test_the_ways_people_write_an_amount(text, value):
    assert amounts(text) == {value}


def test_a_count_after_an_amount_never_hides_the_amount():
    assert 15_000_000 in amounts("vay 15 triệu 3 tháng")


@pytest.mark.parametrize("text", ["ngày 5/1/2027", "mẫu CT01", "không nêu số", "1.2.3"])
def test_other_numbers_are_not_amounts(text):
    assert amounts(text) == set()


@pytest.mark.parametrize(
    "number, words",
    [
        (0, "không"),
        (10, "mười"),
        (15, "mười lăm"),
        (21, "hai mươi mốt"),
        (24, "hai mươi bốn"),
        (55, "năm mươi lăm"),
        (105, "một trăm lẻ năm"),
        (1_005, "một nghìn không trăm lẻ năm"),
        (1_000_001, "một triệu không trăm lẻ một"),
        (2_505_115, "hai triệu năm trăm lẻ năm nghìn một trăm mười lăm"),
        (1_500_000_000, "một tỷ năm trăm triệu"),
        (1_002_000_000_000, "một nghìn không trăm lẻ hai tỷ"),
    ],
)
def test_amounts_are_read_out_as_contracts_write_them(number, words):
    assert in_words(number) == words


def test_an_amount_is_written_in_figures_and_words():
    text = "15.000.000 đồng (bằng chữ: Mười lăm triệu đồng)"
    assert money_text(15_000_000) == text
