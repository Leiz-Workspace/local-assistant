"""ADR-258: several people share the places of CORE, and nobody sees anything of another's turn."""

import asyncio
import contextlib
import hashlib
import json
import random
import re
import secrets
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI

from apps.harness import core_pool, routes
from apps.harness.chat_tools import queued_frame, status_frame
from apps.harness.main import compose
from apps.harness.service import (
    PAGE_TOKENS,
    AdmissionBusy,
    AdmissionPreempted,
    PreemptibleAdmission,
)
from src.application.services.mcp_runtime import McpError
from tests.test_harness_chat_stream import STREAM, frames
from tests.test_product_harness import PREFIX, FixtureInference, fixture_assets

X, Y, Z = (uuid4() for _ in range(3))


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


class Pool:
    """The shared memory of CORE as the admission asks about it."""

    def __init__(self, free=32768):
        self.left, self.booked = free, {}
        self.on_short = self.on_change = None
        self.people_wait = False

    def free(self):
        return self.left

    def held(self, holder):
        return self.booked.get(holder, 0)


class Page:
    """Background work that goes on until it is stopped."""

    def __init__(self, admission, name="pages"):
        self.admission, self.end, self.ended = admission, asyncio.Event(), None
        self.name, self.holder = name, None
        self.task = asyncio.create_task(self.run())

    async def run(self):
        await self.admission.wait_turn(self.name)
        try:
            async with self.admission.background():
                self.holder = core_pool.BEHIND.get()
                await self.end.wait()
            self.ended = "done"
        except AdmissionPreempted:
            self.ended = "stopped"
        except asyncio.CancelledError:
            self.ended = "cancelled"
            raise


# --- the places of people --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_person_never_has_all_places_and_the_next_is_served_at_once():
    admission = PreemptibleAdmission(4)
    order, most = [], 0

    async def turn(owner):
        nonlocal most
        async with admission.held(owner):
            order.append(owner)
            most = max(most, admission._held[X])
            await asyncio.sleep(0.01)

    many = [asyncio.create_task(turn(X)) for _ in range(6)]
    await settle()
    assert order == [X] * 3 and not admission.locked() and admission.in_use()
    other = asyncio.create_task(turn(Y))
    await settle()
    assert order[-1] == Y and admission.locked()
    await asyncio.gather(*many, other)
    assert most == 3 and len(order) == 7
    assert not admission.in_use() and not admission._held and admission.taken == 0


@pytest.mark.asyncio
async def test_the_next_place_goes_to_the_person_who_has_the_fewest():
    admission = PreemptibleAdmission(4)
    for owner in (X, X, X, Y):
        await admission.acquire(owner)
    order = []

    async def turn(owner):
        await admission.acquire(owner)
        order.append(owner)

    waiting = [asyncio.create_task(turn(owner)) for owner in (Y, Z)]
    await settle()
    admission.release(X)
    await settle()
    assert order == [Z]
    admission.release(X)
    await asyncio.gather(*waiting)
    assert order == [Z, Y] and admission._held == {X: 1, Y: 2, Z: 1}


@pytest.mark.asyncio
async def test_the_fourth_request_of_a_person_waits_with_one_ahead():
    admission = PreemptibleAdmission(4)
    for _ in range(3):
        await admission.acquire(X)
    seen = []

    async def ask():
        async with contextlib.aclosing(admission.queue(5, 5, X)) as places:
            async for ahead in places:
                seen.append(ahead)

    waiting = asyncio.create_task(ask())
    await settle()
    assert seen == [1] and admission.taken == 3
    admission.release(X)
    await waiting
    assert seen == [1, 0] and admission._held[X] == 3


