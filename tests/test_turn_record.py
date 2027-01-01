"""One attempt of a turn: replay, effects made once, and CORE that goes away (ADR-259)."""

import asyncio
import contextlib
import json
from contextlib import asynccontextmanager
from datetime import datetime
from functools import partial
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from apps.api.services import llama_gateway
from apps.harness import core_pool, inference
from apps.harness.core_pool import CHAT, COUNT, CoreTransport
from src.application.services import turn_record
from src.application.services.turn_record import RECORD, RecordedFailure, TurnRecord
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.turn_store import TurnStore, TurnStoreError

OWNER = uuid4()
STOPPED = {"finish_reason": "stop", "message": {"content": "Chào bạn."}}


@pytest.fixture
def kept(tmp_path):
    """The two stores and one turn id."""
    store = TurnStore(tmp_path / "state-turns", reserve_bytes=0)
    artifacts = ArtifactStore(tmp_path / "files")
    yield SimpleNamespace(store=store, artifacts=artifacts, turn=str(uuid4()))
    store.close()
    artifacts.close()


@asynccontextmanager
async def attempt(kept, **options):
    """Run one attempt of the turn, the first or the next one."""
    there = any(row.turn_id == kept.turn for row in kept.store.turns())
    if there:
        record = await TurnRecord.load(
            kept.store, OWNER, kept.turn, artifacts=kept.artifacts
        )
    else:
        record = await TurnRecord.create(
            kept.store, OWNER, kept.turn, artifacts=kept.artifacts, **options
        )
    await record.start()
    token = RECORD.set(record)
    try:
        yield record
    finally:
        RECORD.reset(token)
        await record.close()


def stored(kept, run_id, name="a.docx"):
    """One made file, as a tool stores it."""
    return kept.artifacts.put(
        OWNER, b"PK", name=name, kind="artifacts", source="tool", run_id=run_id
    )


def tool(kept, ran, name="a.docx"):
    """A tool that makes one file."""

    async def run():
        ran.append(name)
        return [stored(kept, turn_record.run_id(), name)["id"]]

    return run


def made(kept, ran, argument="bài", name="a.docx"):
    return turn_record.effect("docx", argument, tool(kept, ran, name), files=list)


def files(kept):
    return sorted(row["name"] for row in kept.artifacts.list(OWNER, "artifacts"))


class Core(httpx.AsyncBaseTransport):
    """A made CORE that answers, or breaks as ``broken`` says."""

    def __init__(self, item=STOPPED):
        self.item, self.asked, self.broken = item, [], None

    async def handle_async_request(self, request):
        if request.url.path == COUNT:
            return httpx.Response(200, json={"input_tokens": 10})
        self.asked.append(request.url.path)
        if self.broken is not None:
            return self.broken(request)
        return httpx.Response(
            200, json={"choices": [self.item], "n": len(self.asked)}, request=request
        )


async def ask(pool, text="Xin chào", max_tokens=50, **more):
    """One model call."""
    async with httpx.AsyncClient(base_url="http://core.test", transport=pool) as client:
        body = {"messages": [{"role": "user", "content": text}], **more}
        return await client.post(CHAT, json={**body, "max_tokens": max_tokens})


def broken_by(error):
    def fail(request):
        raise error("gone", request=request)

    return fail


class Cut(httpx.AsyncByteStream):
    """A reply whose connection breaks after the first part."""

    async def __aiter__(self):
        yield b'{"choices":['
        raise httpx.ReadError("gone")


# --- without a record ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_a_record_every_door_only_runs_what_is_behind_it():
    outcome, error = object(), ValueError("as it was")

    async def run():
        return outcome

    async def fail():
        raise error

    for door in (turn_record.read, turn_record.effect):
        assert await door("x", object(), run) is outcome
        with pytest.raises(ValueError) as caught:
            await door("x", object(), fail)
        assert caught.value is error
    now = datetime(2027, 1, 1)
    assert turn_record.turn_time(lambda: now) is now
    assert turn_record.once("x", lambda: outcome) is outcome
    assert turn_record.run_id() != turn_record.run_id()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadError])
