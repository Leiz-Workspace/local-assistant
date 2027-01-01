"""A message about a file the assistant made gets the file, not a text about it (ADR-253)."""

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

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
async def test_a_far_message_without_a_word_for_a_file_is_asked_about_too(store):  # noqa: F811
    """ "Xóa phòng 5 đi, phòng đó trống" three messages later was "done" without a file."""
    owner = uuid4()
    row, text = created(store, owner, DECK), "xóa phần 5 đi, phần đó trống"
    wish, _ = await wished(store, owner, text, [row], Core(), before="Hà Nội mưa.")
    assert wish.kind == made_files.CHANGE
    wish, _ = await wished(store, owner, "cảm ơn bạn", [row], core := Core())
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
        ("slide phần cuối", "change", "change", 1),
        ("khu B", "change", "change", 0),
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


def test_a_picture_is_not_a_file_of_its_own():
    shot, sheet = SimpleNamespace(name="a.PNG"), SimpleNamespace(name="a.xlsx")
    assert not other_file_attached([shot]) and other_file_attached([shot, sheet])


def test_words_for_a_file():
    assert may_mean_file("cái ảnh bìa kia sai") and may_mean_file("slide 3 trống")
    assert not may_mean_file("hôm nay thứ mấy")


def test_a_file_of_another_kind_is_made_from_the_one_there():
    rows = [(1, "artifacts", "Kế hoạch.docx")]
    change = made_files.Wish(made_files.CHANGE, 1, "Kế hoạch.docx")
    made = made_files.other_kind(change, rows, {"deck.create_pptx"})
    assert made == made_files.Wish(made_files.FROM, 1, "Kế hoạch.docx")
    for asked in ({"doc.create_docx"}, {"image.generate"}, set()):
        assert made_files.other_kind(change, rows, asked) is change
    # A deck is there too, so "thêm slide" is about that one.
    rows.append((2, "artifacts", "Giới thiệu.pptx"))
    assert made_files.other_kind(change, rows, {"deck.create_pptx"}) is change
    assert made_files.other_kind(None, rows, {"deck.create_pptx"}) is None


SCAN, SHEET = "ho-so.pdf", "chi-phi.xlsx"


async def beside(kept, owner, text, core, *, edited=False, pictures=()):
    """(wish, state, mounted names) with a deck made in a chat where the user sent files."""
    row = created(kept, owner, DECK)
    sent = [dict(name=n, file_id=upload(kept, owner, n)["id"]) for n in (SCAN, SHEET)]
    messages, request = said(text), request_of(kept)
    body = routes.ChatInput(
        messages=messages,
        conversation_artifact_ids=[row["id"]],
        conversation_file_ids=[item["file_id"] for item in sent],
        earlier_files=sent,
        earlier_pictures=list(pictures),
    )
    if edited:
        for item in body.earlier_files:
            item._edited = (edited, uuid4())
    service = SimpleNamespace(inference=core)
    wish = await routes.made_file_wish(request, owner, body, service, kept, messages)
    files = routes.turn_file_code_inputs(request, owner, body)
    return wish, request.state, [item.name for item in files]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wants", "file"),
    [("change", SCAN), ("read_again", DECK), ("change", "last_answer")],
)
async def test_a_message_about_the_users_own_file_edits_nothing(store, wants, file):  # noqa: F811
    """ "Trang 5 sai số tiền rồi" about a scan was taken for an edit of the made file."""
    core = Core(wants, file)
    core.answer["words"] = "trang 5"
    wish, state, files = await beside(
        store, uuid4(), "Trang 5 sai số tiền rồi, xem lại đi", core, pictures=[SHOT]
    )
    assert wish is None and not state.made_edit_asked and state.made_about is None
    assert DECK not in files
    asked, schema = core.asked[0]
    data = json.loads(asked.rsplit("\n", 1)[1])
    assert data["user_sent_files"] == [SCAN, SHEET, SHOT["name"]]
    # What the message is about is named before it is said what is wanted.
    assert next(iter(schema["properties"])) == "words"
    assert {SCAN, DECK} < set(schema["properties"]["file"]["enum"])


