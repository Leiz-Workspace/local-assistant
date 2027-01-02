"""ADR-262 §7: a turn only carries the saved memories its message has a use for."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.harness import request_intent, routes

MEMORY = (
    "- (about_user) Mẹ bị huyết áp cao.\n  **Cách áp dụng:** Khi nấu cho mẹ, nêm nhạt.\n"
    "- (preference) Thích câu trả lời ngắn.\n"
    "- (project) Đang ôn IELTS."
)


class Core:
    """CORE that answers the question with these numbers, or not at all."""

    def __init__(self, numbers):
        self.numbers, self.asked, self.schemas = numbers, [], []

    async def plan(self, messages, *, schema, **_):
        self.asked.append(messages[0]["content"])
        self.schemas.append(schema)
        if self.numbers is None:
            raise RuntimeError("no answer")
        return json.dumps({"asks": "a", "whom": "b", "in": self.numbers}), {}


def read(numbers, *texts, memory=MEMORY):
    """(The memory the turn is left with, CORE) after messages of the user."""
    rows = [{"role": "user", "content": text} for text in texts]
    for place in range(len(rows) - 1, 0, -1):
        rows.insert(place, {"role": "assistant", "content": "Vâng."})
    body = routes.ChatInput.model_validate({"messages": rows})
    core, turn = Core(numbers), {"memory": memory} if memory else {}
    asyncio.run(routes.read_memory(body, SimpleNamespace(inference=core), turn))
    return turn.get("memory"), core


def test_only_what_the_message_needs_stays_beside_the_preferences():
    memory, core = read([2], "Lên lịch ôn thi")
    assert memory == MEMORY[MEMORY.index("- (preference)") :]
    memory, core = read([0], "Lạm phát là gì")
    assert memory == "- (preference) Thích câu trả lời ngắn."
    # The wish for every answer is not one of the numbers.
    assert core.schemas[0]["properties"]["in"]["items"]["enum"] == [0, 1, 2]
    assert "Thích câu trả lời ngắn" not in core.asked[0]


def test_without_an_answer_the_turn_keeps_all_of_it():
    assert read(None, "Nấu gì tối nay")[0] == MEMORY
    memory, core = read([0], "a" * (request_intent.MESSAGE_CHARS + 1))
    assert memory == MEMORY and not core.asked


def test_a_follow_up_is_read_with_the_message_before():
    _, core = read([1], "Nấu gì cho mẹ", "còn món nào khác không")
    assert '"earlier_message": "Nấu gì cho mẹ"' in core.asked[0]


@pytest.mark.parametrize("memory", ["", "- (preference) Thích câu trả lời ngắn."])
def test_nothing_is_asked_when_there_is_nothing_to_leave_out(memory):
    left, core = read([0], "Nấu gì tối nay", memory=memory)
    assert (left or "") == memory and not core.asked


@pytest.mark.parametrize("text", ["Cảm ơn bạn nhé", "Xin chào"])
def test_a_courtesy_keeps_the_memory_without_a_question(text):
    memory, core = read([0], text)
    assert memory == MEMORY and not core.asked


def test_both_questions_before_a_turn_run_together(monkeypatch):
    started = []

    async def beside(name):
        started.append(name)
        await asyncio.sleep(0)
        assert len(started) == 2

    monkeypatch.setattr(routes, "recall_chats", lambda *_: beside("chats"))
    monkeypatch.setattr(routes, "read_memory", lambda *_: beside("memory"))
    asyncio.run(routes.prepare_turn(None, None, None, None, {}))
    assert started == ["chats", "memory"]
