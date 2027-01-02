"""Kept turns beside their pages: following, stopping, parking, taking up again (ADR-259).

The code of a turn is a short script here that goes through the real doors, over the real stores.
"""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Request

from apps.harness import turn_runs
from apps.harness.chat_tools import artifact_frame, queued_frame, sse
from apps.harness.core_pool import CHAT, COUNT, CoreTransport
from apps.harness.routes import ChatInput, error_frame
from apps.harness.service import HarnessError, PreemptibleAdmission
from apps.harness.turn_clock import TurnClock
from apps.harness.turn_runs import DONE, HEADER, Turns, event_of, payload_of
from src.application.services import turn_record
from src.application.services.turn_record import clean_at_start
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.turn_store import TurnStore, TurnStoreError

CORE = "http://127.0.0.1:1"


def text(value):
    return sse({"choices": [{"delta": {"content": value}}]})


class Time:
    """A clock that only the test moves."""

    def __init__(self):
        self.now = 10_000.0

    def __call__(self):
        return self.now


class Kit:
    """One app after the other over the same folders; ``script`` is what every turn does."""

    def __init__(self, folder):
        self.folder, self.owner = folder, uuid4()
        (folder / "state").mkdir(mode=0o700)
        self.time, self.turns, self.script = Time(), None, None
        # How CORE behaves, what was asked of it, which tools ran, which accounts are there.
        self.well, self.fails, self.asked, self.ran = True, 0, [], []
        self.gate, self.active = None, {}
        self.now = self.most = 0
        self.attempts = []

    async def open(self, store=True):
        self.artifacts = ArtifactStore(self.folder / "state")
        self.store = None
        if store:
            self.store = TurnStore(self.folder / "state-turns", reserve_bytes=0)
            clean_at_start(self.store, self.artifacts)
        self.pool = CoreTransport(inner=httpx.MockTransport(self.core))
        self.admission = PreemptibleAdmission(4)
        service = SimpleNamespace(
            inference=SimpleNamespace(transport=self.pool), admission=self.admission
        )
        self.state = SimpleNamespace(
            product_harness=service,
            artifact_store=self.artifacts,
            account_active=lambda owner: self.active.get(owner, True),
        )
        app = SimpleNamespace(state=self.state)
        self.turns = Turns(app, self.store, clock=self.time)
        await self.turns.start()
        return self.turns

    async def shut(self):
        if self.turns is None:
            return
        await self.turns.close()
        self.turns = None
        for store in (self.store, self.artifacts):
            if store is not None:
                store.close()

    async def core(self, request):
        if request.url.path == "/health":
            return httpx.Response(200 if self.well else 503)
        if request.url.path == COUNT:
            if not self.well:
                raise httpx.ConnectError("gone", request=request)
            return httpx.Response(200, json={"input_tokens": 20})
        self.asked.append(json.loads(request.content)["messages"][0]["content"])
        if self.gate is not None:
            await self.gate.wait()
        if not self.well or self.fails:
            self.fails = max(0, self.fails - 1)
            raise httpx.ConnectError("gone", request=request)
        choice = {"finish_reason": "stop", "message": {"content": "đáp"}}
        return httpx.Response(200, json={"choices": [choice]})

    async def frames(self, body, request, owner, service, clock):
        """Stand in for the route's own ``turn_frames``."""
        assert request.app.state is self.state and request.state.ui_owner == owner
        self.attempts.append(str(body.turn_id))
        script = self.script(self, body)
        if script is None:
            raise HarnessError("tool_args_required", 422)

        async def held():
            await self.admission.acquire(owner)
            self.now += 1
            self.most = max(self.most, self.now)
            try:
                async for frame in script:
                    yield frame
            finally:
                await script.aclose()
                self.now -= 1
                self.admission.release(owner)

        return held()

    async def ask(self, question):
        """One call to CORE, as the code of a turn makes it."""
        async with httpx.AsyncClient(transport=self.pool, base_url=CORE) as client:
            sent = {"messages": [{"role": "user", "content": question}]}
            reply = await client.post(CHAT, json={**sent, "max_tokens": 9})
        return reply.json()["choices"][0]["message"]["content"]

    async def make(self, name="a.docx"):
        """One tool that makes a file."""

        async def run():
            self.ran.append(name)
            return self.artifacts.put(
                self.owner,
                b"PK",
                name=name,
                kind="artifacts",
                source="tool",
                tool="doc.create_docx",
                run_id=turn_record.run_id(),
            )

        return await turn_record.effect(
            "docx", name, run, files=lambda row: [row["id"]]
        )

    # What a page does ------------------------------------------------------------------------

    def request(self, owner=None, account=None, **state):
        owner = owner or self.owner
        name = str(owner) if account is None else account
        headers = [(HEADER.encode(), name.encode())] if name else []
        headers += [(b"authorization", b"x")] if state.pop("bearer", False) else []
        scope = {"type": "http", "headers": headers, "state": {"ui_owner": owner}}
        scope["state"] |= state
        return Request(scope)

    def body(self, turn_id=None, conversation_id=None, content="Hỏi"):
        return ChatInput(
            messages=[{"role": "user", "content": content}],
            turn_id=turn_id or uuid4(),
            conversation_id=conversation_id or uuid4(),
        )

    def send(self, body=None, owner=None):
        """POST a turn: (its kept turn, a page that reads it)."""
        body = body or self.body()
        owner = owner or self.owner
        turn = self.turns.claim(self.request(owner), owner, body, TurnClock())
        return turn, Page(self.turns.follow_claimed(turn))

    def files(self):
        return [row["name"] for row in self.artifacts.list(self.owner, "artifacts")]

    def on_disk(self):
        folder = self.folder / "state-turns"
        return sorted(path.name for path in folder.rglob("*") if path.is_file())


