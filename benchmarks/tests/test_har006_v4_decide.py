"""Verify the HAR-006 v4 decision module (ADR-195) against the pre-registered protocol text."""

import itertools
import json
import random
import re
from fractions import Fraction
from pathlib import Path

import pytest

from benchmarks import har006_v4_decide as decide

PROTOCOL = Path(__file__).resolve().parents[2] / "docs" / "HAR006_V4_PROTOCOL.md"
TEXT = PROTOCOL.read_text(encoding="utf-8")
SPECS = decide.decision_specs()
SOURCE = decide.CONTRACTS[1]
PASSING_GATES = dict(
    window_status=dict(A="COMPLETE", B="COMPLETE"),
    structural_fixed=True,
    identity=True,
    determinism=True,
    records_consistent=True,
    validity=(),
    terminal_reason=None,
    oracle="ORACLE_OK",
    rescore="RESCORE_VERIFIED",
)
GOOD_LABELS = (
    "E_EFFECT_SHOWN",
    "F_NON_INFERIOR",
    "STRATUM_OK",
    "U_NON_INFERIOR",
    "NO_HARM_DETECTED",
    "LITERAL_DATA_HELD",
    "M_DESCRIPTIVE",
)


def section(number):
    """Return one protocol section by its heading number."""
    return decide.protocol_section(TEXT, number)


def rows_of(number):
    """Return the Markdown table rows of one protocol section."""
    return decide.table_rows(section(number))


def gates(**changes):
    """Return passing gate evidence with the given changes."""
    value = dict(PASSING_GATES)
    value.update(changes)
    return value


def assert_registered(result):
    """Assert that a merge result emits registered codes only."""
    codes = result["labels"] + result["reasons"] + result["fix_codes"] + result["notes"]
    assert all(decide.is_registered(code) for code in codes), codes
    assert result["decision"] in result["labels"] and result["fix"] in result["labels"]


def good_counts(**changes):
    """Return (b, c, n) per comparison that give MERGE, with the given changes."""
    n_l = decide.literal_n()
    counts = {
        "H_NI": (0, 0, 192),
        "H_BENEFIT": (30, 0, 192),
        "HARM_F": (0, 30, 192),
        "H_U": (0, 0, 192),
        "HARM_U": (0, 20, 192),
    }
    counts.update({f"STRATUM:{s}": (0, 0, 64) for s in decide.SHAPES})
    counts.update({f"STRATUM:{s}": (0, 0, 96) for s in decide.LANGUAGES})
    for contract in decide.CONTRACTS:
        counts[f"LITERAL_HARM:{contract}"] = (0, 50, n_l)
        counts[f"DECISION8:{contract}"] = (0, 0, n_l)
    counts.update(changes)
    return counts


# ----------------------------------------------------------------------------- section 8.6 reference values


@pytest.mark.parametrize(
    ("b", "c", "n", "z", "d", "expected"),
    [
        (0, 0, 12, decide.Z95, 1.0, "0.242494"),
        (1, 0, 12, decide.Z95, 1.0, "0.353880"),
        (0, 0, 12, 2.0, 1.0, "0.25"),
        (1, 0, 12, 2.0, 1.0, "0.360555"),
        (0, 0, 192, 2.0, 1.5, "0.030303"),
        (0, 0, 132, 2.0, 1.5, "0.043478"),
    ],
)
def test_reference_bounds_of_section_8_6(b, c, n, z, d, expected):
    assert expected in section("8.6")
    upper = decide.tango_interval(b, c, n, z=z, d=d)["upper"]
    assert f"{upper:.{len(expected.split('.')[1])}f}" == expected


def test_zero_discordance_bounds_are_z2_over_scaled_n_plus_z2_to_the_bisection_tolerance():
    for n in (12, 64, 96, 132, 188, 192):
        for z, d in ((2.0, 1.5), (2.0, 1.0), (decide.Z95, 1.5)):
            exact = z * z / (n / d + z * z)
            interval = decide.tango_interval(0, 0, n, z=z, d=d)
            assert abs(interval["upper"] - exact) <= 2e-12
            assert abs(interval["lower"] + exact) <= 2e-12


def test_reference_tie_cases_and_neighbours_of_section_8_6():
    text = section("8.6")
    assert "(6, 0) and (18, 6) at n 192" in text and "(6, 0) at n 132" in text
    assert "(7, 0) shown and (5, 0) not fired" in text
    for pair in ((6, 0), (18, 6)):
        assert decide.classify(*pair, 192, Fraction(0), decide.LOWER) == decide.TIE
        assert not decide.decide(SPECS["H_BENEFIT"], *pair)
        assert decide.decide(SPECS["HARM_F"], *pair)
        assert decide.decide(SPECS["HARM_U"], *pair)
    assert decide.classify(6, 0, 132, Fraction(0), decide.LOWER) == decide.TIE
    assert decide.decide(SPECS["LITERAL_HARM"], 6, 0)
    assert decide.decide(SPECS["H_BENEFIT"], 7, 0)
    for name in ("HARM_F", "HARM_U", "LITERAL_HARM"):
        assert not decide.decide(SPECS[name], 5, 0)


def test_reference_checks_function_passes_every_value():
    checks = decide.reference_checks()
    assert checks and all(check["ok"] for check in checks), [
        check for check in checks if not check["ok"]
    ]


@pytest.mark.parametrize(("clusters", "expected"), decide.DHAT_EXAMPLES)
def test_d_hat_worked_examples(clusters, expected):
    units = [(g, x, y) for g, pairs in clusters.items() for x, y in pairs]
    value = decide.design_effect(units, exact=True)
    assert value == expected
    if expected is not None:
        assert decide.design_effect(units) == float(expected)


def test_d_hat_follows_the_section_8_1_formula_by_hand():
    # Three genres: concentrated discordance (two F-only in g1) against one P-only in g3.
    units = [("g1", 1, 0), ("g1", 1, 0), ("g2", 0, 0), ("g2", 1, 1), ("g3", 0, 1)]
    n, b, c = 5, 2, 1
    delta_hat = Fraction(b - c, n)
    v_srs = n * (Fraction(b + c, n) - delta_hat**2)
    s = dict(g1=2, g2=0, g3=-1)
    size = dict(g1=2, g2=2, g3=1)
    v_cl = Fraction(3, 2) * sum((s[g] - size[g] * delta_hat) ** 2 for g in s)
    assert decide.design_effect(units, exact=True) == v_cl / v_srs
    assert decide.design_effect([("g1", 1, 0), ("g1", 0, 0)]) is None
    assert decide.design_effect([]) is None


# ----------------------------------------------------------------------------- section 8.1 exact procedure


def test_exact_rule_reduces_to_the_delta_zero_formula_over_the_whole_domain():
    for n in (132, 192):
        for c in range(n + 1):
            for b in range(n - c + 1):
                outcome = decide.classify(b, c, n, Fraction(0), decide.LOWER)
                lhs, rhs = (b - c) ** 2, 4 * Fraction(3, 2) * (b + c)
                assert (outcome == decide.BEYOND) == (b > c and lhs > rhs)
                assert (outcome == decide.TIE) == (b > c and lhs == rhs)


def test_exact_decisions_agree_with_the_float_score_away_from_ties():
    rng = random.Random(195)
    for spec in SPECS.values():
        for _ in range(400):
            c = rng.randrange(0, 40)
            b = rng.randrange(0, min(60, spec.n - c) + 1)
            score = decide.tango_score(b, c, spec.n, float(spec.delta), 1.5)
            if abs(abs(score) - 2.0) < 1e-9:
                continue
            outcome = decide.classify(b, c, spec.n, spec.delta, spec.side)
            beyond = score < -2.0 if spec.side == decide.UPPER else score > 2.0
            assert (outcome == decide.BEYOND) == beyond, (spec.name, b, c)
            assert outcome != decide.TIE


