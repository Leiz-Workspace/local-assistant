"""ASSISTANT_O3_TEXT_WITH_CALLS reaches the O3 loop (ADR-212 Amendment 1)."""

import pytest

from apps.harness import main, routes


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "answer"), ("answer", "answer"), ("continue", "continue")],
)
def test_the_app_reads_the_two_rules_and_defaults_to_answer(
    monkeypatch, value, expected
):
    if value is None:
        monkeypatch.delenv(main.TEXT_WITH_CALLS_ENV, raising=False)
    else:
        monkeypatch.setenv(main.TEXT_WITH_CALLS_ENV, value)
    assert main.agent_text_with_calls() == expected


@pytest.mark.parametrize("value", ["", "1", "Continue", "on"])
def test_any_other_value_stops_the_app_at_start(monkeypatch, value):
    monkeypatch.setenv(main.TEXT_WITH_CALLS_ENV, value)
    with pytest.raises(RuntimeError, match="o3_text_with_calls_flag_invalid"):
        main.agent_text_with_calls()


def test_the_route_passes_only_a_valid_rule_to_the_loop():
    service = type("Service", (), {})()
    assert routes.text_with_calls_of(service) == "answer"
    service.agent_text_with_calls = "continue"
    assert routes.text_with_calls_of(service) == "continue"
    service.agent_text_with_calls = "bogus"
    assert routes.text_with_calls_of(service) == "answer"