class Page:
    """Read one stream of frames until it ends or the page is closed."""

    def __init__(self, opening):
        self.got = []
        self.task = asyncio.create_task(self._read(opening))

    async def _read(self, opening):
        frames = await opening
        try:
            async with asyncio.timeout(60):
                async for frame in frames:
                    self.got.append(frame)
        finally:
            await frames.aclose()

    async def close(self):
        self.task.cancel()
        await asyncio.wait({self.task})

    @property
    def begins(self):
        return sum(event_of(frame)[0] == "turn" for frame in self.got)

    @property
    def answer(self):
        """The text since the last ``begin``, as a page builds it."""
        said = ""
        for frame in self.got:
            name, data = event_of(frame)
            if name == "turn":
                said = ""
            elif not name and data != "[DONE]":
                said += payload_of(data)["choices"][0]["delta"]["content"]
        return said

    @property
    def last(self):
        name, data = event_of(self.got[-1])
        return payload_of(data).get("code") if name == "error" else data


async def until(check):
    async with asyncio.timeout(60):
        while not check():
            await asyncio.sleep(0.002)


@pytest_asyncio.fixture
async def kit(tmp_path, monkeypatch):
    kit = Kit(tmp_path)
    monkeypatch.setattr(turn_runs, "turn_frames", kit.frames)
    monkeypatch.setattr(turn_runs, "PAUSE_SECONDS", 0.005)
    yield kit
    if kit.gate is not None:
        kit.gate.set()
    await kit.shut()


async def whole(kit, body):
    """Text, one question, one file, text: the usual turn."""
    yield text("Một ")
    yield text("hai. ")
    answer = await kit.ask("bước 1")
    row = await kit.make()
    yield artifact_frame(row)
    await kit.ask("bước 2")
    yield text(answer)
    yield DONE


def waiting(kit):
    """Keep CORE from answering until the returned event is set."""
    kit.gate = asyncio.Event()
    return kit.gate


# --- following --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_goes_on_without_its_page_and_a_later_one_gets_all_of_it(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn, page = kit.send()
    await until(lambda: page.answer == "Một hai. ")
    await page.close()
    assert turn.followers == 0 and not turn.task.done()
    late = Page(kit.turns.follow(turn))
    await until(lambda: late.answer == "Một hai. ")
    begin = payload_of(event_of(late.got[0])[1])
    assert begin == {"state": "begin", "saved": True, "account": str(kit.owner)}
    # Neighbouring text comes as one frame to those who come later.
    assert len(late.got) == 2
    gate.set()
    await late.task
    assert late.answer == "Một hai. đáp" and late.last == "[DONE]"
    assert kit.ran == ["a.docx"] and len(kit.attempts) == 1
    assert kit.turns.listed(kit.owner) == [
        {
            "turn_id": turn.turn_id,
            "conversation_id": turn.conversation_id,
            "state": "finished",
        }
    ]
    assert kit.turns.listed(uuid4()) == []
    assert kit.on_disk() == [turn.turn_id + ".done"]


@pytest.mark.asyncio
async def test_the_same_request_twice_runs_once(kit):
    await kit.open()
    kit.script = whole
    body = kit.body()
    (first, one), (second, two) = kit.send(body), kit.send(body)
    assert first is second
    await asyncio.gather(one.task, two.task)
    assert one.answer == two.answer == "Một hai. đáp"
    # Also when the answer is there already.
    third, three = kit.send(body)
    await three.task
    assert third is first and three.answer == one.answer
    assert len(kit.attempts) == 1 and kit.files() == ["a.docx"]


@pytest.mark.asyncio
async def test_a_refusal_stays_an_ordinary_error_and_frees_the_id(kit):
    await kit.open()
    kit.script = lambda kit, body: None
    body = kit.body()
    (_, one), (_, two) = kit.send(body), kit.send(body)
    for page in (one, two):
        with pytest.raises(HarnessError, match="tool_args_required"):
            await page.task
    assert kit.turns.turns == {} and kit.on_disk() == []
    kit.script = whole
    _, page = kit.send(body)
    await page.task
    assert page.last == "[DONE]"


@pytest.mark.asyncio
async def test_what_ends_before_it_began_is_removed_so_that_the_page_can_send_it_again(
    kit, monkeypatch
):
    async def paused(kit, body):
        yield queued_frame(2)
        yield error_frame("core_paused")

    await kit.open()
    kit.script, body = paused, kit.body()
    _, page = kit.send(body)
    await page.task
    assert page.last == "core_paused" and kit.on_disk() == []
    # Also when it then runs as without this module.
    with monkeypatch.context() as patch:
        patch.setattr(turn_runs, "OWNER_TURNS", 0)
        request = kit.request(kit.owner)
        assert kit.turns.claim(request, kit.owner, body, TurnClock()) is None
    assert kit.turns.turns == {}
    kit.script = whole
    _, page = kit.send(body)
    await page.task
    assert page.last == "[DONE]" and len(kit.attempts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["core_paused", "inference_busy", "stream_timeout"])
