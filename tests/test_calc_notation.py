"""Check that /calc reads everyday Vietnamese and English number notation or refuses it (ADR-202 D8).

Each case comes from the live audit: calc either refused ordinary input or, worse, returned a
confident wrong figure under "Kết quả tính bởi host". A notation calc cannot decide must be a
finite refusal, never a guess.
"""

import math

import pytest

from apps.harness import chat_tools
from apps.harness.chat_tools import ToolFailure, calculate, number_text


def value_of(expression):
    """Return the rendered value of one expression."""
    return number_text(calculate(expression)[1])


def code_of(expression):
    """Return the finite refusal code of one expression."""
    with pytest.raises(ToolFailure) as error:
        calculate(expression)
    return error.value.code


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # A single three-digit group next to Vietnamese grouping is thousands too.
        ("2.500.000 - 500.000", "2000000"),
        ("1.000.000 + 200.000", "1200000"),
        ("15.000.000 * 12 + 500.000", "180500000"),
        ("85.000 + 1.200.000", "1285000"),
        # A currency marker says the dot groups thousands.
        ("50.000đ * 12", "600000"),
        ("50.000 đ * 12", "600000"),
        ("5.000₫ * 3", "15000"),
        ("1.200.000 VND * 2", "2400000"),
        ("1.200.000 vnđ * 2", "2400000"),
        ("25.000 đồng * 3", "75000"),
        # A decimal comma also makes a single dot group thousands.
        ("50.000 * 0,5", "25000"),
    ],
)
def test_single_dot_group_reads_as_thousands_with_vietnamese_evidence(
    expression, value
):
    """Found live: '2.500.000 - 500.000' returned 2499500 and '50.000 * 12' returned 600."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        "50.000 * 12",
        "5.000 * 3",
        "1.200 * 3",
        "1.000 * 3",
        "15% * 1.000",
        "1.5 * 1.000",
        "max(1.000, 2)",
        "350.000 - 20%",
        # English grouping is not evidence that a dot groups thousands.
        "1,200,000 + 1.500",
    ],
)
def test_single_dot_group_without_evidence_is_refused(expression):
    """Without other evidence '50.000' may be fifty thousand or 50.0, so calc refuses."""
    assert code_of(expression) == "calc_ambiguous_number"


def test_ambiguous_number_is_a_422_code():
    """The new refusal is a finite client error like the other calc codes."""
    assert chat_tools.STATUS["calc_ambiguous_number"] == 422


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("1.200.000 + 10%", "1320000"),
        ("1.200.000 - 20%", "960000"),
        ("1.200.000 - 15%", "1020000"),
        ("200 + 10%", "220"),
        ("200 - 10%", "180"),
        ("100 - 15%", "85"),
        ("100 + 8%", "108"),
        ("100 + 7.5%", "107.5"),
        ("100 + 50 - 10%", "135"),
        ("(200 + 10%) * 2", "440"),
        ("350.000đ - 20%", "280000"),
    ],
)
def test_percent_as_right_operand_of_plus_or_minus_is_relative(expression, value):
    """Found live: '1.200.000 - 20%' returned 1199999.8 instead of 960000."""
    assert value_of(expression) == value


def test_relative_percent_shows_the_rewritten_expression():
    """The result names the arithmetic it ran so the reader can check the reading."""
    assert calculate("200 + 10%") == ("200 * (100 + 10) / 100", 220.0)


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("15% * 1200000", "180000"),
        ("15% của 1.200.000", "180000"),
        ("15% of 1200000", "180000"),
        ("15%+1", "1.15"),
        ("10% + 5%", "0.15"),
        ("100%", "1"),
        ("10 % 3", "1"),
        ("7 // 2 + 7 % 2", "4"),
        ("1.200.000 + 10% * 1.200.000", "1320000"),
        ("100 * (1 - 20%)", "80"),
    ],
)
def test_other_percent_and_modulo_forms_are_unchanged(expression, value):
    """Percent of a value, a leading percentage and modulo keep their earlier meaning."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("1,5 * 2", "3"),
        ("2,5 * 4", "10"),
        ("0,5 + 0,25", "0.75"),
        ("12.500.000 * 0,08", "1000000"),
        ("1.200.000 * 1,1", "1320000"),
        ("12,5% * 80", "10"),
        ("1.200.000,5 * 2", "2400001"),
        ("1.234.567,89 + 1", "1234568.89"),
        ("1.200,5 * 2", "2401"),
    ],
)
def test_decimal_comma_is_a_decimal_point(expression, value):
    """Found live: '12.500.000 * 0,08' and '2,5 * 4' were refused with misleading codes."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("1,200,000 * 0.15", "180000"),
        ("1,200,000 * 0.1", "120000"),
        ("1,200,000 + 1,500", "1201500"),
        ("1,200.5 * 2", "2401"),
        ("$1,200,000 * 2", "2400000"),
        ("1,200,000 USD * 2", "2400000"),
    ],
)
def test_english_comma_grouping_is_thousands(expression, value):
    """Two or more comma groups, or a comma group before a dot decimal, read as English."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("max(1,5)", "5"),
        ("max(1, 9, 3) - min(4, 2)", "7"),
        ("round(2.5,0)", "2"),
        ("hypot(3,4)", "5"),
        ("log(8,2)", "3"),
        ("max (1,5)", "5"),
        # Plain grouping parentheses are not a call, so the comma is a decimal comma.
        ("(1,5) * 2", "3"),
    ],
)
def test_commas_inside_function_calls_stay_argument_separators(expression, value):
    """A comma that separates function arguments is never read as a number comma."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        "1,500 * 2",
        "1.000 + 1,500",
        # Evidence for both conventions in one expression.
        "1.200.000 + 1,200,000",
        "1,200,000 * 0,5",
        # Review round 2: a lone comma group next to Vietnamese evidence is 1.5 in Vietnamese
        # and 1500 in English, so it is refused rather than read as a decimal comma.
        "1.200.000 + 1,500",
        "50.000 * 1,500",
        "50.000đ + 1,500",
        "1,500,000đ + 1,500",
        # A digit-comma-digit inside a call next to Vietnamese grouping may be a decimal comma.
        "round(1.200.000*1,1, 0)",
    ],
)
def test_comma_that_cannot_be_decided_is_refused(expression):
    """'1,500' is 1.5 in Vietnamese and 1500 in English; without evidence calc refuses."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("3 x 4", "12"),
        ("3x4", "12"),
        ("3 X 4", "12"),
        ("10.000.000 x 12", "120000000"),
        ("1.200.000 x 3", "3600000"),
        ("15% x 200", "30"),
        ("(2 + 1) x 4", "12"),
        ("12 × 3 ÷ 4", "9"),
        ("1.200.000 : 3", "400000"),
        ("12 : 4", "3"),
        ("0x10", "16"),
    ],
)
def test_x_and_colon_between_operands_are_multiply_and_divide(expression, value):
    """Found live: '1.200.000 x 2' and '1.200.000 : 3' were refused; hex literals stay."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    ("expression", "code"),
    [
        ("1.2.3", "calc_invalid"),
        ("1.20.000", "calc_invalid"),
        ("0.200.000", "calc_invalid"),
        ("1,2,3", "calc_invalid"),
        ("1.200,000.5", "calc_invalid"),
        ("_percent_(5)", "calc_invalid"),
        ("1 +\x00 2", "calc_invalid"),
        ("max x 2", "calc_invalid"),
        ("x + 1", "calc_unsupported"),
        ("__import__('os')", "calc_unsupported"),
    ],
)
def test_malformed_notation_stays_a_finite_refusal(expression, code):
    """Broken grouping, the internal marker and names never evaluate."""
    assert code_of(expression) == code


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("1.5 * 2", "3"),
        ("0.125 * 8", "1"),
        ("1234.567 * 1000", "1234567"),
        ("17.5% * 2.340.000", "409500"),
        ("1.200.000 * 0.15", "180000"),
        ("1_000 * 3", "3000"),
        ("2^8 + 1", "257"),
    ],
)
def test_unambiguous_dot_decimals_are_unchanged(expression, value):
    """A dot followed by other than three digits, or after a leading 0, is a decimal point."""
    assert value_of(expression) == value


def test_raw_input_is_bounded_before_notation_rewriting():
    """Rewriting runs only on bounded input, so a long pasted text is refused at once."""
    assert code_of("a" * 300 + "(" * 300) == "calc_invalid"
    assert code_of("1" * (chat_tools.CALC_INPUT_CHARS + 1)) == "calc_too_complex"


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # Review round 2: a đ/VND marker used to turn '50,000đ' into 50.0.
        ("50,000đ * 3", "150000"),
        ("50,000 VND * 3", "150000"),
        ("1,500 VND * 2", "3000"),
        ("1,500đ * 2", "3000"),
        ("50,000đ", "50000"),
        ("50,000 đồng x 3", "150000"),
        ("12,000₫ : 4", "3000"),
        # Two thousands styles, each on an amount in đồng, are each decided on their own.
        ("200.000đ + 50,000đ", "250000"),
        ("1,500,000 VND + 200.000đ", "1700000"),
        ("1,500,000đ * 2", "3000000"),
        # A decimal comma that is not three digits keeps its meaning.
        ("1,5đ * 2", "3"),
        ("12,5 * 50.000đ", "625000"),
    ],
)
def test_amount_in_dong_with_one_three_digit_group_is_thousands(expression, value):
    """Amounts in đồng never have a three-place fraction, so '50,000đ' is fifty thousand."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        # Mixed separators with a three-place fraction on an amount in đồng.
        "1.200,000đ",
        "1,200.000 VND",
        # English grouping elsewhere makes a lone dot group undecidable.
        "1,500,000đ + 20.000",
        # Review round 3: a marker on an ungrouped amount is not dot-grouping evidence, so a
        # three-decimal multiplier is not read as thousands (it gave 56250000 for 56250).
        "50000đ * 1.125",
        "50000 VND * 1.125",
        "200000 vnd x 1.075",
        "25000đ x 1.500",
        "5đ + 1.500",
        "50000đ + 20.000",
        "$1.125 * 1000",
        # The marker still shows a Vietnamese writer, so a comma group stays undecidable.
        "50000đ * 1,125",
        "50000đ + 1,500",
        "1,500đ + 1,500",
        "max(50000đ*1,1)",
    ],
)
def test_amount_in_dong_that_cannot_be_decided_is_refused(expression):
    """A marker never turns an undecidable number into a confident figure."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "shown", "value"),
    [
        ("200 + -10%", "200 * (100 - 10) / 100", "180"),
        ("200 - -10%", "200 * (100 + 10) / 100", "220"),
        ("200 + (-10%)", "200 * (100 - 10) / 100", "180"),
        ("200 - (+10%)", "200 * (100 - 10) / 100", "180"),
        ("200 + +10%", "200 * (100 + 10) / 100", "220"),
        ("200 + (10%)", "200 * (100 + 10) / 100", "220"),
    ],
)
def test_signed_percent_follows_the_relative_rule(expression, shown, value):
    """Review round 2: '200 + -10%' returned 199.9 under the old additive reading."""
    text, result = calculate(expression)
    assert text == shown and number_text(result) == value


def test_percent_on_both_sides_stays_additive_with_a_sign():
    """A percentage on the left keeps the additive reading, signed or not."""
    assert value_of("10% + -5%") == "0.05"
    assert value_of("-10% + 5%") == "-0.05"


@pytest.mark.parametrize("expression", ["10:30", "8:30 - 7:45", "23:59", "(10:30) * 2"])
def test_clock_time_is_refused_not_divided(expression):
    """Review round 2: '10:30' returned 0.333 and '8:30 - 7:45' a silent division."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("12 : 4", "3"),
        ("100:25", "4"),
        ("10:3", "3.33333333333333"),
        ("10 : 30", "0.333333333333333"),
    ],
)
def test_other_colons_still_divide(expression, value):
    """A colon that cannot be a clock time is still division."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression, value",
    [
        ("50,000đ * 3", 150000),
        ("1,500đ * 2", 3000),
        ("200.000đ + 50.000đ", 250000),
        ("50.000đ + 20.000", 70000),
    ],
)
def test_amounts_in_dong_read_as_thousands(expression, value):
    assert calculate(expression)[1] == pytest.approx(value)


@pytest.mark.parametrize(
    "expression, code",
    [
        # Removing a currency marker must never glue two numbers into one.
        ("50.000đ5", "calc_invalid"),
        ("50đ.5", "calc_invalid"),
        ("$5$3", "calc_invalid"),
        # A comma-grouped amount shows English grouping, so a lone dot group is ambiguous
        # (70000 under Vietnamese reading, 50020 under English): refused, never guessed.
        ("1,500đ + 20.000", "calc_ambiguous_number"),
        ("50,000đ + 20.000", "calc_ambiguous_number"),
        # A clock time with a sentence-ending period is still a clock time.
        ("8:30.", "calc_ambiguous_number"),
    ],
)
def test_currency_and_clock_edge_cases_are_refused(expression, code):
    with pytest.raises(ToolFailure) as error:
        calculate(expression)
    assert error.value.code == code


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # Review round 3: amounts with a marker that need no grouping evidence still work.
        ("50000đ * 12", "600000"),
        ("50000đ * 1.5", "75000"),
        ("50000đ * 1,5", "75000"),
        ("15.5đ * 2", "31"),
        ("200000 vnd x 1.07", "214000"),
        ("1.200.000 vnđ + 350.000 vnđ", "1550000"),
        ("2.500.000 đồng : 5", "500000"),
    ],
)
def test_amount_in_dong_without_a_three_digit_group_is_unchanged(expression, value):
    """Dropping the bare marker as evidence refuses only the undecidable dot groups."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        # Review round 3: '15% 200.000đ' returned 15 (modulo) instead of 30000.
        "15% 200.000đ",
        "10% 1.000.000đ",
        "50% 200",
        "15% (200)",
        "15% .5",
        "(10)% 200",
        # A modulo whose right operand is an amount in đồng is never what was meant.
        "15%200.000đ",
        "15 % 200.000đ",
        "15 % (200.000đ)",
        "15% $200",
        # Review round 4: a modulo of a dollar amount returned the left operand.
        "15 % 200 USD",
        "15%200 USD",
        "15%200usd",
        "15 % $200",
        "15 %$200",
        "15 % $ 200",
        "15 % ($200)",
        "15 % (200 USD)",
        "10 % 3 USD",
        "15 % 200đ",
    ],
)
def test_percent_followed_by_a_bare_operand_is_refused(expression):
    """'N% X' means N percent of X to a person but modulo to the parser, so calc refuses."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("10 % 3", "1"),
        ("10%3", "1"),
        ("15 % 4", "3"),
        ("15% của 200.000đ", "30000"),
        ("15% of 200000", "30000"),
        ("15% * 200", "30"),
        ("15% x 200", "30"),
        ("15% -200", "-199.85"),
        ("7,5% * 2.000.000", "150000"),
        ("2.000.000 * 7,5%", "150000"),
        ("15% of $200", "30"),
        ("15% của 200 USD", "30"),
        ("$200 * 15%", "30"),
        ("15% * $200", "30"),
        ("200 USD + 15%", "230"),
    ],
)
def test_modulo_and_percent_of_forms_are_kept(expression, value):
    """Spaced or unspaced modulo and an explicit percent-of keep their meaning."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        # Review round 3: 'hypot(3,000, 4,000)' returned 5 and 'min(1,500, 2,000)' returned 0.
        "hypot(3,000, 4,000)",
        "min(1,500, 2,000)",
        "max(1,000, 5)",
        "max(1,500 + 2,000, 3)",
        "pow(2,100)",
        "max(-1,000)",
        # Review round 4: a grouped number with a dot decimal split into two arguments,
        # 'max(1,000.5, 2)' returned 2 and 'min(1,500.25, 2,000.75)' returned 0.75.
        "max(1,000.5, 2)",
        "max(1,000.5)",
        "hypot(3,000.0, 4,000.0)",
        "min(1,500.25, 2,000.75)",
        "max(12,345.67, 1)",
        "hypot(3,000.5, 4)",
    ],
)
def test_thousands_comma_inside_a_call_is_refused(expression):
    """A 1-3 digit head, a comma and exactly three digits may be English grouping."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("max(1,5)", "5"),
        ("hypot(3,4)", "5"),
        ("round(2.5,0)", "2"),
        ("round(2.5,100)", "2.5"),
        ("max(0,500)", "500"),
        ("max(1, 500)", "500"),
        ("log(1000,10)", "3"),
        ("max(1, 9, 3) - min(4, 2)", "7"),
        ("hypot(3, 4) * 1.000.000", "5000000"),
        ("max(0,500.5, 2)", "500.5"),
        ("max(1, 500.5)", "500.5"),
        ("max(1,5.5)", "5.5"),
        ("max(1,50.5)", "50.5"),
        ("1,000.5 + 1", "1001.5"),
    ],
)
def test_argument_commas_that_cannot_be_grouping_still_split(expression, value):
    """A decimal or zero head, a space after the comma or a short tail is an argument comma."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        # Remaining audit: these returned 1350000000, reading the multiplier 1.125 as 1125.
        "1.200.000đ * 1.125",
        "1.200.000 * 1.125",
        "1.200.000 x 1.125",
        "1.200.000X1.125",
        "1.125 * 1.200.000",
        "1.200.000 * 1.125 + 5",
        "round(1.200.000 * 1.125)",
        "1.200.000đ x 1.075",
        "50.000đ * 1.125",
        "1.200*2.000đ",
        "15.000 * 3 + 1.200.000",
        "1.200.000 + 1.125 * 2",
        "2 * -1.125 + 1.200.000",
        # Divisors, floor division, modulo and powers are read the same way.
        "1.200.000 / 1.125",
        "1.200.000 : 1.125",
        "1.000.000đ : 1.000",
        "1.200.000 // 1.500",
        "1.200.000 % 1.500",
        "1.200.000 ^ 1.050",
        "1.200.000 * 1.050 ^ 3",
        # A percentage of a lone group may be 1.5% as well as 1500%.
        "1.200.000 * 1.500%",
        "1.200.000 + 1.500%",
        "15% của 1.500 + 1.200.000",
        # A function argument or a sum with no grouped term shows nothing about the dot.
        "max(1.200.000, 500.000)",
        "abs(-500.000) + 1.200.000",
        "1.200.000 * (1.125 - 0.05)",
        "1.200.000 * (1.125 + 1.250)",
    ],
)
def test_lone_dot_group_outside_a_grouped_sum_is_refused(expression):
    """A single dot group as a factor, divisor, power or argument may be a decimal multiplier."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # Added to or subtracted from a grouped amount, a single group stays thousands.
        ("1.200.000 + 1.500", "1201500"),
        ("2.500.000 - 500.000", "2000000"),
        ("-500.000 + 1.200.000", "700000"),
        ("1.200.000 + -500.000", "700000"),
        ("1.200.000 - 1.500 + 300.000", "1498500"),
        ("500.000 + 300.000 + 1.200.000", "2000000"),
        ("1.200.000 - (500.000 + 300.000)", "400000"),
        ("(2.500.000 - 500.000) * 12", "24000000"),
        ("(2.500.000 - 500.000) : 4", "500000"),
        ("round(2.500.000 - 500.000)", "2000000"),
        ("15.000.000 * 12 + 500.000", "180500000"),
        ("1.200.000 / 12 + 1.500", "101500"),
        ("50.000đ + 20.000", "70000"),
        ("1.200 + 2.000đ", "3200"),
        ("1.200.000đ + 15.000đ * 2", "1230000"),
        # A decimal comma shows the dot only groups digits, so any position is thousands.
        ("50.000 * 0,5", "25000"),
        ("1.200.000 * (1.125 - 0,05)", "1349940000"),
        ("1.200.000,5 * 1.000", "1200000500"),
        # Unambiguous multipliers keep working.
        ("2.500.000 * 1,5", "3750000"),
        ("1.200.000 * 1,5%", "18000"),
        ("1.200.000 * 1.5", "1800000"),
        ("1.200.000 * 0.125", "150000"),
        ("1.200.000đ * 12", "14400000"),
        # An amount in đồng with a group is thousands wherever it stands.
        ("1.200.000 * 1.125đ", "1350000000"),
    ],
)
def test_lone_dot_group_in_a_grouped_sum_or_with_a_decimal_comma_is_thousands(
    expression, value
):
    """'Next to grouped amounts' means a term of the same + / - chain as a grouped term."""
    assert value_of(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        # Documented rule: a comma group next to Vietnamese evidence is refused, never read
        # as a decimal, because '1,125' is also how English writes 1125.
        "2.500.000 * 1,125",
        "1.200.000đ * 1,125",
    ],
)
def test_comma_group_multiplier_next_to_dot_grouping_stays_refused(expression):
    """The decimal comma 1,125 is still refused next to dot grouping (ADR-202 calc notation)."""
    assert code_of(expression) == "calc_ambiguous_number"


def test_english_comma_group_stays_thousands_as_a_factor():
    """An English writer never uses a decimal comma, so '1,125' next to '1,200,000' is 1125."""
    assert value_of("1,200,000 * 1,125") == "1350000000"
    assert value_of("8,500,000 * 1.08") == "9180000"


@pytest.mark.parametrize(
    "expression",
    [
        # Remaining audit: these computed modulo although '$200 % 15' reads as 15 percent.
        "$200 % 15",
        "$ 200 % 15",
        "200đ % 15",
        "200đ%15",
        "200 VND % 15",
        "200 vnđ % 15",
        "200 đồng % 15",
        "200 USD % 15",
        "200usd%15",
        "200.000đ % 15",
        "1.200.000 VND % 7",
        "(200đ + 5) % 15",
        "2 * 200đ % 15",
        "15 % (2 + 200đ)",
        "15 % 200đ",
        "15 % $200",
        "max(200đ, 3) % 7",
    ],
)
def test_modulo_with_a_money_operand_is_refused(expression):
    """A % next to an amount may be a percentage, so calc refuses instead of taking modulo."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "shown", "value"),
    [
        ("200 % 15", "200 % 15", "5"),
        ("10%3", "10%3", "1"),
        ("(1.200.000) % 7", "(1200000) % 7", "4"),
        ("1.200.000 % 7", "1200000 % 7", "4"),
        # The modulo binds tighter than the product, so its operands carry no amount.
        ("15 % 2 * 200đ", "15 % 2 * 200", "200"),
        ("15% của 200.000đ", "(15/100) * 200000", "30000"),
        ("200.000đ * 15%", "200000 * (15/100)", "30000"),
        ("15% * 200.000đ", "(15/100) * 200000", "30000"),
        ("200.000đ + 10%", "200000 * (100 + 10) / 100", "220000"),
        ("200 USD - 10%", "200 * (100 - 10) / 100", "180"),
        ("$200 * 3", "200 * 3", "600"),
        ("3 x $200", "3 * 200", "600"),
        ("$3 x $200", "3 * 200", "600"),
        ("200 USD x 3", "200 * 3", "600"),
        ("200 USD : 4", "200 / 4", "50"),
        ("$1,200.50 * 2", "1200.50 * 2", "2401"),
        ("200đ", "200", "200"),
    ],
)
def test_modulo_without_money_and_percent_of_money_keep_working(
    expression, shown, value
):
    """Plain modulo, percentages of amounts and currency signs keep their reading and display."""
    text, result = calculate(expression)
    assert (text, number_text(result)) == (shown, value)


