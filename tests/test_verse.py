"""Counting, rhyme and tone rules of Vietnamese verse (ADR-238)."""

import re

import pytest

from src.application.services import verse


@pytest.mark.parametrize(
    "first,second",
    [
        ("nhà", "xa"),
        ("quê", "về"),
        ("xuân", "gần"),
        ("mưa", "xưa"),
        ("người", "trời"),
        ("sông", "lòng"),
        ("biển", "miền"),
        ("tay", "ngày"),
        ("hoa", "mà"),
        ("giêng", "nghiêng"),
        ("yêu", "chiều"),
    ],
)
def test_syllables_that_rhyme(first, second):
    """Tone, first consonant and glide do not count; vowels of one family do rhyme."""
    assert verse.rhymes(first, second) and verse.rhymes(second, first)


@pytest.mark.parametrize(
    "first,second", [("nhà", "về"), ("lan", "lang"), ("sông", "sân"), ("trời", "tre")]
)
def test_syllables_that_do_not_rhyme(first, second):
    """Another ending or a far vowel is not a rhyme."""
    assert not verse.rhymes(first, second)


def test_a_sound_luc_bat_has_no_fault():
    """Six and eight syllables, both rhymes and the fixed tones."""
    lines = [
        "Sân nhà nắng ghé hiên sau",
        "Mẹ ngồi nhặt lá trầu cau cuối chiều",
        "Gió đưa khói bếp liêu xiêu",
        "Con đi muôn nẻo vẫn yêu mái nhà",
    ]
    assert verse.faults("luc_bat", lines) == []


def test_every_kind_of_fault_is_named():
    """A short line, a lost rhyme and a wrong tone are told apart by their weight."""
    lines = ["Sân nhà nắng ghé sau", "Mẹ ngồi nhặt lá trầu xanh cuối chiều"]
    found = verse.faults("luc_bat", lines)
    assert (verse.COUNT, 1, "có 5 tiếng, phải có đúng 6 tiếng") in found
    lines = ["Sân nhà nắng ghé hiên sau", "Mẹ ngồi nhặt lá trầu xanh cuối chiều"]
    ((weight, line, words),) = verse.faults("luc_bat", lines)
    assert (weight, line) == (verse.RHYME, 2) and "“xanh”" in words and "“sau”" in words
    lines = ["Sân nắng nắng ghé hiên sau", "Mẹ ngồi nhặt lá trầu cau cuối chiều"]
    assert [item[0] for item in verse.faults("luc_bat", lines)] == [verse.TONE]


def test_a_fixed_form_needs_its_number_of_lines():
    """Eight lines for bát cú; free verse takes any."""
    assert (
        verse.faults("bat_cu", ["Một hai ba bốn năm sáu bảy"] * 7)[0][0] == verse.COUNT
    )
    assert verse.faults("tu_do", ["một", "hai ba bốn"]) == []


def test_a_stanza_may_rhyme_in_any_usual_way():
    """Lines two and four, side by side, or the first with the last."""
    cross = [
        "trời cao mây trắng",
        "gió qua đồng xa",
        "chim về ríu rít",
        "nắng vàng sân nhà",
    ]
    embrace = [
        "nắng vàng sân nhà",
        "trời cao mây trắng",
        "chim về ríu rít",
        "gió qua đồng xa",
    ]
    none = [
        "nắng vàng sân nhà",
        "trời cao mây trắng",
        "chim về ríu rít",
        "gió qua đồng xanh",
    ]
    assert not verse.faults("bon_chu", cross) and not verse.faults("bon_chu", embrace)
    assert verse.weight(verse.faults("bon_chu", none)) == verse.RHYME


def test_the_pattern_lets_through_exactly_the_count():
    """The planner cannot write a line of another length."""
    pattern = re.compile(verse.line_pattern(6))
    assert pattern.match("Sân nhà, nắng ghé hiên sau…")
    assert not pattern.match("Sân nhà nắng ghé sau")
    assert not pattern.match("Sân nhà nắng ghé hiên sau nữa")
    assert verse.line_pattern(None) is None


def test_a_pair_is_found_in_lines_written_apart():
    """The lawful pair comes first, and a rhyme with the same word does not count."""
    firsts = ["Sân nhà nắng ghé hiên sau", "Con thuyền ngủ dưới bến sông"]
    seconds = ["Mẹ ngồi nhặt lá trầu cau cuối chiều", "Ai ngồi đợi ở hiên sau một mình"]
    best = verse.matched("luc_bat", [], firsts, seconds, True)
    assert best[0] == (0, firsts[0], seconds[0])
    assert dict(((a, b), cost) for cost, a, b in best)[firsts[0], seconds[1]] > 0


def test_the_next_line_knows_the_rhyme_it_owes():
    """Within a round, and from one round to the next."""
    lines = ["Sân nhà nắng ghé hiên sau", "Mẹ ngồi nhặt lá trầu cau cuối chiều"]
    assert verse.owed("luc_bat", []) is None
    assert verse.owed("luc_bat", lines) == ("chiều", 6, True)
    assert "yêu" in verse.rhyming("chiều") and "chiều" not in verse.rhyming("chiều")
    assert all(verse.is_even(word) for word in verse.RHYMES)