async def test_a_page_that_was_away_still_learns_why_nothing_came(kit, code):
    """Its chat was not on the screen, so it had given its connection back at ``begin``."""

    async def script(kit, body):
        yield queued_frame(2)
        await gate.wait()
        yield error_frame(code)

    await kit.open()
    kit.script, gate, body = script, asyncio.Event(), kit.body()
    turn, page = kit.send(body)
    await until(lambda: page.got)
    await page.close()
    gate.set()
    await turn.task
    assert [row["state"] for row in kit.turns.listed(kit.owner)] == ["finished"]
    for _ in range(2):
        found = kit.turns.find(kit.owner, turn.turn_id)
        page = Page(kit.turns.follow(found))
        await page.task
        assert page.last == code and page.begins == 1
    assert kit.on_disk() == []
    # It is kept for a few minutes only.
    kit.time.now += turn_runs.FAILED_SECONDS - 1
    await kit.turns.tidy()
    assert kit.turns.turns
    kit.time.now += 1
    await kit.turns.tidy()
    assert kit.turns.turns == {}


@pytest.mark.asyncio
async def test_what_came_to_nothing_is_bounded_and_pushes_no_answer_out(kit):
    async def paused(kit, body):
        yield error_frame("core_paused")

    await kit.open(store=False)
    kit.script = whole
    answer, page = kit.send()
    await page.task
    kit.script = paused
    for _ in range(turn_runs.MAX_OWNER_TURNS + 3):
        last, page = kit.send()
        await page.task
    await kit.turns.tidy()
    assert len(kit.turns.turns) == turn_runs.MAX_OWNER_TURNS + 1
    assert {answer.key, last.key} <= set(kit.turns.turns)


@pytest.mark.asyncio
async def test_an_error_after_some_work_is_kept_like_an_answer(kit):
    async def broken(kit, body):
        yield text("Nửa câu")
        yield error_frame("incomplete_completion")

    await kit.open()
    kit.script = broken
    turn, page = kit.send()
    await page.task
    again = Page(kit.turns.follow(turn))
    await again.task
    assert (again.answer, again.last) == ("Nửa câu", "incomplete_completion")
    assert kit.on_disk() == [turn.turn_id + ".done"]


@pytest.mark.asyncio
async def test_a_stored_answer_goes_in_time_after_a_restart_as_well(kit, monkeypatch):
    """Only its file says so then; with an hourly sweep it stayed there for up to an hour."""
    await kit.open()
    kit.script = whole
    turn, page = kit.send()
    await page.task
    await kit.turns.received(turn)
    await kit.shut()
    monkeypatch.setattr(turn_runs, "LOOK_SECONDS", 0.01)
    await kit.open()
    assert kit.on_disk() == [turn.turn_id + ".done"]
    real = kit.store.clock
    kit.store.clock = lambda: real() + 301
    kit.time.now += 301
    async with asyncio.timeout(5):
        while kit.on_disk():
            await asyncio.sleep(0.01)
    assert kit.turns.turns == {}


@pytest.mark.asyncio
async def test_a_stored_answer_stays_five_minutes_for_the_other_tabs(kit):
    await kit.open()
    kit.script = whole
    turn, page = kit.send()
    with pytest.raises(HarnessError, match="turn_running"):
        await kit.turns.received(turn)
    await page.task
    kit.time.now += 60
    await kit.turns.tidy()
    assert turn.frames is None
    await kit.turns.received(turn)
    kit.time.now += 299
    await kit.turns.tidy()
    other = Page(kit.turns.follow(kit.turns.find(kit.owner, turn.turn_id)))
    await other.task
    assert other.begins == 1 and other.answer == page.answer
    kit.time.now += 1
    await kit.turns.tidy()
    with pytest.raises(HarnessError, match="turn_not_found"):
        kit.turns.find(kit.owner, turn.turn_id)
    assert kit.on_disk() == []


@pytest.mark.asyncio
async def test_a_silent_turn_sends_comments(kit, monkeypatch):
    monkeypatch.setattr(turn_runs, "COMMENT_SECONDS", 0.005)
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    _, page = kit.send()
    await until(lambda: page.got[-1:] == [b": waiting\n\n"])
    gate.set()
    await page.task
    assert page.last == "[DONE]"


# --- who may ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_only_a_page_that_names_its_own_account_has_a_kept_turn(kit):
    await kit.open()
    claim = kit.turns.claim
    for name in (str(uuid4()), "keep"):
        with pytest.raises(HarnessError, match="chat_account_changed"):
            claim(kit.request(account=name), kit.owner, kit.body(), TurnClock())
    for request in (
        kit.request(account=""),
        kit.request(bearer=True),
        kit.request(api_key_id="0" * 12),
    ):
        assert claim(request, kit.owner, kit.body(), TurnClock()) is None
    for missing in ("turn_id", "conversation_id"):
        body = kit.body().model_copy(update={missing: None})
        assert claim(kit.request(), kit.owner, body, TurnClock()) is None
    kit.state.product_harness.inference.transport = None
    assert claim(kit.request(), kit.owner, kit.body(), TurnClock()) is None
    assert not kit.turns.durable and kit.attempts == []


