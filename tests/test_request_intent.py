"""The closed questions about what a message wants (ADR-234 §4, ADR-227 §17, ADR-226 §18)."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from apps.harness import request_intent, routes
from apps.harness.service import PreemptibleAdmission
from src.application.services.creation_intent import named_documents
from src.application.ports.inference import InferenceFailure

CLIP = dict(
    wants_clip=True,
    scene=" mưa  rơi ",
    seconds=3,
    shape="tall",
    from_picture=True,
    people_talk=False,
)


class Reader:
    """Fake CORE: one fixed answer, or an error; keeps what it was asked."""

    def __init__(self, reply):
        self.reply, self.asked = reply, []

    async def plan(self, messages, *, schema, **options):
        self.asked.append((messages[0]["content"], schema))
        if isinstance(self.reply, BaseException):
            raise self.reply
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        return text, {}


@pytest.mark.asyncio
async def test_each_question_returns_its_answer():
    reader = Reader({"kind": "change_song"})
    assert await request_intent.wants_song(reader, "Bớt đoạn 2 đi")
    assert "Bớt đoạn 2 đi" in reader.asked[0][0]
    for kind in ("song_question", "other_text", "chat"):
        assert not await request_intent.wants_song(Reader({"kind": kind}), "x")
    wish = await request_intent.clip_wish(Reader(CLIP), "Biến ảnh này thành video")
    assert wish == request_intent.ClipWish("mưa rơi", 3, True, True)
    plain = CLIP | {"seconds": 0, "shape": "not_said", "from_picture": False}
    wish = await request_intent.clip_wish(Reader(plain), "Quay một clip mưa")
    assert (wish.seconds, wish.portrait, wish.from_picture) == (None, None, False)
    # A spoken clip keeps the whole message: its names, lines and line breaks (ADR-235).
    spoken = plain | {"people_talk": True}
    text = "Làm video:\nBố: đi thôi\nMẹ: ừ"
    wish = await request_intent.clip_wish(Reader(spoken), text, True)
    assert (wish.scene, wish.talk) == (text, True)
    # A host without spoken clips gets the scene for its silent form, not the message.
    silent = await request_intent.clip_wish(Reader(spoken), text)
    assert (silent.scene, silent.talk) == ("mưa rơi", False)
    # A picture cannot speak, so it stays a silent clip.
    photo = Reader(CLIP | {"people_talk": True})
    assert (await request_intent.clip_wish(photo, "x", True)).talk is False
    assert await request_intent.picture_shape(Reader({"shape": "wide"}), "x") == "wide"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        InferenceFailure("x", code="gateway", status_code=503),
        TimeoutError(),
        "not json",
        "[]",
        "{}",
        {"other": 1},
        None,
    ],
)
async def test_a_failed_question_counts_as_nothing_asked(reply, caplog):
    reader = None if reply is None else Reader(reply)
    assert await request_intent.wants_song(reader, "bí mật") is False
    assert await request_intent.clip_wish(reader, "bí mật") is None
    assert await request_intent.picture_shape(reader, "bí mật") == "not_said"
    assert "bí mật" not in caplog.text


@pytest.mark.asyncio
async def test_the_picture_being_drawn_is_named_when_it_says_more_than_the_user():
    reader = Reader({"shape": "tall"})
    await request_intent.picture_shape(reader, "Có, làm đi", "poster khổ dọc")
    await request_intent.picture_shape(reader, "", "poster khổ dọc")
    asked = [text.rsplit("\n", 1)[-1] for text, _ in reader.asked]
    assert json.loads(asked[0]) == {
        "user_message": "Có, làm đi",
        "this_picture": "poster khổ dọc",
    }
    assert json.loads(asked[1]) == {"user_message": "poster khổ dọc"}


@pytest.mark.asyncio
async def test_a_cancelled_question_stays_cancelled():
    with pytest.raises(asyncio.CancelledError):
        await request_intent.wants_song(Reader(asyncio.CancelledError()), "x")


class Answers:
    """Fake CORE that answers one question after another."""

    def __init__(self, *replies):
        self.replies, self.asked = list(replies), []

    async def plan(self, messages, *, schema, **options):
        self.asked.append((messages[0]["content"], schema))
        return json.dumps(self.replies.pop(0)), {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,music",
    [
        (dict(background_music=True, kind=" piano  nhẹ "), "piano nhẹ"),
        (dict(background_music=True, kind=""), ""),
        (dict(background_music=False, kind="piano"), None),
        (dict(nothing=1), None),
    ],
)
async def test_background_music_is_asked_about_on_its_own(reply, music):
    reader = Answers(CLIP, reply)
    wish = await request_intent.clip_wish(reader, "Làm clip mưa", False, True)
    # The scene stays as it was, or the video model would film the instruments.
    assert (wish.scene, wish.music) == ("mưa rơi", music)
    # Nothing more is asked for other messages, nor by a host without the song model.
    other = Answers(CLIP | {"wants_clip": False})
    assert await request_intent.clip_wish(other, "x", False, True) is None
    plain = Answers(CLIP)
    assert (await request_intent.clip_wish(plain, "x")).music is None
    # Only a host with music tells CORE that music may be asked for and is not the scene.
    assert "background music under any clip" in reader.asked[0][0]
    assert "never part of the scene" in reader.asked[0][0]
    assert "background music" not in plain.asked[0][0]


@pytest.mark.asyncio
async def test_a_late_music_answer_does_not_lose_the_clip(monkeypatch):
    """Both questions share one deadline, which the page's own limit is built on."""
    monkeypatch.setattr(request_intent, "INTENT_SECONDS", 0.05)

    class Slow(Answers):
        async def plan(self, messages, *, schema, **options):
            if self.asked:
                monkeypatch.setattr(request_intent, "INTENT_SECONDS", 30)
                self.asked.append(None)
                await asyncio.sleep(30)
            return await super().plan(messages, schema=schema, **options)

    reader = Slow(CLIP)
    async with asyncio.timeout(5):
        wish = await request_intent.clip_wish(reader, "Clip mưa có nhạc", False, True)
    assert (wish.scene, wish.music, len(reader.asked)) == ("mưa rơi", None, 2)