async def test_without_a_record_a_lost_core_fails_as_before(error):
    core = Core()
    core.broken = broken_by(error)
    with pytest.raises(error):
        await ask(CoreTransport(inner=core))
    core.broken = lambda request: httpx.Response(503, json={"error": "loading"})
    reply = await ask(CoreTransport(inner=core))
    assert reply.status_code == 503 and reply.json() == {"error": "loading"}


# --- CORE ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reply_is_given_again_without_asking_core(kept):
    core = Core()
    pool = CoreTransport(inner=core)
    async with attempt(kept):
        first = [(await ask(pool)).json()["n"] for _ in range(2)]
    async with attempt(kept) as record:
        # The bound may follow the time that is left: it makes no other question.
        again = [(await ask(pool, max_tokens=9)).json()["n"] for _ in range(2)]
        assert first == again == [1, 2] and len(core.asked) == 2
        assert pool.free() == pool.pool
        # One more than the first time, or another question: CORE is asked.
        assert (await ask(pool)).json()["n"] == 3
        assert (await ask(pool, "Câu khác")).json()["n"] == 4
        assert record.replayed["model"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["length", None])
async def test_a_cut_reply_is_asked_again_and_still_counts(kept, reason):
    core = Core({**STOPPED, "finish_reason": reason})
    pool = CoreTransport(inner=core)
    async with attempt(kept):
        assert (await ask(pool)).json()["n"] == 1
        core.item = STOPPED
        assert (await ask(pool)).json()["n"] == 2
    async with attempt(kept):
        assert (await ask(pool)).json()["n"] == 3
        # The second of the two was whole.
        assert (await ask(pool)).json()["n"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 500])
async def test_a_refusal_is_not_kept(kept, status):
    core = Core()
    core.broken = lambda request: httpx.Response(status, json={})
    pool = CoreTransport(inner=core)
    async with attempt(kept):
        assert (await ask(pool)).status_code == status
    async with attempt(kept):
        assert (await ask(pool)).status_code == status
    assert len(core.asked) == 2


@pytest.mark.asyncio
async def test_a_streamed_answer_is_written_again(kept):
    core = Core()
    core.broken = lambda request: httpx.Response(200, content=b"data: [DONE]\n\n")
    pool = CoreTransport(inner=core)
    for _ in range(2):
        async with attempt(kept):
            assert (await ask(pool, stream=True)).status_code == 200
    assert len(core.asked) == 2


@pytest.mark.asyncio
async def test_background_work_is_never_recorded(kept):
    core = Core()
    pool = CoreTransport(inner=core)
    token = core_pool.BEHIND.set("index")
    try:
        for _ in range(2):
            async with attempt(kept):
                await ask(pool)
    finally:
        core_pool.BEHIND.reset(token)
    assert len(core.asked) == 2
    assert {row["r"] for row in kept.store.read(OWNER, kept.turn)} == {"head", "run"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [
        broken_by(httpx.ConnectError),
        broken_by(httpx.ReadError),
        broken_by(httpx.WriteError),
        broken_by(httpx.RemoteProtocolError),
        lambda request: httpx.Response(503, json={}),
        lambda request: httpx.Response(200, stream=Cut()),
    ],
    ids=["connect", "read", "write", "protocol", "loading", "in-the-reply"],
)
async def test_a_lost_core_waits_for_the_cancel_and_no_tool_sees_it(
    kept, broken, monkeypatch
):
    monkeypatch.setattr(core_pool, "CLOSED_SECONDS", 0)
    core, told, reasons = Core(), [], []
    pool = CoreTransport(inner=core)

    async def translate():
        try:
            return (await ask(pool, "Dịch")).json()["n"]
        except Exception as error:
            told.append(error)
            raise

    async def turn():
        with contextlib.suppress(Exception):
            await turn_record.effect("image", "mèo", translate)
        told.append("went on")

    core.broken = broken
    async with attempt(kept) as record:
        running = asyncio.create_task(turn())

        def cancel(reason):
            reasons.append(reason)
            running.cancel()

        record.on_interrupt = cancel
        with pytest.raises(asyncio.CancelledError):
            await running
    await asyncio.sleep(0.01)
    assert (reasons, told) == (["core_lost"], [])
    assert pool.free() == pool.pool
    rows = [row["r"] for row in kept.store.read(OWNER, kept.turn)]
    assert [kind for kind in rows if kind != "model"] == ["head", "run", "begin"]
    core.broken = None
    async with attempt(kept) as record:
        assert (record.attempt, record.unclean) == (2, 1)
        assert await turn_record.effect("image", "mèo", translate) == 2