@pytest.mark.asyncio
async def test_nobody_finds_the_turn_of_another_account(kit):
    await kit.open()
    kit.script = whole
    turn, page = kit.send()
    await page.task
    for owner, name in (
        (uuid4(), turn.turn_id),
        (kit.owner, str(uuid4())),
        (kit.owner, "x"),
    ):
        with pytest.raises(HarnessError, match="turn_not_found") as error:
            kit.turns.find(owner, name)
        assert error.value.status == 404
        with pytest.raises(HarnessError, match="turn_not_found"):
            await kit.turns.stop(owner, name)
    assert await kit.turns.forget(uuid4()) == 0
    assert kit.turns.find(kit.owner, turn.turn_id.upper()) is turn


@pytest.mark.asyncio
async def test_a_fifth_unfinished_turn_runs_as_before(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    pages = [kit.send()[1] for _ in range(4)]
    assert kit.turns.claim(kit.request(), kit.owner, kit.body(), TurnClock()) is None
    other = uuid4()
    assert kit.send(owner=other)[0] is not None
    gate.set()
    await asyncio.gather(*(page.task for page in pages))
    assert kit.send()[0] is not None


# --- stopping ---------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", ["preparing", "running", "queued", "waiting", "parked", "finished"]
)
async def test_a_stop_ends_a_turn_in_every_state_and_it_never_comes_back(kit, state):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    body = kit.body()
    if state == "queued":
        for _ in range(4):
            await kit.admission.acquire()
    if state == "waiting":
        kit.well = False
        gate.set()
    turn, page = kit.send(body)
    if state == "queued":
        await until(lambda: kit.admission.waited_for)
    elif state == "waiting":
        await until(lambda: turn.state == "waiting" and turn.task.done())
    elif state == "finished":
        gate.set()
        await page.task
    elif state != "preparing":
        await until(lambda: kit.asked)
    if state == "parked":
        await page.close()
        turn.ask("parked")
        await until(lambda: turn.state == "parked" and turn.task.done())
    await kit.turns.stop(kit.owner, turn.turn_id)
    assert kit.on_disk() == [] and kit.turns.turns == {}
    await asyncio.wait({page.task})
    if state == "preparing":
        assert str(page.task.exception()) == "turn_stopped"
    if state != "finished":
        assert DONE not in page.got
        assert not kit.admission._held
    with pytest.raises(HarnessError, match="turn_stopped"):
        kit.send(body)
    attempts = len(kit.attempts)
    await kit.shut()
    await kit.open()
    kit.well = True
    gate.set()
    await asyncio.sleep(0.05)
    assert kit.turns.turns == {} and len(kit.attempts) == attempts


@pytest.mark.asyncio
async def test_a_stop_that_comes_before_its_request_holds_for_ten_minutes(kit):
    await kit.open()
    kit.script, body = whole, kit.body()
    with pytest.raises(HarnessError, match="turn_not_found"):
        await kit.turns.stop(kit.owner, str(body.turn_id))
    with pytest.raises(HarnessError, match="turn_stopped"):
        kit.send(body)
    # The id is that of this account alone.
    assert kit.send(body, owner=uuid4())[0] is not None
    kit.time.now += 600
    assert kit.send(body)[0] is not None


@pytest.mark.asyncio
async def test_deleted_conversations_take_their_turns_with_them(kit):
    await kit.open()
    kit.script = whole
    gone, stays = uuid4(), uuid4()
    turns = [kit.send(kit.body(conversation_id=chat)) for chat in (gone, gone, stays)]
    await asyncio.gather(*(page.task for _, page in turns))
    assert await kit.turns.forget(kit.owner, [str(gone)]) == 2
    assert [row["conversation_id"] for row in kit.turns.listed(kit.owner)] == [
        str(stays)
    ]
    assert kit.on_disk() == [turns[2][0].turn_id + ".done"]
    gate = waiting(kit)
    body = kit.body()
    running, page = kit.send(body)
    await until(lambda: page.got)
    assert await kit.turns.forget(kit.owner) == 2
    assert kit.on_disk() == [] and running.task.done()
    # A request of the deleted conversation that is still on its way brings nothing back.
    with pytest.raises(HarnessError, match="turn_stopped"):
        kit.send(body)
    gate.set()


