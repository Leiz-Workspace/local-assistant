"""Titles with a capital on every word are written the Vietnamese way (ADR-253)."""

import asyncio
import json

import pytest

from apps.harness import title_case

WRONG = "Lợi Ích Của Cây Xanh Ở Đà Lạt"
RIGHT = "Lợi ích của cây xanh ở Đà Lạt"


class Core:
    """CORE with one ready answer; it counts what it was asked."""

    def __init__(self, *titles):
        self.titles, self.asked = titles, 0

    async def plan(self, messages, schema, **_):
        self.asked += 1
        return json.dumps({"titles": self.titles}), None


@pytest.mark.parametrize(
    "title, wrong",
    [
        (WRONG, True),
        (RIGHT, False),
        ("LỢI ÍCH CỦA CÂY XANH", False),
        ("Hà Nội", False),
        ("How To Plant A Tree", False),
        ("Trước và Sau khi khai trương", False),
    ],
)
def test_a_capital_on_every_word_is_found(title, wrong):
    assert title_case.every_word_capital(title) == wrong


@pytest.mark.parametrize(
    "kind, part",
    [("pptx", {"title": WRONG}), ("docx", {"type": "heading", "text": WRONG})],
)
def test_the_names_keep_their_capitals(kind, part):
    place = "slides" if kind == "pptx" else "blocks"
    other = {"type": "paragraph", "text": WRONG, "title": "Kết luận"}
    plan = {"title": WRONG, place: [part, other]}
    core = Core(RIGHT)
    fixed = asyncio.run(title_case.with_right_titles(core, kind, plan, "làm slide"))
    assert fixed["title"] == RIGHT and RIGHT in fixed[place][0].values()
    assert fixed[place][1] == other and core.asked == 1


@pytest.mark.parametrize(
    "answer", ["Lợi ích của cây xanh", "Lợi ích của cây ở Đà Lạt!", None]
)
def test_an_answer_with_other_words_is_not_taken(answer):
    plan = {"title": WRONG, "slides": [{"title": WRONG}]}
    fixed = asyncio.run(title_case.with_right_titles(Core(answer), "pptx", plan, ""))
    assert fixed == plan


def test_nothing_is_asked_without_such_a_title_or_when_the_user_typed_it():
    core, plan = Core(RIGHT), {"title": RIGHT, "slides": [{"title": WRONG}]}
    said = f"làm slide “{WRONG}”"
    assert asyncio.run(title_case.with_right_titles(core, "pptx", plan, said)) == plan
    assert core.asked == 0


def test_the_first_word_keeps_its_capital():
    """One answer gave "quy trình của một buổi tập yoga" (measured 2026-12-31)."""
    import asyncio
    import json

    from apps.harness import title_case

    class Core:
        async def plan(self, messages, **_):
            return json.dumps({"titles": ["quy trình tập yoga"]}), {}

    made = asyncio.run(title_case.right_titles(Core(), ["Quy Trình Tập Yoga"], ""))
    assert made == {"Quy Trình Tập Yoga": "Quy trình tập yoga"}
