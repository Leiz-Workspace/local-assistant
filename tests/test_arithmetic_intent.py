"""The parser of messages that are only an arithmetic expression (roadmap 1.3)."""

import pytest

from src.application.services.arithmetic_intent import (
    MAX_EXPRESSION_CHARS,
    arithmetic_expression,
)

BIG = "2349242235654 + 6243523642345"


@pytest.mark.parametrize(
    "text, expression",
    [
        (BIG, BIG),
        (BIG + " = ?", BIG),
        ("Tính 12*7", "12*7"),
        ("12 x 7 bằng bao nhiêu?", "12 x 7"),
        ("what is 3+4?", "3+4"),
        ("(3+4)^2", "(3+4)^2"),
        ("Cho mình hỏi 2 + 2 là mấy vậy?", "2 + 2"),
        ("bạn ơi, 5*5 bằng mấy?", "5*5"),
        ("tính giúp mình 1,5 + 2,3 nhé", "1,5 + 2,3"),
        ("100 / 4 =", "100 / 4"),
        ("3 - -2", "3 - -2"),
        ("  " + BIG + "  ", BIG),
    ],
)
def test_a_message_that_is_only_an_expression_yields_it(text, expression):
    assert arithmetic_expression(text) == expression


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        None,
        42,
        "2024",
        "-5",
        "12 x",
        "x + 2",
        "(1+2",
        "1+2)",
        "0912-345-678",
        "2026-12-08",
        "8/12/2026",
        "8.12.2026",
        "Năm 2024 có bao nhiêu ngày?",
        "tính 15% của 200",
        "Giải thích 2+2",
        "2+2 và 3+3 khác nhau thế nào",
        "Tóm tắt báo cáo doanh thu quý 3",
        "1 + 2\n3 + 4",
        "İ 1+2",
    ],
)
def test_text_that_is_not_only_an_expression_yields_none(text):
    assert arithmetic_expression(text) is None


def test_the_expression_length_is_bounded():
    at_limit = "+".join(["1"] * (MAX_EXPRESSION_CHARS // 2)) + "1"
    assert len(at_limit) <= MAX_EXPRESSION_CHARS
    assert arithmetic_expression(at_limit) == at_limit
    over = at_limit + "+1"
    assert len(over) > MAX_EXPRESSION_CHARS
    assert arithmetic_expression(over) is None