# --- CORE goes away -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_goes_on_when_core_is_back_and_does_nothing_twice(kit):
    async def script(kit, body):
        yield text("Đầu. ")
        await kit.ask("bước 1")
        row = await kit.make()
        yield artifact_frame(row)
        if kit.attempts == [str(body.turn_id)]:
            kit.well = False
        yield text(await kit.ask("bước 2"))
        yield DONE

    await kit.open()
    kit.script = script
    turn, page = kit.send()
    await until(lambda: turn.state == "waiting" and turn.task.done())
    # The page reads the log in a task of its own, so its last frame can come a moment later.
    await until(lambda: page.got[-1:] == turn.frames[-1:])
    # No place is held, and the page is told what it waits for.
    assert kit.admission.taken == 0 and kit.pool.free() == kit.pool.pool
    assert payload_of(event_of(page.got[-1])[1]) == {
        "state": "waiting",
        "holder": "core",
    }
    assert kit.turns.listed(kit.owner)[0]["state"] == "waiting"
    assert page.answer == "Đầu. "
    await asyncio.sleep(0.03)
    assert len(kit.attempts) == 1
    kit.well = True
    await page.task
    assert page.begins == 2 and page.answer == "Đầu. đáp" and page.last == "[DONE]"
    assert kit.asked == ["bước 1", "bước 2", "bước 2"]
    assert kit.ran == ["a.docx"] and kit.files() == ["a.docx"]


@pytest.mark.asyncio
async def test_after_a_lost_core_turns_go_on_one_at_a_time(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    sent = [kit.send(owner=owner) for owner in (kit.owner, uuid4(), uuid4())]
    await until(lambda: len(kit.asked) == 3)
    assert kit.most == 3
    kit.well = False
    gate.set()
    await until(lambda: all(turn.state == "waiting" for turn, _ in sent))
    kit.most, kit.well = 0, True
    await asyncio.gather(*(page.task for _, page in sent))
    assert kit.most == 1 and len(kit.attempts) == 6
    assert all(page.last == "[DONE]" for _, page in sent)


@pytest.mark.asyncio
async def test_a_turn_that_loses_core_twice_is_given_up(kit):
    async def script(kit, body):
        yield artifact_frame(await kit.make())
        kit.fails = 1
        await kit.ask("hỏng")
        yield DONE

    await kit.open()
    kit.script = script
    turn, page = kit.send()
    await page.task
    assert page.last == "turn_gave_up" and len(kit.attempts) == 2
    # What it made is the person's all the same.
    last = [name for name, _ in map(event_of, page.got[-2:])]
    assert last == ["artifact", "error"] and kit.ran == ["a.docx"]
    assert turn.state == "finished" and kit.on_disk() == [turn.turn_id + ".done"]


@pytest.mark.asyncio
async def test_a_question_sent_while_core_is_away_waits_and_counts_no_fault(kit):
    await kit.open()
    kit.script, kit.well = whole, False
    first, one = kit.send()
    await until(lambda: first.state == "waiting" and first.task.done())
    second, two = kit.send()
    await until(lambda: second.state == "waiting")
    assert (first.unclean, second.unclean) == (1, 0) and len(kit.attempts) == 1
    kit.well = True
    await asyncio.gather(one.task, two.task)
    assert one.last == two.last == "[DONE]"


@pytest.mark.asyncio
async def test_nothing_is_taken_up_beside_a_gpu_job_or_the_probe_of_the_sandbox(kit):
    await kit.open()
    kit.script, kit.well = whole, False
    turn, page = kit.send()
    await until(lambda: turn.state == "waiting" and turn.task.done())
    busy, probe = [True], asyncio.get_running_loop().create_future()
    kit.state.gpu_jobs = SimpleNamespace(busy=lambda: busy[0])
    kit.state.code_probe = probe
    kit.well = True
    await asyncio.sleep(0.03)
    assert len(kit.attempts) == 1
    busy[0] = False
    await asyncio.sleep(0.03)
    assert len(kit.attempts) == 1
    probe.set_result(None)
    await page.task
    assert page.last == "[DONE]"


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["gpu", "probe"])
async def test_nothing_is_taken_up_beside_what_began_while_core_was_asked(kit, what):
    await kit.open()
    kit.script, kit.well = whole, False
    turn, page = kit.send()
    await until(lambda: turn.state == "waiting" and turn.task.done())
    busy, probe = [False], asyncio.get_running_loop().create_future()
    kit.state.gpu_jobs = SimpleNamespace(busy=lambda: busy[0])
    asked, answer = asyncio.Event(), asyncio.Event()

    async def healthy(_url):
        asked.set()
        await answer.wait()
        return True

    kit.pool.healthy = healthy
    await asked.wait()
    if what == "gpu":
        busy[0] = True
    else:
        kit.state.code_probe = probe
    kit.well = True
    answer.set()
    await asyncio.sleep(0.03)
    assert len(kit.attempts) == 1
    busy[0] = False
    probe.set_result(None)
    await page.task
    assert page.last == "[DONE]" and len(kit.attempts) == 2


@pytest.mark.asyncio
async def test_a_busy_queue_or_a_pause_is_no_fault_of_a_turn_that_goes_on(kit):
    async def script(kit, body):
        yield text("Một")
        await kit.ask("bước 1")
        count = len(kit.attempts)
        if count == 1:
            kit.fails = 1
            await kit.ask("bước 2")
        if count < 6:
            yield error_frame("core_paused" if count % 2 else "inference_busy")
            return
        yield DONE

    await kit.open()
    kit.script = script
    turn, page = kit.send()
    await page.task
    assert page.last == "[DONE]" and len(kit.attempts) == 6
    # A page that reads slowly passes over attempts that are gone, so they are counted on the turn.
    assert turn.run == 6 and page.answer == "Một"


