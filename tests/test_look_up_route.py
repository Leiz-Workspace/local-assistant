"""ADR-246 §9.2: which turns the host may look up before the model answers."""

from types import SimpleNamespace

import pytest

from apps.harness import request_intent, routes, search_topics
from tests.test_context_routes import FakeLoop, FakeRegistry
from tests.test_skill_taint_routes_p5 import service

QUESTION = "Vượt đèn đỏ bị phạt bao nhiêu?"
PICTURE = SimpleNamespace(name="bien-bao.jpg", content="Biển báo cấm rẽ trái")


async def look_up_of(monkeypatch, text, **turn):
    """The callback a turn gives the loop, or None when the model decides alone."""
    given = []

    class Loop(FakeLoop):
        def __init__(self, *args, **kwargs):
            given.append(kwargs["look_up"])

    monkeypatch.setattr(routes, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(routes, "AgentLoop", Loop)
    for name, value in turn.items():
        monkeypatch.setattr(routes, name, lambda *args, value=value: value)
    chat = routes.ChatInput.model_validate(
        {"messages": [{"role": "user", "content": text}]}
    )
    await routes.run_agent(chat, "owner", service(), {})
    return given[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "turn", "offered"),
    [
        (QUESTION, {}, True),
        ("Cảm ơn bạn nhé", {}, False),
        ("Hãy ghi nhớ là tôi ăn chay", {}, False),
        (QUESTION, {"rag_scope": ("file",)}, False),
        (QUESTION, {"earlier_pictures": (PICTURE,)}, False),
    ],
    ids=["question", "thanks", "remember", "project-files", "earlier-picture"],
)
async def test_the_users_own_material_and_courtesy_are_left_to_the_model(
    monkeypatch, text, turn, offered
):
    look_up = await look_up_of(monkeypatch, text, **turn)
    assert (look_up is not None) is offered


@pytest.mark.asyncio
async def test_the_kind_is_kept_for_the_search_it_was_found_for(monkeypatch):
    async def found(inference, text, earlier):
        assert (text, earlier) == (QUESTION, "")
        return request_intent.LookUp("law", "mức phạt vượt đèn đỏ")

    monkeypatch.setattr(request_intent, "look_up", found)
    look_up = await look_up_of(monkeypatch, QUESTION)
    token = search_topics.NEEDED.set(None)
    try:
        words = await look_up(QUESTION)
        assert words == "mức phạt vượt đèn đỏ"
        assert search_topics.take_need(words) == "law"
    finally:
        search_topics.NEEDED.reset(token)
