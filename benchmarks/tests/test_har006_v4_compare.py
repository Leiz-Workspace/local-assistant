from benchmarks.context_har006_v4_compare import cases_from_scores


def test_case_conversion_handles_empty_scores():
    assert cases_from_scores([], [], []) == ([], [], [])
