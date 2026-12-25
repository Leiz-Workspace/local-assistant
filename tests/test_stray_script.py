"""Stray East Asian words are rewritten in chat answers; deliberate ones stay."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.harness.inference import sse
from apps.harness.stray_script import (
    acceptable,
    affected_lines,
    clean_completion_text,
    clean_frames,
    script_closed,
    without_stray_words,
)
from src.application.services.plan_script import PATTERN, chat_wants_east_asian

STRAY = "Giữ lối thoát hiểm thông thoáng, không堆放 đồ đạc."
CLEAN = "Giữ lối thoát hiểm thông thoáng, không để đồ đạc."
DONE = b"data: [DONE]\n\n"


class Rewriter:
    """Stand in for ProductInference.plan with fixed lines, an error or a hang."""

    def __init__(self, *lines, error=None):
        self.lines, self.error, self.calls = lines, error, []

    async def plan(self, messages, *, schema):
        self.calls.append((messages, schema))
        if self.error is not None:
            raise self.error
        return json.dumps({"lines": list(self.lines)}), {}


async def frames_of(chunks, error=None):
    for chunk in chunks:
        yield chunk
    if error is not None:
        raise error


def delta(text, **more):
    return sse({"choices": [{"delta": {"content": text}, **more}]})


def text_of(frames):
    text = ""
    for frame in frames:
        if frame.startswith(b"data: {"):
            for choice in json.loads(frame[6:]).get("choices") or []:
                text += (choice.get("delta") or {}).get("content", "")
    return text


async def collected(chunks, inference, closed=True, error=None):
    out = []
    async for frame in clean_frames(frames_of(chunks, error), inference, closed):
        out.append(frame)
    return out


@pytest.mark.parametrize(
    "line",
    [
        STRAY,
        "Mất nước即使是 ở mức độ nhẹ",
        "da mất độ 弹性.",
        "| không堆放 đồ | 2 lần |",
    ],
)
def test_a_word_inside_a_sentence_is_stray(line):
    assert affected_lines(line) == [0]


@pytest.mark.parametrize(
    "line",
    [
        "Trà gọi là 茶 trong tiếng Trung",
        "| 茶 | chá |",
        'Biển hiệu ghi "出口" ở cuối hành lang',
        "Hãng Hoa Vi (华为) ra mắt máy mới",
        "**茶** (chá)",
        "```\nx = độ 弹性 của\n```",
        "Không có gì lạ ở đây 😀",
    ],
)
def test_a_deliberate_word_stays(line):
    assert affected_lines(line) == []


@pytest.mark.parametrize(
    ("new", "good"),
    [
        ("Gọi 114 khi có cháy, đứng xa 0,5 m", True),
        ("Gọi 115 khi có cháy, đứng xa 0,5 m", False),
        ("Gọi 114 khi có cháy, đứng 远 0,5 m", False),
        ("Gọi 114\nkhi có cháy, đứng xa 0,5 m", False),
        ("114 0,5", False),
        ("", False),
        (None, False),
    ],
)
def test_a_rewrite_must_keep_the_facts(new, good):
    assert acceptable("Gọi 114 khi có cháy, đứng 远离 0,5 m", new) is good


@pytest.mark.asyncio
async def test_only_the_affected_line_changes():
    text = f"# Hướng dẫn\n\n1. Gọi 114.\n{STRAY}\nHết."
    rewriter = Rewriter(CLEAN)
    assert await without_stray_words(rewriter, text) == text.replace(STRAY, CLEAN)
    ((messages, schema),) = rewriter.calls
    assert "Gọi 114" not in messages[0]["content"]
    lines = schema["properties"]["lines"]
    assert lines["items"]["pattern"] == PATTERN
    assert lines["minItems"] == lines["maxItems"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rewriter",
    [
        Rewriter(error=ValueError("x")),
        Rewriter(error=TimeoutError()),
        Rewriter(),
        Rewriter(STRAY),
        SimpleNamespace(),
    ],
)
async def test_a_failed_rewrite_keeps_the_answer(rewriter):
    assert await without_stray_words(rewriter, STRAY) is None


@pytest.mark.asyncio
async def test_a_clean_stream_passes_unchanged_without_a_second_call():
    chunks = [delta("Chào "), delta("bạn"), sse({"usage": {"total_tokens": 3}}), DONE]
    rewriter = Rewriter()
    assert await collected(chunks, rewriter) == chunks
    assert rewriter.calls == []


@pytest.mark.asyncio
async def test_a_stray_word_is_rewritten_before_it_is_shown():
    start, _, rest = STRAY.partition("堆")
    chunks = [
        sse({"choices": [{"delta": {"reasoning_content": "nghĩ"}}]}),
        delta("Mở đầu.\n" + start[:10]),
        delta(start[10:] + "堆"),
        delta(rest + "\nGọi 114."),
        delta(" Hết", finish_reason="stop"),
        sse({"usage": {"total_tokens": 9}}),
        DONE,
    ]
    out = await collected(chunks, Rewriter(CLEAN))
    assert text_of(out) == f"Mở đầu.\n{CLEAN}\nGọi 114. Hết"
    assert "堆".encode() not in b"".join(out)
    assert text_of(out[:3]) == "Mở đầu.\n" + start
    assert b'"finish_reason": "stop"' in out[-3] and b"usage" in out[-2]
    assert out[-1] == DONE


@pytest.mark.asyncio
async def test_a_rewrite_that_changes_shown_text_is_dropped():
    start, _, rest = STRAY.partition("堆")
    out = await collected(
        [delta(start), delta("堆" + rest), DONE], Rewriter("Khác. " + CLEAN)
    )
    assert text_of(out) == STRAY


@pytest.mark.asyncio
async def test_a_deliberate_word_is_held_only_until_its_line_ends():
    rewriter = Rewriter()
    chunks = [delta("Hoa Vi ("), delta("华为"), delta(") mở\nbán"), delta(" máy"), DONE]
    out = await collected(chunks, rewriter)
    assert text_of(out) == "Hoa Vi (华为) mở\nbán máy"
    assert text_of(out[:2]) == "Hoa Vi (华为) mở\nbán"
    assert rewriter.calls == []


@pytest.mark.asyncio
async def test_an_open_turn_and_a_failed_stream_keep_the_text():
    chunks = [delta(STRAY), DONE]
    assert await collected(chunks, Rewriter(CLEAN), closed=False) == chunks
    out = []
    with pytest.raises(RuntimeError):
        async for frame in clean_frames(
            frames_of([delta(STRAY)], RuntimeError()), Rewriter(CLEAN), True
        ):
            out.append(frame)
    assert text_of(out) == STRAY


@pytest.mark.asyncio
async def test_cancelling_closes_the_inner_stream():
    closed = asyncio.Event()

    async def endless():
        try:
            while True:
                yield delta("a")
                await asyncio.sleep(0)
        finally:
            closed.set()

    frames = clean_frames(endless(), Rewriter(), True)
    await anext(frames)
    await frames.aclose()
    assert closed.is_set()


def user(text):
    return [{"role": "user", "content": text}]


def test_what_opens_a_chat_answer():
    assert chat_wants_east_asian(user("tin mới về Trung Quốc"))
    assert chat_wants_east_asian(user("ký tự tượng hình của trà"))
    assert chat_wants_east_asian(
        user("tóm tắt"), [b"Attached file: a\n\n" + "茶".encode()]
    )
    assert not chat_wants_east_asian(
        user("tóm tắt"), [("Tool result: /web\n\n" + "tin " * 50 + "中文").encode()]
    )
    assert chat_wants_east_asian(user("chào"), rules=("Luôn trả lời bằng tiếng Nhật",))
    assert not chat_wants_east_asian(user("Viết bài về da, đừng chèn tiếng Trung"))
    assert not script_closed(user("chào"), {}, [SimpleNamespace(text="茶是一种饮料")])


@pytest.mark.asyncio
async def test_a_whole_answer_is_cleaned_only_on_a_closed_turn():
    rewriter = Rewriter(CLEAN)
    assert await clean_completion_text(rewriter, user("an toàn"), {}, STRAY) == CLEAN
    asked = user("dịch sang tiếng Trung")
    assert await clean_completion_text(rewriter, asked, {}, STRAY) == STRAY
