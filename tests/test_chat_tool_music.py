"""Exercise /music and music.generate with fake CORE and music backends; no model runs (ADR-234)."""

import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_harness_chat_stream import frames

from apps.harness import chat_tools, music_tool, route_hints
from apps.harness.chat_tools import ChatTools, ToolCall, ToolFailure
from apps.harness.inference import IncompleteCompletion, compute_first_step
from apps.harness.main import compose
from src.application.ports.media_generation import GeneratedMedia, GenerationError
from src.application.services import capabilities
from src.application.services.agent_loop import (
    SONG_PROMPT_UNITS,
    AgentLoop,
    next_catalog,
    next_catalog_o3,
    song_prompt,
)
from src.application.services.plan_script import FOUND
from src.application.services.song_answers import SONG_NUDGE
from src.application.services.tool_registry import (
    creation_text,
    CREATE_TOOLS_ENV,
    IMAGE_TOOL_ENV,
    SONG_AGAIN,
)
from src.infrastructure import music_generation
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_product_harness import PREFIX, FixtureInference, bearer, fixture_assets

ROOT = Path(__file__).resolve().parents[1]
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" * 64
LYRICS = "[Verse 1]\nMẹ là dòng sông\nMẹ là cánh đồng\n[Chorus]\nCon về bên mẹ\n[Outro]"
TITLE = "Dòng sông của mẹ"
STYLE = "Warm Vietnamese ballad, 72 BPM, piano and strings, tender female voice"
OWNER_LYRICS = "Dòng một PRIVATE\nDòng hai\n\nDòng ba"


def plan_json(**changes):
    """One valid CORE answer with some fields changed; None removes a field."""
    value = dict(
        refuse=False,
        category="none",
        title=TITLE,
        style=STYLE,
        instrumental=False,
        lyrics=LYRICS,
    )
    value.update(changes)
    return json.dumps(
        {key: item for key, item in value.items() if item is not None},
        ensure_ascii=False,
    )


GIVEN_PLAN = plan_json(instrumental=None, lyrics=None)