@pytest.mark.asyncio
async def test_a_length_above_the_longest_clip_reaches_the_page(monkeypatch):
    """The page says that it is too long; the grammar must not make another number of it."""
    schema = request_intent.CLIP_SCHEMA["properties"]["seconds"]
    assert schema["maximum"] == 3600
    long = CLIP | {"seconds": 120, "from_picture": False}
    assert (await request_intent.clip_wish(Reader(long), "x")).seconds == 120
    request, _ = request_for(monkeypatch, Reader(long))
    body = routes.ClipWishInput(text="Tạo video: mưa rơi 2 phút")
    clip = (await routes.read_clip_wish(body, request))["clip"]
    assert (clip["prompt"], clip["seconds"]) == ("mưa rơi", 120)


def test_the_music_question_differs_from_the_plain_one_in_its_two_places():
    plain, music = (
        request_intent.CLIP_QUESTION,
        request_intent.CLIP_QUESTION_WITH_MUSIC,
    )
    for text in (
        "The host can put background music under any clip",
        "its length, its shape or its background music",
    ):
        assert text in music and text not in plain
    for text in ("A clip of any length", "2 phút is 120"):
        assert text in music and text in plain


def request_for(monkeypatch, reader, available=True, talk=False):
    """A request whose app has a clip maker, and the service that reads messages."""
    service = SimpleNamespace(inference=reader, admission=PreemptibleAdmission())

    async def owner_service(request):
        return "owner", service

    monkeypatch.setattr(routes, "owner_service", owner_service)
    monkeypatch.setattr(
        routes,
        "video_capability",
        lambda app, jobs: {"available": available, "dialogue": {"available": talk}},
    )
    state = SimpleNamespace(generation_jobs=object())
    return SimpleNamespace(app=SimpleNamespace(state=state)), service


@pytest.mark.asyncio
async def test_the_route_reads_a_message_and_frees_the_model(monkeypatch):
    body = routes.ClipWishInput(text="Biến ảnh này thành video dọc 3 giây")
    request, service = request_for(monkeypatch, Reader(CLIP))
    assert await routes.read_clip_wish(body, request) == {
        "clip": {
            "prompt": "mưa rơi",
            "seconds": 3,
            "portrait": True,
            "from_picture": True,
            "talk": False,
            "music": None,
            "effects": "",
            "sounds_said": None,
        }
    }
    assert not service.admission.locked()
    other = Reader(CLIP | {"wants_clip": False})
    request, service = request_for(monkeypatch, other)
    assert await routes.read_clip_wish(body, request) == {"clip": None}
    assert not service.admission.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("talk", [True, False])
async def test_the_route_offers_a_spoken_clip_only_when_it_can_be_made(
    monkeypatch, talk
):
    body = routes.ClipWishInput(text="Tạo video bố con nói chuyện")
    reader = Reader(CLIP | {"people_talk": True, "from_picture": False})
    request, _ = request_for(monkeypatch, reader, talk=talk)
    clip = (await routes.read_clip_wish(body, request))["clip"]
    assert clip["talk"] is talk
    assert clip["prompt"] == (body.text if talk else "mưa rơi")


