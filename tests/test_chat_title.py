"""Test the naming of conversations, with a fake model behind the real admission (ADR-261)."""

import asyncio
import json
import logging
import re
from types import SimpleNamespace

import httpx
import pytest

from apps.harness import chat_title as module
from apps.harness.chat_title import (
    KINDS,
    LANGUAGE_SCHEMA,
    ChatTitles,
    calculation,
    read_title,
    title_request,
    title_schema,
)
from apps.harness.inference import IncompleteCompletion
from apps.harness.service import HarnessError, PreemptibleAdmission
from tests.test_memory_routes import state_client
from tests.test_product_harness import PREFIX, bearer

ASKED = [
    ("user", "gia thue kho o Binh Duong 200m2?", []),
    ("assistant", "Khoảng 17 triệu đồng một tháng.", ["bao-gia.xlsx"]),
]
BODY = {
    "id": "c1",
    "messages": [dict(role=role, content=text, files=f) for role, text, f in ASKED],
}


def named(title, kind="request", request="năm 2031"):
    """The model's answer with this name, and a request that cannot stand in for it."""
    return json.dumps({"kind": kind, "request": request, "title": title})


class Model:
    """A service whose model answers what the test says."""

    def __init__(
        self,
        answer="Giá thuê kho Bình Dương",
        profile="core",
        kind="request",
        language='{"language": "Vietnamese"}',
        **options,
    ):
        """Bind a real admission with one place."""
        self.kind, self.language, self.languages = kind, language, []
        self.admission, self.answer, self.asked = PreemptibleAdmission(), answer, []
        service = SimpleNamespace(
            admission=self.admission, profile=profile, inference=self
        )
        self.titles = ChatTitles(service, **options)

    async def plan(self, messages, *, schema, max_output_tokens):
        """Answer as the model does, or fail as the test says."""
        assert self.admission.taken == 1
        if schema is LANGUAGE_SCHEMA:
            self.languages.append(messages[0]["content"])
            if isinstance(self.language, Exception):
                raise self.language
            return self.language, {}
        assert max_output_tokens == 240
        self.asked.append((messages[0]["content"], schema))
        answer = self.answer() if callable(self.answer) else self.answer
        if asyncio.iscoroutine(answer):
            answer = await answer
        if isinstance(answer, Exception):
            raise answer
        return named(answer, self.kind), {}

    async def name(self, **options):
        """Name the conversation above."""
        return await self.titles.name("owner", "c1", ASKED, **options)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["core", "unrestricted"])
async def test_both_stacks_name_a_conversation_after_its_content(profile, caplog):
    caplog.set_level(logging.INFO)
    model = Model(profile=profile)
    assert await model.name() == "Giá thuê kho Bình Dương"
    data = json.loads(model.asked[0][0].split("\n\n", 1)[1])
    assert data["messages"][0] == {"user": ASKED[0][1]}
    assert data["messages"][1]["files"] == ["bao-gia.xlsx"]
    assert "branch_of" not in data and not model.admission.in_use()
    assert "chat_title_done" in caplog.text
    assert "Bình" not in caplog.text and "kho" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "english"),
    [
        ('{"language": "English"}', True),
        ('{"language": "Vietnamese"}', False),
        ('{"language": "another"}', False),
        # The language the answer is wanted in is not the one the user writes in.
        ('{"result": "Vietnamese", "language": "English"}', True),
        ('{"result": "English", "language": "Vietnamese"}', False),
        ('{"result": "none", "language": "French"}', False),
        # An answer that cannot be read must not cost the conversation its name.
        ("[]", False),
        ('{"langu', False),
        (IncompleteCompletion("INCOMPLETE", None), False),
    ],
)
async def test_an_english_conversation_is_named_in_english(language, english):
    model = Model("Capital of Australia", language=language)
    asked = [
        ("user", "capital of Australia", []),
        ("assistant", "Thủ đô của Úc là Canberra.", ["uc.pdf"]),
    ]
    assert await model.titles.name("owner", "c1", asked, "Chuyến đi")
    (only,) = model.languages
    # The language is judged without the answer, the file and the parent beside it.
    assert json.loads(only.split("\n\n", 1)[1]) == ["capital of Australia"]
    ((question, _),) = model.asked
    assert ("one short line in English, also" in question) is english
    assert ("in English too" in question) is english
    assert ("Its user writes in English" in question) is english
    assert "{" not in question.split("\n\n", 1)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wanted", "written", "told"),
    [
        ("Vietnamese", "English", True),
        ("French", "English", True),
        ("English", "English", False),
        ("none", "English", False),
        ("English", "Vietnamese", True),
        ("French", "Vietnamese", True),
        ("Vietnamese", "Vietnamese", False),
        ("none", "Vietnamese", False),
        ("English", "French", False),
    ],
)
async def test_a_wish_for_another_answer_language_does_not_name_the_chat(
    wanted, written, told
):
    answer = json.dumps({"asks": "what is", "result": wanted, "language": written})
    model = Model("Black holes", language=answer)
    await model.titles.name(
        "owner", "c1", [("user", "what is a black hole? answer in Vietnamese", [])]
    )
    ((question, _),) = model.asked
    assert ("is about the answer alone" in question) is told
    assert ("title stay Vietnamese" in question) is (told and written == "Vietnamese")
    # Anyone who does not write in English and wishes for nothing is asked as before.
    own = written != "English" and not told
    assert ("in the same language" in question) is own


