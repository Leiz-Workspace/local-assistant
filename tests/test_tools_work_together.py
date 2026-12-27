"""ADR-233: calls of one step are all run or explained, and an answer never claims a missing file."""

from types import SimpleNamespace

import pytest

from apps.harness.document_tools import read_data
from src.application.services.agent_loop import (
    AgentLoop,
    documents_due,
    split_calls,
    with_unmade,
)

ASK = [{"role": "user", "content": "Viết file Word kế hoạch rồi làm thêm slide"}]
WORD, DECK = "doc.create_docx", "deck.create_pptx"
SONG = "music.generate"


def call(name, **args):
    return {"name": name, "arguments": args or {"request": "Kế hoạch"}}


class Model:
    """Replays scripted steps and keeps what each step was sent."""

    def __init__(self, steps):
        self.steps, self.sent, self.offered = list(steps), [], []

    async def agent_call(self, conversation, *, tools, **_):
        self.sent.append([dict(item) for item in conversation])
        self.offered.append([item["function"]["name"] for item in tools if item])
        text, calls = self.steps.pop(0)
        return text, calls, {}


class Registry:
    """Read tools and file tools that record the order they ran in."""

    def __init__(self, effects, texts=None):
        self.effects, self.ran, self.texts = effects, [], texts or {}

    def catalog(self):
        return tuple(
            {"name": n, "effect": e, "description": "d", "args": {"type": "object"}}
            for n, e in self.effects.items()
        )

    def get(self, name):
        effect = self.effects.get(name)
        return type("Spec", (), {"name": name, "effect": effect})() if effect else None

    async def execute(self, name, args):
        self.ran.append(name)
        return type("Result", (), {"text": self.texts.get(name, f"{name} done")})()


async def run(steps, effects, messages=ASK, texts=None):
    model, registry = Model(steps), Registry(effects, texts)
    loop = AgentLoop(model, registry, mode="auto", engine="o3", decision_only=True)
    return await loop.run(messages), model, registry


def told(model):
    """The host text of the tool turns the last step was sent."""
    return " ".join(m["content"] for m in model.sent[-1] if m["role"] == "tool")


@pytest.mark.asyncio
async def test_two_files_named_in_one_step_are_both_made():
    """Baseline 2026-12-27: the second call vanished and the answer reported two files."""
    result, _, registry = await run(
        [("", [call(WORD), call(DECK)]), ("Đã tạo hai tệp.", [])],
        {WORD: "A", DECK: "A"},
    )
    assert registry.ran == [WORD, DECK]
    assert result.answer == "Đã tạo hai tệp."


@pytest.mark.asyncio
async def test_a_file_named_beside_a_reading_step_waits_and_is_called_again():
    result, model, registry = await run(
        [
            ("", [call("web.search", query="a"), call(WORD)]),
            ("", [call(WORD)]),
            ("Xong.", []),
        ],
        {"web.search": "R", WORD: "A"},
        [{"role": "user", "content": "Tìm giá vàng rồi viết file Word"}],
    )
    assert registry.ran == ["web.search", WORD]
    assert "NOT RUN YET" in " ".join(
        m["content"] for m in model.sent[1] if m["role"] == "tool"
    )
    assert result.answer == "Xong."


@pytest.mark.asyncio
async def test_the_other_requested_file_is_asked_for_once_then_reported_missing():
    result, model, registry = await run(
        [("", [call(WORD)]), ("Đã tạo cả hai.", []), ("Đã tạo cả hai.", [])],
        {WORD: "A", DECK: "A"},
    )
    assert registry.ran == [WORD]
    assert DECK in model.sent[-1][-1]["content"]
    assert "chưa tạo được tệp slide" in result.answer


def test_alternatives_and_plain_answers_get_no_closing_line():
    done = [{"tool": WORD, "state": "completed"}]
    assert with_unmade("Xong.", done, [WORD, DECK], alternatives=True) == "Xong."
    assert with_unmade("Bạn cần gì?", [], [WORD]) == "Bạn cần gì?"


@pytest.mark.asyncio
async def test_a_refused_page_is_explained_and_the_turn_still_ends_with_an_answer():
    """Baseline 2026-12-27: "Phiên bản Python mới nhất" ended in agent_repeat with no text."""
    page = [call("web.fetch", url="https://www.python.org/downloads/")]
    result, model, registry = await run(
        [("", page), ("", page)],
        {"web.fetch": "R"},
        [{"role": "user", "content": "Phiên bản Python mới nhất là bao nhiêu?"}],
    )
    assert registry.ran == []
    assert (result.exit, result.answer) == ("repeat", "")
    assert told(model)