@pytest.mark.parametrize(
    ("expression", "code"),
    [
        # A marker the modulo rule could not attach to a written number is refused.
        ("5e3đ % 7", "calc_invalid"),
        ("5e3đ * 2", "calc_invalid"),
        ("1_000đ % 7", "calc_invalid"),
        ("log10đ", "calc_invalid"),
        # The internal tag names cannot be typed in.
        ("_tag1_(5) % 3", "calc_invalid"),
        ("_tag4_(1500) * 2", "calc_invalid"),
        ("_tag", "calc_invalid"),
    ],
)
def test_untaggable_amounts_and_internal_tags_are_refused(expression, code):
    """Tags are internal: input cannot forge them and an amount must be one they can carry."""
    assert code_of(expression) == code


def test_tags_do_not_count_against_the_shown_limits():
    """Thirty amounts in đồng fit the 256-character and 128-node limits as shown."""
    expression = " + ".join(["1đ"] * 30)
    text, value = calculate(expression)
    assert text == " + ".join(["1"] * 30) and value == 30
    assert chat_tools.TAG_PREFIX not in text


def test_tags_still_meet_the_node_limit():
    """Many tagged amounts cannot slip past the node bound."""
    assert code_of(" + ".join(["1đ"] * 200)) == "calc_too_complex"


