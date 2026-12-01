import pytest

from src.application.services.agent_loop import (
    AgentError,
    AgentLoop,
    ActionAnswer,
    parse_action,
)


def test_strict_actions():
    assert isinstance(parse_action('{"action":{"answer":{"text":"ok"}}}'), ActionAnswer)
    with pytest.raises(AgentError, match="agent_invalid_action"):
        parse_action('{"action":{"call":{"tool":"x","args":{}},"answer":{"text":"y"}}}')


@pytest.mark.asyncio
async def test_propose_stops_after_approval_required():
    class FakeInference:
        async def action(self, *args, **kwargs):
            return {"action": {"call": {"tool": "time.now", "args": {}}}}

    class R:
        def catalog(self):
            return ({"name": "time.now", "effect": "R", "description": "time"},)

        def get(self, name):
            return type("S", (), {"name": name, "effect": "R"})()

        async def execute(self, name, args):
            raise AssertionError("not executed")

    with pytest.raises(AgentError, match="approval_required"):
        await AgentLoop(FakeInference(), R(), mode="propose").run([])


@pytest.mark.asyncio
async def test_auto_reaches_answer():
    class FakeInference:
        def __init__(self):
            self.n = 0

        async def action(self, *args, **kwargs):
            self.n += 1
            return {"action": {"answer": {"text": "done"}}}

    class R:
        def catalog(self):
            return ()

    result = await AgentLoop(FakeInference(), R(), mode="auto").run([])
    assert result.answer == "done"
