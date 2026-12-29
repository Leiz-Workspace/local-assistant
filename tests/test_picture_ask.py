"""A picture word that may mean something else is settled by one question to CORE."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness import document_tools, picture_ask
from apps.harness.chat_tools import ToolCall

STORY = "viết truyện ngắn ra file word về ba bạn tranh nhau một suất học bổng"


class Core:
    """Answer the question with a fixed meaning, or fail."""

    def __init__(self, meaning=None, error=None):
        self.meaning, self.error, self.asked = meaning, error, []

    async def plan(self, messages, *, schema, now):
        self.asked.append(messages[-1]["content"])
        if self.error:
            raise self.error
        return json.dumps(dict(word="tranh nhau", meaning=self.meaning)), None


def settled(text, core, **more):
    """The call after the question, and whether its file is to have a picture."""
    call = ToolCall("docx", text, owner_text=text, **more)
    state = SimpleNamespace(product_harness=SimpleNamespace(inference=core))
    tools = SimpleNamespace(app=SimpleNamespace(state=state), clock=datetime.now)
    asyncio.run(picture_ask.settle(tools, call))
    return document_tools.wants_image(call)


def test_a_contest_is_no_picture():
    core = Core("another_word")
    assert not settled(STORY, core)
    assert len(core.asked) == 1 and STORY in core.asked[0]


def test_a_text_about_pictures_has_none_and_a_file_with_one_keeps_it():
    text = "viết bài văn về hình ảnh người lính"
    assert not settled(text, Core("what_the_text_is_about"))
    assert settled("tờ rơi tiệm bánh, có ảnh bánh kem", Core("picture_in_the_file"))


@pytest.mark.parametrize(
    ("text", "wanted"),
    [
        ("hướng dẫn trồng rau kèm hình minh họa", True),
        ("viết blog Sa Pa, chèn ảnh ruộng bậc thang", True),
        ("nội quy phòng gym, chèn logo", True),
        ("viết truyện về ông lái đò", False),
        ("báo cáo tình hình khu phố", False),
    ],
)
def test_clear_requests_ask_nothing(text, wanted):
    core = Core("another_word")
    assert settled(text, core) is wanted
    assert core.asked == []


@pytest.mark.parametrize("error", [RuntimeError("down"), ValueError("bad")])
def test_without_an_answer_the_words_decide_as_before(error):
    assert settled(STORY, Core(error=error))
    assert settled(STORY, Core("unknown"))


def test_a_cancelled_turn_stays_cancelled():
    with pytest.raises(asyncio.CancelledError):
        settled(STORY, Core(error=asyncio.CancelledError()))