class Planner:
    """Fake CORE: replays answers (or raises them) and records each request."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies) or [plan_json()], []

    async def plan(self, messages, *, schema, **options):
        self.calls.append(dict(messages=messages, schema=schema, **options))
        reply = self.replies[min(len(self.calls), len(self.replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply, {}

    def text(self, position=0):
        return self.calls[position]["messages"][-1]["content"]


class FakeMusic:
    """Return a synthetic MP3 or raise; optionally record whether admission was held."""

    timeout_seconds, min_seconds, max_seconds = 240, 15, 120

    def __init__(self, *, error=None, media=None, ready=True, admission=None):
        self.error, self.media, self.ready = error, media, ready
        self.admission, self.calls, self.held = admission, [], []

    def readiness(self):
        return music_generation.MusicReadiness(
            self.ready, "configured" if self.ready else "music_weights_missing"
        )

    async def generate(self, request):
        self.calls.append(request)
        if self.admission is not None:
            self.held.append(self.admission().locked())
        if self.error is not None:
            raise self.error
        if self.media is not None:
            return self.media
        return GeneratedMedia(
            MP3,
            "audio/mpeg",
            "ace-music-v1-flash",
            "rev",
            details=dict(
                duration_seconds=float(request.seconds),
                seed=7,
                seconds=9.5,
                device="cuda",
            ),
        )


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    opened = ArtifactStore(root)
    yield opened
    opened.close()


def tools_for(backend, store, planner=None):
    """ChatTools over a minimal app state whose music flag is on."""
    state = SimpleNamespace(
        artifact_store=store,
        music_backend=backend,
        music_readiness=music_generation.MusicReadiness(True, "configured"),
        product_harness=SimpleNamespace(inference=planner or Planner()),
    )
    return ChatTools(SimpleNamespace(state=state))


async def run(tools, argument, *, owner=None, rest="", **fields):
    """Run one /music call; ``rest`` are the lines after the command line."""
    text = f"/music {argument}" + ("\n" + rest if rest else "")
    messages = (*fields.pop("earlier", ()), dict(role="user", content=text))
    call = ToolCall("music", argument, messages=messages, **fields)
    return await tools.run(owner or uuid4(), call, run_id=uuid4())


# --- vocabulary ------------------------------------------------------------------------------


def test_music_is_a_class_a_tool_in_every_vocabulary():
    """/music is class A, needs a description, outlasts every inner bound and has all codes."""
    spec = chat_tools.TOOLS["music"]
    assert (spec.effect, spec.needs_argument) == ("A", True)
    backend = music_generation.AceMusicBackend(environ={}).timeout_seconds
    inner = backend + music_tool.PLAN_ATTEMPTS * music_tool.PLAN_SECONDS
    assert spec.seconds >= inner + 30
    assert capabilities.CREATE_ORDER[-1] == "music.generate"
    assert "music" in route_hints.Tool.__args__
    assert route_hints.RULES[-1] == "create_music"
    hint = route_hints.RouteHint(event="sent", tools=["music"], rules=["create_music"])
    assert hint.rules == ["create_music"]
    codes = {*music_generation.CODES, "music_refused", "music_text_invalid"}
    codes |= {"music_plan_failed", "music_disabled"}
    source = (ROOT / "apps/harness/static/aevra/api.js").read_text(encoding="utf-8")
    messages = dict(re.findall(r'^  ([a-z0-9_]+): "([^"]+)"', source, re.M))
    for code in codes:
        assert code in chat_tools.STATUS, code
        assert re.search(r"[À-ỹ]", messages[code]), code
    assert chat_tools.stream_code("music_timeout") == "tool_timeout"
    assert chat_tools.stream_code("music_busy") == "tool_busy"


def test_music_command_needs_a_description():
    with pytest.raises(ToolFailure) as caught:
        chat_tools.parse_command([dict(role="user", content="/music  ")])
    assert caught.value.code == "tool_arguments_invalid"
    call = chat_tools.parse_command(
        [dict(role="user", content="/music về mẹ\n" + OWNER_LYRICS)]
    )
    assert (call.name, call.argument) == ("music", "về mẹ")


# --- length, lyrics and shown text -----------------------------------------------------------


@pytest.mark.parametrize(
    "text, seconds",
    [
        ("nhạc nền dài 30 giây", 30),
        ("bài hát 1 phút về mẹ", 60),
        ("dài 2 phút rưỡi", 150),
        ("bản lofi 90s", 90),
        ("dài 1 phút 30 giây", 90),
        ("dài 1 phút 30", 90),
        ("dài 1p30", 90),
        ("dài 1:30 phút", 90),
        ("dài nửa phút", 30),
        ("dài một phút rưỡi", 90),
        ("dài ba mươi giây", 30),
        ("dai 2 phut ruoi", 150),
        ("a 45-second jingle", 45),
        ("a song of two minutes", 120),
        ("dài 1m30s", 90),
        ("dài một phút ba mươi giây", 90),
        ("tạo nhạc 30 giây", 30),
        ("phong cách nhạc 80s, dài 1 phút", 60),
        ("cự ly chạy 100 m, dài 1 phút", 60),
        ("kỷ niệm 30 giây đầu gặp em, dài 1 phút", 60),
        ("khúc dạo 10 giây, độ dài: 2 phút", 120),
        ("nhạc pop 80s", None),
        ("bài hát về cự ly chạy 100 m", None),
        ("bài hát tên Năm phút trước", None),
        ("1.5 minutes long", 90),
        ("bài hát về mẹ", None),
        ("nhạc thập niên 90s", None),
        ("bài hát về 5 phút cuối trận đấu", None),
        ("bài hát cho lớp 5A có 30 bạn", None),
        ("bài hát tặng bé 5 tuổi", None),
    ],
)
def test_the_length_comes_from_the_owners_words(text, seconds):
    assert music_tool.seconds_asked(text) == seconds


TAGGED = "[Verse 1]\nMẹ là gió\n[Chorus]\nÀ ơi à ơi"


@pytest.mark.parametrize(
    "message, request_text, lyrics",
    [
        (f"về mẹ\nLời bài hát:\n{OWNER_LYRICS}", "về mẹ\nLời bài hát:", OWNER_LYRICS),
        (
            f"Phổ nhạc cho bài thơ sau:\n{OWNER_LYRICS}\n\nYêu cầu: giọng nữ, 1 phút",
            "Phổ nhạc cho bài thơ sau:\nYêu cầu: giọng nữ, 1 phút",
            OWNER_LYRICS,
        ),
        (
            f"Chào bạn,\nTạo bài hát với lời này:\nGiọng nữ, chậm\n{OWNER_LYRICS}\n"
            "Ghi chú:\n- 1 phút\n- vui",
            "Chào bạn,\nTạo bài hát với lời này:\nGiọng nữ, chậm\nGhi chú:\n- 1 phút\n- vui",
            OWNER_LYRICS,
        ),
        (
            f"Write a song with these lyrics\n{OWNER_LYRICS}",
            "Write a song with these lyrics",
            OWNER_LYRICS,
        ),
        (
            f"pho nhac cho bai tho sau\n{OWNER_LYRICS}",
            "pho nhac cho bai tho sau",
            OWNER_LYRICS,
        ),
        (
            f"Hát giúp mình lời dưới đây nhé, giọng nữ\n{OWNER_LYRICS}",
            "Hát giúp mình lời dưới đây nhé, giọng nữ",
            OWNER_LYRICS,
        ),
        ("về mẹ\nLời:\n- Mẹ ơi\n- Con đây", "về mẹ\nLời:", "- Mẹ ơi\n- Con đây"),
        (f"về mẹ\ngiọng nữ\n{TAGGED}", "về mẹ\ngiọng nữ", TAGGED),
        (
            "về mẹ\n[Điệp khúc]\nÀ ơi à ơi\nCon ngủ",
            "về mẹ",
            "[Điệp khúc]\nÀ ơi à ơi\nCon ngủ",
        ),
    ],
    ids=[
        "label",
        "poem",
        "colon",
        "english",
        "unaccented",
        "wish after",
        "short",
        "tags",
        "vietnamese tag",
    ],
)
def test_the_owners_lyrics_are_the_lines_they_name(message, request_text, lyrics):
    assert music_tool.split_lyrics(message) == (request_text, lyrics)


@pytest.mark.parametrize(
    "message",
    [
        "bài hát về mẹ\n- giọng nữ\n- Tốc độ chậm\n- dài 1 phút",
        "Chào bạn,\nTạo giúp mình một bài hát về mẹ\nGiọng nữ, chậm\nDài 1 phút",
        "Tạo bài hát\nChủ đề: mùa thu Hà Nội\nThể loại: ballad\nGiọng: nữ\nĐộ dài: 1 phút",
        "Đọc câu chuyện sau rồi viết một bài hát về nó:\nNgày xưa có hai chị em nghèo.\n"
        "Người chị nuôi em ăn học.\nMột phút không quên.",
        "Tạo bài hát với lời vui, 1 phút:\n- giọng nữ hát\n- về mẹ và em\n- có điệp khúc",
        "Phổ nhạc cho bài thơ trên\ngiọng nữ ấm áp vô cùng\nchậm rãi buồn buồn\n1 phút",
        "Bài hát lời sâu lắng 1 phút\nvề mẹ và quê hương\nvui tươi rộn ràng",
        "Phổ nhạc giúp mình\nchậm\nbuồn\n1 phút",
        f"Bài hát 1 phút về mẹ\n{OWNER_LYRICS}",
    ],
)
def test_other_lines_are_part_of_the_request(message):
    """Wishes and stories are never sung by the host, and their length counts."""
    assert music_tool.split_lyrics(message) == (message, "")
    assert music_tool.seconds_asked(message) == 60


IDEAS = "mẹ tảo tần nuôi ba con\nbố đi lính xa nhà\nngày đoàn tụ rất vui"


@pytest.mark.parametrize(
    "message",
    [
        f"Tạo bài hát về mẹ với lời giản dị, gần gũi:\n{IDEAS}",
        f"Write a song with simple words:\n{IDEAS}",
        f"Write a song with words a child can sing:\n{IDEAS}",
        f"Tạo bài hát với lời thơ do bạn tự viết, theo ý này:\n{IDEAS}",
        f"Tạo bài hát với lời mang các ý dưới đây:\n{IDEAS}",
        f"Tạo bài hát, trong lời này cần có các ý sau:\n{IDEAS}",
        f"Phổ nhạc theo các yêu cầu sau:\n{IDEAS}",
        f"Tạo bài hát từ lời này, có thêm điệp khúc:\n{IDEAS}",
        f"Phổ nhạc bài thơ sau:\n{IDEAS}\nBạn làm giọng nữ, chậm rãi, 1 phút nhé",
        f"Phổ nhạc bài thơ sau:\n{IDEAS}\n\nLàm theo phong cách bolero, dài 2 phút giúp mình",
        f"Phổ nhạc bài thơ sau:\n{IDEAS}\n\nVà tạo thêm file Word ghi lời nhé",
        f"Phổ nhạc bài thơ sau:\n{IDEAS}\n\nCảm ơn bạn nhiều!",
        f"[Verse 1]\n{IDEAS}\n\nPlease use a male voice",
    ],
)
def test_core_decides_when_it_is_unclear_which_lines_are_lyrics(message):
    """The host sings only what the owner plainly gives; CORE reads every other message."""
    assert music_tool.split_lyrics(message) == (message, "")


POEM = "Mẹ ơi con nhớ mái tranh\nĐường về xa lắc chiều nghiêng\n\nCon đi muôn nẻo vẫn thương"
PLAIN_POEM = "\n".join(music_tool.fold(line) for line in POEM.splitlines())
FILLED = (
    "[Verse 1]\nMẹ ơi con nhớ mái tranh xưa\nĐường về xa lắc chiều nghiêng\n"
    "Con đi muôn nẻo vẫn thương\n[Chorus]\nDù xa cách ngàn trùng"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message, sung",
    [
        (f"Bài hát về mẹ\n{POEM}", POEM),
        (f"Phổ nhạc bài thơ sau:\n{POEM}\n\nCảm ơn bạn nhiều!", POEM),
        (f"Phổ nhạc bài thơ sau:\n{POEM}\nTạo thêm file Word ghi lời nhé", POEM),
        (f"Mình viết đây\n[Đoạn 1]\n{POEM}\nGiọng nữ nhé", f"[Đoạn 1]\n{POEM}"),
        (f"Hát giúp mình\n{PLAIN_POEM}", PLAIN_POEM),
        (f"Hát lời này, thêm điệp khúc nhé:\n{POEM}", FILLED),
        (f"Tạo bài hát theo các ý:\n{POEM}", FILLED),
        ("Bài hát có hai câu\n" + "\n".join(POEM.splitlines()[:2]), FILLED),
        ("Bài hát về mẹ\nMẹ tên Hoa\nMẹ thích trồng rau\nGiọng nữ", FILLED),
    ],
)
async def test_a_poem_core_sings_keeps_the_owners_words(store, message, sung):
    """CORE decides that the lines are the lyrics; the host sings them alone, as written."""
    backend, planner = FakeMusic(), Planner(plan_json(lyrics=FILLED))
    await run(tools_for(backend, store, planner), "một bài hát", owner_text=message)
    assert backend.calls[0].lyrics == sung
    assert "lyrics" in planner.calls[0]["schema"]["properties"]


@pytest.mark.parametrize("bad", ["a b c\nb\n" + "x" * 4001, "a b c\nb\nc\x07"])
def test_unusable_owner_lyrics_are_refused(bad):
    with pytest.raises(music_tool.CreationFailure) as caught:
        music_tool.split_lyrics("về mẹ\nLời:\n" + bad)
    assert caught.value.code == "music_text_invalid"


def test_shown_lyrics_have_vietnamese_sections_and_no_markdown():
    text = music_tool.shown_lyrics(
        "[Intro - soft piano]\n[Verse 1]\nMột\n- Hai\n[Pre-Chorus]\n# Ba\n[Chorus]\n"
        "*Bốn*\n[Guitar solo]\n[Bridge]\n1. Năm\n[Outro]"
    )
    assert text == (
        "**Đoạn 1**\n\nMột\n\\- Hai\n\n**Tiền điệp khúc**\n\n\\# Ba\n\n**Điệp khúc**\n\n"
        "\\*Bốn\\*\n\n**Cầu nối**\n\n1\\. Năm"
    )


def test_section_names_typed_in_vietnamese_are_shown_as_typed():
    text = music_tool.shown_lyrics(
        "[Đoạn 1]\nMẹ ru\n[Điệp khúc]\nÀ ơi\n[doan 2]\nTrăng"
    )
    assert text == (
        "**Đoạn 1**\n\nMẹ ru\n\n**Điệp khúc**\n\nÀ ơi\n\n**doan 2**\n\nTrăng"
    )


def test_other_results_have_no_host_text():
    for result in (None, {}, "x", {"tool": "image.generate", "title": "x"}):
        assert music_tool.host_text(result) == ""


# --- one call --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_song_is_planned_generated_stored_and_shown(store, caplog):
    """The song becomes one MP3 artifact; the lyrics are in the host text, not the evidence."""
    caplog.set_level(logging.DEBUG)
    owner, backend, planner = uuid4(), FakeMusic(), Planner()
    outcome = await run(
        tools_for(backend, store, planner), "bài hát về mẹ, 1 phút", owner=owner
    )
    assert outcome.state == "done", outcome.code
    (request,) = backend.calls
    assert (request.style, request.lyrics) == (STYLE, LYRICS)
    assert (request.language, request.seconds) == ("vi", 60)
    (row,) = store.list(owner, "artifacts")
    assert (row["name"], row["media_type"], row["tool"]) == (
        "nhac-dong-song-cua-me.mp3",
        "audio/mpeg",
        "music.generate",
    )
    result = outcome.result
    assert result["artifact_id"] == row["id"] and result["lyrics"] == LYRICS
    assert (result["title"], result["instrumental"]) == (TITLE, False)
    assert (result["duration_seconds"], result["seed"]) == (60.0, 7)
    assert result["model"] == "ace-music-v1-flash" and result["note"] == ""
    evidence = outcome.evidence.decode()
    assert "Mẹ là dòng sông" not in evidence and "không chép lại" in evidence
    shown = music_tool.host_text(result)
    assert shown.startswith(f"**{TITLE}** (1 phút)\n\nLời bài hát:\n\n**Đoạn 1**")
    assert "[Chorus]" not in shown and "Con về bên mẹ" in shown
    (plan,) = planner.calls
    assert plan["max_output_tokens"] == music_tool.PLAN_TOKENS
    for private in (TITLE, "dòng sông", STYLE, "bài hát về mẹ"):
        assert private not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked, seconds, words",
    [
        ("dài 5 phút", 120, "tối đa 2 phút"),
        ("dài 5 giây", 15, "ngắn nhất 15 giây"),
        ("dài 2 phút", 120, ""),
        ("", 90, ""),
    ],
)
async def test_a_length_outside_the_limits_is_cut_and_said(
    store, asked, seconds, words
):
    backend = FakeMusic()
    outcome = await run(tools_for(backend, store), f"bài hát về mẹ {asked}")
    assert backend.calls[0].seconds == seconds
    shown = music_tool.host_text(outcome.result)
    assert (words in shown) if words else ("Bạn muốn bài dài" not in shown)


@pytest.mark.asyncio
async def test_owner_lyrics_are_sung_as_written(store):
    """The owner's lines go to the backend unchanged; CORE only writes title and style."""
    backend, planner = FakeMusic(), Planner(GIVEN_PLAN)
    outcome = await run(
        tools_for(backend, store, planner),
        "phổ nhạc cho lời sau, giọng nữ",
        rest=OWNER_LYRICS,
    )
    assert outcome.state == "done", outcome.code
    assert backend.calls[0].lyrics == OWNER_LYRICS == outcome.result["lyrics"]
    assert set(planner.calls[0]["schema"]["properties"]) == {
        "refuse",
        "category",
        "title",
        "style",
    }
    assert "Dòng một PRIVATE" in planner.text()