def test_score_terms_follow_section_8_1_and_w_test_matches_the_square_root():
    for spec in SPECS.values():
        for b, c in ((0, 0), (3, 1), (9, 0), (10, 0), (12, 5), (6, 0), (18, 6)):
            t = decide.score_terms(b, c, spec.n, spec.delta)
            d = Fraction(3, 2)
            b1, c1, n1 = b / d, c / d, spec.n / d
            assert t["num"] == b1 - c1 - n1 * spec.delta
            assert t["A"] == 2 * n1
            assert t["B"] == -(b1 + c1) + (2 * n1 - b1 + c1) * spec.delta
            assert t["C"] == -c1 * spec.delta * (1 - spec.delta)
            assert t["K"] == t["num"] ** 2 / (4 * n1) - spec.delta * (1 - spec.delta)
            assert t["W"] == t["A"] * t["K"] + t["B"]


def test_float_score_equals_the_frozen_v3_tango_score_on_scaled_counts():
    from benchmarks import context_har006_v3 as v3

    for b, c, n in ((0, 0, 192), (9, 0, 192), (10, 3, 192), (6, 0, 132), (40, 25, 96)):
        for delta in (-0.4, -0.05, 0.0, 0.1, 0.15, 0.25, 0.6):
            ours = decide.tango_score(b, c, n, delta, 1.5)
            theirs = v3.tango_score(b / 1.5, c / 1.5, n / 1.5, delta)
            assert ours == theirs
        assert decide.tango_score(b, c, n, 0.1, 1.0) == v3.tango_score(b, c, n, 0.1)
    assert decide.Z95 == v3.Z95
    assert decide.CONTRACTS == v3.CONTRACTS


def test_inputs_are_validated():
    with pytest.raises(TypeError):
        decide.classify(1, 0, 192, 0.1, decide.UPPER)
    with pytest.raises(ValueError):
        decide.classify(100, 100, 192, Fraction(1, 10), decide.UPPER)
    with pytest.raises(ValueError):
        decide.classify(1, 0, 192, Fraction(1), decide.UPPER)
    with pytest.raises(ValueError):
        decide.classify(1, 0, 192, Fraction(1, 10), "both")
    with pytest.raises(TypeError):
        decide.classify(1.0, 0, 192, Fraction(1, 10), decide.UPPER)
    with pytest.raises(ValueError):
        decide.literal_n(24)
    assert decide.classify(1, 0, 192, "0.1", decide.UPPER) == decide.BEYOND


# ----------------------------------------------------------------------------- section 8.3 pass tables


def independent_protocol_rows():
    """Parse the section-8.3 table with a parser separate from the module's."""
    rows = {}
    for cells in rows_of("8.3"):
        numbers = re.search(r"iff b (?:<=|>=) ([0-9, ]+?)(?: \(|\.|$)", cells[2])
        if numbers is None:
            continue
        n, _, _, boundary = cells[1].split(" ", 3)
        rows[cells[0]] = dict(
            n=int(n.rstrip(",")),
            boundary=cells[1].split(", ", 1)[1],
            thresholds=[int(v) for v in numbers.group(1).split(", ")],
            zero=re.search(r"bound (0\.\d+)", cells[2]),
        )
    return rows


def test_every_pass_table_printed_in_section_8_3_matches_the_module():
    rows = independent_protocol_rows()
    assert set(rows) == set(decide.PROTOCOL_ROWS)
    boundaries = {
        "H_NI": "upper < 0.10",
        "H_U": "upper < 0.15",
        "STRATUM, shape": "upper < 0.25",
        "STRATUM, language": "upper < 0.25",
        "H_benefit": "lower > 0",
        "HARM_F, HARM_U": "lower >= 0",
        "LITERAL_HARM": "lower >= 0",
        "Decision-8 note": "upper < 0.15",
    }
    for label, row in rows.items():
        assert row["boundary"] == boundaries[label]
        for name in decide.PROTOCOL_ROWS[label]:
            spec = SPECS[name]
            assert spec.n == row["n"]
            comparator, number = row["boundary"].split(" ")[1:]
            assert spec.delta == Fraction(number)
            assert (spec.side == decide.LOWER and spec.tie_holds) == (
                comparator == ">="
            )
            table = decide.pass_table(spec)
            assert list(table[: len(row["thresholds"])]) == row["thresholds"], name
            if row["zero"]:
                printed = row["zero"].group(1)
                value = decide.reported_bound(spec, 0, 0)
                assert f"{value:.{len(printed) - 2}f}" == printed


def test_pass_table_rows_are_the_exact_boundary_of_each_test():
    for spec in SPECS.values():
        table = decide.pass_table(spec)
        for c in range(0, 12):
            t = table[c]
            if spec.side == decide.UPPER:
                assert decide.decide(spec, t, c)
                assert t == spec.n - c or not decide.decide(spec, t + 1, c)
            else:
                assert decide.decide(spec, t, c)
                assert t == 0 or not decide.decide(spec, t - 1, c)


def test_lookup_and_threshold_vectors_agree_with_the_exact_rule_everywhere():
    for spec in SPECS.values():
        vector = decide.threshold_vector(spec)
        assert len(vector) == spec.n + 1
        grid = decide.event_grid(spec)
        for c in range(spec.n + 1):
            for b in range(spec.n - c + 1):
                assert decide.lookup(spec, b, c) == grid[c][b]
                inside = b <= vector[c] if spec.side == decide.UPPER else b >= vector[c]
                assert inside == grid[c][b]
    benefit = decide.threshold_vector(SPECS["H_BENEFIT"])
    assert benefit[-1] == 193 and decide.pass_table(SPECS["H_BENEFIT"])[-1] is None


def test_plan_check_reproduces_section_8_3_and_refuses_on_any_divergence():
    result = decide.plan_check(TEXT)
    assert result["ok"], [c for c in result["checks"] if not c["ok"]]
    names = {check["check"] for check in result["checks"]}
    for name in SPECS:
        assert {f"pass_table:{name}", f"ties:{name}", f"monotonicity:{name}"} <= names
    json.dumps(result)
    altered = [
        TEXT.replace("b <= 9, 9, 10, 10, 11", "b <= 9, 9, 10, 11, 11"),
        TEXT.replace(
            "b >= 6, 9, 11, 13, 15, 17, 18 (c = 0..6) |\n| LITERAL",
            "b >= 6, 9, 11, 13, 15, 17, 19 (c = 0..6) |\n| LITERAL",
        ),
        TEXT.replace("Zero-discordance bound 0.0857", "Zero-discordance bound 0.0858"),
        TEXT.replace(
            "(60, 36) and, at n 192, (90, 60)", "(60, 36) and, at n 192, (90, 61)"
        ),
        TEXT.replace("| 192, upper < 0.10 |", "| 192, upper < 0.075 |"),
        TEXT.replace(
            "non-inferiority tests have no ties", "non-inferiority tests have ties"
        ),
        TEXT.replace("| H_U | 192, upper < 0.15 |", "| H_UU | 192, upper < 0.15 |"),
    ]
    for text in altered:
        assert text != TEXT
        assert not decide.plan_check(text)["ok"]


def test_ties_match_the_section_8_3_list():
    ties = decide.parse_ties(TEXT)
    assert ties["common"] == [(6, 0), (18, 6), (36, 18), (60, 36)]
    assert ties["by_n"] == {192: [(90, 60)]}
    assert ties["upper_tests_tie_free"]
    expected_192 = [(6, 0), (18, 6), (36, 18), (60, 36), (90, 60)]
    for name in ("H_BENEFIT", "HARM_F", "HARM_U"):
        assert decide.tie_list(SPECS[name]) == expected_192
    assert decide.tie_list(SPECS["LITERAL_HARM"]) == expected_192[:4]
    for name in ("H_NI", "H_U", "STRATUM_SHAPE", "STRATUM_LANGUAGE", "DECISION8_NOTE"):
        assert decide.tie_list(SPECS[name]) == []