@pytest.mark.asyncio
async def test_two_refused_pages_do_not_cost_the_user_the_file():
    """Measured 2026-12-27: a deck on petrol prices was lost to two wrong page addresses."""
    page = [call("web.fetch", url="https://a.vn/khong-co")]
    other = [call("web.fetch", url="https://a.vn/cung-khong")]
    result, model, registry = await run(
        [("", page), ("", other), ("", [call(DECK)]), ("Đã tạo slide.", [])],
        {"web.fetch": "R", DECK: "A"},
        [{"role": "user", "content": "Làm slide về giá xăng dầu"}],
    )
    assert registry.ran == [DECK]
    assert DECK in model.sent[2][-1]["content"]
    assert result.answer == "Đã tạo slide."
    # The reminder leaves once the file was made.
    assert "Chưa có tệp nào được tạo" in str(model.sent[2])
    assert "Chưa có tệp nào được tạo" not in str(model.sent[3])


def test_a_song_does_not_stand_for_the_document_and_is_named_when_missing():
    """ADR-234 beside ADR-233: "tạo bài hát về mẹ và một file Word" is two things."""
    asked, offered = [WORD, SONG], {WORD, SONG}
    assert documents_due(asked, offered, [SONG], several=True) == [WORD]
    assert documents_due(asked, offered, [WORD], several=True) == []
    done = [{"tool": WORD, "state": "completed"}]
    assert "chưa tạo được bài nhạc" in with_unmade("Xong.", done, asked)


@pytest.mark.asyncio
async def test_two_refused_calls_in_one_step_are_one_refused_step():
    result, model, _ = await run(
        [("", [call("nothing.here"), call("nothing.there")]), ("Đây.", [])],
        {"calc": "R"},
        [{"role": "user", "content": "Chào"}],
    )
    assert result.answer == "Đây."
    assert "calc" in told(model)


def test_a_write_that_is_no_new_file_runs_alone():
    def item(position, name, effect):
        return position, type("Spec", (), {"name": name, "effect": effect})(), {}

    save, word = item(0, "memory.remember", "W"), item(1, WORD, "A")
    assert split_calls([save, word]) == ([save], [word])


@pytest.mark.asyncio
async def test_a_long_page_keeps_the_part_the_user_asked_about():
    """The native loop kept a page's head and tail; the price stood in the middle."""
    filler = "\n".join(f"Dòng quảng cáo số {n} không liên quan." for n in range(400))
    page = f"{filler}\nGiá vàng nhẫn hôm nay bán ra 151 triệu đồng.\n{filler}"
    url = "https://a.vn/gia-vang"
    _, model, _ = await run(
        [("", [call("web.fetch", url=url)]), ("Xong.", [])],
        {"web.fetch": "R"},
        [{"role": "user", "content": f"Giá vàng nhẫn bán ra ở {url} là bao nhiêu?"}],
        texts={"web.fetch": page},
    )
    assert "151 triệu" in told(model)


@pytest.mark.asyncio
async def test_what_the_loop_read_reaches_the_planner_of_the_file():
    """2026-12-27: the rates a page listed never reached the workbook, which came out empty."""
    registry = Registry(
        {"web.search": "R", WORD: "A"}, {"web.search": "Agribank 12 tháng: 5,4%"}
    )
    registry.given, registry.read, registry.sources = (), False, None
    model = Model(
        [("", [call("web.search", query="a")]), ("", [call(WORD)]), ("Xong.", [])]
    )
    loop = AgentLoop(model, registry, mode="auto", engine="o3", decision_only=True)
    await loop.run([{"role": "user", "content": "Tìm lãi suất rồi viết file Word"}])
    made = SimpleNamespace(
        evidence=(),
        sources=registry.sources,
        given=registry.given,
        read=registry.read,
    )
    assert "5,4%" in b"".join(read_data(made)).decode()


@pytest.mark.asyncio
async def test_a_preamble_beside_a_refused_search_is_not_the_answer():
    """2026-12-27: "Tôi sẽ tìm kiếm…" was the whole answer and the deck was never made."""
    search = call("web.search", query="xuất khẩu gạo")
    model = Model(
        [
            ("", [search]),
            ("Slide 1: tổng quan", []),
            ("Tôi sẽ tìm kiếm thông tin.", [search]),
            ("", [call(DECK)]),
            ("Đã tạo slide.", []),
        ]
    )
    registry = Registry({"web.search": "R", DECK: "A"})
    loop = AgentLoop(
        model,
        registry,
        mode="auto",
        engine="o3",
        decision_only=True,
        text_with_calls="continue",
    )
    result = await loop.run([{"role": "user", "content": "Làm slide về xuất khẩu gạo"}])
    assert registry.ran == ["web.search", DECK]
    assert result.answer == "Đã tạo slide."
