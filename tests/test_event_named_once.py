"""An event the user named once does not become a weekly one (ADR-203 §49)."""

from datetime import date

import pytest

from src.application.services.plan_wording import without_repeat

TODAY = date(2026, 12, 27)
ASK = "Viết file word thông báo cắt nước chung cư từ thứ tư đến thứ sáu, có bảng lịch"


@pytest.mark.parametrize(
    "text,shown",
    [
        # Live and development runs, 2026-12-27.
        (
            "được thực hiện vào các ngày thứ Tư, thứ Năm và thứ Sáu hàng tuần.",
            "được thực hiện vào các ngày thứ Tư, thứ Năm và thứ Sáu.",
        ),
        ("từ Thứ Tư đến Thứ Sáu hàng tuần", "từ Thứ Tư đến Thứ Sáu"),
        ("về việc cắt nước định kỳ để bảo trì", "về việc cắt nước để bảo trì"),
        (
            "Cắt nước định kỳ vào thứ Tư mỗi tuần, và thứ Năm hằng tuần.",
            "Cắt nước vào thứ Tư, và thứ Năm.",
        ),
        # A paragraph with line breaks, as the planner writes its opening.
        (
            "Kính gửi Quý cư dân,\n\nBan Quản lý thông báo việc cắt nước định kỳ để bảo trì.",
            "Kính gửi Quý cư dân,\n\nBan Quản lý thông báo việc cắt nước để bảo trì.",
        ),
        # Other days, other work.
        ("Giờ hành chính: Thứ 2 - Thứ 6 hàng tuần", None),
        ("để bảo trì định kỳ hệ thống", None),
        ("Vệ sinh bể nước hàng tuần", None),
        ("từ thứ Tư đến thứ Sáu tuần tới", None),
    ],
)
def test_only_the_events_own_days_lose_the_repeat(text, shown):
    assert without_repeat(text, ASK, TODAY) == (shown or text)


@pytest.mark.parametrize(
    "ask",
    [
        "thông báo cắt nước định kỳ từ thứ tư đến thứ sáu",
        "thong bao don ve sinh thu tu hang tuan",
        "thông báo họp vào các thứ tư",
        # No day was given, so the file may say any.
        "thông báo cắt nước chung cư",
    ],
)
def test_a_repeat_the_user_named_stays(ask):
    text = "Cắt nước định kỳ vào thứ Tư hàng tuần"
    assert without_repeat(text, ask, TODAY) == text


def test_a_request_without_accents_counts_too():
    ask = "thong bao cat nuoc chung cu tu thu tu den thu sau"
    assert without_repeat("thứ Năm hàng tuần", ask, TODAY) == "thứ Năm"