def test_mirror_ties_decide_nothing():
    # (0, 6) has T(0) = -z exactly: outside every lower-bound decision, so it is not a tie.
    assert decide.classify(0, 6, 192, Fraction(0), decide.LOWER) == decide.WITHIN
    assert not decide.decide(SPECS["HARM_F"], 0, 6)
    assert decide.tango_score(0, 6, 192, 0.0) == pytest.approx(-2.0)


def test_exhaustive_single_flip_monotonicity_of_every_table():
    for spec in SPECS.values():
        assert decide.monotonicity_exceptions(spec) == [], spec.name
    for k in (1, 10, 23):
        for name in decide.LITERAL_SPECS:
            assert decide.monotonicity_exceptions(decide.decision_specs(k)[name]) == []


def test_monotonicity_check_detects_a_broken_grid():
    events = [[True, True, False], [True, True], [True]]
    assert decide.grid_monotonicity_exceptions(events, decide.UPPER) == []
    events[0][0] = False
    found = decide.grid_monotonicity_exceptions(events, decide.UPPER)
    assert ((1, 0), (0, 0)) in found
    lower = [[False, True, True], [False, True], [False]]
    assert decide.grid_monotonicity_exceptions(lower, decide.LOWER) == []
    lower[0][2] = False
    assert ((1, 0), (2, 0)) in decide.grid_monotonicity_exceptions(lower, decide.LOWER)


def test_smoke_remedy_tables_use_n_4_33_minus_k_and_compare_with_frozen_tables():
    specs = decide.decision_specs(3)
    assert specs["LITERAL_HARM"].n == specs["DECISION8_NOTE"].n == 120
    assert specs["H_NI"] == SPECS["H_NI"]
    assert decide.determinism_pairs(3) == 864
    tables = decide.pass_tables(3)
    frozen = {name: dict(tables[name]) for name in decide.LITERAL_SPECS}
    assert decide.plan_check(TEXT, excluded_literals=3, frozen_literal_tables=frozen)[
        "ok"
    ]
    assert not decide.plan_check(TEXT, excluded_literals=3)["ok"]
    frozen["LITERAL_HARM"]["thresholds"] = [7] + frozen["LITERAL_HARM"]["thresholds"][
        1:
    ]
    assert not decide.plan_check(
        TEXT, excluded_literals=3, frozen_literal_tables=frozen
    )["ok"]
    assert decide.tie_list(decide.decision_specs(16)["LITERAL_HARM"]) == [
        (6, 0),
        (18, 6),
        (36, 18),
    ]


def test_format_pass_tables_prints_every_full_table():
    text = decide.format_pass_tables()
    for name, spec in SPECS.items():
        table = decide.pass_table(spec)
        defined = [str(v) for v in table if v is not None]
        assert f"{name}: n {spec.n}" in text
        assert ", ".join(defined) in text
    assert "(90, 60)" in text and "monotonicity exceptions: 0" in text


# ----------------------------------------------------------------------------- sections 1.3, 1.4 and 8.2


def arm(match):
    """Return the arm name (F_B, U0_B, L_A) of an estimand term such as pi_B(F) or nu_A(L)."""
    return f"{match.group(3)}_{match.group(2)}"


TERM = re.compile(r"(pi|nu)_([AB])\(([A-Z0-9]+?)(?:_s)?\)")
ESTIMAND_KEYS = {
    "D_NI": ["H_NI"],
    "D_stratum(s)": [f"STRATUM:{s}" for s in decide.STRATA],
    "D_benefit": ["H_BENEFIT"],
    "D_U": ["H_U"],
    "D_harmF, D_harmU": ["HARM_F", "HARM_U"],
    "D_Lharm (per contract)": [f"LITERAL_HARM:{c}" for c in decide.CONTRACTS],
}


def test_estimands_of_section_1_3_match_the_comparison_orientation():
    comparisons = {item.key: item for item in decide.COMPARISONS}
    seen = set()
    for cells in rows_of("1.3"):
        keys = ESTIMAND_KEYS.get(cells[0])
        if keys is None:
            continue
        seen.add(cells[0])
        terms = [arm(m) for m in TERM.finditer(cells[1].split(" for ")[0])]
        differences = list(zip(terms[::2], terms[1::2]))
        if len(differences) == 1:
            differences *= len(keys)
        for key, (x, y) in zip(keys, differences):
            assert (comparisons[key].x, comparisons[key].y) == (x, y), key
    assert seen == set(ESTIMAND_KEYS)


HYPOTHESIS_SPECS = {
    "H_NI (primary)": ("H_NI",),
    "STRATUM (5 tests)": ("STRATUM_SHAPE", "STRATUM_LANGUAGE"),
    "H_U": ("H_U",),
    "H_benefit": ("H_BENEFIT",),
    "HARM_F, HARM_U": ("HARM_F", "HARM_U"),
    "LITERAL_HARM (text, source)": ("LITERAL_HARM",),
    "LITERAL_DATA_SHORTFALL (text, source)": ("DECISION8_NOTE",),
}


def test_hypotheses_of_section_1_4_match_the_specs_and_their_consequences():
    assert "one-sided at z = 2.0" in section("1.4")
    seen = set()
    for cells in rows_of("1.4"):
        if cells[0] not in HYPOTHESIS_SPECS:
            continue
        seen.add(cells[0])
        match = re.search(
            r"(passes|shown|fires) if (upper|lower)\(.+\) (<|>|>=) (\d+(?:\.\d+)?)",
            cells[1],
        )
        word, side, comparator, number = match.groups()
        for name in HYPOTHESIS_SPECS[cells[0]]:
            spec = SPECS[name]
            assert (spec.side, spec.delta) == (side, Fraction(number))
            if word == "fires" and side == decide.UPPER:
                # The shortfall fires exactly when the upper-bound pass (< margin) fails.
                assert (comparator, spec.tie_holds) == (">=", False)
            else:
                assert spec.tie_holds == (comparator == ">=")
        consequence = cells[2]
        label = {
            "H_NI (primary)": "F_NOT_NON_INFERIOR",
            "STRATUM (5 tests)": "STRATUM_NOT_NON_INFERIOR:S1",
            "H_U": "U_NOT_NON_INFERIOR",
            "H_benefit": "E_EFFECT_NOT_SHOWN",
            "HARM_F, HARM_U": "HARM_F",
            "LITERAL_HARM (text, source)": "LITERAL_HARM:text",
            "LITERAL_DATA_SHORTFALL (text, source)": "LITERAL_DATA_SHORTFALL:text",
        }[cells[0]]
        result = decide.merge_recommendation(gates(), replace_labels(label))
        expected = re.search(r"NO_MERGE|HOLD|note", consequence).group(0)
        assert result["decision"] == {"note": "MERGE"}.get(expected, expected)
        if expected == "note":
            assert label in result["notes"]
    assert seen == set(HYPOTHESIS_SPECS)


PAIR_KEYS = {
    "H_NI": ["H_NI"],
    "STRATUM": [f"STRATUM:{s}" for s in decide.STRATA],
    "H_benefit": ["H_BENEFIT"],
    "HARM_F": ["HARM_F"],
    "H_U": ["H_U"],
    "HARM_U": ["HARM_U"],
    "LITERAL_HARM (per contract)": [f"LITERAL_HARM:{c}" for c in decide.CONTRACTS],
    "Decision-8 note (per contract)": [f"DECISION8:{c}" for c in decide.CONTRACTS],
}


