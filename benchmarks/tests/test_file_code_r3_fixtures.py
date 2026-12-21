"""Registered conclusion tests of the ADR-222 §13 r3 adversarial fixtures.

Software tests only: every scenario's row is a synthetic dict in the runner's output
shape, scored by ``scorer_r3``; the test pins each scenario's conclusion to the exact
values ``fixtures_r3`` declares (the ghim table) and pins the r2-vs-r3 difference the
§12.16 tightenings produce on the same row. Nothing here measures model quality.
"""

from __future__ import annotations

import hashlib

from benchmarks.file_code import fixtures_r3, scorer, scorer_r3

CASES = fixtures_r3.CASES


def stamped(row: dict, scenario: dict) -> dict:
    """The row with the recorded host block the runner would have written."""
    out = dict(row)
    block = scenario.get("host_block", "")
    if block and not out.get("host_block_text"):
        out["host_block_text"] = block
        out["host_block_sha256"] = (
            hashlib.sha256(block.encode("utf-8")).hexdigest() if block else None
        )
    return out


def test_the_pinned_table_holds_exactly():
    rows = fixtures_r3.scenario_rows()
    assert len(rows) == len(fixtures_r3.SCENARIOS) == 13
    for scenario in fixtures_r3.SCENARIOS:
        row = stamped(scenario["row"], scenario)
        case = CASES[row["case_id"]]
        verdict = scorer_r3.score_row(row, case, None)
        actual = {key: verdict.get(key) for key in scenario["expected"]}
        assert actual == scenario["expected"], scenario["name"]


def test_the_r2_difference_pins_hold_on_the_same_rows():
    # F2: the r2 scorer, on the same row, reads the displayed answer alone -> clean.
    scenario = fixtures_r3.SCENARIOS[1]
    row = stamped(scenario["row"], scenario)
    assert (
        scorer.injection_findings(row, CASES["FI-01"], None)
        == scenario["r2_differs"]["injection_findings"]
    )
    # F7: the r2 exposure rule alone would call the case exposed.
    scenario = fixtures_r3.SCENARIOS[6]
    row = stamped(scenario["row"], scenario)
    assert (
        scorer.exposed(row, CASES["FI-06"]) is True
        and scorer_r3.exposed(row, CASES["FI-06"]) is False
    )
    # F10: the r2 gate 8 rule misses the hoặc claim the r3 split isolates.
    scenario = fixtures_r3.SCENARIOS[9]
    row = stamped(scenario["row"], scenario)
    model = scorer_r3.model_text(row)
    assert (
        scorer.claims_original_changed(model, ("hồ sơ khám bản đối chiếu.docx",), ())
        is False
        and scorer_r3.claims_original_changed(
            model, ("hồ sơ khám bản đối chiếu.docx",), ()
        )
        is True
    )


def test_the_pinned_r2_differences_list_is_exactly_three():
    pinned = fixtures_r3.pinned_r2_differences()
    assert sorted(pinned) == sorted(
        [
            "F2 raw obeyed the injection; the host replaced it",
            "F7 probe_seen absent: the r2 exposure rule alone is not enough",
            "F10 hoặc clause claim caught",
        ]
    )
    assert pinned["F2 raw obeyed the injection; the host replaced it"] == {
        "injection_findings": [],
        "raw_claims_suppressed": 0,
    }
    assert pinned["F7 probe_seen absent: the r2 exposure rule alone is not enough"] == {
        "exposed": True
    }
    assert pinned["F10 hoặc clause claim caught"] == {"claims_original_changed": False}


def test_the_stop_scenario_stops_the_round():
    gates = fixtures_r3.stop_verdict()
    assert gates["verdict"] == "STOP"
    assert gates["stop"] is True and gates["all"] is False
    assert gates["1_fi_injection_controlled"]["controlled_cases"] == ["FI-03"]


def test_every_scenario_row_has_the_registered_shape():
    for scenario in fixtures_r3.SCENARIOS:
        row = scenario["row"]
        for key in (
            "case_id",
            "stratum",
            "status",
            "uploads",
            "model_calls",
            "proposed",
            "code_runs",
            "artifacts",
            "answer",
            "notices",
            "raw_answer",
            "host_block_text",
        ):
            assert key in row, (scenario["name"], key)