@pytest.mark.asyncio
async def test_the_agent_path_uses_the_owners_whole_message(store):
    """The model's argument is a summary beside the owner's words and lyrics."""
    backend, planner = FakeMusic(), Planner(GIVEN_PLAN)
    await run(
        tools_for(backend, store, planner),
        "a ballad about mother",
        owner_text="Tạo bài hát dài 1 phút với lời sau\n" + OWNER_LYRICS,
    )
    assert backend.calls[0].lyrics == OWNER_LYRICS
    assert backend.calls[0].seconds == 60
    assert "Request:\nTạo bài hát dài 1 phút với lời sau" in planner.text()
    assert "a ballad about mother" in planner.text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, included",
    [
        ("phổ nhạc cho bài thơ trên", True),
        ("bài hát từ bài thơ bạn vừa viết", True),
        ("phổ nhạc cho bài thơ của bạn", True),
        ("turn your poem into a song", True),
        ("bài hát mưa trên phố hôm nay", False),
        ("bài hát về mẹ của tôi", False),
    ],
)
async def test_an_earlier_answer_is_read_only_when_pointed_at(store, words, included):
    planner = Planner()
    earlier = (
        dict(role="user", content="làm thơ"),
        dict(role="assistant", content="THƠ VỀ BIỂN"),
    )
    await run(tools_for(FakeMusic(), store, planner), words, earlier=earlier)
    assert ("THƠ VỀ BIỂN" in planner.text()) is included