@pytest.mark.asyncio
async def test_a_gpu_job_waits_for_every_place_and_nobody_passes_it():
    admission = PreemptibleAdmission(4)
    await admission.acquire(X)
    await admission.acquire(Y)
    order = []

    async def turn(name, **options):
        await admission.acquire(**options)
        order.append(name)

    job = asyncio.create_task(turn("job", whole=True))
    await settle()
    later = asyncio.create_task(turn("later", owner=Z))
    await settle()
    admission.release(X)
    await settle()
    assert order == [] and admission.extras(Y, 2) == 0
    admission.release(Y)
    await settle()
    assert order == ["job"] and admission.locked() and admission.taken == 4
    admission.release(whole=True)
    await asyncio.gather(job, later)
    assert order == ["job", "later"]


@pytest.mark.asyncio
async def test_no_place_is_lost_when_waiting_requests_are_cancelled():
    for seed in range(100):
        rng = random.Random(seed)
        admission = PreemptibleAdmission(rng.choice([1, 2, 4]))
        now = most = 0

        async def turn(owner, whole):
            nonlocal now, most
            await admission.acquire(owner, whole)
            size = admission.places if whole else 1
            now += size
            most = max(most, now)
            try:
                for _ in range(rng.randrange(4)):
                    await asyncio.sleep(0)
            finally:
                now -= size
                admission.release(owner, whole)

        tasks = []
        for _ in range(30):
            whole = rng.random() < 0.1
            owner = None if whole else rng.choice([X, Y, Z, None])
            tasks.append(asyncio.create_task(turn(owner, whole)))
            for _ in range(rng.randrange(3)):
                await asyncio.sleep(0)
            if rng.random() < 0.5:
                rng.choice(tasks).cancel()
        async with asyncio.timeout(5):
            await asyncio.gather(*tasks, return_exceptions=True)
        assert most <= admission.places and now == 0, seed
        assert admission.taken == 0 and admission._queue == [], seed
        assert not admission._held, seed


@pytest.mark.asyncio
async def test_a_request_cancelled_just_as_its_place_comes_gives_it_on():
    admission = PreemptibleAdmission(1)
    await admission.acquire(X)
    first = asyncio.create_task(admission.acquire(Y))
    second = asyncio.create_task(admission.acquire(Z))
    await settle()
    admission.release(X)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait_for(second, 1)
    assert admission._held == {Z: 1}


def test_only_who_has_a_place_can_give_it_back():
    admission = PreemptibleAdmission(4)
    admission._serve()
    with pytest.raises(RuntimeError):
        admission.release()
    with pytest.raises(RuntimeError):
        admission.release(X)
    with pytest.raises(RuntimeError):
        admission.release(whole=True)


@pytest.mark.asyncio
async def test_a_place_is_not_given_back_in_the_name_of_somebody_else():
    admission = PreemptibleAdmission(4)
    await admission.acquire(X)
    with pytest.raises(RuntimeError):
        admission.release(Y)
    assert admission._held == {X: 1} and admission.taken == 1


@pytest.mark.asyncio
async def test_extra_places_leave_one_for_the_next_person():
    admission = PreemptibleAdmission(4)
    await admission.acquire(X)
    assert admission.extras(X, 5) == 2 and admission.taken == 3
    await asyncio.wait_for(admission.acquire(Y), 1)
    assert admission.extras(Y, 1) == 0
    for _ in range(3):
        admission.release(X)
    admission.release(Y)
    assert admission.taken == 0
    single = PreemptibleAdmission(1)
    await single.acquire(X)
    assert single.extras(X, 2) == 0


@pytest.mark.asyncio
async def test_a_turn_that_steps_aside_comes_back_after_a_person_and_a_clip():
    admission = PreemptibleAdmission(4)
    order = []
    for owner in (X, Y, Z, None):
        await admission.acquire(owner)
    # Nobody waits: it keeps its place.
    assert [ahead async for ahead in admission.aside(5, 5, X)] == []

    async def turn(name, **options):
        await admission.acquire(**options)
        order.append(name)
        await asyncio.sleep(0)
        admission.release(**options)

    person = asyncio.create_task(turn("person", owner=uuid4()))
    clip = asyncio.create_task(turn("clip", whole=True))
    await settle()

    async def step_aside():
        async for _ in admission.aside(5, 5, X):
            pass
        order.append("back")

    back = asyncio.create_task(step_aside())
    await settle()
    assert order == ["person"]
    for owner in (Y, Z, None):
        admission.release(owner)
    await asyncio.gather(person, clip, back)
    assert order == ["person", "clip", "back"] and admission._held == {X: 1}