@pytest.mark.asyncio
async def test_the_route_asks_nothing_while_it_cannot_help(monkeypatch):
    body = routes.ClipWishInput(text="Tạo video mưa")
    reader = Reader(CLIP)
    request, _ = request_for(monkeypatch, reader, available=False)
    assert await routes.read_clip_wish(body, request) == {"clip": None}
    request, service = request_for(monkeypatch, reader)
    monkeypatch.setattr(routes, "CLIP_WISH_WAIT_SECONDS", 0.01)
    await service.admission.acquire()
    assert await routes.read_clip_wish(body, request) == {"clip": None}
    assert service.admission.locked() and not reader.asked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,sounds,said",
    [
        (
            dict(
                only_speech=False,
                without_sounds=False,
                asks_for_sounds=True,
                kind=" tiếng  sóng ",
            ),
            "tiếng sóng",
            True,
        ),
        (
            dict(
                only_speech=False, without_sounds=False, asks_for_sounds=True, kind=""
            ),
            "",
            True,
        ),
        (
            dict(
                only_speech=True,
                without_sounds=False,
                asks_for_sounds=True,
                kind="tiếng nói của hai người bạn",
            ),
            "",
            False,
        ),
        (
            dict(
                only_speech=False,
                without_sounds=False,
                asks_for_sounds=False,
                kind="còi",
            ),
            "",
            False,
        ),
        (
            dict(
                only_speech=False,
                without_sounds=True,
                asks_for_sounds=True,
                kind="sóng",
            ),
            None,
            True,
        ),
        # A clip has its sounds unless the message clearly wants none.
        (dict(nothing=1), "", None),
    ],
)
async def test_background_sounds_are_there_unless_refused(reply, sounds, said):
    reader = Answers(CLIP, reply)
    wish = await request_intent.clip_wish(reader, "Làm clip mưa", effects=True)
    assert (wish.scene, wish.effects) == ("mưa rơi", sounds)
    assert wish.sounds_said is said
    # A host without the sound model asks nothing more.
    plain = Answers(CLIP)
    assert (await request_intent.clip_wish(plain, "x")).effects == ""
    assert len(plain.asked) == 1


XLSX, DOCX = "sheet.create_xlsx", "doc.create_docx"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer,names,wanted",
    [
        (dict(about="new_file", files=["xlsx"]), {XLSX}, {XLSX}),
        # One kind is named, so that is the one.
        (dict(about="new_file", files=[]), {XLSX}, {XLSX}),
        (dict(about="new_file", files=[]), {XLSX, DOCX}, set()),
        (dict(about="new_file", files=["docx"]), {XLSX, DOCX}, {DOCX}),
        (dict(about="how_to", files=["xlsx"]), {XLSX}, set()),
        (dict(about="old_file", files=["docx"]), {DOCX}, set()),
        ("no JSON", {XLSX}, set()),
    ],
)
async def test_a_file_that_is_named_without_a_verb(answer, names, wanted):
    """Measured 2026-12-29: "excel tổng hợp doanh thu …" was told no file can be made."""
    reader = Reader(answer)
    assert await request_intent.wished_files(reader, "excel chi tiêu", names) == wanted
    kinds = reader.asked[0][1]["properties"]["files"]["items"]["enum"]
    assert kinds == sorted(name.rpartition("_")[2] for name in names)


@pytest.mark.asyncio
async def test_a_message_that_names_no_file_costs_no_question():
    reader = Reader({})
    names = named_documents("hôm nay trời đẹp, mình nghe nói excellent")
    assert await request_intent.wished_files(reader, "x", names) == frozenset()
    assert reader.asked == []
    assert named_documents("Slide về cá, bản WORD nữa") == {"deck.create_pptx", DOCX}
    assert named_documents(None) == frozenset()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "wanted"),
    [
        (
            {
                "kind": "law",
                "wants": "mức phạt",
                "about": " chậm sang tên ",
            },
            ("law", "mức phạt chậm sang tên"),
        ),
        (
            {
                "kind": "studies",
                "wants": "nghiên cứu",
                "about": "ngủ trưa",
            },
            ("studies", "nghiên cứu ngủ trưa"),
        ),
        (
            {
                "kind": "law",
                "wants": "nghiên cứu",
                "about": "nghỉ thai sản",
            },
            ("law", "quy định nghỉ thai sản"),
        ),
        ({"kind": "law", "wants": "mức phạt", "about": " "}, None),
        ({"kind": "knowledge", "wants": "x", "about": "x"}, None),
        ({"kind": "other", "wants": "", "about": ""}, None),
        ({"kind": "law"}, None),
        (InferenceFailure("down"), None),
    ],
)
async def test_only_law_and_studies_are_looked_up(answer, wanted, caplog):
    caplog.set_level("INFO")
    reader = Reader(answer)
    got = await request_intent.look_up(reader, "bí mật", "câu trước")
    assert got == (wanted and request_intent.LookUp(*wanted))
    assert '"earlier_message": "câu trước"' in reader.asked[0][0]
    assert "bí mật" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["muc phat vuot den do", "mức phạt vượt đèn đỏ"])