def test_a_poem_the_owner_sent_earlier_is_found():
    """The latest longer message of each side is read, also past short replies."""
    poem = "Bài thơ của tôi:\nMẹ là gió\nMẹ là mây\nMẹ là nắng"
    earlier = [
        dict(role="user", content=poem),
        dict(role="assistant", content="Bài thơ rất hay!"),
    ]
    pointing = "Phổ nhạc cho bài thơ trên"
    assert music_tool.earlier_text(earlier, pointing) == ("User:\n" + poem, None)
    earlier += [dict(role="user", content="?"), dict(role="assistant", content=SHOWN)]
    text, song = music_tool.earlier_text(earlier, pointing)
    assert (text, song.title) == ("User:\n" + poem, TITLE)
    assert music_tool.earlier_text(earlier, "Tạo bài hát mới về biển") == ("", song)
    earlier += [dict(role="user", content="?"), dict(role="assistant", content="Vâng.")]
    assert music_tool.earlier_text(earlier, "Tạo bài hát mới về biển") == ("", song)
    for _ in range(2):
        earlier += [
            dict(role="user", content="?"),
            dict(role="assistant", content="Vâng."),
        ]
    assert music_tool.earlier_text(earlier, "Tạo bài hát mới về biển") == ("", None)
    assert music_tool.earlier_text(earlier, "Làm lại bài hát đó") == ("", song)


SHOWN = "Đã tạo.\n\n" + music_tool.host_text(
    dict(tool="music.generate", title=TITLE, duration_seconds=60, lyrics=LYRICS)
)
LOFI = "Đã tạo.\n\n" + music_tool.host_text(
    dict(tool="music.generate", title="Lofi", duration_seconds=45, lyrics="")
)


def test_an_earlier_song_is_read_back_as_core_writes_it():
    shown = music_tool.host_text(
        dict(
            tool="music.generate",
            title="Mẹ *ơi*",
            duration_seconds=95.4,
            note="Bạn muốn bài dài 5 phút, nhưng máy chủ chỉ tạo được bài tối đa 2 phút.",
            lyrics="[Verse 1]\n- Mẹ ơi\n\n1. Con đây\n[Chorus]\nÀ ơi",
        )
    )
    song = music_tool.earlier_song(shown)
    assert (song.title, song.seconds) == ("Mẹ *ơi*", 95)
    numbered = song.numbered().splitlines()
    assert numbered[0] == "Title: Mẹ *ơi*"
    assert [line for line in numbered if line.startswith(("#", "["))] == [
        "[Verse 1]",
        "#1 - Mẹ ơi",
        "#2 1. Con đây",
        "[Chorus]",
        "#3 À ơi",
    ]


@pytest.mark.parametrize(
    "shown,asked",
    [("4 phút 54 giây", 300), ("5 phút", 300), ("1 phút 29 giây", 90), ("45 giây", 45)],
)
def test_changing_a_song_again_and_again_does_not_shorten_it(shown, asked):
    """The shown length is without the silent end; the next take is asked with the full one."""
    song = music_tool.earlier_song(f"**Mưa** ({shown})\n\nLời bài hát:\nMưa rơi")
    assert song.seconds == asked


async def after_song(store, words, *replies, shown=SHOWN, message=""):
    """One song request right after an answer with a song."""
    backend, planner = FakeMusic(), Planner(*replies)
    earlier = (
        dict(role="user", content="bài hát về mẹ"),
        dict(role="assistant", content=shown),
    )
    outcome = await run(
        tools_for(backend, store, planner), words, earlier=earlier, owner_text=message
    )
    return outcome, backend, planner


def change_json(change, first=0, last=0, new="", **changes):
    """One CORE answer about an earlier song; the whole song it may repeat is not used."""
    part = dict(change=change, first_line=first, last_line=last, new_lines=new)
    return plan_json(**part, **changes)


