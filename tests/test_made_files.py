"""A message about a file the assistant made gets the file, not a text about it (ADR-253)."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import made_files, routes
from src.application.services.created_files import (
    NOTHING_SENT_ANSWER,
    claims_file_edit,
    claims_file_sent,
    may_mean_file,
    other_file_attached,
)
from tests.test_agent_file_code import store, upload  # noqa: F401
from tests.test_created_files import created, turn_result

DECK = "Thuyết tương đối hẹp.pptx"
MADE = f'Đã tạo bộ slide "{DECK}" gồm 8 slide.'
SHOT = {
    "name": "anh-chup.png",
    "content": "Trang bìa, chữ trên ảnh: Thểit tông gái hẹp",
}


class Core:
    """Answers the closed question once and keeps what it was asked."""

    def __init__(self, wants="change", file=DECK, fails=False):
        self.answer, self.asked, self.fails = (
            {"wants": wants, "file": file},
            [],
            fails,
        )

    async def plan(self, messages, schema=None, **_):
        self.asked.append((messages[0]["content"], schema))
        if self.fails:
            raise RuntimeError("busy")
        return json.dumps(self.answer), {}


def said(text, before=MADE):
    return [
        {"role": "user", "content": "Tạo slide về thuyết tương đối hẹp"},
        {"role": "assistant", "content": before},
        {"role": "user", "content": text},
    ]


def body_of(messages, made, attachments=()):
    return routes.ChatInput(
        messages=messages,
        conversation_artifact_ids=[row["id"] for row in made],
        attachments=list(attachments),
    )


def request_of(kept):
    return SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=kept)),
        state=SimpleNamespace(),
    )


async def wished(kept, owner, text, made, core, attachments=(), before=MADE):
    """(wish, files mounted for the turn), as the agent turn works them out."""
    messages, request = said(text, before), request_of(kept)
    body = body_of(messages, made, attachments)
    service = SimpleNamespace(inference=core)
    wish = await routes.made_file_wish(request, owner, body, service, kept, messages)
    return wish, routes.turn_file_code_inputs(request, owner, body)


@pytest.mark.asyncio
async def test_a_screenshot_of_the_deck_with_a_fault_edits_the_deck(store):  # noqa: F811
    # The owner's chat of 2026-12-30: the picture kept the deck out of the turn.
    owner = uuid4()
    row, core = created(store, owner, DECK), Core()
    text = "sửa lại đúng chữ đi"
    wish, files = await wished(store, owner, text, [row], core, [SHOT])
    assert wish.kind == made_files.CHANGE
    assert [item.name for item in files] == [DECK]
    asked, schema = core.asked[0]
    assert "Thểit tông gái hẹp" in asked and text in asked
    assert schema["properties"]["file"]["enum"] == [DECK]


@pytest.mark.asyncio
async def test_a_picture_to_change_itself_leaves_the_deck_alone(store):  # noqa: F811
    owner = uuid4()
    row = created(store, owner, DECK)
    wish, files = await wished(
        store, owner, "sửa ảnh này cho sáng hơn", [row], Core("other"), [SHOT]
    )
    assert wish is None and files == ()


@pytest.mark.asyncio
async def test_core_is_not_asked_when_the_words_settle_it(store):  # noqa: F811
    owner = uuid4()
    row, sent = created(store, owner, DECK), upload(store, owner, "moi.docx")
    now = {"name": "moi.docx", "content": "x", "file_id": sent["id"]}
    for text, attachments in (
        ("đổi tiêu đề slide 2 thành Mở đầu", ()),
        ("cảm ơn bạn", ()),
        ("sửa giúp tôi", (now,)),
    ):
        core = Core()
        wish, _ = await wished(store, owner, text, [row], core, attachments)
        assert wish is None and core.asked == [], text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "wants", "kind"),
    [
        ("tạo cho tôi file word về nội quy", "new_file", None),
        ("vẽ lại ảnh bìa: quầy bánh mì buổi sáng", "change", "change"),
        ("tạo thêm slide về giá", "change", "change"),
        ("làm slide về Huế", "send", None),
        ("chuyển thành file word", "change", None),
    ],
)
async def test_something_new_or_a_change_of_the_file(store, text, wants, kind):  # noqa: F811
    owner, core = uuid4(), Core(wants)
    row = created(store, owner, DECK)
    wish, files = await wished(store, owner, text, [row], core)
    assert getattr(wish, "kind", None) == kind and len(core.asked) == 1
    assert bool(files) == (kind == "change")


@pytest.mark.asyncio
async def test_a_failed_question_leaves_the_turn_as_it_was(store):  # noqa: F811
    owner = uuid4()
    row = created(store, owner, DECK)
    text = "Gửi lại slide cho tôi đi"
    assert (await wished(store, owner, text, [row], Core(fails=True)))[0] is None


@pytest.mark.asyncio
async def test_a_far_message_without_a_word_for_a_file_is_not_asked_about(store):  # noqa: F811
    owner = uuid4()
    row, core = created(store, owner, DECK), Core()
    text = "thời tiết hôm nay thế nào"
    wish, _ = await wished(store, owner, text, [row], core, before="Hà Nội mưa.")
    assert wish is None and core.asked == []


@pytest.mark.asyncio
async def test_a_foreign_file_is_never_offered(store):  # noqa: F811
    row, core = created(store, uuid4(), DECK), Core("send")
    wish, files = await wished(store, uuid4(), "Gửi lại slide cho tôi đi", [row], core)
    assert wish is None and files == () and core.asked == []


@pytest.mark.asyncio
async def test_the_file_meant_is_the_first_one(store):  # noqa: F811
    owner = uuid4()
    first, last = created(store, owner, DECK), created(store, owner, "Kinh phí.xlsx")
    wish, files = await wished(
        store, owner, "bìa trông chưa được", [first, last], Core()
    )
    assert wish.name == DECK
    assert [item.name for item in files][0] == DECK


@pytest.mark.asyncio
async def test_asking_again_puts_the_stored_file_into_the_answer(store):  # noqa: F811
    owner = uuid4()
    row = created(store, owner, DECK)
    wish, _ = await wished(
        store, owner, "Gửi lại slide cho tôi đi", [row], Core("send")
    )
    assert wish.kind == made_files.SEND
    result = made_files.sent_again(store.get(owner, wish.identifier, "artifacts"))
    assert [item["id"] for item in result.artifacts] == [row["id"]]
    assert result.final_text and DECK in result.answer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "wants", "kind", "asked"),
    [
        ("Gửi lại slide cho tôi đi", "send", "send", 1),
        ("slide phần cuối", "change", None, 1),
        ("khu B", "change", None, 0),
    ],
)
async def test_after_a_turn_that_saved_nothing(store, text, wants, kind, asked):  # noqa: F811
    # The status line of the failed edit made "Gửi lại slide" run that edit once more.
    owner, core = uuid4(), Core(wants)
    row = created(store, owner, DECK)
    before = "Bạn muốn sửa gì?\n\n> Lượt này không tạo tệp mới nào."
    messages = [
        {"role": "user", "content": "sửa lại đúng chữ đi"},
        {"role": "assistant", "content": before},
        {"role": "user", "content": text},
    ]
    wish = await routes.made_file_wish(
        request_of(store),
        owner,
        body_of(messages, [row]),
        SimpleNamespace(inference=core),
        store,
        messages,
    )
    assert (getattr(wish, "kind", None), len(core.asked)) == (kind, asked)


@pytest.mark.parametrize(
    "answer",
    [
        "Đã gửi lại bộ slide cho bạn rồi nhé.",
        "Tôi đã đính kèm tệp ở trên.",
        "Slide đã được gửi, bạn có thể tải xuống ngay.",
    ],
)
def test_an_answer_that_says_it_sent_a_file(answer):
    assert claims_file_sent("Gửi lại slide cho tôi đi", answer)
    assert not claims_file_sent("Slide này nói về gì?", answer)


def test_an_honest_answer_is_no_claim():
    ask = "Gửi lại slide cho tôi đi"
    assert not claims_file_sent(ask, "Bạn mở câu trả lời trước để tải tệp.")
    assert not claims_file_sent(ask, "Tệp bạn đã gửi không mở được.")


def test_an_edit_of_a_deck_is_claimed_too():
    assert claims_file_edit(
        "sửa slide cho đúng chữ", "Tôi đã cập nhật nội dung slide cho bạn."
    )


@pytest.mark.asyncio
async def test_the_host_answers_when_nothing_was_sent():
    ask = "Gửi lại slide cho tôi đi"
    answer = await routes.answer_without_unmade_file(
        SimpleNamespace(inference=None),
        [{"role": "user", "content": ask}],
        ask,
        {},
        turn_result(answer="Đã gửi lại bộ slide cho bạn."),
    )
    assert answer == NOTHING_SENT_ANSWER


def test_a_turn_with_only_a_picture_is_checked_for_claims():
    registry = SimpleNamespace(get=lambda name: None)
    shot, sheet = SimpleNamespace(name="a.PNG"), SimpleNamespace(name="a.xlsx")
    assert not other_file_attached([shot]) and other_file_attached([shot, sheet])
    for item, checked in ((shot, True), (sheet, False)):
        body = SimpleNamespace(attachments=(item,))
        assert routes.fileless_turn(body, (), registry, turn_result()) is checked


def test_words_for_a_file():
    assert may_mean_file("cái ảnh bìa kia sai") and may_mean_file("slide 3 trống")
    assert not may_mean_file("hôm nay thứ mấy")
