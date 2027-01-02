"""The sums an answer writes out are worked out again (ADR-252 §2.9)."""

import pytest

from src.application.services import agent_loop, sheet_templates
from src.application.services.written_sums import not_worked_out, wrong_sums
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
        ("3² + 4² = 26", "25"),
        ("2**3 + 1 = 24", "9"),
        ("- 9: 3² = 6", "9"),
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
        # Powers: an answer that was right got "1³ + 5³ + 3 = 9" under it (live 2027-01-02).
        "- 2: 2¹ = 2 ✓; 9: 9 = 9; 3² + 4² = 25; (1 + 2)³ = 27; 2^10 = 1024; 2**3 + 1 = 9",
        "153: 1³ + 5³ + 3³ = 1 + 125 + 27 = 153; $3^{3} + 7^{3} + 1^{3} = 371$",
        # Sums of another kind, or with something that is no number.
        "1 giờ + 30 phút = 90 phút; 17 ÷ 5 = 3 dư 2; 7 + 8 = 3 (mod 12)",
        "x^4 - 5x^3 + 3x^2 + 7x - 2 = 0; y = 3x + 2 = 8; a + 5 × 3 = 20",
        "```python\n5 * 3 = 16\n```",
        "10 / 0 = 5",
        # A side in the middle with a part that is not read, and a result cut at its base.
        "F = 9 × 10⁹ × 2 × 10⁻⁶ = 18000; S = 1/2 × 5 × 4 × sin(30°) = 5",
        "x = 3 × 2 × √4 = 12; A = 100 × (1 + 0,06/12)^(12×2) = 112,72",
        "V = 1/3 × 3 × 4 × π = 12,57; V = 3 × 2 (m) × 4 = 24",
        "$AC^2 = 3^2 + 4^2 - 2 \\times 3 \\times 4 \\times \\cos 60^\\circ = 13$",
        "n = 0,1 × 0,02 = 2 × 10⁻³ mol; $1/8 = 2^{-3}$; 1 : 100 = 10⁻²",
        "4 × 3 × 2 = 4!",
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


def test_figures_nobody_worked_out_are_counted():
    line = "[Aevra tính từ toàn bộ tệp: 300 dòng. Cột “gia”: tổng 36352512; nhỏ nhất 35500.5]"
    said = "Tổng **36.352.512** của 300 dòng, NV028, ngày 20/11/2026, giá 35.500,50; 3 người."
    assert not_worked_out(said, [line]) == {3}
    assert not_worked_out("- 13.400.000\n- 12 ngày\n- 12 ngày", [line, None]) == {
        13400000,
        12,
    }
    assert not_worked_out("", []) == set()


@pytest.mark.parametrize(
    "right",
    [
        "20 m^2 × 150.000 đồng = 3.000.000 đồng",
        "$12 \\text{ m}^2 \\times 250.000 = 3.000.000$",
        "4 cm^3 + 5 cm^3 = 9 cm^3",
        "2^3^2 = 512",
        # Beyond what the host works out: no fault, and no wait (review 2027-01-02).
        "7¹²³⁴⁵⁶⁷⁸⁹ = 5",
        "10¹⁰⁰⁰⁰ = 1 googol",
        "(99^99)^99 = 1",
        "2^64 = 18.446.744.073.709.551.616",
    ],
)
def test_squares_of_a_unit_and_huge_powers_are_no_fault(right):
    assert wrong_sums(right) == []


def test_money_and_years_are_read_in_what_was_not_worked_out():
    held = "1.250.000 và 200.000"
    assert not_worked_out("1.250.000đ, 200.000 đ, năm 2026", [held]) == set()
    assert not_worked_out("tổng 1.450.000đ", [held]) == {1450000}


def test_small_figures_count_and_the_numbers_of_a_list_do_not():
    """Days of leave were looked up by eye: 1, 8, 7 and 3 (live 2027-01-02)."""
    answer = (
        "1. NV001: 1 ngày\n2. NV004: 8 ngày\n### 3. thang-07.csv\n| 4 | NV007 | 7 |"
    )
    assert not_worked_out(answer, ["Ai nghỉ nhiều nhất?"]) == {1, 8, 7}


@pytest.mark.parametrize(
    "right",
    [
        "BCNN(12; 18) = 2².3² = 36",
        "ƯCLN = 2².3 = 12",
        "2.3² = 18",
        "2^2 . 3^2 = 36",
        "3.10^2 = 300",
        "1.5² = 2.25",
        "2^10 ≈ 10^3",
        "2^20 ≈ 10^6",
        "2^30 ≈ 10^9",
        "2^10 = 1 KB",
        "2^32 = 4 GB",
        "2^16 = 64K",
        "1024 × 1024 = 1 MB",
        "(10 cm)³ = 1 lít",
    ],
)
def test_school_notation_and_sizes_are_no_fault(right):
    assert wrong_sums(right) == []


def test_a_wrong_power_is_still_found():
    assert wrong_sums("2².3² = 30")[0][2] == "36"
    assert wrong_sums("2^10 = 1000")[0][2] == "1.024"
    assert wrong_sums("2^10 ≈ 2000")
    assert wrong_sums("5 × 2 lít = 12 lít")


@pytest.mark.parametrize(
    "text",
    [
        "$$12 - 2 = 2M - M$$",
        "12 - 2 = 2m - m",
        "4 + 6 = 2x",
        "12 - 2 = 2 M",
        "6 - 2 = 2a",
    ],
)
def test_a_side_with_an_unknown_is_no_result(text):
    """A right equation was called wrong: "12 - 2 = 10, không phải 2" (live 2027-01-02)."""
    assert wrong_sums(text) == []


@pytest.mark.parametrize(
    "text", ["5 × 3m = 16m", "5 × 50.000 = 240.000đ", "5 × 2000 = 15k"]
)
def test_a_result_with_its_unit_is_still_checked(text):
    assert wrong_sums(text)


@pytest.mark.parametrize(
    "text",
    [
        r"Khoảng cách AB là: $\sqrt{(5-2)^2 + (7-3)^2} = 5$.",
        r"$\sqrt{6^2 + 8^2} = 10$",
        r"$\frac{1}{2^3} = 0,125$",
        r"$\frac{12}{2^2} = 3$",
        r"BMI của bạn: $\frac{65}{(1,7)^2} \approx 22,5$",
        "√(6² + 8²) = 10",
        "√25 × 2 = 10",
        r"$\Delta = 7^2 - 4.1.10 = 9$",
        "Δ = 5^2 - 4.1.6 = 1",
        "7² - 4.10 = 9",
        r"8 - 4 = 2\sqrt{4}",
    ],
)
def test_roots_fractions_and_dots_of_school_books_are_no_fault(text):
    """A right distance was called wrong, and the model told to change it (third review)."""
    assert wrong_sums(text) == []


def test_a_sum_with_braces_or_groups_is_still_checked():
    assert wrong_sums("$2^{10} = 1000$")
    assert wrong_sums("2 × 1.234.567 = 2.000.000")


def test_the_result_of_a_right_sum_is_worked_out():
    text = "Cà phê: 935 × 120.000,50 = 112.200.467,5; gạo: 36.352.512"
    known = ("935 và 120.000,50",)
    assert not_worked_out(text, known) == {36352512}
    assert len(not_worked_out(text.replace("935 ×", "936 ×"), known)) == 3