@pytest.mark.asyncio
async def test_a_vietnamese_branch_that_wants_english_is_not_called_english():
    answer = json.dumps(
        {"asks": "vì sao", "result": "English", "language": "Vietnamese"}
    )
    model = Model("Vì sao trời mưa", language=answer)
    await model.titles.name(
        "owner",
        "c1",
        [("user", "vì sao trời mưa, trả lời bằng tiếng Anh", [])],
        "Explain gravity",
    )
    ((question, _),) = model.asked
    assert "title stay Vietnamese" in question
    assert "Its user writes in English" not in question


def test_the_wanted_language_is_settled_before_the_written_one():
    assert list(LANGUAGE_SCHEMA["properties"]) == ["asks", "result", "language"]
    pattern = LANGUAGE_SCHEMA["properties"]["asks"]["pattern"]
    assert re.match(pattern, "") and re.match(pattern, "giải thích giúp mình")
    assert not re.match(pattern, "x" * 51) and not re.match(pattern, "hai\ndòng")


@pytest.mark.asyncio
async def test_a_conversation_of_files_alone_is_not_asked_for_its_language():
    model = Model()
    await model.titles.name("owner", "c1", [("user", " ", ["IMG_2231.jpg"])])
    assert not model.languages and len(model.asked) == 1


@pytest.mark.asyncio
async def test_a_calculation_is_its_own_name_and_the_model_is_not_asked(monkeypatch):
    # Not even a pause of the model keeps it from its name.
    monkeypatch.setattr(module, "blocked", lambda *_: "core_paused")
    model = Model("Sum two phone numbers", language='{"language": "English"}')
    asked = [
        ("user", "126481294792 + 714234710924 = ?", []),
        ("assistant", "Kết quả là **840716005716**.", []),
    ]
    title = await model.titles.name("owner", "c1", asked, "Chuyến đi")
    assert title == "126481294792 + 714234710924 = ?"
    assert not model.asked and not model.languages and not model.titles._waiting


@pytest.mark.parametrize(
    ("text", "title"),
    [
        ("12 x 5 = ?", "12 x 5 = ?"),
        ("10X20", "10X20"),
        ("2x + 3 = 7", "2x + 3 = 7"),
        ("x + 5 = 12", "x + 5 = 12"),
        ("20271231-20270102", "20271231-20270102"),
        ("\n  (3,5 - 1) / 2  \n= ?", "(3,5 - 1) / 2"),
        ("1+" * 50 + "1", "1+" * 30),
        # Words, a number alone and no number at all are for the model.
        ("tính 12 + 5", None),
        ("12 + 5 km", None),
        ("xx + 5", None),
        ("2", None),
        ("0912345678", None),
        ("200.000", None),
        ("= ?", None),
        ("", None),
    ],
)
def test_only_a_calculation_without_words_names_itself(text, title):
    assert calculation([("user", text, []), ("assistant", "Đây là 17.", [])]) == title


