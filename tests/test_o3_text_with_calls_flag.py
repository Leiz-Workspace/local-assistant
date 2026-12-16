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


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", ["answer", "continue"])
async def test_the_rule_reaches_the_loop_the_route_builds(monkeypatch, rule):
    """ASSISTANT_O3_TEXT_WITH_CALLS → ProductHarness → routes.run_agent → AgentLoop."""
    from types import SimpleNamespace

    from apps.harness.service import ProductHarness

    built = []

    class Registry:
        def __init__(self, *args, **kwargs):
            pass

        def note_external_read(self, name):
            pass

        def creation_seconds(self):
            return 0

    class Loop:
        def __init__(self, *args, **kwargs):
            built.append(kwargs)

        async def run(self, messages, **options):
            return SimpleNamespace(
                steps=[], observations=[], decision="answer", artifacts=[]
            )

    monkeypatch.setattr(routes, "ToolRegistry", Registry)
    monkeypatch.setattr(routes, "AgentLoop", Loop)
    monkeypatch.setenv(main.TEXT_WITH_CALLS_ENV, rule)
    harness = ProductHarness(
        object(), agent_engine="o3", agent_text_with_calls=main.agent_text_with_calls()
    )
    service = SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        agent_engine=harness.agent_engine,
        agent_text_with_calls=harness.agent_text_with_calls,
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        skills=SimpleNamespace(catalog_for=lambda owner: []),
        profile="core",
        mcp_registry=None,
    )
    body = routes.ChatInput.model_validate(
        {"messages": [{"role": "user", "content": "Tìm hạn hợp đồng."}]}
    )
    options, _ = routes.chat_options(body, "owner", service)
    await routes.run_agent(body, "owner", service, options)
    assert built[-1]["engine"] == "o3"
    assert built[-1]["text_with_calls"] == rule
