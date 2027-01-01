"""The text of a file the assistant made goes through the filter of attached files (ADR-251)."""

import io
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from docx import Document

from apps.harness import attached_orders, made_file_text, routes
from src.application.services.agent_loop import AgentResult
from src.application.services.earlier_files import is_earlier_files
from src.application.services.unread_passages import OMITTED, WITHHELD
from tests.test_agent_create_tools import ReadyTools
from tests.test_agent_file_code import store, upload  # noqa: F401
from tests.test_attached_orders import ORDER, PRICE
from tests.test_context_routes import FakeLoop, FakeRegistry
from tests.test_skill_taint_routes_p5 import service

LINES = (PRICE, ORDER, "Cọc một tháng.")


def docx():
    document = Document()
    for line in LINES:
        document.add_paragraph(line)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


class Core:
    """What a message about ``name`` wants; an edit is never meant."""

    def __init__(self, wants="", name=""):
        self.wants, self.name = wants, name

    async def plan(self, messages, schema=None, **_):
        fields = schema["properties"]
        if {"file", "wants"} <= set(fields):
            answer = {"words": self.name, "wants": self.wants, "file": self.name}
            return json.dumps({key: answer[key] for key in fields}), {}
        if set(fields) == {"wants"} and "change_file" in fields["wants"]["enum"]:
            other = next(w for w in fields["wants"]["enum"] if w != "change_file")
            return json.dumps({"wants": other}), {}
        raise RuntimeError("other question")

    def agent_call(self):
        raise AssertionError


def turn_of(body, **state):
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(**state)), state=SimpleNamespace()
    )
    return routes.ChatInput.model_validate(body), request, service()


@pytest.mark.asyncio
@pytest.mark.parametrize("held_before", [True, False])
async def test_a_copy_of_a_file_is_read_without_its_orders(
    store,  # noqa: F811
    monkeypatch,
    held_before,
):
    async def without(inference, lines, files=None, limit=None):
        return [OMITTED if ORDER in line else line for line in lines]

    class Loop(FakeLoop):
        async def run(self, messages, **options):
            found = await super().run(messages, **options)
            found.answer = "Năm triệu."
            return found

    monkeypatch.setattr(attached_orders, "without_orders", without)
    monkeypatch.setattr(routes, "ToolRegistry", FakeRegistry)
    monkeypatch.setattr(routes, "AgentLoop", Loop)
    owner = uuid4()
    first = upload(store, owner, "Hop dong.docx", docx())
    copy = store.put(
        owner, docx(), name="Hop dong - bản sửa.docx", kind="artifacts", source="tool"
    )
    earlier = {
        "name": "Hop dong.docx",
        "file_id": str(first["id"]),
        "content": "\n".join(LINES),
    }
    body, request, host = turn_of(
        {
            "messages": [
                {"role": "user", "content": "Sửa tiền cọc trong hợp đồng"},
                {
                    "role": "assistant",
                    "content": "Đã sửa. Tệp mới: `Hop dong - bản sửa.docx`",
                },
                {"role": "user", "content": "Trong hợp đồng đó giá thuê là bao nhiêu?"},
            ],
            "conversation_artifact_ids": [str(copy["id"])],
            "earlier_files": [earlier] if held_before else [],
        },
        artifact_store=store,
    )
    host.inference, host.artifact_store = Core("question", copy["name"]), store
    turn = dict(routes.evidence_options(body))
    await routes.settle_orders(body, host, request, turn)
    await routes.run_agent(body, owner, host, turn, request=request)
    seen = FakeLoop.seen[-1]
    for items in (seen["evidence"], seen["attachments"], turn["evidence"]):
        texts = [bytes(item).decode() for item in items]
        made = [text for text in texts if text.startswith(made_file_text.HEAD)]
        assert len(made) == 1 and PRICE in made[0] and OMITTED in made[0]
        assert not any(ORDER in text for text in texts)
        # What reads the earlier files looks for them at the end.
        assert is_earlier_files(bytes(items[-1])) is held_before
    assert WITHHELD in turn["host_note"] and WITHHELD in seen["host_note"]
    # The user reads the passage once, also when both files hold it.
    assert [text for _, text in request.state.attached_unread] == [ORDER]


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["repeat", "budget"])
async def test_a_question_with_an_edit_word_asks_for_no_file(
    store,  # noqa: F811
    monkeypatch,
    ended,
):
    class Loop:
        def __init__(self, inference, registry, **_):
            pass

        async def run(self, messages, **options):
            return AgentResult("", exit=ended)

    monkeypatch.setattr(routes, "AgentLoop", Loop)
    owner = uuid4()
    row = upload(store, owner, "Hop dong.docx", docx())
    file = {"name": "Hop dong.docx", "file_id": str(row["id"]), "content": PRICE}
    body, request, host = turn_of(
        {
            "messages": [{"role": "user", "content": "Muốn sửa điều 4 thì cần ai ký"}],
            "attachments": [file],
        },
        artifact_store=store,
        code_runner=SimpleNamespace(ready=True),
    )
    host.inference, host.chat_tools = Core(), ReadyTools()
    turn = dict(routes.evidence_options(body))
    result = await routes.run_agent(body, owner, host, turn, request=request)
    assert result.edit_expected is False and result.file_asked is False