@pytest.mark.parametrize(
    "expression",
    [
        # Review: these became '(200/100) -15' = -13, hiding the modulo from the amount rule.
        "200đ % -15",
        "200đ %-15",
        "200đ % +15",
        "200 VND % -15",
        "200 vnđ % - 15",
        "200 đồng % -15",
        "$200 % -15",
        "$ 200 % -15",
        "200 USD % -15",
        "200usd % -15",
        "200.000đ % -15",
        "1.200.000 VND % -7",
        "15 % -200đ",
        "15 % - $200",
        "15 % -(200đ)",
        "15 % -200 USD",
        "1.200.000đ % -200 USD",
        "200 % -1.5đ",
        # Without an amount the same form reads as modulo of a negative number as well when
        # the sign touches its operand.
        "200 % -15",
        "200 %-15",
        "200 % +15",
        "200 % --15",
        "200 % - -15",
        "200 % -.5",
        "200 % -(15)",
        "200 % -pi",
        "200 % -sqrt(4)",
        "10 % -3",
        "1.5 % -0.5",
        "2 ^ 3 % -5",
        # An amount next to the percent sign is refused with any spacing of the sign.
        "200đ % - 15",
        "200 %đ - 15",
        "15 % - 200đ",
        # An amount in a currency used as a percentage has no single reading either.
        "200đ%",
        "200đ% -15",
        "200đ%-15",
        "200đ% + 5",
        "200.000đ% - 15",
        "200.000đ% của 5",
        "200 USD%",
        "$200%",
        "$200% * 3",
    ],
)
def test_spaced_percent_before_a_signed_operand_is_refused(expression):
    """'200 % -15' is modulo or '200 percent minus 15', so calc refuses instead of guessing."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    ("expression", "shown", "value"),
    [
        # A percent sign touching its number keeps the percentage reading before a sign.
        ("15% -200", "(15/100) -200", "-199.85"),
        ("15% - 200", "(15/100) - 200", "-199.85"),
        ("15%-3", "(15/100)-3", "-2.85"),
        ("15% - 3", "(15/100) - 3", "-2.85"),
        ("15% + 3", "(15/100) + 3", "3.15"),
        ("200% - 15", "(200/100) - 15", "-13"),
        ("(15%) - 3", "((15/100)) - 3", "-2.85"),
        ("50% * -4", "(50/100) * -4", "-2"),
        ("-50% * 4", "-(50/100) * 4", "-2"),
        ("10% + -5%", "(10/100) + -(5/100)", "0.05"),
        ("15% * -200.000đ", "(15/100) * -200000", "-30000"),
        # Relative percentages and spaced percentages without a signed operand keep working.
        ("200.000đ - 10%", "200000 * (100 - 10) / 100", "180000"),
        ("200.000đ - 10 %", "200000 * (100 - 10) / 100", "180000"),
        ("200.000đ - 10% - 5.000", "200000 * (100 - 10) / 100 - 5000", "175000"),
        ("200 USD - 10% - 5", "200 * (100 - 10) / 100 - 5", "175"),
        ("100 - 10% - 5", "100 * (100 - 10) / 100 - 5", "85"),
        ("200 + -10%", "200 * (100 - 10) / 100", "180"),
        ("10 % * 200", "(10/100) * 200", "20"),
        ("5 % của 200đ", "(5/100) * 200", "10"),
        ("5 % of $200", "(5/100) * 200", "10"),
        # No percentage can be read after a parenthesis or inside one: these stay modulo.
        ("(200) % -15", "(200) % -15", "-10"),
        ("(200)% -15", "(200)% -15", "-10"),
        ("200 % (-15)", "200 % (-15)", "-10"),
        ("sqrt(16) % -3", "sqrt(16) % -3", "-2"),
        ("-200 % 15", "-200 % 15", "10"),
    ],
)
def test_percent_before_a_sign_keeps_documented_readings(expression, shown, value):
    """Touching percentages, relative percentages and parenthesised modulo are unchanged."""
    text, result = calculate(expression)
    assert (text, number_text(result)) == (shown, value)


@pytest.mark.parametrize("expression", ["200đ % (-15)", "(200đ) % -15"])
def test_parenthesised_signed_modulo_with_money_stays_refused(expression):
    """The amount rule still sees a modulo whose signed operand sits in parentheses."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    "expression",
    [
        "200%usd 15",
        "200%usd15",
        "200%đ 15",
        "200%vnd15",
        "200%đ(15)",
        "200% đ 15",
        # Verification round: a signed operand, a name operand and a second percent sign.
        "200 %đ -15",
        "200 %USD - 15",
        "200 %₫ +15",
        "100 - 10 %đ - 5",
        "200%đ round(15)",
        "200%đ pi",
        "200 %đ round(15)",
        "200% round(15)",
        "200% pi",
        "200%đ% 15",
    ],
)
def test_currency_marker_between_percent_and_operand_is_refused(expression):
    """Final review 2026-12-04: '200%usd 15' lost its marker and ran as 200 % 15 = 5."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    "expression, value",
    [
        ("15% x 200", 30),
        ("15% của 200.000đ", 30000),
        ("15% of 200 USD", 30),
        ("15% * pi", 0.15 * math.pi),
        ("15% Của 200", 30),
        ("15% OF 200", 30),
        ("50% Của 1.200.000đ", 600000),
    ],
)
def test_percent_marker_checks_keep_valid_percentages(expression, value):
    """The percent-operand refusals leave the times sign, 'của'/'of' and signs alone."""
    _, result = chat_tools.calculate(expression)
    assert result == pytest.approx(value)


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # Verification round 3: a plain number with a sign spaced from its operand keeps the
        # percentage reading, as it did before the signed-operand rule.
        ("200 % - 15", -13),
        ("10 % + 5", 5.1),
        ("100 - 10 % - 5", 85),
        ("200 - 10 % + 5", 185),
        ("15 %- 3", -2.85),
        ("1.200.000 x 10 % - 50.000", 70000),
        ("200 x 10 % + 100", 120),
        ("1,5 % - 0,5", -0.485),
    ],
)
def test_spaced_percent_before_a_spaced_sign_keeps_the_percentage(expression, value):
    _, result = calculate(expression)
    assert result == pytest.approx(value)


@pytest.mark.parametrize(
    "expression",
    [
        "8%(1.200.000 + 300.000)",
        "8%(1.200.000)",
        "10%(200 + 300)",
        "15%(200)",
        "15%2.000.000",
        "8%2.500.000 + 100.000",
    ],
)
def test_touching_percent_before_a_bracket_or_grouped_number_is_refused(expression):
    """Verification round 3: '8%(1.200.000)' ran as modulo and returned 8."""
    assert code_of(expression) == "calc_ambiguous_number"


@pytest.mark.parametrize(
    "expression",
    [
        # Final verification: a currency word right after a percent sign makes the
        # percentage an amount, and an amount anywhere next to a spaced "% -" is refused.
        "200%đ - 15",
        "100 - 10%đ - 5",
        "200%USD - 15",
        "200%đ -15",
        "200%đ * 3",
        "200%đ",
        "15%đ x 200",
        "max(15%đ, 20)",
        "15 % - (200đ)",
        "15 % - ($200)",
        "15 % - round(200đ)",
        "1.200.000 x 10 % - (50.000đ)",
        "200 USD - 10 % - 5",
    ],
)
def test_an_amount_next_to_a_percentage_is_refused(expression):
    assert code_of(expression) == "calc_ambiguous_number"