def test_words_said_later_or_a_file_name_a_chat_that_opens_with_a_calculation():
    opening = ("user", "12 + 5", [])
    assert calculation([opening, ("user", "7", [])]) == "12 + 5"
    assert calculation([opening, ("user", "giá thuê kho?", [])]) is None
    assert calculation([("user", "12 + 5", ["kho.xlsx"])]) is None
    assert calculation([("assistant", "12 + 5", [])]) is None


def test_a_branch_is_told_what_it_came_from_and_a_long_text_keeps_both_ends():
    text = title_request([("user", "đầu " + "x" * 9000 + " cuối", [])], "Thuê kho")
    question, raw = text.split("\n\n", 1)
    data = json.loads(raw)
    assert data["branch_of"] == "Thuê kho" and "branch_of" in question
    (line,) = data["messages"]
    assert line["user"].startswith("đầu") and line["user"].endswith("cuối")
    assert len(line["user"]) < 1300


@pytest.mark.parametrize(
    ("given", "title"),
    [
        ('"giá thuê  kho."', "Giá thuê kho"),
        ("Kho 200m2 giá 17 triệu", "Kho 200m2 giá 17 triệu"),
        # A number nobody gave, no word, and a name the grammar cut.
        ("Thuê kho năm 2031", None),
        (" .. ", None),
        ("x" * 70, None),
        (None, None),
    ],
)
def test_a_name_is_one_clean_line_with_known_numbers_only(given, title):
    raw = named(given)
    if title is None:
        with pytest.raises(ValueError):
            read_title(raw, ASKED)
    else:
        assert read_title(raw, ASKED) == title


@pytest.mark.parametrize("title", ["Thuê kho năm 2031", "x" * 70, " .. ", None])
def test_the_request_stands_in_for_a_name_that_will_not_do(title):
    assert read_title(named(title, request="giá thuê kho"), ASKED) == "Giá thuê kho"


def test_a_number_from_the_name_of_the_parent_is_known():
    raw = named("Thêm thợ chụp ảnh cho 300 khách")
    with pytest.raises(ValueError):
        read_title(raw, ASKED)
    assert read_title(raw, ASKED, "Đám cưới 300 khách").endswith("300 khách")


@pytest.mark.parametrize(
    "raw", ["[]", "null", "{", '{"title": "Kho"}', named(3), named("Kho", "other")]
)
def test_an_answer_that_is_no_name_is_refused(raw):
    with pytest.raises(ValueError):
        read_title(raw, ASKED)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [kind for kind in KINDS if kind != "request"])
async def test_a_conversation_about_nothing_yet_gets_no_name(kind):
    model = Model(kind=kind)
    assert await model.name() is None and not model.admission.in_use()


def test_the_request_is_spelled_out_before_the_name():
    schema = title_schema(["gia kho"])
    assert list(schema["properties"]) == ["kind", "request", "title"]


def test_foreign_scripts_are_allowed_only_when_the_user_used_or_asked_for_them():
    def allows(asked, title):
        pattern = title_schema([asked])["properties"]["title"]["pattern"]
        return re.match(pattern, title) is not None

    assert allows("giá kho", "Giá thuê kho ở Đồng Nai")
    assert not allows("giá kho", "Giá thuê 仓库") and not allows("giá kho", "Склад")
    assert allows("dịch sang tiếng Trung: xin chào", "Dịch 你好")
    assert allows("Склад là gì?", "Nghĩa của từ склад")
    assert not allows("giá kho", "hai\ndòng") and not allows("giá kho", "x" * 71)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "code", "status"),
    [
        ("Thuê kho năm 2031", "title_invalid", 502),
        (IncompleteCompletion("INCOMPLETE", None), "title_invalid", 502),
        (httpx.ConnectError("away"), "inference_unavailable", 503),
    ],
)
async def test_a_failure_is_a_code_and_leaves_the_model_free(answer, code, status):
    model = Model(answer)
    with pytest.raises(HarnessError) as failed:
        await model.name()
    assert (failed.value.code, failed.value.status) == (code, status)
    assert not model.admission.in_use() and not model.titles._waiting