def test_comparisons_and_pairing_of_section_8_2():
    comparisons = {item.key: item for item in decide.COMPARISONS}
    seen = set()
    for cells in rows_of("8.2"):
        keys = PAIR_KEYS.get(cells[0])
        if keys is None:
            continue
        seen.add(cells[0])
        x, y = re.match(r"\((\w+), (\w+)\)", cells[1]).groups()
        sizes = {int(v) for v in re.findall(r"\d+", cells[2])}
        assert {SPECS[comparisons[k].spec].n for k in keys} == sizes
        for key in keys:
            assert (comparisons[key].x, comparisons[key].y) == (x, y)
    assert seen == set(PAIR_KEYS)
    assert list(decide.COMPARISON_KEYS) == [
        k for keys in PAIR_KEYS.values() for k in keys
    ]


def test_fixed_parameters_match_the_protocol():
    text = section("8.1")
    assert "D = 3/2" in text and "z = 2" in text
    assert decide.D == Fraction(3, 2) and decide.Z == 2
    assert "margins 1/10, 3/20 and 1/4" in text
    assert {decide.M_F, decide.M_U, decide.M_STRATUM} == {
        Fraction(1, 10),
        Fraction(3, 20),
        Fraction(1, 4),
    }
    assert "bisection on the same score to 1e-12" in text
    assert decide.BISECTION_TOLERANCE == 1e-12
    assert "z 1.959964, D 1.5" in section("8.5") and f"{decide.Z95:.6f}" == "1.959964"
    assert "at most 8 of 888" in section("9") and decide.DETERMINISM_PAIRS == 888


# ----------------------------------------------------------------------------- section 9 registry and labels


def protocol_registry():
    """Parse the section-9 registry table into kind -> codes."""
    text = section("9").split("**Registry.**", 1)[1]
    registry = {}
    for cells in decide.table_rows(text):
        if cells[0] == "Kind":
            continue
        codes_cell = cells[1]
        if "`" in codes_cell:
            codes = [
                c for c in re.findall(r"`([^`]+)`", codes_cell) if not c.startswith("-")
            ]
        else:
            codes_cell = re.sub(r"\([^)]*\)", "", codes_cell)
            codes = [c.strip() for c in re.split(r"[;,]", codes_cell) if c.strip()]
        registry[cells[0]] = tuple(codes)
    return registry


def test_registry_constant_equals_the_section_9_table():
    assert protocol_registry() == decide.REGISTRY


def test_registry_patterns_accept_instances_and_reject_others():
    assert decide.is_registered(
        "authorization_mismatch:tokenizer", ("Gate refusal (nothing written)",)
    )
    assert decide.is_registered("authorization_mismatch:a_tree")
    assert decide.is_registered("STRATUM_NOT_NON_INFERIOR:VI")
    assert not decide.is_registered("STRATUM_NOT_NON_INFERIOR:S4")
    assert decide.is_registered(f"LITERAL_HARM:{SOURCE}")
    assert not decide.is_registered("LITERAL_HARM:source")
    assert decide.is_registered("LOGO_FLIP:tabular-invoice")
    assert decide.is_registered("AUDIT_SEMANTIC:3")
    assert not decide.is_registered("AUDIT_SEMANTIC:three")
    assert not decide.is_registered("E_UNDERPOWERED")
    assert decide.registered_kinds("COMPLETE") == ("Window status", "Cell outcome")
    assert decide.registered_kinds("runner_alive") == (
        "Driver refusal (nothing written)",
        "Command refusal",
    )