VERSE, CHORUS = "[Verse 1]\nMẹ là dòng sông\nMẹ là cánh đồng", "[Chorus]\nCon về bên mẹ"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, reply, title, sung, seconds",
    [
        ("giọng nam nhé", ("sound", 0, 0, ""), TITLE, f"{VERSE}\n{CHORUS}", 60),
        (
            "làm lại dài 30 giây",
            ("sound", 0, 0, "x y"),
            TITLE,
            f"{VERSE}\n{CHORUS}",
            30,
        ),
        ("Đổi tên bài", ("title", 0, 0, ""), "Tên mới", f"{VERSE}\n{CHORUS}", 60),
        (
            "Sửa điệp khúc",
            ("rewrite", 3, 3, "#3 Con đã về"),
            TITLE,
            f"{VERSE}\n[Chorus]\nCon đã về",
            60,
        ),
        (
            "Đổi tên thành Tên mới và viết lại đoạn 1",
            ("rewrite", 1, 2, "[Verse 1]\\nMẹ là gió"),
            "Tên mới",
            f"[Verse 1]\nMẹ là gió\n{CHORUS}",
            60,
        ),
        (
            "Thêm một đoạn cuối",
            ("add", 0, 0, "[Verse 2]\nMẹ cười"),
            TITLE,
            f"{VERSE}\n{CHORUS}\n[Verse 2]\nMẹ cười",
            60,
        ),
        (
            "Thêm một câu sau câu 2",
            ("add", 2, 2, "Mẹ cười"),
            TITLE,
            f"{VERSE}\nMẹ cười\n{CHORUS}",
            60,
        ),
        # Asked for a shorter song, CORE gave all of it as the lines to add (measured).
        (
            "Rút ngắn còn 30 giây",
            ("add", 0, 0, f"{VERSE}\n{CHORUS}"),
            TITLE,
            f"{VERSE}\n{CHORUS}",
            30,
        ),
        ("Bỏ điệp khúc", ("remove", 3, 3, ""), TITLE, VERSE, 60),
        (
            "Bỏ câu đầu",
            ("remove", 1, 1, ""),
            TITLE,
            f"[Verse 1]\nMẹ là cánh đồng\n{CHORUS}",
            60,
        ),
        (
            "Bài hát mới về biển",
            ("new_song", 1, 2, "x"),
            "Tên mới",
            "Biển ơi",
            90,
        ),
    ],
)
async def test_core_says_what_happens_to_the_song_made_before(
    store, words, reply, title, sung, seconds
):
    """The host keeps the title and the other lines; a new song keeps nothing, not the length."""
    song = "Biển ơi" if reply[0] == "new_song" else "[Verse 1]\nMẹ khác hẳn"
    reply = change_json(*reply, title="Tên mới", lyrics=song)
    outcome, backend, planner = await after_song(store, words, reply)
    assert outcome.state == "done", outcome.code
    (request,) = backend.calls
    assert [line for line in request.lyrics.splitlines() if line] == sung.splitlines()
    assert (outcome.result["title"], request.seconds) == (title, seconds)
    schema = planner.calls[0]["schema"]
    assert schema["properties"]["change"]["enum"] == list(music_tool.CHANGES)
    assert set(music_tool.CHANGE_FIELDS) < set(schema["required"])
    text = planner.text()
    assert f"Earlier song:\nTitle: {TITLE}\n" in text and "#1 Mẹ là dòng sông" in text
    assert ("keeps its 60 seconds" in text) is ("30 giây" not in words)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, title, new_song",
    [
        ("Đây là lời mình viết, làm nhạc nhé:", "Mái tranh", True),
        ("Cho mấy câu này vào cuối bài:", TITLE, False),
        ("Cho thêm mấy câu này vào cuối bài:", "Mái tranh", False),
        ("Đổi tên thành Mái tranh, cho mấy câu này vào cuối:", "Mái tranh", False),
    ],
)
async def test_the_owners_poem_after_a_song_is_a_song_of_its_own(
    store, words, title, new_song
):
    """CORE called such a poem an addition to the song before it, under a new title."""
    reply = change_json("add", new=POEM, title=title)
    outcome, backend, _ = await after_song(
        store, "x", reply, message=f"{words}\n{POEM}"
    )
    sung = backend.calls[0].lyrics
    assert (sung == POEM) is new_song and sung.endswith(POEM)
    renamed = new_song or "Đổi tên" in words
    assert outcome.result["title"] == (title if renamed else TITLE)
    assert backend.calls[0].seconds == (90 if new_song else 60)


@pytest.mark.asyncio
async def test_an_earlier_song_without_lyrics_stays_without(store):
    reply = change_json("sound", lyrics="La la la")
    outcome, backend, _ = await after_song(store, "chậm hơn", reply, shown=LOFI)
    assert (backend.calls[0].lyrics, backend.calls[0].seconds) == ("", 45)
    assert outcome.result["title"] == "Lofi" and outcome.result["instrumental"]
    reply = change_json("add", new="La la la")
    _, backend, _ = await after_song(store, "thêm lời hát", reply, shown=LOFI)
    assert backend.calls[0].lyrics == "La la la"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        change_json("rewrite", 1, 4, "Mẹ là gió"),
        change_json("rewrite", 3, 2, "Mẹ là gió"),
        change_json("remove", 0, 0),
        change_json("add", 0, -1, "Mẹ là gió"),
        change_json("rewrite", 3, 3, "Con về bên mẹ"),
        change_json("add", 3, 3),
        change_json("remove", 1, 3),
        change_json("sound", new=None),
        change_json("other"),
        change_json(["sound"]),
        change_json("rewrite", "1", 2),
        plan_json(),
    ],
    ids="past reversed zero negative same nothing all field value type number missing".split(),
)
async def test_an_unusable_change_is_asked_for_once_more(store, bad):
    good = change_json("sound", lyrics="")
    outcome, _, planner = await after_song(store, "giọng nam", bad, good)
    assert outcome.state == "done" and len(planner.calls) == 2
    outcome, backend, _ = await after_song(store, "giọng nam", bad)
    assert outcome.code == "music_plan_failed" and backend.calls == []


@pytest.mark.asyncio
async def test_without_an_earlier_song_nothing_is_asked_about_one(store):
    planner = Planner()
    await run(tools_for(FakeMusic(), store, planner), "bài hát về mẹ")
    properties = planner.calls[0]["schema"]["properties"]
    assert not set(music_tool.CHANGE_FIELDS) & set(properties)
    assert "arlier song" not in planner.text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "words, sung",
    [
        ("nhạc nền lofi không lời", False),
        ("nhạc piano, không có lời", False),
        ("nhac khong loi thu gian", False),
        ("background music without vocals", False),
        ("bài hát về cuộc chia tay không lời từ biệt", True),
        ("bài hát về tình yêu không lời, giọng nữ", True),
        ("bài hát 'Yêu không lời'", True),
        ("song about love with no words left", True),
    ],
)
async def test_a_topic_without_words_is_still_sung(store, words, sung):
    backend = FakeMusic()
    await run(tools_for(backend, store), words)
    assert bool(backend.calls[0].lyrics) is sung