@pytest.mark.asyncio
@pytest.mark.parametrize("edited", [None, "app - bản sửa.py"])
async def test_an_edit_word_does_not_bring_the_made_file_back(store, edited):  # noqa: F811
    """The user's own file was meant, yet the made one was mounted and edited.

    The copy of a code file is no made file CORE is told about, so its source stays named.
    """
    core = Core("change", SCAN)
    core.answer["words"] = "trang 5"
    text = "Trang 5 trong file sai số tiền rồi, sửa lại đi"
    wish, state, files = await beside(store, uuid4(), text, core, edited=edited)
    assert wish is None and len(core.asked) == 1
    assert bool(state.made_edit_asked) == bool(edited)
    assert SCAN in core.asked[0][0] and DECK not in files


@pytest.mark.asyncio
async def test_a_second_edit_goes_on_from_the_copy_of_the_users_file(store):  # noqa: F811
    """With a deck made later, the text from before the first edit was edited again."""
    owner = uuid4()
    first = upload(store, owner, "app.py")
    copy = store.put(
        owner,
        b"# 1\n",
        name="app - bản sửa.py",
        kind="artifacts",
        source="tool",
        edited_from=UUID(first["id"]),
    )
    deck = created(store, owner, DECK)
    core = Core("change", "app.py")
    core.answer["words"] = "file app.py"
    messages, request = said("Sửa hàm net trong file app.py"), request_of(store)
    body = routes.ChatInput(
        messages=messages,
        conversation_artifact_ids=[deck["id"], copy["id"]],
        conversation_file_ids=[first["id"]],
        earlier_files=[dict(name="app.py", content="x", file_id=first["id"])],
    )
    body.earlier_files[0]._edited = (copy["name"], UUID(copy["id"]))
    service = SimpleNamespace(inference=core)
    assert (
        await routes.made_file_wish(request, owner, body, service, store, messages)
        is None
    )
    files = [item.name for item in routes.turn_file_code_inputs(request, owner, body)]
    # The host edits the first one when it is sure that an edit is asked for.
    assert request.state.made_edit_asked
    assert files[0] == copy["name"] and DECK not in files


@pytest.mark.asyncio
async def test_a_word_for_a_file_does_not_settle_which_one(store):  # noqa: F811
    text, core = f"Sửa ô B3 trong {SHEET} thành 500", Core("change", SHEET)
    core.answer["words"] = SHEET
    wish, state, files = await beside(store, uuid4(), text, core)
    assert wish is None and not state.made_edit_asked and len(core.asked) == 1
    assert files[0] == SHEET


@pytest.mark.asyncio
async def test_the_made_file_is_still_changed_beside_the_users_files(store):  # noqa: F811
    core = Core("change", DECK)
    core.answer["words"] = "slide 3"
    wish, _, files = await beside(store, uuid4(), "slide 3 chữ nhỏ quá", core)
    assert (wish.kind, wish.name) == (made_files.CHANGE, DECK) and files[0] == DECK


@pytest.mark.asyncio
async def test_without_other_files_the_measured_question_stays(store):  # noqa: F811
    """Also when all the user sent is known by its edited copy, which is a made file."""
    owner, text = uuid4(), "slide 3 chữ nhỏ quá"
    row, alone = created(store, owner, DECK), Core()
    await wished(store, owner, text, [row], alone)
    await beside(store, owner, text, core := Core(), edited=DECK)
    assert core.asked == alone.asked
    task, schema = made_files.question([DECK])
    assert alone.asked[0][0].startswith(task) and alone.asked[0][1] == schema
    assert "user_sent" not in alone.asked[0][0]
    assert list(schema["properties"]) == ["wants", "file"]