async def test_a_message_without_accents_is_read_with_them_first(text):
    answer = {"kind": "law", "wants": "mức phạt", "about": "vượt đèn đỏ"}
    if text.isascii():
        answer = {"read_as": "Mức phạt vượt đèn đỏ?", **answer}
    reader = Reader(answer)
    got = await request_intent.look_up(reader, text)
    assert got == request_intent.LookUp("law", "mức phạt vượt đèn đỏ")
    assert ("read_as" in reader.asked[0][0]) == text.isascii()


@pytest.mark.asyncio
async def test_a_long_message_is_left_to_the_model():
    """Its instruction may stand at the end, and pasted text must not reach a search site."""
    reader = Reader({"kind": "law", "wants": "quy định", "about": "hợp đồng"})
    text = "Điều 1. Bên A thuê bên B. " * 100 + "Tóm tắt giúp tôi, đừng tra mạng."
    assert await request_intent.look_up(reader, text) is None
    assert reader.asked == []
    # Nor is it read as the message before a short question.
    await request_intent.look_up(reader, "Nộp phạt ở đâu?", text)
    assert (
        'earlier_message": ' not in reader.asked[0][0]
        and "Bên A" not in reader.asked[0][0]
    )


@pytest.mark.asyncio
async def test_a_message_behind_a_question_may_be_a_request_of_its_own():
    from types import SimpleNamespace

    from apps.harness import edit_choices, routes

    class Reader:
        def __init__(self, message):
            self.message, self.asked = message, 0

        async def plan(self, messages, schema, **_):
            self.asked += 1
            return json.dumps({"message": self.message}), None

    def turns(reply):
        asked = f"Bạn nói rõ giúp tôi nhé?\n\n{edit_choices.NOTHING_SAVED}"
        said = ("Thêm cột đã đóng tiền chưa vào bảng", asked, reply)
        roles = ("user", "assistant", "user")
        return [dict(role=role, content=text) for role, text in zip(roles, said)]

    for word, joined in (("own", False), ("reply", True)):
        request, reader = SimpleNamespace(state=SimpleNamespace()), Reader(word)
        service, messages = SimpleNamespace(inference=reader), turns("Tô vàng phòng 3")
        await routes.note_own_request(request, service, messages)
        assert reader.asked == 1
        assert (routes.settled_edit(request, messages) is not None) is joined
    # A word or two is always the reply.
    await routes.note_own_request(request, service, turns("cột cuối"))
    assert reader.asked == 1


@pytest.mark.parametrize(
    "reply, wants",
    [('{"wants": "make_picture"}', True), ('{"wants": "other"}', False), ("x", None)],
)
@pytest.mark.asyncio
async def test_a_word_for_drawing_is_asked_about(reply, wants):
    class Inference:
        async def plan(self, messages, schema, **limits):
            assert "Hạn nộp bản vẽ" in messages[0]["content"]
            return reply, None

    found = await request_intent.wants_picture(
        Inference(), "Hạn nộp bản vẽ là khi nào?"
    )
    assert found is wants


@pytest.mark.asyncio
async def test_a_result_put_into_a_file_asks_for_a_new_one():
    """Measured 2027-01-02: without a file there, "cho kết quả đó vào file Excel" got none."""
    reader = Reader(dict(about="into_file", files=["xlsx"]))
    text = "Cho kết quả đó vào file Excel"
    found = await request_intent.wished_files(reader, text, {XLSX}, there=False)
    assert found == {XLSX}
    assert "into_file" in reader.asked[0][1]["properties"]["about"]["enum"]
    # Beside a file it may mean that file, so the answer is not offered.
    reader = Reader(dict(about="old_file", files=[]))
    assert await request_intent.wished_files(reader, text, {XLSX}) == frozenset()
    assert "into_file" not in reader.asked[0][1]["properties"]["about"]["enum"]