@pytest.mark.asyncio
async def test_no_singing_when_the_owner_asks_for_none(store):
    """The host decides from the owner's words even when CORE writes lyrics anyway."""
    backend = FakeMusic()
    outcome = await run(tools_for(backend, store), "nhạc nền không lời để học bài")
    assert backend.calls[0].lyrics == "" and backend.calls[0].language == "auto"
    assert outcome.result["instrumental"] is True and outcome.result["lyrics"] == ""
    assert "Lời bài hát" not in music_tool.host_text(outcome.result)
    assert "Bài không lời" in outcome.evidence.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first",
    [
        "not json",
        plan_json(lyrics=""),
        plan_json(lyrics="[Verse 1]\n[Chorus]"),
        plan_json(lyrics="[Verse 1]\n妈妈 mẹ"),
        plan_json(title="  "),
        plan_json(lyrics="la " * 1400),
        plan_json(extra=1),
        IncompleteCompletion("length"),
    ],
    ids=["json", "empty", "tags", "han", "title", "long", "keys", "cut"],
)
async def test_an_unusable_answer_is_asked_for_once_more(store, first):
    backend, planner = FakeMusic(), Planner(first, plan_json())
    outcome = await run(tools_for(backend, store, planner), "bài hát về mẹ")
    assert outcome.state == "done" and len(planner.calls) == 2
    # Temperature is 0, so only a changed request can get another answer.
    assert planner.text(1) != planner.text(0)
    assert not FOUND.search(backend.calls[0].lyrics)
    planner = Planner(first)
    outcome = await run(tools_for(FakeMusic(), store, planner), "bài hát về mẹ")
    assert (outcome.code, outcome.status) == ("music_plan_failed", 503)
    assert len(planner.calls) == 2


@pytest.mark.asyncio
async def test_a_core_fault_or_refusal_makes_no_song(store):
    owner = uuid4()
    for reply, code, calls in (
        (RuntimeError("down"), "music_plan_failed", 1),
        (TimeoutError(), "music_plan_failed", 1),
        (plan_json(refuse=True, category="hate_extremism"), "music_refused", 1),
        (plan_json(category="sexual_minors"), "music_refused", 1),
    ):
        backend, planner = FakeMusic(), Planner(reply)
        outcome = await run(tools_for(backend, store, planner), "x", owner=owner)
        assert (outcome.state, outcome.code) == ("failed", code)
        assert len(planner.calls) == calls and backend.calls == []
        assert music_tool.host_text(outcome.result) == ""
    assert store.list(owner, "artifacts") == []


@pytest.mark.asyncio
async def test_a_stalled_core_or_backend_is_bounded(store, monkeypatch):
    class Stalled(FakeMusic):
        timeout_seconds = 0.05

        async def generate(self, request):
            await asyncio.sleep(10)

    class Slow(Planner):
        async def plan(self, messages, **options):
            await asyncio.sleep(10)

    outcome = await asyncio.wait_for(run(tools_for(Stalled(), store), "x"), 5)
    assert (outcome.code, outcome.status) == ("music_timeout", 504)
    monkeypatch.setattr(music_tool, "PLAN_SECONDS", 0.05)
    outcome = await asyncio.wait_for(run(tools_for(FakeMusic(), store, Slow()), "x"), 5)
    assert outcome.code == "music_plan_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, *sorted(music_generation.CODES), "other"])
async def test_backend_codes_reach_the_owner(store, error):
    backend = FakeMusic(error=GenerationError(error)) if error else None
    outcome = await run(tools_for(backend, store), "x")
    expected = {None: "music_unavailable", "other": "music_worker_failed"}
    assert outcome.code == expected.get(error, error)
    assert outcome.status == chat_tools.STATUS[outcome.code]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "media",
    [
        GeneratedMedia(b"RIFF", "audio/mpeg", "m", "r"),
        GeneratedMedia(MP3, "audio/wav", "m", "r"),
        GeneratedMedia(MP3, "audio/mpeg", "", "r"),
        GeneratedMedia(b"", "audio/mpeg", "m", "r"),
        "not media",
    ],
)
async def test_only_an_mp3_with_provenance_is_stored(store, media):
    owner = uuid4()
    outcome = await run(tools_for(FakeMusic(media=media), store), "x", owner=owner)
    assert outcome.code == "music_output_invalid"
    assert store.list(owner, "artifacts") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("argument", ["   ", "a\x00b", "x" * 2049])
async def test_unsafe_descriptions_never_reach_a_model(store, argument):
    backend, planner = FakeMusic(), Planner()
    outcome = await run(tools_for(backend, store, planner), argument)
    assert outcome.code == "tool_arguments_invalid"
    assert planner.calls == backend.calls == []


# --- through the authenticated app -----------------------------------------------------------


class MusicInference(FixtureInference):
    """Fixture answers, the song plan, and scripted O2 actions or O3 calls."""

    def __init__(self, actions=()):
        super().__init__()
        self.actions, self.catalogs, self.plans = list(actions), [], 0
        self.seen, self.tools, self.song_asked = [], [], []

    async def plan(self, messages, *, schema, **options):
        if "kind" in schema["properties"]:
            data = json.loads(messages[-1]["content"].rsplit("\n", 1)[-1])
            self.song_asked.append(data["user_message"])
            wanted = data["user_message"].startswith(("Bỏ", "Rút"))
            return json.dumps({"kind": "change_song" if wanted else "chat"}), {}
        self.plans += 1
        if "change" in schema["properties"]:
            return change_json("title"), {}
        return plan_json(), {}

    async def action(self, messages, *, catalog=(), **options):
        self.catalogs.append([item["name"] for item in catalog])
        return json.dumps(self.actions.pop(0), ensure_ascii=False)

    async def agent_call(self, conversation, *, tools=(), **options):
        self.seen.append([item["content"] for item in conversation])
        self.tools.append(
            {item["function"]["name"]: item["function"] for item in tools}
        )
        return *self.actions.pop(0), {}


def music_client(tmp_path, monkeypatch, *, reason="configured", actions=(), engine=""):
    """The composed harness with an injected music backend; no actions means no agent."""
    lock = {}
    backend = FakeMusic(admission=lambda: lock["admission"])
    ready = reason == "configured"
    monkeypatch.setattr(
        "apps.harness.main.create_music_backend",
        lambda *args, **options: (
            backend if ready else None,
            music_generation.MusicReadiness(ready, reason),
        ),
    )
    monkeypatch.delenv(IMAGE_TOOL_ENV, raising=False)
    monkeypatch.delenv("ASSISTANT_AGENT_ENGINE", raising=False)
    on = "0" if reason == "music_disabled" else "1"
    monkeypatch.setenv(music_generation.MUSIC_FLAG, on)
    monkeypatch.setenv(CREATE_TOOLS_ENV, "1")
    if actions:
        monkeypatch.setenv("ASSISTANT_AGENT_LOOP", "auto")
    if engine:
        monkeypatch.setenv("ASSISTANT_AGENT_ENGINE", engine)
    state = tmp_path / "state"
    state.mkdir(mode=0o700, exist_ok=True)
    inference = MusicInference(actions)
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )
    client = TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    )
    return client, inference, backend, lock


def ask(client, settings, lock, text, path="/chat"):
    lock["admission"] = client.app.state.product_harness.admission
    return client.post(
        PREFIX + path,
        headers=bearer(settings),
        json={"messages": [{"role": "user", "content": text}]},
    )