@pytest.mark.asyncio
async def test_a_turn_stopped_while_it_stands_aside_has_no_place():
    admission = PreemptibleAdmission(1)
    await admission.acquire(X)
    person = asyncio.create_task(admission.acquire(Y))
    await settle()
    away = admission.aside(5, 5, X)
    assert await anext(away) == 1
    await person
    await away.aclose()
    assert admission._held == {Y: 1} and admission._queue == []


# --- background work ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_work_has_three_places_at_rest_and_one_beside_people():
    admission = PreemptibleAdmission(4)
    pages = [Page(admission) for _ in range(5)]
    await settle()
    assert [bool(page.holder) for page in pages] == [True] * 3 + [False] * 2
    # There is a place for the first person: nothing is stopped, and no new page starts.
    await admission.acquire(X)
    pages[0].end.set()
    pages[1].end.set()
    await settle()
    assert admission.taken == 2 and pages[3].holder is None
    pages[2].end.set()
    await settle()
    assert pages[3].holder and pages[4].holder is None
    # Beside three people the last place is for the next one.
    await admission.acquire(Y)
    await admission.acquire(Z)
    assert pages[3].ended is None and admission.spare() == 0
    pages[3].end.set()
    await settle()
    assert pages[4].holder is None and admission.spare() == 0
    with pytest.raises(AdmissionBusy):
        async with admission.background():
            raise AssertionError("not reached")
    pages[4].task.cancel()
    await asyncio.gather(*(page.task for page in pages), return_exceptions=True)


@pytest.mark.asyncio
async def test_people_stop_the_newest_background_work_and_only_what_they_need():
    admission = PreemptibleAdmission(4)
    pages = [Page(admission) for _ in range(3)]
    await settle()
    await admission.acquire(X)
    assert [page.ended for page in pages] == [None] * 3
    await asyncio.wait_for(admission.acquire(Y), 1)
    assert [page.ended for page in pages] == [None, None, "stopped"]
    # A real cancellation is not taken for one that makes way.
    pages[1].task.cancel()
    await settle()
    assert pages[1].ended == "cancelled"
    await asyncio.wait_for(asyncio.gather(admission.acquire(Z), admission.acquire()), 1)
    assert pages[0].ended == "stopped" and admission.locked()


@pytest.mark.asyncio
async def test_a_gpu_job_stops_all_background_work():
    admission = PreemptibleAdmission(4)
    pages = [Page(admission) for _ in range(3)]
    await settle()
    await asyncio.wait_for(admission.acquire(whole=True), 1)
    assert {page.ended for page in pages} == {"stopped"}
    assert admission.spare() == 0 and admission.taken == 4


@pytest.mark.asyncio
async def test_a_call_without_room_stops_as_many_pages_as_it_lacks():
    admission, pool = PreemptibleAdmission(4), Pool()
    admission.join(pool)
    pages = [Page(admission) for _ in range(3)]
    await settle()
    pool.booked = {page.holder: 9000 for page in pages}
    pool.on_short(10000)
    await settle()
    assert [page.ended for page in pages] == [None, "stopped", "stopped"]
    # Without room for a page none begins, and it begins when room comes back.
    pool.left = PAGE_TOKENS - 1
    late = Page(admission)
    await settle()
    assert late.holder is None
    pool.left = PAGE_TOKENS
    pool.on_change()
    await settle()
    assert late.holder
    for page in (pages[0], late):
        page.end.set()
        await page.task


@pytest.mark.asyncio
async def test_calls_of_background_work_name_their_holder_and_others_do_not():
    admission = PreemptibleAdmission(4)
    async with admission.background():
        first = core_pool.BEHIND.get()
        assert first is admission._background[0]
    assert core_pool.BEHIND.get() is False


# --- what the page is told ---------------------------------------------------------------------


