"""Exercise /music and music.generate with fake CORE and music backends; no model runs (ADR-233)."""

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
from apps.harness.inference import IncompleteCompletion
from apps.harness.main import compose
from src.application.ports.media_generation import GeneratedMedia, GenerationError
from src.application.services import capabilities
from src.application.services.plan_script import FOUND
from src.application.services.tool_registry import CREATE_TOOLS_ENV, IMAGE_TOOL_ENV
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


def test_three_lines_after_the_request_are_the_owners_lyrics():
    split = music_tool.split_lyrics
    assert split("về mẹ\n" + OWNER_LYRICS) == ("về mẹ", OWNER_LYRICS)
    assert split("về mẹ\nLời bài hát:\n" + OWNER_LYRICS) == ("về mẹ", OWNER_LYRICS)
    two = "về mẹ\ngiọng nữ\nvui"
    assert split(two) == (two, "")
    for bad in ("a\nb\n" + "x" * 4001, "a\nb\nc\x07"):
        with pytest.raises(music_tool.CreationFailure) as caught:
            split("về mẹ\n" + bad)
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
        tools_for(backend, store, planner), "ballad về mẹ", rest=OWNER_LYRICS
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
    [("phổ nhạc cho bài thơ trên", True), ("bài hát mưa trên phố hôm nay", False)],
)
async def test_an_earlier_answer_is_read_only_when_pointed_at(store, words, included):
    planner = Planner()
    earlier = (
        dict(role="user", content="làm thơ"),
        dict(role="assistant", content="THƠ VỀ BIỂN"),
    )
    await run(tools_for(FakeMusic(), store, planner), words, earlier=earlier)
    assert ("THƠ VỀ BIỂN" in planner.text()) is included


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

    async def plan(self, messages, *, schema, **options):
        self.plans += 1
        return plan_json(), {}

    async def action(self, messages, *, catalog=(), **options):
        self.catalogs.append([item["name"] for item in catalog])
        return json.dumps(self.actions.pop(0), ensure_ascii=False)

    async def agent_call(self, conversation, **options):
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
