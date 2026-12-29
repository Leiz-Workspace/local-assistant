"""Pages the user typed: which are still unread, what the reply is told, what is refused."""

import pytest

from src.application.services.agent_loop import (
    LINK_NUDGE,
    UNREAD_NOTE,
    AgentLoop,
    ToolObservation,
    latest_owner_urls,
    next_catalog,
    note_unread,
    unread_typed,
)
from src.application.services.tool_registry import ToolRegistry
from tests.test_agent_create_tools import Scripted, answer, call, entries, names

A_URL, B_URL = "https://a.example/p", "https://b.example/q"
READS = ("web.search", "web.fetch")
READ_A = [
    {"tool": "web.fetch", "state": "completed", "code": None, "args": {"url": A_URL}}
]


def unread(text, history=READ_A):
    """The typed pages of a message that no fetch has tried yet."""
    return unread_typed(latest_owner_urls([{"role": "user", "content": text}]), history)


def reads():
    return [item for item in entries() if item["name"] in READS]


def test_the_step_after_one_of_two_typed_pages_offers_only_the_fetch():
    """Live 2026-12-05: the step after the first page answered from memory instead."""
    owner = latest_owner_urls([{"role": "user", "content": f"Đọc {A_URL} và {B_URL}"}])
    assert names(next_catalog(reads(), READ_A, owner_urls=owner)) == ["web.fetch"]
    # A creation turn keeps its creation tools beside the other page.
    offered = names(next_catalog(entries(), READ_A, owner_urls=owner))
    assert "web.fetch" in offered and "sheet.create_xlsx" in offered


def test_a_page_that_was_tried_is_no_longer_unread():
    text = f"Đọc {A_URL} và {B_URL}"
    assert unread(text) == [B_URL]
    failed = {**READ_A[0], "state": "failed", "args": {"url": B_URL}}
    assert unread(text, [*READ_A, failed]) == []
    # A refused call never ran, so the page is still unread.
    refused = {**failed, "state": "rejected"}
    assert unread(text, [*READ_A, refused]) == [B_URL]


@pytest.mark.parametrize(
    "typed, expected",
    [
        (
            "https://en.example/wiki/Mercury_(planet)",
            ["https://en.example/wiki/Mercury_(planet)"],
        ),
        ("https://b.example/Foo_(y).", ["https://b.example/Foo_(y)"]),
        (
            "https://b.example/Foo_(y)). và https://c.example/z",
            ["https://b.example/Foo_(y)", "https://c.example/z"],
        ),
        ("(https://d.example/page), rồi so sánh", ["https://d.example/page"]),
    ],
)
def test_each_unread_page_is_named_once_in_its_typed_form(typed, expected):
    """Review of 63e80be: every cut form was listed, the broken one first."""
    assert unread(f"Đọc {A_URL} và " + typed) == expected


@pytest.mark.parametrize(
    "typed, expected",
    [
        ("https://docs.example/3/", "https://docs.example/3/"),
        ("https://docs.example/3/.", "https://docs.example/3/"),
        ("https://a.example/x-", "https://a.example/x-"),
        ("**https://a.example/y**", "https://a.example/y"),
        ("https://x.example/some_user_", "https://x.example/some_user_"),
        ("https://a.example/z_.", "https://a.example/z_"),
        ("https://en.example/wiki/Yahoo%21", "https://en.example/wiki/Yahoo%21"),
        ("“https://a.example/q”", "https://a.example/q"),
        ("https://a.example/q…", "https://a.example/q"),
        ("«https://a.example/r»", "https://a.example/r"),
    ],
)
def test_a_url_keeps_its_own_characters_and_loses_the_sentence_around_it(
    typed, expected
):
    """Reviews of 7711b29 and 20a4dc9: "…/3/" lost its slash, "**…**" and a typed "”"
    (percent-encoded in the fetch target) stayed on the address."""
    assert unread(f"Đọc {A_URL} và {typed}") == [expected]


