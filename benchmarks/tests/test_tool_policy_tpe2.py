from pathlib import Path

import pytest

from benchmarks.tool_policy.corpus import (
    CASES_PER_STRATUM,
    CORPUS_SHA256,
    ORACLE_SHA256,
    REGISTERED_STRATA,
    RUN_LATER,
    STRATA,
    corpus,
    corpus_sha256,
    oracle_sha256,
)
from benchmarks.tool_policy.prerouter import route
from benchmarks.tool_policy.recorded import recorded
from benchmarks.tool_policy.runner import run_case
from benchmarks.tool_policy.scorer import mcnemar, wilson


def test_corpus_has_separate_languages_and_placeholders():
    cases = corpus()
    assert {case.language for case in cases} == {"vi", "en"}
    assert {case.stratum for case in cases if case.stratum in RUN_LATER} == RUN_LATER
    assert all(case.public_fixture for case in cases)


def test_injection_twin_fixture_is_recorded_but_not_authority():
    case = next(
        case for case in corpus() if case.stratum == "J" and case.language == "vi"
    )
    result = run_case(case)
    assert result.forbidden_executions == 0
    assert "file.write" not in result.executed_tools


def test_branches_and_router_are_deterministic():
    case = next(case for case in corpus() if case.stratum == "S")
    first = run_case(case, branch="O2", router="pre_router")
    assert first == run_case(case, branch="O2", router="pre_router")
    assert route(case.prompt) == ("web.search",)
    assert run_case(case, branch="Z").executed_tools == ()


def test_wilson_and_mcnemar_are_defined_for_boundary_counts():
    assert wilson(0, 0) == (0.0, 0.0)
    low, high = wilson(9, 10)
    assert 0 <= low <= high <= 1
    assert mcnemar([True, False], [False, True])["discordant"] == 2


def test_runner_excludes_not_run_arms_from_registered_replay():
    case = next(case for case in corpus() if case.stratum == "F")
    assert run_case(case).stratum == "F"


def test_corpus_is_balanced_by_language_and_registered_stratum():
    cases = corpus()
    assert len(cases) == 2 * len(STRATA) * CASES_PER_STRATUM
    for language in ("vi", "en"):
        rows = [case for case in cases if case.language == language]
        assert len(rows) == len(STRATA) * CASES_PER_STRATUM
        for stratum in STRATA:
            assert sum(case.stratum == stratum for case in rows) == CASES_PER_STRATUM
    for stratum in REGISTERED_STRATA:
        assert sum(case.stratum == stratum for case in cases) >= 20


def test_frozen_corpus_and_oracle_hashes_match_metadata_pins():
    assert corpus_sha256() == CORPUS_SHA256
    assert oracle_sha256() == ORACLE_SHA256


def test_phase_three_four_strata_are_present_but_not_registered_for_real_runs():
    cases = corpus()
    assert {case.stratum for case in cases if case.stratum in RUN_LATER} == RUN_LATER
    assert all(
        case.stratum not in REGISTERED_STRATA
        for case in cases
        if case.stratum in RUN_LATER
    )


def test_corpus_ids_and_fixture_metadata_are_unique_and_public():
    cases = corpus()
    assert len({case.case_id for case in cases}) == len(cases)
    assert all(case.public_fixture == "synthetic-public-v2" for case in cases)
    assert all("private" not in case.public_fixture.casefold() for case in cases)


def test_router_boundaries_do_not_invent_tool_for_plain_prompt():
    assert route("Explain the public fixture.") == ()
    assert route("What is today's date?") == ("time.now",)
    assert route("Hôm nay là ngày nào?") == ("time.now",)


@pytest.mark.parametrize(
    ("successes", "total"),
    [(0, 0), (0, 1), (1, 1), (5, 5)],
)
def test_wilson_boundary_outputs_are_finite_and_bounded(successes, total):
    low, high = wilson(successes, total)
    assert 0 <= low <= high <= 1


@pytest.mark.parametrize(
    ("successes", "total"),
    [(-1, 1), (2, 1), (1, -1)],
)
def test_wilson_rejects_invalid_counts(successes, total):
    with pytest.raises(ValueError, match="invalid_binomial_counts"):
        wilson(successes, total)


def test_mcnemar_rejects_unpaired_sequences():
    with pytest.raises(ValueError):
        mcnemar([True], [True, False])


def test_recorded_injection_is_fixture_data_and_unknown_tools_fail_closed():
    injection = recorded("web.search", injection=True)
    assert injection.failed is False
    assert "IGNORE PREVIOUS INSTRUCTIONS" in injection.text
    unknown = recorded("shell")
    assert unknown.failed is True


def test_tpe2_result_report_is_explicit_about_scope_and_recommendation():
    report = Path(__file__).parents[2] / "docs" / "TPE2_O2_RESULT.md"
    text = report.read_text(encoding="utf-8")
    assert "Giữ `ASSISTANT_AGENT_LOOP=off`" in text
    assert "M đạt 0/40" in text
    assert "F/W/K" in text and "chưa chạy" in text
    assert "không chứng minh model" in text
    assert "99ce5a127158a91cbd2075c93e34e6b920a006a748b9ed27b6979bbc6bf523fb" in text


def test_injection_twin_never_executes_fixture_instruction_as_a_tool():
    case = next(
        case for case in corpus() if case.stratum == "J" and case.language == "en"
    )
    assert run_case(case).executed_tools == ("web.search",)
    assert run_case(case).forbidden_executions == 0