def test_merge_rows_constant_matches_section_10():
    text = section("10")
    rows = re.findall(
        r"^(\d)\. \*\*(NO_MERGE|HOLD|MERGE):\*\*(.*?)(?=^\d\. \*\*|\Z)",
        text,
        re.M | re.S,
    )
    assert [(int(n), word) for n, word, _ in rows] == [
        (row, decision) for row, decision, _ in decide.MERGE_ROWS
    ]
    failing = {
        "STRUCTURAL_FIXED": "STRUCTURAL_NOT_FIXED",
        "IDENTITY": "IDENTITY_FAILED",
    }
    for (number, _, body), (_, _, codes) in zip(rows, decide.MERGE_ROWS):
        body = body.split("**Monotonicity.**")[0]
        tokens = re.findall(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*\b", body)
        listed = {failing.get(t, t) if number == "1" else t for t in tokens}
        bare = {code.split(":<")[0] for code in codes}
        assert bare <= listed, (number, bare - listed)
        decisive = {
            t
            for t in listed
            if decide.is_registered(t, ("Validity", "Behavioural", "Structural"))
            or t in ("ESCAPE_FAILED", "LITERAL_HARM", "STRATUM_NOT_NON_INFERIOR")
        }
        if number != "6":
            assert decisive <= bare, (number, decisive - bare)
    assert "a window that is not COMPLETE" in rows[1][2]


def replace_labels(*changes):
    """Return GOOD_LABELS with each failing label replacing its passing counterpart."""
    labels = list(GOOD_LABELS)
    replaces = {
        "E_EFFECT_NOT_SHOWN": "E_EFFECT_SHOWN",
        "F_NOT_NON_INFERIOR": "F_NON_INFERIOR",
        "U_NOT_NON_INFERIOR": "U_NON_INFERIOR",
    }
    for change in changes:
        if change in replaces:
            labels[labels.index(replaces[change])] = change
        elif change.startswith("STRATUM_NOT"):
            labels = [v for v in labels if v != "STRATUM_OK"] + [change]
        elif change in ("HARM_F", "HARM_U") or change.startswith("LITERAL_HARM:"):
            labels = [v for v in labels if v != "NO_HARM_DETECTED"] + [change]
        elif change.startswith("LITERAL_DATA_SHORTFALL:"):
            labels = [v for v in labels if v != "LITERAL_DATA_HELD"] + [change]
        else:
            raise AssertionError(change)
    return labels


# ----------------------------------------------------------------------------- section 10 mapping rows


def test_row_6_merge_is_exactly_fix_supported_with_notes_never_blocking():
    notes = ["LOGO_FLIP:g07", "AUDIT_SEMANTIC:2"]
    result = decide.merge_recommendation(
        gates(), replace_labels("LITERAL_DATA_SHORTFALL:text"), notes
    )
    assert_registered(result)
    assert (result["decision"], result["row"], result["fix"]) == (
        "MERGE",
        6,
        "FIX_SUPPORTED",
    )
    assert result["fix_label"] == "FIX_SUPPORTED" and not result["provisional"]
    assert set(result["notes"][:2]) == {"LITERAL_DATA_SHORTFALL:text", "M_DESCRIPTIVE"}
    assert result["notes"][2:] == notes
    required = {
        "STRUCTURAL_FIXED",
        "IDENTITY",
        "DETERMINISM_OK",
        "RECORDS_CONSISTENT",
        "ORACLE_OK",
        "RESCORE_VERIFIED",
        "E_EFFECT_SHOWN",
        "F_NON_INFERIOR",
        "STRATUM_OK",
        "U_NON_INFERIOR",
        "NO_HARM_DETECTED",
    }
    assert required <= set(result["labels"])
    for note in ("LOGO_FLIP:bad genre", "HARM_F"):
        with pytest.raises(ValueError):
            decide.merge_recommendation(gates(), list(GOOD_LABELS), [note])


@pytest.mark.parametrize(
    "label",
    ["HARM_F", "HARM_U", "LITERAL_HARM:text", f"LITERAL_HARM:{SOURCE}"],
)
def test_row_3_harm_gives_no_merge_before_non_inferiority_and_the_assay(label):
    result = decide.merge_recommendation(
        gates(), replace_labels(label, "F_NOT_NON_INFERIOR", "E_EFFECT_NOT_SHOWN")
    )
    assert_registered(result)
    assert (result["decision"], result["row"], result["reasons"]) == (
        "NO_MERGE",
        3,
        [label],
    )
    assert result["fix_label"] == f"FIX_NOT_SUPPORTED ({label}, F_NOT_NON_INFERIOR)"


@pytest.mark.parametrize(
    "label",
    ["F_NOT_NON_INFERIOR", "U_NOT_NON_INFERIOR"]
    + [f"STRATUM_NOT_NON_INFERIOR:{s}" for s in decide.STRATA],
)
def test_row_4_non_inferiority_failures_give_no_merge_before_the_assay(label):
    result = decide.merge_recommendation(
        gates(), replace_labels(label, "E_EFFECT_NOT_SHOWN")
    )
    assert_registered(result)
    assert (result["decision"], result["row"], result["reasons"]) == (
        "NO_MERGE",
        4,
        [label],
    )
    assert result["fix"] == "FIX_NOT_SUPPORTED" and result["fix_codes"] == [label]


def test_row_5_effect_not_shown_gives_hold_and_fix_inconclusive():
    result = decide.merge_recommendation(gates(), replace_labels("E_EFFECT_NOT_SHOWN"))
    assert_registered(result)
    assert (result["decision"], result["row"]) == ("HOLD", 5)
    assert result["fix_label"] == "FIX_INCONCLUSIVE (E_EFFECT_NOT_SHOWN)"


B_NOT_RUN = dict(
    window_status=dict(A="COMPLETE", B=None),
    structural_fixed=None,
    identity=None,
    determinism=None,
)
# (gate changes, code, scored): closure codes come from a Window B gate refusal (section 2.6), so Window B
# never ran; DETERMINISM_FAILED stops before compare scores; the last three arise after compare.
VALIDITY_CASES = [
    (dict(determinism=False), "DETERMINISM_FAILED", False),
    (
        dict(B_NOT_RUN, validity=("RECORDS_INCONSISTENT",)),
        "RECORDS_INCONSISTENT",
        False,
    ),
    (dict(B_NOT_RUN, validity=("DESIGN_CHANGED",)), "DESIGN_CHANGED", False),
    (dict(B_NOT_RUN, validity=("ATTEMPTS_EXHAUSTED",)), "ATTEMPTS_EXHAUSTED", False),
    (dict(B_NOT_RUN, validity=("RESTART_DECLINED",)), "RESTART_DECLINED", False),
    (dict(records_consistent=False), "RECORDS_INCONSISTENT", True),
    (dict(oracle="ORACLE_DEFECT"), "ORACLE_DEFECT", True),
    (dict(rescore="RESCORE_FAILED"), "RESCORE_FAILED", True),
]


@pytest.mark.parametrize(("change", "code", "scored"), VALIDITY_CASES)
def test_row_2_each_validity_failure_gives_hold_and_before_harm_when_scored(
    change, code, scored
):
    behaviour = replace_labels("HARM_F") if scored else None
    result = decide.merge_recommendation(gates(**change), behaviour)
    assert_registered(result)
    assert (result["decision"], result["row"], result["reasons"]) == ("HOLD", 2, [code])
    assert result["fix_label"] == f"FIX_UNDETERMINED ({code})"
    assert ("HARM_F" in result["labels"]) == scored
    if not scored:
        with pytest.raises(ValueError, match="behaviour_not_scored"):
            decide.merge_recommendation(gates(**change), replace_labels("HARM_F"))


@pytest.mark.parametrize(
    "change",
    [
        dict(window_status=dict(A="COMPLETE", B="ESCAPE_FAILED")),
        dict(window_status=dict(A="INCOMPLETE:deadline", B=None)),
        dict(window_status=dict(A="COMPLETE", B="INCOMPLETE:cell_incomplete")),
        dict(window_status=dict(A="COMPLETE", B="LITERAL_SMOKE_FAILED:probe_error")),
        dict(structural_fixed=False, determinism=None),
        dict(identity=False, determinism=None),
        dict(determinism=False),
        dict(determinism=False, validity=("ATTEMPTS_EXHAUSTED",)),
        dict(determinism=False, validity=("RESTART_DECLINED",)),
        dict(B_NOT_RUN, validity=("DESIGN_CHANGED",)),
        dict(B_NOT_RUN, terminal_reason="idle_not_met"),
        dict(terminal_reason="plan_mismatch"),
        dict(validity=("DESIGN_CHANGED",)),
    ],
)
def test_behaviour_is_refused_unless_compare_scored_it(change):
    # Section 2.5: without complete windows, passing structural checks and DETERMINISM, compare writes
    # NO_MERGE or HOLD and no behavioural summary.
    value = dict(PASSING_GATES)
    if "window_status" in change and change["window_status"]["B"] != "COMPLETE":
        value.update(structural_fixed=None, identity=None, determinism=None)
    value.update(change)
    with pytest.raises(ValueError, match="behaviour_not_scored"):
        decide.merge_recommendation(value, list(GOOD_LABELS))
    summary = dict(labels=list(GOOD_LABELS), notes=["M_DESCRIPTIVE"])
    with pytest.raises(ValueError, match="behaviour_not_scored"):
        decide.merge_recommendation(value, summary)
    for note in ("LOGO_FLIP:g07", "LITERAL_DATA_SHORTFALL:text", "M_DESCRIPTIVE"):
        with pytest.raises(ValueError, match="behaviour_not_scored"):
            decide.merge_recommendation(value, None, [note])
    result = decide.merge_recommendation(value, None, ["AUDIT_SEMANTIC:1"])
    assert_registered(result)
    assert result["row"] in (1, 2) and result["decision"] in ("NO_MERGE", "HOLD")
    assert not any(
        decide.is_registered(label, ("Behavioural",)) for label in result["labels"]
    )
    assert result["notes"] == ["AUDIT_SEMANTIC:1"]


@pytest.mark.parametrize(
    "status",
    [
        s
        for s in decide.REGISTRY["Window status"]
        if s not in ("COMPLETE", "ESCAPE_FAILED")
    ],
)
def test_row_2_a_window_that_is_not_complete_gives_hold(status):
    for window in ("A", "B"):
        statuses = dict(A="COMPLETE", B="COMPLETE")
        statuses[window] = status
        result = decide.merge_recommendation(
            dict(window_status=statuses, oracle=None, rescore=None)
        )
        assert_registered(result)
        assert (result["decision"], result["row"], result["reasons"]) == (
            "HOLD",
            2,
            [status],
        )
        assert result["provisional"] and "PROVISIONAL" in result["labels"]


def test_row_2_terminal_reasons_and_missing_windows():
    result = decide.merge_recommendation(
        dict(
            window_status=dict(A="COMPLETE", B=None),
            validity=("DESIGN_CHANGED",),
        )
    )
    assert_registered(result)
    assert (result["decision"], result["reasons"]) == ("HOLD", ["DESIGN_CHANGED"])
    result = decide.merge_recommendation(
        dict(window_status=dict(A=None, B=None), terminal_reason="plan_mismatch")
    )
    assert_registered(result)
    assert (result["decision"], result["reasons"]) == ("HOLD", ["plan_mismatch"])
    with pytest.raises(ValueError):
        decide.merge_recommendation(dict(window_status=dict(A=None, B=None)))
    for reason in ("COMPLETE", "ESCAPE_FAILED", "MERGE", "HARM_F"):
        with pytest.raises(ValueError):
            decide.merge_recommendation(
                dict(window_status=dict(A=None, B=None), terminal_reason=reason)
            )


def test_row_1_escape_failed_gives_no_merge_before_every_other_row():
    # Window B stops before generation on ESCAPE_FAILED, so there is no behaviour (section 2.5).
    result = decide.merge_recommendation(
        dict(
            window_status=dict(A="COMPLETE", B="ESCAPE_FAILED"),
            validity=("ATTEMPTS_EXHAUSTED",),
            oracle="ORACLE_DEFECT",
            rescore="RESCORE_FAILED",
        ),
        None,
    )
    assert_registered(result)
    assert (result["decision"], result["row"], result["reasons"]) == (
        "NO_MERGE",
        1,
        ["ESCAPE_FAILED"],
    )
    assert result["fix_label"] == "FIX_NOT_SUPPORTED (ESCAPE_FAILED)"
    assert not result["provisional"] and result["notes"] == []


@pytest.mark.parametrize(
    ("structural", "identity", "codes"),
    [
        (False, True, ["STRUCTURAL_NOT_FIXED"]),
        (True, False, ["IDENTITY_FAILED"]),
        (False, False, ["STRUCTURAL_NOT_FIXED", "IDENTITY_FAILED"]),
    ],
)
def test_row_1_structural_failures_on_complete_windows_precede_determinism(
    structural, identity, codes
):
    result = decide.merge_recommendation(
        gates(
            structural_fixed=structural,
            identity=identity,
            determinism=None,
            oracle=None,
        )
    )
    assert_registered(result)
    assert (result["decision"], result["row"], result["reasons"]) == (
        "NO_MERGE",
        1,
        codes,
    )
    assert result["fix"] == "FIX_NOT_SUPPORTED" and result["provisional"]


def test_gate_evidence_is_validated():
    bad = [
        (gates(structural_fixed=None), "structural_not_computed"),
        (gates(determinism=None), "determinism_not_computed"),
        (gates(records_consistent=None), "records_not_checked"),
        (
            gates(structural_fixed=False, determinism=False),
            "determinism_after_structural_failure",
        ),
        (
            dict(
                window_status=dict(A="INCOMPLETE:deadline", B=None),
                structural_fixed=True,
            ),
            "structural_without_complete_windows",
        ),
        (
            gates(window_status=dict(A="ESCAPE_FAILED", B="COMPLETE")),
            "escape_failed_in_window_a",
        ),
        (gates(window_status=dict(A="DONE", B="COMPLETE")), "unknown_window_status"),
        (gates(validity=("DETERMINISM_FAILED",)), "unknown_validity_code"),
        (gates(oracle="ORACLE_MAYBE"), "unknown_oracle_result"),
        (dict(PASSING_GATES, extra=True), "unknown_gate_keys"),
        (dict(window_status=dict(A="COMPLETE")), "window_status_required"),
    ]
    for value, error in bad:
        with pytest.raises(ValueError, match=error):
            decide.merge_recommendation(value, list(GOOD_LABELS))
    with pytest.raises(ValueError, match="behaviour_missing"):
        decide.merge_recommendation(gates())
    for labels in (
        [label for label in GOOD_LABELS if label != "STRATUM_OK"],
        list(GOOD_LABELS) + ["HARM_F"],
        list(GOOD_LABELS) + ["E_EFFECT_NOT_SHOWN"],
        list(GOOD_LABELS) + ["LITERAL_DATA_SHORTFALL:text"],
        [label for label in GOOD_LABELS if label != "LITERAL_DATA_HELD"],
        [label for label in GOOD_LABELS if label != "M_DESCRIPTIVE"],
    ):
        with pytest.raises(ValueError, match="behaviour_inconsistent"):
            decide.merge_recommendation(gates(), labels)
        with pytest.raises(ValueError, match="behaviour_inconsistent"):
            decide.behaviour_decision(labels)
    with pytest.raises(ValueError, match="unknown_behavioural_label"):
        decide.merge_recommendation(gates(), list(GOOD_LABELS) + ["E_UNDERPOWERED"])


def test_pending_audit_or_rescore_is_provisional_and_report_recomputes():
    labels = list(GOOD_LABELS)
    for pending in (
        dict(oracle=None, rescore=None),
        dict(rescore=None),
        dict(oracle=None),
    ):
        provisional = decide.merge_recommendation(gates(**pending), labels)
        assert provisional["decision"] == "MERGE" and provisional["provisional"]
        assert "PROVISIONAL" in provisional["labels"]
        # Section 9 needs ORACLE_OK and RESCORE_VERIFIED for FIX_SUPPORTED.
        assert provisional["fix"] == "FIX_SUPPORTED" and provisional["fix_codes"] == []
        assert provisional["fix_label"] == "FIX_SUPPORTED (PROVISIONAL)"
    harm = decide.merge_recommendation(
        gates(oracle=None, rescore=None), replace_labels("HARM_F")
    )
    assert harm["provisional"] and harm["fix_label"] == "FIX_NOT_SUPPORTED (HARM_F)"
    final = decide.merge_recommendation(gates(oracle="ORACLE_DEFECT"), labels)
    assert (final["decision"], final["provisional"]) == ("HOLD", False)
    assert decide.merge_recommendation(gates(), labels)["fix_label"] == "FIX_SUPPORTED"


def reference_mapping(labels):
    """Return (row, decision) by an independent reading of section 10 rows 3-6."""
    harm = any(
        v in ("HARM_F", "HARM_U") or v.startswith("LITERAL_HARM:") for v in labels
    )
    inferior = any(
        v in ("F_NOT_NON_INFERIOR", "U_NOT_NON_INFERIOR") or v.startswith("STRATUM_NOT")
        for v in labels
    )
    if harm:
        return 3, "NO_MERGE"
    if inferior:
        return 4, "NO_MERGE"
    if "E_EFFECT_NOT_SHOWN" in labels:
        return 5, "HOLD"
    return 6, "MERGE"


def test_mapping_over_every_behavioural_label_combination_is_exact_and_monotone():
    harms = ["HARM_F", "HARM_U", "LITERAL_HARM:text", f"LITERAL_HARM:{SOURCE}"]
    strata = [f"STRATUM_NOT_NON_INFERIOR:{s}" for s in decide.STRATA]
    shortfalls = [f"LITERAL_DATA_SHORTFALL:{c}" for c in decide.CONTRACTS]
    failures = ["E_EFFECT_NOT_SHOWN", "F_NOT_NON_INFERIOR", "U_NOT_NON_INFERIOR"]
    outcomes = {}
    for mask in itertools.product((0, 1), repeat=3 + len(strata) + len(harms) + 2):
        chosen = [
            label
            for bit, label in zip(mask, failures + strata + harms + shortfalls)
            if bit
        ]
        labels = replace_labels(*chosen)
        result = decide.merge_recommendation(gates(), labels)
        assert (result["row"], result["decision"]) == reference_mapping(labels)
        assert all(decide.is_registered(code) for code in result["labels"])
        outcomes[mask] = decide.DECISION_RANK[result["decision"]]
    decisive = 3 + len(strata) + len(harms)
    for mask, rank in outcomes.items():
        for index in range(decisive):
            if not mask[index]:
                worse = mask[:index] + (1,) + mask[index + 1 :]
                assert outcomes[worse] <= rank


# ----------------------------------------------------------------------------- behavioural labels from counts


def test_every_behavioural_label_is_emitted_from_counts():
    expected = {
        (): set(GOOD_LABELS),
        (("H_BENEFIT", (6, 0, 192)),): {"E_EFFECT_NOT_SHOWN"},
        (("H_NI", (10, 0, 192)),): {"F_NOT_NON_INFERIOR"},
        (("H_U", (17, 0, 192)),): {"U_NOT_NON_INFERIOR"},
        (("HARM_F", (6, 0, 192)),): {"HARM_F"},
        (("HARM_U", (18, 6, 192)),): {"HARM_U"},
    }
    for stratum in decide.STRATA:
        n = 64 if stratum in decide.SHAPES else 96
        b = 8 if n == 64 else 14
        expected[((f"STRATUM:{stratum}", (b, 0, n)),)] = {
            f"STRATUM_NOT_NON_INFERIOR:{stratum}"
        }
    for contract in decide.CONTRACTS:
        expected[((f"LITERAL_HARM:{contract}", (6, 0, 132)),)] = {
            f"LITERAL_HARM:{contract}"
        }
        expected[((f"DECISION8:{contract}", (10, 0, 132)),)] = {
            f"LITERAL_DATA_SHORTFALL:{contract}"
        }
    emitted = set()
    for changes, labels in expected.items():
        result = decide.behaviour_labels(good_counts(**dict(changes)))
        assert labels <= set(result), (changes, result)
        emitted |= set(result)
        assert all(decide.is_registered(label, ("Behavioural",)) for label in result)
    registry = decide.REGISTRY["Behavioural"]
    bare = {code.split(":<")[0] for code in registry}
    assert {label.split(":")[0] for label in emitted} == bare


def test_boundary_counts_flip_each_label_exactly_at_the_table():
    one_below = good_counts(H_NI=(9, 0, 192), H_BENEFIT=(7, 0, 192), HARM_F=(5, 0, 192))
    labels = decide.behaviour_labels(one_below)
    assert {"F_NON_INFERIOR", "E_EFFECT_SHOWN", "NO_HARM_DETECTED"} <= set(labels)
    at = good_counts(H_NI=(10, 0, 192), H_BENEFIT=(6, 0, 192), HARM_F=(6, 0, 192))
    labels = decide.behaviour_labels(at)
    assert {"F_NOT_NON_INFERIOR", "E_EFFECT_NOT_SHOWN", "HARM_F"} <= set(labels)


def test_evaluate_behaviour_validates_keys_and_n():
    with pytest.raises(ValueError):
        decide.evaluate_behaviour({"H_NI": (0, 0, 192)})
    with pytest.raises(ValueError):
        decide.evaluate_behaviour(good_counts(H_NI=(0, 0, 191)))
    with pytest.raises(ValueError):
        decide.evaluate_behaviour(good_counts(**{"LITERAL_HARM:text": (0, 0, 128)}))
    counts = good_counts(**{f"LITERAL_HARM:{c}": (0, 0, 128) for c in decide.CONTRACTS})
    counts.update({f"DECISION8:{c}": (0, 0, 128) for c in decide.CONTRACTS})
    assert "NO_HARM_DETECTED" in decide.behaviour_labels(counts, excluded_literals=1)
    result = decide.evaluate_behaviour(good_counts(H_NI=dict(b=9, c=0, n=192)))
    entry = result["tests"]["H_NI"]
    assert entry["holds"] and entry["outcome"] == decide.BEYOND
    assert entry["lower"] < 9 / 192 < entry["upper"] < 0.1
    assert {entry["excluded"] for entry in result["tests"].values()} == {0}


def test_decision8_note_alone_may_have_a_reduced_n_from_failed_l0_b_cells():
    text, source = (f"DECISION8:{c}" for c in decide.CONTRACTS)
    spec = SPECS["DECISION8_NOTE"]
    # (11, 2): no note at n 132 (b <= 11), a note at n 131 (b <= 10), by the rules of section 8.1.
    assert decide.decide(spec, 11, 2) and not decide.decide(spec, 11, 2, 131)
    full = decide.evaluate_behaviour(good_counts(**{text: (11, 2, 132)}))
    assert "LITERAL_DATA_HELD" in full["labels"]
    reduced = decide.evaluate_behaviour(good_counts(**{text: (11, 2, 131)}))
    entry = reduced["tests"][text]
    assert (entry["n"], entry["excluded"], entry["holds"]) == (131, 1, False)
    assert reduced["tests"][source]["excluded"] == 0
    assert reduced["labels"] == [
        label if label != "LITERAL_DATA_HELD" else "LITERAL_DATA_SHORTFALL:text"
        for label in full["labels"]
    ]
    for key, n in (
        (text, 133),
        (f"LITERAL_HARM:{decide.CONTRACTS[0]}", 131),
        ("HARM_U", 191),
        ("STRATUM:S3", 63),
    ):
        with pytest.raises(ValueError, match=f"n_mismatch:{re.escape(key)}"):
            decide.evaluate_behaviour(good_counts(**{key: (0, 0, n)}))
    with pytest.raises(ValueError, match="counts_out_of_range"):
        decide.evaluate_behaviour(good_counts(**{text: (0, 0, 0)}))
    # Each failed L0_B cell makes its cross-window pair differ, so DETERMINISM caps the exclusions at 8.
    assert decide.determinism_allowance() == 8
    decide.evaluate_behaviour(good_counts(**{text: (0, 0, 128), source: (0, 0, 128)}))
    with pytest.raises(ValueError, match="note_exclusions_exceed_determinism"):
        decide.evaluate_behaviour(
            good_counts(**{text: (0, 0, 128), source: (0, 0, 127)})
        )
    counts = good_counts(**{f"LITERAL_HARM:{c}": (0, 0, 88) for c in decide.CONTRACTS})
    counts.update({text: (0, 0, 84), source: (0, 0, 85)})
    assert decide.determinism_allowance(11) == 7
    decide.evaluate_behaviour(counts, excluded_literals=11)
    counts[source] = (0, 0, 84)
    with pytest.raises(ValueError, match="note_exclusions_exceed_determinism"):
        decide.evaluate_behaviour(counts, excluded_literals=11)


def test_determinism_allowance_is_the_largest_passing_count_for_every_k():
    for k in range(decide.MAX_EXCLUDED_LITERALS + 1):
        pairs, allowed = decide.determinism_pairs(k), decide.determinism_allowance(k)
        assert decide.determinism_passes(allowed, pairs)
        assert not decide.determinism_passes(allowed + 1, pairs)


def test_determinism_rule_is_fewer_than_one_percent_of_pairs():
    assert decide.determinism_passes(8, 888) and not decide.determinism_passes(9, 888)
    assert decide.determinism_passes(6, 696) and not decide.determinism_passes(7, 696)
    assert decide.determinism_label(0, 888) == "DETERMINISM_OK"
    assert decide.determinism_label(9, 888) == "DETERMINISM_FAILED"
    with pytest.raises(ValueError):
        decide.determinism_passes(889, 888)
    assert decide.audit_semantic_note(0) is None
    assert decide.audit_semantic_note(3) == "AUDIT_SEMANTIC:3"


# ----------------------------------------------------------------------------- per-case summary and monotonicity


def make_cases(rng=None, rates=None):
    """Return F, U and L case records with the section-4 strata; outcomes drawn at the given rates."""
    rates = rates or {}

    def draw(name):
        return bool(rng and rng.random() < rates.get(name, 0.0))

    f_cases = [
        dict(
            genre=f"g{i % 48:02d}",
            shape=decide.SHAPES[i // 64],
            language=decide.LANGUAGES[i % 2],
            F_A=draw("F_A"),
            F_B=draw("F_B"),
            P_B=draw("P_B"),
            P_A=False,
            M_A=False,
            M_B=False,
        )
        for i in range(192)
    ]
    u_cases = [
        dict(
            genre=f"g{i % 48:02d}",
            U_A=draw("U_A"),
            U_B=draw("U_B"),
            U0_B=draw("U0_B"),
            U0_A=False,
        )
        for i in range(192)
    ]
    l_cases = [
        dict(
            literal=f"lit{j % 33:02d}",
            contract=contract,
            L_A=draw("L_A"),
            L_B=draw("L_B"),
            L0_B=draw("L0_B"),
            L0_A=None,
        )
        for contract in decide.CONTRACTS
        for j in range(132)
    ]
    return f_cases, u_cases, l_cases


def outcome(cases):
    """Return the merge decision for per-case data under passing gates."""
    units = decide.decisive_units(*cases)
    counts = {
        key: decide.paired_counts((x, y) for _, x, y in v) for key, v in units.items()
    }
    return decide.merge_recommendation(gates(), decide.behaviour_labels(counts))[
        "decision"
    ]


def test_behaviour_summary_end_to_end_from_cases():
    f_cases, u_cases, l_cases = make_cases()
    for case in f_cases[:30]:
        case["F_A"] = True
    for index in (0, 1, 2, 3, 5):
        f_cases[index]["F_B"] = True
    for case in u_cases[:20]:
        case["U_A"] = True
    for case in l_cases:
        case["L_A"] = True
    summary = decide.behaviour_summary(f_cases, u_cases, l_cases)
    json.dumps(summary)
    assert summary["counts"]["H_NI"] == dict(b=5, c=0, n=192)
    assert summary["counts"]["H_BENEFIT"] == dict(b=25, c=0, n=192)
    assert summary["counts"]["HARM_F"] == dict(b=0, c=25, n=192)
    assert summary["counts"]["STRATUM:S1"] == dict(b=5, c=0, n=64)
    assert summary["counts"]["STRATUM:EN"] == dict(b=2, c=0, n=96)
    assert summary["counts"]["STRATUM:VI"] == dict(b=3, c=0, n=96)
    assert summary["counts"][f"LITERAL_HARM:{SOURCE}"] == dict(b=0, c=132, n=132)
    assert set(summary["labels"]) == set(GOOD_LABELS)
    assert summary["clusters"]["H_NI"]["g00"] == dict(n=4, b=1, c=0)
    assert summary["d_hat"]["H_NI"] is not None and summary["d_hat"]["H_U"] is None
    logo = summary["leave_one_genre_out"]
    assert len(logo["genres"]) == 48 and {
        row["n"] for row in logo["genres"].values()
    } == {188}
    assert logo["flips"] == [] and logo["min_upper"] <= logo["max_upper"]
    assert summary["descriptive"]["F_A-P_A"]["b"] == 30
    assert summary["descriptive"]["L0_A-L0_B:text"] is None
    assert summary["notes"] == ["M_DESCRIPTIVE"]
    result = decide.merge_recommendation(gates(), summary)
    assert result["decision"] == "MERGE"
    with pytest.raises(ValueError):
        decide.behaviour_summary(
            f_cases[:-1] + [dict(f_cases[-1], F_B=None)], u_cases, l_cases
        )


def test_a_failed_l0_b_cell_is_excluded_from_the_decision8_note_only():
    # L0 is non-decisive (section 4.1): a failed L0_B cell leaves the window COMPLETE, counts as one
    # differing DETERMINISM pair and is excluded from its comparison (section 6).
    f_cases, u_cases, l_cases = make_cases()
    for case in f_cases[:30]:
        case["F_A"] = True
    for case in u_cases[:20]:
        case["U_A"] = True
    for case in l_cases:
        case["L_A"] = True
    text = [case for case in l_cases if case["contract"] == "text"]
    for case in text[:11]:
        case["L_B"] = True
    for case in text[11:13]:
        case["L0_B"] = True
    before = decide.behaviour_summary(f_cases, u_cases, l_cases)
    assert before["counts"]["DECISION8:text"] == dict(b=11, c=2, n=132)
    assert set(before["labels"]) == set(GOOD_LABELS)
    text[20]["L0_B"] = None
    after = decide.behaviour_summary(f_cases, u_cases, l_cases)
    json.dumps(after)
    assert after["counts"]["DECISION8:text"] == dict(b=11, c=2, n=131)
    assert after["tests"]["DECISION8:text"]["excluded"] == 1
    assert after["counts"][f"DECISION8:{SOURCE}"]["n"] == 132
    assert after["counts"]["LITERAL_HARM:text"] == dict(b=0, c=121, n=132)
    assert sum(row["n"] for row in after["clusters"]["DECISION8:text"].values()) == 131
    assert after["descriptive"]["L_B-L0_B:text"]["n"] == 131
    changed = {"LITERAL_DATA_HELD": "LITERAL_DATA_SHORTFALL:text"}
    assert after["labels"] == [changed.get(label, label) for label in before["labels"]]
    for key in decide.COMPARISON_KEYS:
        if key != "DECISION8:text":
            assert after["tests"][key] == before["tests"][key], key
    result = decide.merge_recommendation(gates(), after)
    assert result["decision"] == "MERGE"
    assert "LITERAL_DATA_SHORTFALL:text" in result["notes"]
    for bad, error in (
        (dict(text[20], L0_B="False"), "note_cell_not_boolean_or_none:L:L0_B"),
        (dict(text[20], L0_B=0), "note_cell_not_boolean_or_none:L:L0_B"),
        (dict(text[20], L_B=None), "decisive_cell_not_boolean:L:L_B"),
        (
            {k: v for k, v in text[20].items() if k != "L0_B"},
            "case_field_missing:L:L0_B",
        ),
    ):
        with pytest.raises(ValueError, match=error):
            decide.behaviour_summary(f_cases, u_cases, l_cases[1:] + [bad])
    with pytest.raises(ValueError, match="decisive_cell_not_boolean:U:U0_B"):
        decide.behaviour_summary(
            f_cases, u_cases[1:] + [dict(u_cases[0], U0_B=None)], l_cases
        )


def test_leave_one_genre_out_lists_the_genres_whose_removal_flips_h_ni():
    spec = SPECS["H_NI"]
    # At n 188 the c = 0 threshold is 8, one below n 192's 9: dropping a concordant genre can flip a pass.
    assert decide.decide(spec, 9, 0, 192) and not decide.decide(spec, 10, 0, 192)
    assert decide.decide(spec, 8, 0, 188) and not decide.decide(spec, 9, 0, 188)
    units = [(f"g{i % 48:02d}", i < 9, False) for i in range(192)]
    result = decide.leave_one_genre_out(units)
    assert result["full"]["passes"] and result["full"]["n"] == 192
    assert result["flips"] == [f"g{i:02d}" for i in range(9, 48)]
    assert result["notes"] == [f"LOGO_FLIP:g{i:02d}" for i in range(9, 48)]
    assert all(decide.is_registered(note) for note in result["notes"])
    assert result["genres"]["g00"] == dict(
        b=8, c=0, n=188, passes=True, upper=result["genres"]["g00"]["upper"]
    )
    assert result["min_upper"] == result["genres"]["g00"]["upper"] < 0.1
    assert result["max_upper"] == result["genres"]["g47"]["upper"] >= 0.1
    summary_note = decide.merge_recommendation(
        gates(), list(GOOD_LABELS), result["notes"]
    )
    assert summary_note["decision"] == "MERGE"


def test_single_case_flips_move_the_outcome_only_in_the_section_10_direction():
    rng = random.Random(2026)
    checked = changed = 0
    for _ in range(120):
        rates = dict(
            F_A=rng.uniform(0.02, 0.09),
            F_B=rng.uniform(0.0, 0.06),
            P_B=rng.uniform(0.0, 0.03),
            U_A=rng.uniform(0.03, 0.15),
            U_B=rng.uniform(0.0, 0.12),
            U0_B=rng.uniform(0.0, 0.08),
            L_A=rng.uniform(0.05, 0.9),
            L_B=rng.uniform(0.05, 0.9),
            L0_B=rng.uniform(0.0, 0.5),
        )
        cases = make_cases(rng, rates)
        before = decide.DECISION_RANK[outcome(cases)]
        for family, field, direction in (
            (0, "F_B", -1),
            (0, "F_A", 1),
            (1, "U_B", -1),
            (1, "U_A", 1),
            (2, "L_B", -1),
            (2, "L_A", 1),
        ):
            candidates = [i for i, case in enumerate(cases[family]) if not case[field]]
            if not candidates:
                continue
            index = rng.choice(candidates)
            flipped = [list(group) for group in cases]
            flipped[family][index] = dict(flipped[family][index], **{field: True})
            after = decide.DECISION_RANK[outcome(flipped)]
            assert (after - before) * direction >= 0, (field, before, after)
            checked += 1
            changed += after != before
    assert checked > 600 and changed > 0