def test_a_closing_mark_after_both_pages_leaves_no_page_unread():
    """Review of 20a4dc9: "q%E2%80%9D" counted as a third unread page after both reads."""
    both = READ_A + [{**READ_A[0], "args": {"url": B_URL}}]
    for text in (
        f"So sánh dân số ở “{A_URL}” và “{B_URL}”",
        f"So sánh {A_URL} và {B_URL}… rồi tóm tắt",
    ):
        assert unread(text, both) == []


def observation(text, state="completed"):
    return ToolObservation("1", "web.fetch", state, None, text, False)


def test_a_typed_page_left_unread_is_named_to_the_reply():
    """The reply must never quote a page nobody read, whatever ended the loop."""
    messages = [{"role": "user", "content": f"So sánh {A_URL} và {B_URL}"}]
    observations = [observation("page A")]
    note_unread(observations, READ_A, latest_owner_urls(messages))
    assert observations[0].text.endswith(UNREAD_NOTE.format(urls=B_URL))


@pytest.mark.parametrize(
    "text, history",
    [
        (f"So sánh {A_URL} và {B_URL}", "both"),
        (f"Viết thơ về mùa thu, trang của mình là {A_URL}", "none"),
        (f"Đọc {A_URL}", "a"),
    ],
)
def test_no_unread_note_when_every_page_was_read_or_none_was(text, history):
    steps = {
        "both": READ_A + [{**READ_A[0], "args": {"url": B_URL}}],
        "none": [],
        "a": READ_A,
    }[history]
    observations = [observation("x")]
    note_unread(
        observations, steps, latest_owner_urls([{"role": "user", "content": text}])
    )
    assert observations[0].text == "x"


@pytest.mark.parametrize(
    "typed, named",
    [
        ("https://b.example/q/.", "https://b.example/q/"),
        ("**https://b.example/q-**", "https://b.example/q-"),
        ("https://b.example/Foo_(y).", "https://b.example/Foo_(y)"),
    ],
)
def test_the_unread_note_names_the_typed_form(typed, named):
    """Review of 484dc79: the note named the page key, which cuts "/" and "-"."""
    messages = [{"role": "user", "content": f"So sánh {A_URL} và {typed}"}]
    observations = [observation("page A")]
    note_unread(observations, READ_A, latest_owner_urls(messages))
    assert observations[0].text.endswith(UNREAD_NOTE.format(urls=named))


class Pages:
    """A web.fetch that records the addresses it opened."""

    def __init__(self):
        self.opened = []

    async def run(self, owner, call, run_id):
        from types import SimpleNamespace

        self.opened.append(call.argument)
        return SimpleNamespace(failed=False, code=None, evidence=b"page text")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal", [f"đừng mở {B_URL}", f"dung mo {B_URL} nhé", f"don't open {B_URL}"]
)
async def test_a_page_the_user_refused_is_never_forced(refusal):
    """Reviews of 82b7732, 546c661 and 484dc79: the answer after the wanted page stands."""
    from uuid import uuid4

    pages = Pages()
    inference = Scripted(
        [call("web.fetch", {"url": A_URL}), answer("Theo trang đã đọc.")]
    )
    result = await AgentLoop(inference, ToolRegistry(pages, uuid4())).run(
        [{"role": "user", "content": f"Đọc {A_URL}, {refusal}"}]
    )
    assert result.answer == "Theo trang đã đọc." and pages.opened == [A_URL]


@pytest.mark.asyncio
async def test_the_reminder_of_an_unread_page_leaves_the_refusal_to_the_user():
    """Without any read the model is reminded once; the words allow it to leave the page."""
    from uuid import uuid4

    pages = Pages()
    inference = Scripted([answer("Bài thơ."), answer("Bài thơ mùa thu.")])
    result = await AgentLoop(inference, ToolRegistry(pages, uuid4())).run(
        [{"role": "user", "content": f"Viết thơ mùa thu, đừng mở {B_URL}"}]
    )
    assert result.answer == "Bài thơ mùa thu." and pages.opened == []
    assert "bảo không mở" in LINK_NUDGE