@pytest.mark.asyncio
async def test_others_that_reach_a_door_wait_too_until_the_attempt_is_closed(kept):
    core = Core()
    core.broken = broken_by(httpx.ConnectError)
    pool = CoreTransport(inner=core)
    async with attempt(kept) as record:
        record.on_interrupt = lambda reason: None
        waiting = [
            asyncio.create_task(ask(pool)),
            asyncio.create_task(ask(pool, "Câu khác")),
        ]
        await asyncio.sleep(0.01)
        waiting.append(asyncio.create_task(made(kept, [])))
        await asyncio.sleep(0.01)
        assert not any(task.done() for task in waiting)
    done = await asyncio.gather(*waiting, return_exceptions=True)
    assert all(isinstance(item, asyncio.CancelledError) for item in done)
    assert files(kept) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [COUNT, "/apply-template", "/tokenize", "/v1/models"])
async def test_a_core_that_loads_its_model_is_lost_on_every_path(kept, path):
    """Otherwise a count that failed for it would be told as a failure of the turn."""
    loading = httpx.MockTransport(lambda request: httpx.Response(503, json={}))
    pool, url, reasons = CoreTransport(inner=loading), "http://core.test" + path, []
    async with attempt(kept) as record:
        running = asyncio.create_task(
            pool.handle_async_request(httpx.Request("POST", url, json={"a": 1}))
        )
        record.on_interrupt = lambda reason: (reasons.append(reason), running.cancel())
        with pytest.raises(asyncio.CancelledError):
            await running
    assert reasons == ["core_lost"]


@pytest.mark.asyncio
async def test_the_count_of_a_text_passes_a_kept_turn_and_is_not_kept(
    kept, monkeypatch
):
    """The gateway counts rendered texts for the context popover and for prompts alike (#412)."""
    for module in (llama_gateway, inference):
        monkeypatch.setattr(module, "require_current_binding", lambda: None)
    asked = []

    def core(request):
        asked.append((request.url.path, json.loads(request.content)["content"]))
        return httpx.Response(200, json={"tokens": [1, 2, 3]})

    pool = CoreTransport(inner=httpx.MockTransport(core))
    product = inference.ProductInference(profile="core", transport=pool)
    for _ in range(2):
        async with attempt(kept) as record:
            assert await product.count_texts(["a", "b"]) == [3, 3]
            assert record.made == record.replayed == record.counts == {}
    assert asked == [("/tokenize", "a"), ("/tokenize", "b")] * 2


class Body(httpx.AsyncByteStream):
    """The body of a reply, which somebody has to close."""

    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        yield b"{}"

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("path", [CHAT, COUNT, "/tokenize"])
async def test_the_reply_of_a_core_that_loads_its_model_is_closed(kept, path, recorded):
    """Nobody gets it in a kept turn, and its connection is one all calls share."""
    bodies = []

    async def loading(request):
        bodies.append(Body())
        return httpx.Response(503, stream=bodies[-1])

    pool = CoreTransport(inner=httpx.MockTransport(loading))

    async def post():
        async with httpx.AsyncClient(
            base_url="http://core.test", transport=pool
        ) as client:
            return await client.post(path, json={"messages": [], "max_tokens": 9})

    if not recorded:
        assert (await post()).status_code == 503
    else:
        async with attempt(kept) as record:
            running = asyncio.create_task(post())
            record.on_interrupt = lambda reason: running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
    assert bodies and all(body.closed for body in bodies)