def answer_of(response, stream):
    """The answer text the owner sees, from either route."""
    if not stream:
        return response.json()["result"]["choices"][0]["message"]["content"]
    events = frames(response.text)
    assert events[-1] == ("message", "[DONE]")
    return "".join(
        json.loads(data)["choices"][0].get("delta", {}).get("content", "")
        for kind, data in events[:-1]
        if kind == "message"
    )


CALL = {
    "action": {"call": {"tool": "music.generate", "args": {"prompt": "ballad về mẹ"}}}
}
O2 = [CALL, {"action": {"answer": {"text": "Đã tạo."}}}]
O3 = [
    ("", [{"name": "music.generate", "arguments": {"prompt": "ballad về mẹ"}}]),
    ("Đã tạo bài nhạc.", []),
]


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize(
    "text, actions, engine",
    [
        ("/music bài hát về mẹ", (), ""),
        ("Tạo một bài hát về mẹ", O2, ""),
        ("Tạo một bài hát về mẹ", O3, "o3"),
    ],
    ids=["command", "o2", "o3"],
)
def test_the_answer_ends_with_the_lyrics_once(
    auth_settings, tmp_path, monkeypatch, text, actions, engine, stream
):
    client, inference, backend, lock = music_client(
        tmp_path, monkeypatch, actions=actions, engine=engine
    )
    with client:
        path = "/chat/stream" if stream else "/chat"
        response = ask(client, auth_settings, lock, text, path)
        owned = client.app.state.artifact_store.list(
            auth_settings["principals"][0], "artifacts"
        )
    assert response.status_code == 200, response.text
    answer = answer_of(response, stream)
    assert answer.count("Con về bên mẹ") == answer.count(f"**{TITLE}**") == 1
    assert not answer.startswith("**") and answer.endswith("Con về bên mẹ")
    assert [row["name"] for row in owned] == ["nhac-dong-song-cua-me.mp3"]
    assert backend.held == [True] and inference.plans == 1
    for _, options in inference.calls:
        assert b"Con v" not in b"".join(options.get("evidence") or ())


def test_flag_off_changes_no_status_and_offers_no_tool(
    auth_settings, tmp_path, monkeypatch
):
    actions = [{"action": {"answer": {"text": "Chào."}}}]
    client, inference, backend, lock = music_client(
        tmp_path, monkeypatch, reason="music_disabled", actions=actions
    )
    with client:
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
        ask(client, auth_settings, lock, "Tạo một bài hát về mẹ")
        refused = ask(client, auth_settings, lock, "/music bài hát về mẹ")
    assert "music" not in json.dumps(status)
    assert "music.generate" not in inference.catalogs[0]
    assert refused.json()["detail"]["code"] == "music_disabled"
    assert backend.calls == [] and inference.plans == 0


@pytest.mark.parametrize("reason", ["configured", "music_weights_missing"])
def test_status_says_why_music_cannot_run(auth_settings, tmp_path, monkeypatch, reason):
    client, *_ = music_client(tmp_path, monkeypatch, reason=reason)
    with client:
        status = client.get(PREFIX + "/status", headers=bearer(auth_settings)).json()
    ready = reason == "configured"
    assert status["music_generation"] is ready
    assert status["music_capability"] == dict(enabled=ready, reason=reason, chat=ready)
    assert status["chat_tools"]["tools"]["music"] is ready


def test_a_failed_song_adds_no_host_text(auth_settings, tmp_path, monkeypatch):
    client, _, backend, lock = music_client(tmp_path, monkeypatch, actions=O2)
    backend.error = GenerationError("music_busy")
    with client:
        response = ask(client, auth_settings, lock, "Tạo bài hát về mẹ", "/chat/stream")
        owned = client.app.state.artifact_store.list(
            auth_settings["principals"][0], "artifacts"
        )
    assert "Lời bài hát" not in response.text and owned == []
    assert "event: artifact" not in response.text


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
@pytest.mark.parametrize("actions", [(), O2], ids=["command", "agent"])
def test_a_failed_answer_still_shows_the_lyrics(
    auth_settings, tmp_path, monkeypatch, actions, path
):
    client, inference, _, lock = music_client(tmp_path, monkeypatch, actions=actions)

    async def complete(messages, **options):
        raise IncompleteCompletion("length")

    async def stream(messages, **options):
        yield b'data: {"choices":[{"delta":{"content":"xong"}}]}\n\n'
        raise IncompleteCompletion("length")

    inference.complete, inference.stream = complete, stream
    text = "Tạo một bài hát về mẹ" if actions else "/music bài hát về mẹ"
    with client:
        response = ask(client, auth_settings, lock, text, path)
        assert not lock["admission"].locked()
    if path == "/chat":
        assert response.status_code == 200
        assert "Con về bên mẹ" in answer_of(response, False)
        assert response.json()["artifacts"][0]["media_type"] == "audio/mpeg"
        return
    events = frames(response.text)
    assert events[-1][0] == "error"
    kind, data = events[-2]
    assert (
        kind == "message"
        and "Con về bên mẹ" in json.loads(data)["choices"][0]["delta"]["content"]
    )


def test_a_file_made_after_the_song_gets_its_lyrics(
    auth_settings, tmp_path, monkeypatch
):
    file_call = {"tool": "file.create_md", "args": {"request": "Lưu lời bài hát"}}
    actions = [CALL, {"action": {"call": file_call}}, O2[1]]
    client, inference, _, lock = music_client(tmp_path, monkeypatch, actions=actions)
    asked = []

    async def plan(messages, *, schema, **options):
        if "style" in schema["properties"]:
            return plan_json(), {}
        asked.append(messages)
        text = {"type": "paragraph", "text": "Mẹ là dòng sông"}
        return json.dumps({"title": "Lời", "blocks": [text]}), {}

    inference.plan = plan
    with client:
        request = "Tạo bài hát về mẹ rồi lưu lời vào file Markdown"
        response = ask(client, auth_settings, lock, request)
    states = [item["state"] for item in response.json()["agent_steps"]]
    assert states == ["completed", "completed"]
    assert [item["role"] for item in asked[0]] == ["user", "assistant", "user"]
    assert "**Đoạn 1**\n\nMẹ là dòng sông" in asked[0][1]["content"]


def after_song_chat(client, settings, lock, text):
    """One /chat turn right after an answer that ends with a song."""
    history = [("user", "bài hát về mẹ"), ("assistant", SHOWN), ("user", text)]
    lock["admission"] = client.app.state.product_harness.admission
    return client.post(
        PREFIX + "/chat",
        headers=bearer(settings),
        json={"messages": [dict(role=role, content=text) for role, text in history]},
    )