@pytest.mark.asyncio
async def test_a_turn_that_never_gets_a_place_ends_with_that(kit):
    async def script(kit, body):
        yield text("Một")
        yield error_frame("inference_busy")

    await kit.open()
    kit.script = script
    _, page = kit.send()
    await page.task
    assert page.last == "inference_busy"
    assert len(kit.attempts) == turn_runs.MAX_BUSY + 1


@pytest.mark.asyncio
async def test_a_run_that_takes_another_way_makes_nothing_and_shows_the_files(kit):
    async def script(kit, body):
        first = len(kit.attempts) == 1
        yield artifact_frame(await kit.make("a.docx" if first else "b.docx"))
        kit.fails = 1
        await kit.ask("hỏng")
        yield DONE

    await kit.open()
    kit.script = script
    _, page = kit.send()
    await page.task
    assert page.last == "turn_changed" and kit.files() == ["a.docx"]
    assert payload_of(event_of(page.got[-2])[1])["name"] == "a.docx"


# --- nobody watches -----------------------------------------------------------------------------


async def unwatched(kit, **more):
    """A running turn whose page was closed."""
    turn, page = kit.send(**more)
    count = len(kit.attempts)
    await until(lambda: page.answer and len(kit.asked) > count - 1)
    await page.close()
    return turn