async def told(frames, places=4):
    """Everything never_silent passes on."""
    admission = PreemptibleAdmission(places)
    async with contextlib.aclosing(routes.never_silent(frames, admission)) as chunks:
        return [chunk async for chunk in chunks]


@pytest.mark.asyncio
async def test_a_silent_stream_says_what_it_waits_for(monkeypatch):
    monkeypatch.setattr(routes, "SILENCE_LOOK_SECONDS", 0.01)
    monkeypatch.setattr(routes, "QUEUE_FRAME_SECONDS", 0.03)

    async def stream():
        yield b"a"
        turn = core_pool.TURN.get()
        turn["waits"] = "inference"
        await asyncio.sleep(0.05)
        turn["waits"] = None
        await asyncio.sleep(0.02)
        yield b"b"
        await asyncio.sleep(0.05)
        yield b"c"

    seen = await told(stream())
    assert [chunk for chunk in seen if chunk in (b"a", b"b", b"c")] == [
        b"a",
        b"b",
        b"c",
    ]
    waited = seen[1 : seen.index(b"b")]
    assert waited[0] == status_frame("inference") and waited[-1] == queued_frame(0)
    assert set(seen[seen.index(b"b") + 1 : -1]) == {b": waiting\n\n"}


WRITING = b'event: status\ndata: {"state": "writing"}\n\n'


async def waiting_turn(seconds, wait):
    """An agent step that waits for room at first; ``seconds`` before each frame of the loop."""
    turn = core_pool.TURN.get()
    turn["waits"] = "inference"
    asyncio.get_running_loop().call_later(wait, turn.update, {"waits": None})
    for pause in seconds:
        await asyncio.sleep(pause)
        yield WRITING


@pytest.mark.asyncio
async def test_the_notice_of_a_wait_is_taken_back_although_the_loop_speaks(monkeypatch):
    monkeypatch.setattr(routes, "SILENCE_LOOK_SECONDS", 0.04)
    monkeypatch.setattr(routes, "QUEUE_FRAME_SECONDS", 0.2)
    # The loop's own frame comes between the notice and the end of the wait.
    seen = await told(waiting_turn([0.32, 0.16], 0.36))
    assert seen == [status_frame("inference"), WRITING, queued_frame(0), WRITING]
    # And when the wait ends right before a frame, the page hears of that first.
    monkeypatch.setattr(routes, "SILENCE_LOOK_SECONDS", 0.22)
    seen = await told(waiting_turn([0.4], 0.3))
    assert seen == [status_frame("inference"), queued_frame(0), WRITING]


@pytest.mark.asyncio
async def test_a_wait_is_told_although_the_loop_speaks_more_often(monkeypatch):
    monkeypatch.setattr(routes, "SILENCE_LOOK_SECONDS", 0.02)
    monkeypatch.setattr(routes, "QUEUE_FRAME_SECONDS", 0.2)
    seen = await told(waiting_turn([0.1] * 8, 0.6))
    assert seen.count(status_frame("inference")) == 1
    assert seen.count(queued_frame(0)) == 1
    # Nothing is taken back that was never told.
    assert set(await told(waiting_turn([0.06] * 3, 0.1))) == {WRITING}


@pytest.mark.asyncio
async def test_an_error_and_a_stop_pass_through_a_watched_stream():
    async def failing():
        yield b"a"
        raise ValueError("x")

    with pytest.raises(ValueError):
        await told(failing())
    ended = []

    async def endless():
        try:
            yield b"a"
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            ended.append(True)

    watched = routes.never_silent(endless(), PreemptibleAdmission(4))
    assert await anext(watched) == b"a"
    await watched.aclose()
    # The turn is over, and its place given back, before the stream is.
    assert ended == [True]


@pytest.mark.asyncio
async def test_with_one_place_a_stream_is_passed_on_in_the_same_task():
    task = asyncio.current_task()

    async def stream():
        assert asyncio.current_task() is task and core_pool.TURN.get() is None
        yield b"a"

    assert await told(stream(), places=1) == [b"a"]