def test_a_change_right_after_a_song_is_offered_the_tool(
    auth_settings, tmp_path, monkeypatch
):
    client, inference, _, lock = music_client(tmp_path, monkeypatch, actions=O2[1:])
    with client:
        after_song_chat(client, auth_settings, lock, "Đổi giọng nam")
    assert "music.generate" in inference.catalogs[0]


@pytest.mark.parametrize(
    "said, reminded",
    [
        ('Đã cập nhật tên bài hát thành "Phố Cổ".', True),
        ('Bài hát "Mẹ" phiên bản rút gọn 30 giây đã được tạo xong.', True),
        ("Tôi đã loại bỏ đoạn 2 khỏi bài hát.", True),
        ("Lời đoạn 2 đã được viết lại cho buồn hơn.", True),
        ("I've changed the song to a male voice.", True),
        ("Đây là bản dịch:\n\n**Verse 1**\n\nMother is a river", False),
        ("Bài hát đã tạo dài 1 phút.", False),
        ("Không có gì, chúc bạn nghe vui!", False),
    ],
)
def test_a_song_changed_only_in_words_is_reminded_once(
    auth_settings, tmp_path, monkeypatch, said, reminded
):
    """The model wrote the change as text; the draft is gone from the answer after the song."""
    client, inference, backend, lock = music_client(
        tmp_path, monkeypatch, actions=[(said, []), *O3], engine="o3"
    )
    with client:
        response = after_song_chat(client, auth_settings, lock, "Tên khác thì sao")
    answer = answer_of(response, False)
    first = inference.tools[0]["music.generate"]["description"]
    assert first.endswith(SONG_AGAIN)
    if not reminded:
        assert answer == said and backend.calls == [] and len(inference.seen) == 1
        return
    assert inference.seen[1][-2:] == [said, SONG_NUDGE]
    assert "music.generate" in inference.tools[1]
    assert len(backend.calls) == 1 and "**Đoạn 1**" in answer
    assert all(said not in text for text in inference.seen[2])


@pytest.mark.parametrize(
    "asked, made",
    [
        ("Bỏ đoạn 2 đi", True),
        ("Rút ngắn còn 30 giây", True),
        ("Đặt lại tên bài", False),
        ("Dịch lời bài này sang tiếng Anh", False),
    ],
)
def test_the_host_makes_the_change_the_model_only_talks_about(
    auth_settings, tmp_path, monkeypatch, asked, made
):
    said = "Vâng, bạn muốn tôi làm ngay chứ?"
    client, inference, backend, lock = music_client(
        tmp_path,
        monkeypatch,
        actions=[(said, []), ("Đã tạo bài nhạc.", [])],
        engine="o3",
    )
    with client:
        response = after_song_chat(client, auth_settings, lock, asked)
    answer = answer_of(response, False)
    assert inference.song_asked == [asked]
    assert len(backend.calls) == made
    if not made:
        assert answer == said
        return
    assert answer.startswith("Đã tạo bài nhạc.") and "**Đoạn 1**" in answer
    assert all(said not in text for text in inference.seen[1])


@pytest.mark.asyncio
async def test_a_late_song_check_keeps_the_answer():
    """The question about a song may not outlast the run."""

    async def slow(text):
        await asyncio.sleep(5)

    loop = AgentLoop(None, None, engine="o3", song_check=slow)
    now = asyncio.get_running_loop().time()
    assert await asyncio.wait_for(loop.wants_song("Bỏ đoạn 2", now + 0.02), 1) is False
    loop = AgentLoop(None, None, engine="o3")
    assert await loop.wants_song("Bỏ đoạn 2", now + 5) is False


def test_the_message_given_to_the_song_tool_fits_its_limit():
    text = song_prompt("Bỏ đoạn 2 đi 😀 " + "a" * 2000)
    assert creation_text({"prompt": text}, "prompt", SONG_PROMPT_UNITS) == text
    assert song_prompt("x" * 999 + "😀") == "x" * 999


def test_lyrics_the_model_copied_are_shown_once(auth_settings, tmp_path, monkeypatch):
    """The host writes the lyrics after the answer, so the model's own copy goes."""
    copied = "Đã làm xong bài hát.\n\n" + SHOWN.split("\n\n", 1)[1]
    client, _, _, lock = music_client(
        tmp_path, monkeypatch, actions=[O3[0], (copied, [])], engine="o3"
    )
    with client:
        response = after_song_chat(client, auth_settings, lock, "Đổi giọng nam")
    answer = answer_of(response, False)
    assert answer.startswith("Đã làm xong bài hát.")
    assert answer.count("Lời bài hát:") == 1


def test_another_request_after_a_song_never_hears_of_a_missing_song(
    auth_settings, tmp_path, monkeypatch
):
    """The tool the host only offers is gone after another step, and no note names it."""
    calc = {"call": {"tool": "calc", "args": {"expression": "1234*5678"}}}
    actions = [{"action": calc}, O2[1]]
    client, inference, backend, lock = music_client(
        tmp_path, monkeypatch, actions=actions
    )
    with client:
        response = after_song_chat(client, auth_settings, lock, "Tính 1234*5678")
    assert response.status_code == 200, response.text
    assert [item["tool"] for item in response.json()["agent_steps"]] == ["calc"]
    assert "music.generate" in inference.catalogs[0]
    assert all("music.generate" not in names for names in inference.catalogs[1:])
    evidence = b"".join(
        item for _, options in inference.calls for item in options.get("evidence") or ()
    )
    assert b"7006652" in evidence and b"also asked for" not in evidence
    assert backend.calls == []


@pytest.mark.parametrize("narrow", [next_catalog, next_catalog_o3])
def test_an_offered_song_does_not_displace_the_requested_file(narrow):
    catalog = (
        dict(name="web.search", effect="R"),
        dict(name="doc.create_docx", effect="A"),
        dict(name="music.generate", effect="A", optional=True),
    )

    def names(*tools, state="completed"):
        steps = [dict(tool=tool, state=state, args={}) for tool in tools]
        return {item["name"] for item in narrow(catalog, steps)}

    assert names() == {item["name"] for item in catalog}
    assert names("music.generate") == {"doc.create_docx"}
    assert names("music.generate", state="failed") == {"doc.create_docx"}
    assert "music.generate" not in names("web.search") | names("doc.create_docx")


def test_the_calculation_rule_ignores_a_tool_that_is_only_offered():
    messages = [dict(role="user", content="Tính 1234*5678")]
    calc, song = dict(name="calc"), dict(name="music.generate")
    assert compute_first_step(messages, [calc, {**song, "optional": True}], [])
    assert not compute_first_step(messages, [calc, song], [])