@pytest.mark.asyncio
async def test_a_persons_message_goes_first_and_the_name_comes_after_it():
    started = asyncio.Event()

    async def first():
        started.set()
        await asyncio.sleep(30)

    model = Model(lambda: first() if len(model.asked) == 1 else "Giá thuê kho")
    naming = asyncio.create_task(model.name())
    await started.wait()
    async with asyncio.timeout(5):
        await model.admission.acquire("somebody")
    await asyncio.sleep(0.02)
    assert len(model.asked) == 1 and not naming.done()
    model.admission.release("somebody")
    assert await asyncio.wait_for(naming, 5) == "Giá thuê kho"
    # The language was known from the first try.
    assert len(model.languages) == 1


@pytest.mark.asyncio
async def test_a_name_that_never_gets_a_place_ends_and_one_account_cannot_pile_up():
    model = Model(wait_seconds=0.1)
    await model.admission.acquire("somebody")
    waiting = [asyncio.create_task(model.name()) for _ in range(module.MAX_WAITING)]
    await asyncio.sleep(0.01)
    with pytest.raises(HarnessError, match="inference_busy"):
        await model.name()
    ended = await asyncio.gather(*waiting, return_exceptions=True)
    assert {error.code for error in ended} == {"inference_busy"}
    model.admission.release("somebody")
    assert not model.asked and not model.titles._waiting
    assert await model.name()


@pytest.mark.asyncio
async def test_a_page_that_leaves_frees_its_place():
    model = Model(lambda: asyncio.sleep(30))
    naming = asyncio.create_task(model.name())
    while not model.asked:
        await asyncio.sleep(0)
    naming.cancel()
    with pytest.raises(asyncio.CancelledError):
        await naming
    assert not model.admission.in_use() and not model.titles._waiting


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "code"),
    [("measurement_lock_held", "inference_busy"), ("core_paused", "core_paused")],
)
async def test_nothing_is_asked_during_a_measurement_or_a_pause(
    monkeypatch, held, code
):
    monkeypatch.setattr(module, "blocked", lambda *_: held)
    model = Model()
    with pytest.raises(HarnessError, match=code):
        await model.name()
    assert not model.asked


@pytest.fixture
def app(auth_settings, tmp_path):
    """The composed app and the credentials of two accounts."""
    with state_client(tmp_path) as client:
        yield client, auth_settings


def test_the_route_names_for_its_account_and_hides_what_it_refuses(app):
    client, settings = app
    asked = []

    async def name(owner, chat, messages, branch_of):
        asked.append((chat, messages, branch_of))
        return "Thuê kho"

    assert isinstance(client.app.state.chat_titles, ChatTitles)
    client.app.state.chat_titles = SimpleNamespace(name=name)
    headers = bearer(settings, 0)

    def post(body):
        return client.post(f"{PREFIX}/titles", headers=headers, json=body)

    assert post(BODY).json() == {"title": "Thuê kho"}
    assert post(BODY | {"branch_of": "Kho"}).status_code == 200
    assert asked == [("c1", ASKED, None), ("c1", ASKED, "Kho")]
    for wrong in (
        {"messages": []},
        {"messages": BODY["messages"] * 3},
        {"messages": [dict(role="user", content=" ")]},
        {"messages": [dict(role="system", content="bí mật")]},
        {"messages": [dict(role="user", content="bí mật" * 1000)]},
        {"id": "../x"},
        {"more": 1},
    ):
        refused = post(BODY | wrong)
        assert refused.status_code == 422, wrong
        assert "title_request_invalid" in refused.text and "bí mật" not in refused.text
    assert client.post(f"{PREFIX}/titles", json=BODY).status_code == 401
    client.app.state.chat_titles = None
    assert post(BODY).json()["detail"]["code"] == "title_unavailable"