# --- the outside servers -------------------------------------------------------------------------


class Servers:
    """MCP servers that know one turn at a time."""

    def __init__(self, fail=()):
        self.owner, self.fail = None, set(fail)

    async def begin_turn(self, owner):
        if owner in self.fail:
            raise McpError("server_unavailable")
        self.owner = owner


@pytest.mark.asyncio
async def test_a_second_turn_does_not_take_the_outside_tools_of_the_first(monkeypatch):
    monkeypatch.setattr(routes, "MCP_TURN_SECONDS", 0.05)
    service, servers = SimpleNamespace(mcp_turn=asyncio.Lock()), Servers()
    first = await routes.begin_mcp_turn(service, servers, X, None)
    assert first.locked() and servers.owner == X
    # The second has none, instead of those of the first.
    assert await routes.begin_mcp_turn(service, servers, Y, None) is None
    assert servers.owner == X
    second = asyncio.create_task(routes.begin_mcp_turn(service, servers, Y, None))
    await settle()
    first.release()
    assert (await second) is first and servers.owner == Y
    first.release()
    failing = Servers(fail=[X])
    assert await routes.begin_mcp_turn(service, failing, X, None) is None
    assert not service.mcp_turn.locked()


# --- several people in the app at the same time --------------------------------------------------

PEOPLE = 5


class Echo(FixtureInference):
    """CORE that calculates once for each person and then repeats all it was shown."""

    def __init__(self):
        super().__init__()
        self.now = self.most = 0
        self.shown = {}
        self.gate = asyncio.Event()

    async def agent_call(self, messages, *, tools=(), **options):
        text = f"{messages} {options.get('evidence')} {options.get('attachments')}"
        people = set(re.findall(r"NGUOI-(\d)", text))
        assert len(people) == 1, "one turn holds the text of two people"
        (person,) = people
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            self.shown.setdefault(person, []).append(text)
            await self.gate.wait()
            await asyncio.sleep(random.random() / 50)
        finally:
            self.now -= 1
        if str(7000 + int(person)) not in text:
            args = {"expression": f"7000+{person}"}
            return "", [{"name": "calc", "arguments": args}], {}
        words = " ".join(sorted(set(re.findall(r"(?:RIENG|TEP)-\d", text))))
        return f"Xin chào {words}: {7000 + int(person)}.", [], {}


class Turn:
    """One request over raw ASGI, with a disconnect."""

    def __init__(self, app, path, token, body, headers=()):
        self.leave, self.messages, given = asyncio.Event(), [], []
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"127.0.0.1:7090"),
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-length", str(len(body)).encode()),
                *(headers or [(b"content-type", b"application/json")]),
            ],
            "client": ("127.0.0.1", 49001),
            "server": ("127.0.0.1", 7090),
        }

        async def receive():
            if not given:
                given.append(True)
                return {"type": "http.request", "body": body, "more_body": False}
            await self.leave.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            self.messages.append(message)

        self.call = asyncio.create_task(app(scope, receive, send))

    @property
    def text(self):
        return b"".join(row.get("body", b"") for row in self.messages).decode()

    @property
    def status(self):
        return self.messages[0]["status"]


def chat(app, token, person):
    """One message of a person with a file, both of which name the person."""
    message = {
        "role": "user",
        "content": f"NGUOI-{person} hỏi: RIENG-{person} cộng lại là bao nhiêu?",
    }
    file = {"name": f"rieng-{person}.txt", "content": f"Ghi chú TEP-{person}."}
    body = {"messages": [message], "attachments": [file]}
    return Turn(app, STREAM, token, json.dumps(body).encode())


@pytest.fixture
def many(tmp_path, monkeypatch, files_without_orders):
    """The app with several people who sign in with tokens of their own."""
    tokens = [secrets.token_urlsafe(48) for _ in range(PEOPLE)]
    rows = [
        {"id": str(uuid4()), "token_sha256": hashlib.sha256(t.encode()).hexdigest()}
        for t in tokens
    ]
    path = tmp_path / "people.json"
    path.write_text(json.dumps({"principals": rows}))
    path.chmod(0o600)
    monkeypatch.setenv("ASSISTANT_AUTH_FILE", str(path))
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    inference = Echo()
    app = compose(
        FastAPI(),
        inference=inference,
        asset_root=fixture_assets(tmp_path),
        history_dir=state,
    )
    return SimpleNamespace(app=app, tokens=tokens, inference=inference)