@pytest.mark.asyncio
async def test_a_turn_nobody_watches_makes_way_after_two_minutes(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn = await unwatched(kit)
    kit.turns.look()
    kit.time.now += 300
    kit.turns.look()
    assert turn.wish is None, "nobody waits"
    for _ in range(3):
        await kit.admission.acquire()
    other = asyncio.create_task(kit.admission.acquire(uuid4()))
    await until(lambda: kit.admission.waited_for)
    # A page that asks for the list watches all turns of its account.
    kit.turns.listed(kit.owner)
    kit.turns.look()
    assert turn.wish is None
    kit.time.now += 60
    kit.turns.look()
    kit.time.now += 59
    kit.turns.look()
    assert turn.wish is None
    kit.time.now += 1
    kit.turns.look()
    await other
    await until(lambda: turn.task.done())
    assert turn.state == "parked"
    gate.set()
    for _ in range(3):
        kit.admission.release()
    await asyncio.sleep(0.03)
    assert turn.state == "parked" and len(kit.attempts) == 1
    page = Page(kit.turns.follow(turn))
    await page.task
    assert page.last == "[DONE]" and page.answer == "Một hai. đáp"
    assert len(kit.attempts) == 2 and turn.unclean == 0


@pytest.mark.asyncio
async def test_a_turn_that_waits_itself_does_not_make_way_for_itself(kit):
    await kit.open()
    kit.script = whole
    for _ in range(4):
        await kit.admission.acquire()
    turn, page = kit.send()
    await until(lambda: kit.admission.waited_for)
    await page.close()
    kit.time.now += 60
    kit.turns.look()
    kit.time.now += 300
    kit.turns.look()
    assert turn.wish is None
    for _ in range(4):
        kit.admission.release()
    await until(lambda: turn.state == "finished")


@pytest.mark.asyncio
async def test_looking_in_does_not_start_the_thirty_minutes_again(kit):
    await kit.open()
    kit.script, _ = whole, waiting(kit)
    turn = await unwatched(kit)
    for _ in range(2):
        kit.time.now += 60
        kit.turns.look()
        kit.time.now += 830
        kit.turns.look()
        page = Page(kit.turns.follow(turn))
        await until(lambda: page.got)
        kit.turns.look()
        await page.close()
    assert turn.alone == 1780 and turn.wish is None and turn.state == "running"
    kit.time.now += turn_runs.WATCHED_SECONDS
    kit.turns.look()
    await until(lambda: turn.task.done())
    assert turn.state == "parked"


@pytest.mark.asyncio
async def test_one_account_has_one_running_turn_that_nobody_watches(kit):
    await kit.open()
    kit.script, _ = whole, waiting(kit)
    first = await unwatched(kit)
    kit.time.now += 1
    second = await unwatched(kit)
    other = await unwatched(kit, owner=uuid4())
    kit.time.now += turn_runs.WATCHED_SECONDS
    kit.turns.look()
    await until(lambda: second.task.done())
    assert (first.state, second.state, other.state) == ("running", "parked", "running")


@pytest.mark.asyncio
async def test_an_unsaved_turn_that_nobody_watches_ends(kit):
    """There is nothing to go on from; today it would end as soon as its page is closed."""
    await kit.open(store=False)
    kit.script, _ = whole, waiting(kit)
    turn, page = kit.send()
    await until(lambda: page.answer)
    assert payload_of(event_of(page.got[0])[1])["saved"] is False
    assert not kit.turns.durable
    await page.close()
    kit.time.now += 1
    kit.turns.look()
    kit.time.now += 1800
    kit.turns.look()
    await until(lambda: turn.state == "finished")
    page = Page(kit.turns.follow(turn))
    await page.task
    assert page.last == "turn_gave_up" and page.answer == "Một hai. "


# --- the app stops and starts ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_goes_on_in_the_next_app_with_what_it_has(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn, page = kit.send()
    gate.set()
    await until(lambda: "bước 2" in kit.asked or page.task.done())
    await page.task
    await kit.shut()
    # A finished answer is delivered by the next app.
    await kit.open()
    kept = kit.turns.find(kit.owner, turn.turn_id)
    assert kept.state == "finished" and kept.conversation_id == turn.conversation_id
    late = Page(kit.turns.follow(kept))
    await late.task
    assert late.answer == page.answer and late.last == "[DONE]"
    # An unfinished one goes on.
    gate = waiting(kit)
    kit.asked.clear()
    body = kit.body(content="Câu khác")
    turn, page = kit.send(body)
    await until(lambda: kit.asked)
    await kit.shut()
    await asyncio.wait({page.task})
    assert DONE not in page.got and turn.turn_id + ".jsonl" in kit.on_disk()
    gate.set()
    await kit.open()
    again = kit.turns.find(kit.owner, turn.turn_id)
    page = Page(kit.turns.follow(again))
    await page.task
    assert page.last == "[DONE]" and again.unclean == 0
    assert kit.attempts.count(turn.turn_id) == 2


@pytest.mark.asyncio
async def test_ten_clean_restarts_do_not_use_a_turn_up_but_two_kills_do(kit):
    kit.script = whole
    await kit.open()
    waiting(kit)
    turn, _ = kit.send()
    for _ in range(10):
        count = len(kit.attempts)
        await until(lambda: kit.asked)
        kit.asked.clear()
        await kit.shut()
        await kit.open()
        await until(lambda: len(kit.attempts) > count)
    found = kit.turns.find(kit.owner, turn.turn_id)
    assert found.unclean == 0
    for _ in range(2):
        # Killed: nothing is said of the end of the attempt.
        await until(lambda: kit.asked)
        kit.asked.clear()
        log = next((kit.folder / "state-turns").rglob("*.jsonl"))
        as_it_was = log.read_bytes()
        count = len(kit.attempts)
        await kit.shut()
        log.write_bytes(as_it_was)
        await kit.open()
        await until(
            lambda: len(kit.attempts) > count or not kit.on_disk()[0].endswith("l")
        )
    found = kit.turns.find(kit.owner, turn.turn_id)
    page = Page(kit.turns.follow(found))
    await page.task
    assert page.last == "turn_gave_up" and len(kit.attempts) == count


@pytest.mark.asyncio
async def test_a_parked_turn_stays_parked_until_somebody_opens_it(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn = await unwatched(kit)
    turn.ask("parked")
    await until(lambda: turn.task.done())
    await kit.shut()
    gate.set()
    await kit.open()
    await asyncio.sleep(0.03)
    found = kit.turns.find(kit.owner, turn.turn_id)
    assert found.state == "parked" and len(kit.attempts) == 1
    page = Page(kit.turns.follow(found))
    await page.task
    assert page.last == "[DONE]"


@pytest.mark.asyncio
async def test_watched_turns_go_first_and_accounts_in_turn(kit):
    await kit.open()
    kit.script, kit.well = whole, False
    other = uuid4()
    names = {}
    for name, owner in (("a1", kit.owner), ("a2", kit.owner), ("b1", other)):
        turn, page = kit.send(owner=owner)
        names[turn.turn_id] = name
        await until(lambda: turn.state == "waiting" and turn.task.done())
        await page.close()
    await kit.shut()
    kit.attempts.clear()
    await kit.open()
    kit.turns.listed(other)
    kit.well = True
    await until(lambda: len(kit.turns.turns) == 3 and not kit.turns.in_line)
    await until(lambda: all(t.state == "finished" for t in kit.turns.turns.values()))
    assert [names[item] for item in kit.attempts] == ["b1", "a1", "a2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, None])
async def test_the_turns_of_a_gone_account_end_and_an_unknown_one_waits(kit, active):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn, _ = kit.send()
    await until(lambda: kit.asked)
    await kit.shut()
    gate.set()
    kit.active[kit.owner] = active
    await kit.open()
    await asyncio.sleep(0.03)
    assert len(kit.attempts) == 1
    if active is False:
        assert kit.turns.turns == {} and kit.on_disk() == []
        return
    assert kit.turns.find(kit.owner, turn.turn_id).state == "waiting"
    kit.active.clear()
    kit.time.now += 60
    await until(lambda: kit.turns.turns[turn.key].state == "finished")


@pytest.mark.asyncio
async def test_a_key_revoked_while_its_turn_runs_ends_it_with_the_sweep(kit):
    await kit.open()
    kit.script, _ = whole, waiting(kit)
    turn, page = kit.send()
    await until(lambda: kit.asked)
    kit.active[kit.owner] = None
    await kit.turns.sweep()
    assert turn.state == "running"
    kit.active[kit.owner] = False
    await kit.turns.sweep()
    await page.task
    assert kit.turns.turns == {} and kit.on_disk() == [] and DONE not in page.got


@pytest.mark.asyncio
async def test_an_account_that_goes_while_its_turn_waits_is_asked_about_again(kit):
    await kit.open()
    kit.script, kit.well = whole, False
    turn, page = kit.send()
    await until(lambda: turn.state == "waiting" and turn.task.done())
    kit.active[kit.owner] = False
    kit.well = True
    await page.task
    assert len(kit.attempts) == 1 and DONE not in page.got
    assert kit.turns.turns == {} and kit.on_disk() == []


@pytest.mark.asyncio
async def test_a_record_of_another_format_ends_only_its_own_turn(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    (bad, _), (good, _) = kit.send(), kit.send()
    await until(lambda: len(kit.asked) == 2)
    await kit.shut()
    gate.set()
    log = next((kit.folder / "state-turns").rglob(bad.turn_id + ".jsonl"))
    head, _, rest = log.read_bytes().partition(b"\n")
    log.write_bytes(json.dumps({**json.loads(head), "v": 99}).encode() + b"\n" + rest)
    await kit.open()
    pages = [
        Page(kit.turns.follow(kit.turns.find(kit.owner, turn.turn_id)))
        for turn in (bad, good)
    ]
    await asyncio.gather(*(page.task for page in pages))
    assert [page.last for page in pages] == ["turn_changed", "[DONE]"]


@pytest.mark.asyncio
async def test_a_parked_turn_that_has_to_wait_is_tried_again_by_itself(kit):
    """Nobody else waits, so the line is asleep while the key file cannot be read."""
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn = await unwatched(kit)
    turn.ask("parked")
    await until(lambda: turn.task.done() and turn.state == "parked")
    await until(lambda: not kit.turns.wake.is_set())
    gate.set()
    kit.active[kit.owner] = None
    page = Page(kit.turns.follow(turn))
    await until(lambda: turn.again_at)
    assert turn.state == "waiting" and len(kit.attempts) == 1
    kit.active.clear()
    kit.time.now += turn_runs.LATER_SECONDS
    async with asyncio.timeout(10):
        await page.task
    assert page.last == "[DONE]" and len(kit.attempts) == 2


@pytest.mark.asyncio
async def test_a_page_that_opens_a_turn_while_it_is_parked_gets_its_answer(kit):
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn = await unwatched(kit)
    gate.set()
    turn.ask("parked")
    page = Page(kit.turns.follow(turn))
    async with asyncio.timeout(10):
        await page.task
    assert page.last == "[DONE]" and len(kit.attempts) == 2


@pytest.mark.asyncio
async def test_a_page_whose_first_read_comes_after_the_parking_gets_its_answer(kit):
    """It opened the turn in the last moment of the attempt, and reads its frames only later."""
    await kit.open()
    kit.script, gate = whole, waiting(kit)
    turn = await unwatched(kit)
    gate.set()
    keep, opened = turn.record.yielded, []

    async def yielded(why):
        await keep(why)
        opened.append(await kit.turns.follow(turn))

    turn.record.yielded = yielded
    turn.ask("parked")
    await until(lambda: opened and turn.task.done())

    async def later():
        return opened[0]

    page = Page(later())
    async with asyncio.timeout(10):
        await page.task
    assert page.last == "[DONE]" and len(kit.attempts) == 2


@pytest.mark.asyncio
async def test_a_page_in_a_hidden_tab_still_watches(kit):
    """A browser lets its timers run about once a minute."""
    await kit.open()
    kit.script, _ = whole, waiting(kit)
    made = [await unwatched(kit) for _ in range(2)]
    for _ in range(3):
        kit.turns.listed(kit.owner)
        for _ in range(13):
            kit.time.now += 5
            kit.turns.look()
    assert [turn.wish for turn in made] == [None, None]


@pytest.mark.asyncio
async def test_a_stopped_turn_the_disk_kept_is_deleted_later(kit, monkeypatch):
    await kit.open()
    kit.script, _ = whole, waiting(kit)
    turn, page = kit.send()
    await until(lambda: kit.asked)

    def broken(*_):
        raise TurnStoreError("turn_store_unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(kit.store, "delete", broken)
        with pytest.raises(HarnessError, match="turn_store_unavailable"):
            await kit.turns.stop(kit.owner, turn.turn_id)
        kit.time.now += turn_runs.LATER_SECONDS
        await kit.turns.tidy()
        assert turn.key in kit.turns.turns and kit.on_disk()
    await kit.turns.tidy()
    assert kit.on_disk(), "not at once again"
    kit.time.now += turn_runs.LATER_SECONDS
    await kit.turns.tidy()
    assert kit.turns.turns == {} and kit.on_disk() == []
    await page.task


# --- approval cards ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_approval_card_is_never_on_disk_and_ends_with_its_time(kit):
    secret = "Người nhận: bi-mat@example.com"

    async def script(kit, body):
        await kit.ask(secret)
        approval = {"kind": "connector_action", "preview": secret}
        row = {"state": "rejected", "code": "approval_required", "approval": approval}
        yield sse(row, event="tool_result")
        yield error_frame("approval_required")

    await kit.open()
    kit.script = script
    for way in ("received", "time"):
        turn, page = kit.send()
        await page.task
        assert page.last == "approval_required"
        assert kit.on_disk() == []
        again = Page(kit.turns.follow(kit.turns.find(kit.owner, turn.turn_id)))
        await again.task
        assert secret in b"".join(again.got).decode()
        if way == "received":
            await kit.turns.received(turn)
        else:
            kit.time.now += 899
            await kit.turns.tidy()
            assert kit.turns.turns
            kit.time.now += 1
            await kit.turns.tidy()
        assert kit.turns.turns == {}
