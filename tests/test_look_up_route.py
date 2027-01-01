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


class BothQuestions:
    """CORE that answers the look-up question and the one about earlier conversations."""

    def __init__(self):
        self.asked = []

    async def plan(self, messages, *, schema, **_):
        self.asked.append("look_up" if "kind" in schema["properties"] else "chats")
        if self.asked[-1] == "chats":
            return '{"needs": false, "about": "", "time_named": "no_time"}', {}
        return '{"kind": "law", "wants": "mức phạt", "about": "vượt đèn đỏ"}', {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "internet", "ahead"),
    [
        (QUESTION, True, True),
        (QUESTION, False, False),
        ("Hãy ghi nhớ là tôi ăn chay", True, False),
        ("Tạo file Word đơn xin nghỉ phép", True, False),
    ],
    ids=["question", "internet-off", "remember", "a-file"],
)
async def test_both_questions_are_asked_at_once_and_only_once(
    monkeypatch, text, internet, ahead
):
    monkeypatch.setattr(routes, "agent_on", lambda service: True)
    monkeypatch.setattr(routes, "internet_on", lambda app: internet)
    chat = routes.ChatInput.model_validate(
        {"messages": [{"role": "user", "content": text}], "earlier_chats": True}
    )
    store = SimpleNamespace(latest=lambda *_, **__: ["another chat"])
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(chat_store=store))
    )
    core = BothQuestions()
    turn = SimpleNamespace(inference=core)
    await routes.recall_chats(chat, request, "owner", turn, {})
    assert core.asked == (["chats", "look_up"] if ahead else ["chats"])
    assert set(chat._looked_up) == ({text} if ahead else set())


@pytest.mark.asyncio
async def test_what_was_asked_ahead_is_not_asked_again(monkeypatch):
    async def again(*_):
        raise AssertionError("asked twice")

    monkeypatch.setattr(request_intent, "look_up", again)
    given = []

    class Loop(FakeLoop):
        def __init__(self, *args, **kwargs):
            given.append(kwargs["look_up"])

    monkeypatch.setattr(routes, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(routes, "AgentLoop", Loop)
    chat = routes.ChatInput.model_validate(
        {"messages": [{"role": "user", "content": QUESTION}]}
    )
    chat._looked_up[QUESTION] = request_intent.LookUp("law", "mức phạt vượt đèn đỏ")
    await routes.run_agent(chat, "owner", service(), {})
    token = search_topics.NEEDED.set(None)
    try:
        assert await given[-1](QUESTION) == "mức phạt vượt đèn đỏ"
        chat._looked_up[QUESTION] = None
        assert await given[-1](QUESTION) is None
    finally:
        search_topics.NEEDED.reset(token)
