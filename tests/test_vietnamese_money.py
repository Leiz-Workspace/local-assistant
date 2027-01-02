"""Amounts of money: read from the owner's words, written in figures and in words."""

import pytest

from src.application.services.vietnamese_money import (
    amounts,
    in_words,
    money_text,
    with_units,
)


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


@pytest.mark.parametrize(
    "text, spelled",
    [
        ("lần lượt 10, 12 và 20 triệu", "lần lượt 10 triệu, 12 triệu và 20 triệu"),
        ("lần lượt 2,5 và 3 triệu", "lần lượt 2,5 triệu và 3 triệu"),
        ("giá 100, 200, 300 nghìn/kg", "giá 100 nghìn, 200 nghìn, 300 nghìn/kg"),
        ("phòng 1, 2, 3 triệu", "phòng 1, 2, 3 triệu"),
        ("tháng 1 và 2 triệu", "tháng 1 và 2 triệu"),
        ("vay 2,5 triệu, 3 triệu", "vay 2,5 triệu, 3 triệu"),
    ],
)
def test_a_unit_said_once_belongs_to_the_whole_list(text, spelled):
    assert with_units(text) == spelled


def test_a_count_after_an_amount_is_no_part_of_it():
    """Live 2027-01-02: "350 nghìn 24 ngày" stood in a payroll as 350.240."""
    assert amounts("Nam 350 nghìn 24 ngày, Lan 280 nghìn 25 ngày") == {350_000, 280_000}
    assert amounts("vay 15 triệu 3 tháng") == {15_000_000}
    assert amounts("350 nghìn 24") == {350_000}
    assert 2_500_000 in amounts("2 triệu 5") and 10_500 in amounts("10 nghìn 5")
    assert amounts("350 nghìn 500 ngày") == {350_500}
    for said in ("ăn 3 triệu 5 Nam trả", "ăn 3 triệu 5 Lan trả", "trả 3 triệu 5 ngay"):
        assert 3_500_000 in amounts(said)