@pytest.mark.asyncio
async def test_a_slow_core_is_not_a_lost_one(kept):
    core = Core()
    core.broken = broken_by(httpx.ReadTimeout)
    async with attempt(kept) as record:
        with pytest.raises(httpx.ReadTimeout):
            await ask(CoreTransport(inner=core))
        assert record.interrupted is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "well"),
    [
        (lambda request: httpx.Response(200, json={"status": "ok"}), True),
        (lambda request: httpx.Response(503, json={}), False),
        (broken_by(httpx.ConnectError), False),
        (broken_by(httpx.ReadTimeout), False),
    ],
    ids=["ok", "loading", "gone", "slow"],
)
async def test_whether_core_is_back(broken, well):
    core = Core()
    core.broken = broken
    assert await CoreTransport(inner=core).healthy("http://core.test/v1") is well
    assert core.asked == ["/health"]


# --- what is made ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_file_is_made_once(kept):
    ran = []
    async with attempt(kept) as record:
        first = await made(kept, ran)
        run = record.run_id
    async with attempt(kept) as record:
        assert await made(kept, ran) == first
        assert record.run_id == run
        assert [row["id"] for row in await record.files()] == first
    assert ran == ["a.docx"] and files(kept) == ["a.docx"]


@pytest.mark.asyncio
async def test_the_begin_is_on_disk_before_the_tool_and_the_end_before_its_outcome(
    kept,
):
    seen = []

    async def run():
        seen.append(kept.store.read(OWNER, kept.turn)[-1]["r"])
        return []

    async with attempt(kept):
        await turn_record.effect("docx", "bài", run)
        seen.append(kept.store.read(OWNER, kept.turn)[-1]["r"])
    assert seen == ["begin", "done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["app-start", "next-attempt"])
async def test_what_a_broken_off_tool_left_is_removed_and_made_again(kept, way):
    ran = []

    async def killed():
        stored(kept, turn_record.run_id(), "half.docx")
        raise asyncio.CancelledError

    async with attempt(kept):
        await made(kept, ran, "một", "one.docx")
        with pytest.raises(asyncio.CancelledError):
            await turn_record.effect("docx", "hai", killed, files=list)
    other = stored(kept, uuid4(), "other.docx")
    assert files(kept) == ["half.docx", "one.docx", "other.docx"]
    if way == "app-start":
        assert turn_record.clean_at_start(kept.store, kept.artifacts) == 1
        assert turn_record.clean_at_start(kept.store, kept.artifacts) == 0
        assert files(kept) == ["one.docx", "other.docx"]
    async with attempt(kept):
        assert files(kept) == ["one.docx", "other.docx"]
        await made(kept, ran, "một", "one.docx")
        await made(kept, ran, "hai", "two.docx")
    assert ran == ["one.docx", "two.docx"]
    assert files(kept) == ["one.docx", "other.docx", "two.docx"]
    assert kept.artifacts.get(OWNER, UUID(other["id"]), "artifacts")


@pytest.mark.asyncio
async def test_a_left_file_that_was_used_or_copied_stays(kept):
    async with attempt(kept):

        async def killed():
            run = turn_record.run_id()
            rows = [stored(kept, run, f"{name}.docx") for name in ("used", "copied")]
            kept.artifacts.items[UUID(rows[0]["id"])]["last_used_at"] = "later"
            kept.artifacts.put(
                OWNER,
                b"PK",
                name="copy.docx",
                kind="artifacts",
                source="tool",
                edited_from=UUID(rows[1]["id"]),
            )
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await turn_record.effect("docx", "bài", killed)
    assert turn_record.clean_at_start(kept.store, kept.artifacts) == 0
    assert files(kept) == ["copied.docx", "copy.docx", "used.docx"]


@pytest.mark.asyncio
async def test_a_turn_that_takes_another_way_makes_nothing_more(kept):
    ran, reasons = [], []
    async with attempt(kept):
        await made(kept, ran)
    async with attempt(kept) as record:
        running = asyncio.create_task(made(kept, ran, "bài khác", "b.docx"))

        def cancel(reason):
            reasons.append(reason)
            running.cancel()

        record.on_interrupt = cancel
        with pytest.raises(asyncio.CancelledError):
            await running
        assert reasons == ["turn_changed"]
        assert [row["name"] for row in await record.files()] == ["a.docx"]
    assert ran == ["a.docx"] and files(kept) == ["a.docx"]


@pytest.mark.asyncio
async def test_a_failed_tool_fails_again_with_its_code_and_stops_no_later_one(kept):
    ran = []

    class Failed(RuntimeError):
        code, status = "sandbox_busy", 503

    async def fail():
        ran.append("failed")
        raise Failed("text that is not kept")

    async with attempt(kept):
        with pytest.raises(Failed):
            await turn_record.effect("code.run", "x", fail)
    async with attempt(kept):
        # It was asked differently this time: nothing was made, so nothing stands in the way.
        await made(kept, ran)
    async with attempt(kept):
        with pytest.raises(RecordedFailure) as caught:
            await turn_record.effect("code.run", "x", fail)
        assert (caught.value.code, caught.value.status) == ("sandbox_busy", 503)
    assert ran == ["failed", "a.docx"]
    path = json.dumps(kept.store.read(OWNER, kept.turn))
    assert "not kept" not in path


@pytest.mark.asyncio
async def test_a_reading_is_done_once_and_not_given_when_its_source_is_gone(kept):
    ran, there = [], [True]

    async def run():
        ran.append("read")
        return {"text": "nội dung", "n": len(ran)}

    def read():
        return turn_record.read("file.read", {"b": 1, "a": 2}, run, still=still)

    def still(packed):
        assert packed["text"] == "nội dung"
        return there[0]

    for expected in (1, 1):
        async with attempt(kept):
            assert (await read())["n"] == expected
    there[0] = False
    async with attempt(kept):
        assert (await read())["n"] == 2


@pytest.mark.asyncio
async def test_what_a_tool_asks_inside_shifts_nobody_elses_count(kept):
    core = Core()
    pool = CoreTransport(inner=core)

    async def asks():
        return (await ask(pool)).json()["n"]

    for _ in range(2):
        async with attempt(kept):
            assert await turn_record.effect("image", "mèo", asks) == 1
            assert await asks() == 2
    assert len(core.asked) == 2


@pytest.mark.asyncio
async def test_an_outcome_that_is_no_json_ends_the_record_and_not_the_turn(kept):
    async def run():
        return {"bytes": b"x"}

    async with attempt(kept) as record:
        assert await turn_record.effect("image", "mèo", run) == {"bytes": b"x"}
        assert record.saved is False
    assert kept.store.turns() == []


# --- time, memory, ids -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("zone", ["Asia/Ho_Chi_Minh", None])
async def test_a_turn_has_one_time_also_after_midnight(kept, zone):
    times = [
        datetime(2026, 12, 31, 23, 59, 30).astimezone(ZoneInfo(zone) if zone else None),
        datetime(2027, 1, 1, 9).astimezone(ZoneInfo(zone) if zone else None),
    ]
    seen = []
    for now in times:
        async with attempt(kept):
            seen += [turn_record.turn_time(lambda: now) for _ in range(2)]
    assert seen == [times[0]] * 4
    assert {item.utcoffset() for item in seen} == {times[0].utcoffset()}
    if zone:
        assert {item.tzinfo.key for item in seen} == {zone}


@pytest.mark.asyncio
async def test_a_value_is_worked_out_once(kept):
    for value in ("nhớ: ăn chay", "nhớ: ăn mặn"):
        async with attempt(kept):
            assert turn_record.once("memory", lambda: value) == "nhớ: ăn chay"
            assert turn_record.once("none", lambda: None) is None


@pytest.mark.asyncio
async def test_a_value_whose_source_is_gone_is_worked_out_again_and_then_stays(kept):
    for value, still, told in (
        ("cũ", lambda _: True, "cũ"),
        ("mới", lambda row: row != "cũ", "mới"),
        ("khác", lambda row: row != "cũ", "mới"),
    ):
        async with attempt(kept):
            assert turn_record.once("memory", lambda: value, still) == told


# --- the life of the record ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_room_the_turn_goes_on_unsaved(kept):
    ran = []
    kept.store.turn_bytes = 700
    async with attempt(kept) as record:
        assert record.saved
        turn_record.once("memory", lambda: "x" * 800)
        await made(kept, ran)
        assert record.saved is False
        assert await record.finish(["frame"]) is False
    assert ran == ["a.docx"] and kept.store.turns() == []
    kept.store.turn_bytes = 10
    async with attempt(kept) as record:
        assert record.saved is False
        await made(kept, ran)
    assert len(ran) == 2


@pytest.mark.asyncio
async def test_an_unsaved_turn_reports_a_lost_core_as_before(kept):
    kept.store.turn_bytes = 10
    core = Core()
    core.broken = broken_by(httpx.ConnectError)
    async with attempt(kept):
        with pytest.raises(httpx.ConnectError):
            await ask(CoreTransport(inner=core))


@pytest.mark.asyncio
async def test_a_turn_without_a_store_has_one_run_id_and_one_time():
    record = await TurnRecord.create(None, OWNER, str(uuid4()))
    await record.start()
    token = RECORD.set(record)
    try:
        assert not record.saved
        assert turn_record.run_id() == turn_record.run_id() == record.run_id
        await record.close()
        # A task that outlives the turn stands outside of it again.
        assert turn_record.current() is None
    finally:
        RECORD.reset(token)


@pytest.mark.asyncio
async def test_clean_ends_are_not_counted_against_a_turn(kept):
    for why in ("parked", "stopping"):
        async with attempt(kept) as record:
            await record.yielded(why)
    async with attempt(kept) as record:
        assert (record.attempt, record.unclean) == (3, 0)
    async with attempt(kept) as record:
        assert (record.attempt, record.unclean) == (4, 1)


@pytest.mark.asyncio
async def test_a_finished_answer_takes_the_place_of_its_record(kept):
    chat = str(uuid4())
    async with attempt(kept, conversation_id=chat, body={"stream": True}) as record:
        assert record.body == {"stream": True}
        await made(kept, [])
        assert await record.finish(["event: a\n\n"]) is True
    assert kept.store.finished(OWNER, kept.turn) == {
        "conversation_id": chat,
        "frames": ["event: a\n\n"],
    }


@pytest.mark.asyncio
async def test_a_stopped_turn_writes_no_more_and_can_be_thrown_away(kept):
    async with attempt(kept) as record:
        running = asyncio.create_task(made(kept, []))
        record.stop()
        await asyncio.sleep(0.05)
        assert not running.done()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert await record.finish(["frame"]) is False
        assert files(kept) == []
    with pytest.raises(TurnStoreError) as caught:
        async with attempt(kept):
            pass
    assert caught.value.code == "turn_closed"
    kept.turn = str(uuid4())
    async with attempt(kept) as record:
        gone = kept.turn
        await record.discard()
    assert gone not in {row.turn_id for row in kept.store.turns()}


@pytest.mark.asyncio
async def test_a_tool_that_outlives_its_attempt_writes_nothing_into_the_next(kept):
    released = asyncio.Event()

    async def slow():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await released.wait()
        return []

    async with attempt(kept):
        old = asyncio.create_task(turn_record.effect("docx", "bài", slow))
        await asyncio.sleep(0.05)
        old.cancel()
    async with attempt(kept) as record:
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await old
        assert record.attempt == 2
    kinds = [(row["r"], row.get("a")) for row in kept.store.read(OWNER, kept.turn)]
    assert kinds == [("head", None), ("run", 1), ("begin", 1), ("run", 2)]


@pytest.mark.asyncio
async def test_no_disk_work_runs_on_the_event_loop(kept, monkeypatch):
    import threading

    main, seen = threading.get_ident(), []

    def watch(name):
        function = getattr(kept.store, name)

        def called(*arguments, **options):
            seen.append(threading.get_ident())
            return function(*arguments, **options)

        monkeypatch.setattr(kept.store, name, called)

    for name in ("create", "append", "read", "finish", "delete"):
        watch(name)
    async with attempt(kept):
        turn_record.once("memory", partial(str, "x"))
        await made(kept, [])
    async with attempt(kept) as record:
        await record.finish([])
    assert len(seen) >= 6 and main not in seen


@pytest.mark.asyncio
async def test_an_outcome_that_cannot_be_packed_is_still_the_outcome(kept):
    async def run():
        return b"\xff"

    async with attempt(kept) as record:
        got = await turn_record.read("x", 1, run, pack=lambda raw: raw.decode())
        assert got == b"\xff" and record.saved