@pytest.mark.asyncio
async def test_turns_at_the_same_time_never_see_each_other(many):
    app, inference = many.app, many.inference
    async with app.router.lifespan_context(app):
        admission = app.state.product_harness.admission
        assert admission.places == core_pool.PLACES == 4
        page = Page(admission)
        await settle()
        assert page.holder
        turns = [chat(app, many.tokens[n], n) for n in range(PEOPLE)]
        async with asyncio.timeout(20):
            while inference.now < 4:
                await asyncio.sleep(0.005)
            while not any('"queued"' in turn.text for turn in turns):
                await asyncio.sleep(0.005)
        # Four people are served at once, the page made way and the fifth is told the place.
        assert page.ended == "stopped" and admission.locked()
        job_ran = asyncio.Event()

        async def job():
            await admission.acquire(whole=True)
            assert inference.now == 0 and admission.taken == 4
            job_ran.set()
            admission.release(whole=True)

        gpu = asyncio.create_task(job())
        # One person stops, and one sends a file meanwhile.
        if "1" not in inference.shown:
            pytest.fail("the person who stops must be one of those served")
        turns[1].leave.set()
        sent = Turn(
            app,
            PREFIX + "/attachments/extract",
            many.tokens[0],
            b"TEP-0 moi",
            [
                (b"content-type", b"text/plain"),
                (b"x-aevra-filename", b"moi.txt"),
            ],
        )
        async with asyncio.timeout(20):
            await turns[1].call
            await sent.call
            assert not job_ran.is_set()
            inference.gate.set()
            await asyncio.gather(*(turn.call for turn in turns), gpu)
        assert job_ran.is_set() and admission.taken == 0 and not admission._held
    assert sent.status == 200 and "TEP-0" in sent.text
    assert inference.most == 4
    for person, turn in enumerate(turns):
        assert turn.status == 200
        # The host writes the answer in parts; only the text of its own person is in it.
        answer = "".join(
            json.loads(data)["choices"][0].get("delta", {}).get("content", "")
            for event, data in frames(turn.text)
            if event == "message" and data != "[DONE]"
        )
        others = set(re.findall(r"(?:RIENG|TEP|NGUOI)-(\d)", turn.text + answer))
        assert others <= {str(person)}
        if person == 1:
            assert answer == ""
            continue
        assert f"RIENG-{person} TEP-{person}: {7000 + person}." in answer
        calls = [data for event, data in frames(turn.text) if event == "tool_call"]
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_fourth_tab_of_one_person_does_not_hold_the_next_person_back(many):
    app, inference = many.app, many.inference
    async with app.router.lifespan_context(app):
        tabs = [chat(app, many.tokens[0], 0) for _ in range(5)]
        async with asyncio.timeout(20):
            while inference.now < 3:
                await asyncio.sleep(0.005)
            other = chat(app, many.tokens[1], 1)
            while inference.now < 4:
                await asyncio.sleep(0.005)
            assert "1" in inference.shown
            inference.gate.set()
            await asyncio.gather(*(turn.call for turn in (*tabs, other)))
        assert not app.state.product_harness.admission.in_use()
    assert all('"[DONE]' not in turn.text and "[DONE]" in turn.text for turn in tabs)
    assert sum('"queued"' in turn.text for turn in tabs) == 2


@pytest.mark.asyncio
async def test_status_tells_nobody_which_tool_another_person_runs(many):
    app = many.app
    async with app.router.lifespan_context(app):
        app.state.chat_tools.running["fetch"] += 1
        report, busy = routes.tool_capabilities(app, app.state.product_harness)
    assert report["running"] is None and busy == {"admission": False, "tool": None}
