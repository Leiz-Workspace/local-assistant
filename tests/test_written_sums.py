"""The sums an answer writes out are worked out again (ADR-252 §2.9)."""

import pytest

from src.application.services import agent_loop, sheet_templates
from src.application.services.written_sums import wrong_sums
from tests.test_agent_create_tools import answer
from tests.test_file_third_check import chat

WRONG = "Tổng: 1.124 × 82.000,50 = **92.128.582 VND**, cao nhất."
RIGHT = "Tổng: 1.124 × 82.000,50 = **92.168.562 VND**, cao nhất."


@pytest.mark.parametrize(
    ("said", "right"),
    [
        (WRONG, "92.168.562"),
        ("- Kết quả: `45 * 50000 * 1.5 = 3.375.000.000`", "3.375.000"),
        ("5 giờ vượt quá (45 - 40): `5 × 50.000 × 1.5 = 3.750.000đ`", "375.000"),
        ("40 * 50000 + 5 * 50000 * 1.5 = 2.000.000 + 3.750.000", "2.375.000"),
        ("(3 + 4) × 5 = 60", "35"),
    ],
)
def test_a_wrong_sum_is_found(said, right):
    assert [item[2] for item in wrong_sums(said)] == [right]


@pytest.mark.parametrize(
    "said",
    [
        RIGHT,
        "Tính: $18.500.000 \\times 3 = 55.500.000$ đồng.",
        "$18.500.000 \\div 240 \\approx 77.083\\ \\text{đồng}/m^2$",
        "1200000 / 4565000 × 100 = 26,29%",
        "18,6 tỷ × 12% = 2,232 tỷ; 20 triệu + 500 nghìn = 20,5 triệu",
        "1.250 × 2 = 2.500; 2,5 × 4 = 10; 5 x 1.2 = 6",
        "-5 + 8 = 3; 5 - 8 = -3; 6 : 2 = 3",
        # Sums of another kind, or with something that is no number.
        "1 giờ + 30 phút = 90 phút; 17 ÷ 5 = 3 dư 2; 7 + 8 = 3 (mod 12)",
        "x^4 - 5x^3 + 3x^2 + 7x - 2 = 0; y = 3x + 2 = 8; a + 5 × 3 = 20",
        "```python\n5 * 3 = 16\n```",
        "10 / 0 = 5",
        "",
    ],
)
def test_a_right_or_an_unreadable_sum_is_left_alone(said):
    assert wrong_sums(said) == []


def test_a_wrong_sum_of_the_user_is_theirs():
    said = "5 × 3 = 16 là sai."
    assert agent_loop.sums_put_right(said, ())
    assert not agent_loop.sums_put_right(
        said, [{"content": "Vì sao 5 × 3 = 16 là sai?"}]
    )


@pytest.mark.parametrize("second", [RIGHT, WRONG])
def test_http_the_answer_is_written_again_with_the_right_sum(
    auth_settings, tmp_path, monkeypatch, second
):
    seen = chat(
        auth_settings,
        tmp_path,
        monkeypatch,
        "Doanh thu nước mắm là bao nhiêu?",
        [answer(WRONG), answer(second)],
    )
    # Asked once only; an answer that stays wrong gets the right figure under it.
    assert ("Aevra tính lại" in seen.text) is (second == WRONG)
    assert "92.168.562" in seen.text
    assert "[Host]" not in seen.text


def test_a_price_keeps_its_fraction():
    source = (
        "Gạo 35500,50 đồng; cà phê 120000.5; nước 82.000,25; trà 9000 và 9000,5; 3,5 kg"
    )
    assert sheet_templates.cut_fractions(source) == {
        35500: 35500.5,
        120000: 120000.5,
        82000: 82000.25,
    }
    money = {"kind": "money"}
    cleaner = sheet_templates.Cleaner(source, {9000.0, 35500.0}, None)
    assert cleaner.held(money, 35500) == 35500.5
    assert cleaner.held(money, 9000) == 9000
    assert sheet_templates.styled("money", value=35500.5)["number_format"] == "#,##0.00"
    assert sheet_templates.styled("money", value=35500)["number_format"] == "#,##0"
