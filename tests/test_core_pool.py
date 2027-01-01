"""Room in the shared memory of CORE: never overbooked, always given back, people first (ADR-258)."""

import asyncio
import json
import random
import time

import httpx
import pytest

from apps.api.routes import chat
from apps.api.services import document_ocr, files
from apps.api.services.llama_gateway import GatewayError, LlamaGateway
from apps.harness import core_pool
from apps.harness.core_pool import CoreTransport
from src.infrastructure.inference.core_vision_chat import CoreVisionChatAdapter

BASE = "http://core.test"
FULL = {"error": {"code": 500, "message": "Context size has been exceeded."}}


class Parts(httpx.AsyncByteStream):
    """A reply body in parts, with a gate before the last one."""

    def __init__(self, core, need, parts, gate=None):
        self.core, self.need, self.parts, self.gate = core, need, parts, gate
        self.open = True

    async def __aiter__(self):
        for index, part in enumerate(self.parts):
            if self.gate is not None and index == len(self.parts) - 1:
                await self.gate.wait()
            yield part
        self.stop()

    def stop(self):
        if self.open:
            self.open = False
            self.core.running -= self.need
            self.core.calls -= 1

    async def aclose(self):
        # As llama.cpp: it notices the closed connection only a little later.
        asyncio.get_running_loop().call_later(0.05, self.stop)


class Core(httpx.AsyncBaseTransport):
    """A made CORE: counts what runs at once, and breaks as llama.cpp does when it is too much."""

    def __init__(self, pool=1000):
        self.pool, self.running, self.calls = pool, 0, 0
        self.most, self.most_calls = 0, 0
        self.seen, self.bodies, self.gate = [], [], None
        self.answer = None
        self.counted = True

    async def handle_async_request(self, request):
        self.seen.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            if not self.counted:
                return httpx.Response(404)
            body = json.loads(request.content)
            return httpx.Response(200, json={"input_tokens": body.get("prompt", 1)})
        if request.url.path != core_pool.CHAT:
            return httpx.Response(200, json={"path": request.url.path})
        self.bodies.append(request)
        body = json.loads(request.content)
        if self.answer is not None:
            made = self.answer(body)
            if made is not None:
                return made
        # llama.cpp ends one answer alone at the context size.
        need = min(self.pool, body["prompt"] + body.get("max_tokens", 0))
        self.running, self.calls = self.running + need, self.calls + 1
        self.most = max(self.most, self.running)
        self.most_calls = max(self.most_calls, self.calls)
        usage = f'"usage":{{"prompt_tokens":{body.get("used", body["prompt"])}}}}}'
        parts = [b'{"choices":[],', usage.encode()]
        if body.get("stream"):
            parts = [b'data: {"choices":[]}\n\n', b"data: [DONE]\n\n", b""]
        stream = Parts(self, need, parts, self.gate)
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            await stream.aclose()
            raise
        return httpx.Response(200, stream=stream)


class Known(httpx.AsyncBaseTransport):
    """Say that the model "m" is loaded, and send everything else on."""

    def __init__(self, inner):
        self.inner = inner

    async def handle_async_request(self, request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        return await self.inner.handle_async_request(request)


@pytest.fixture
def quick(monkeypatch):
    """The waits after a closed connection and for room, short enough for a test."""
    monkeypatch.setattr(core_pool, "CLOSED_SECONDS", 0.1)
    monkeypatch.setattr(core_pool, "SPARE_TOKENS", 0)
    monkeypatch.setattr(core_pool, "SMALL_TOKENS", 100)


async def call(pool, prompt, output, behind=False, **more):
    """Send one call and read its whole reply."""
    token = core_pool.BEHIND.set(behind)
    try:
        async with httpx.AsyncClient(base_url=BASE, transport=pool) as client:
            return await client.post(
                core_pool.CHAT, json=dict(prompt=prompt, max_tokens=output, **more)
            )
    finally:
        core_pool.BEHIND.reset(token)


async def until(check, seconds=2):
    """Wait until something is true."""
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.001)


def test_the_memory_is_never_overbooked_whatever_ends_a_call(quick):
    """Random sizes, stops and errors: CORE never holds more, and all room comes back."""

    async def run():
        chance = random.Random(9)
        core = Core()
        core.answer = lambda body: (
            httpx.Response(body["status"], json={}) if "status" in body else None
        )
        pool = CoreTransport(4, 1000, core)

        async def one():
            more = (
                {"status": chance.choice([400, 500])} if chance.random() < 0.2 else {}
            )
            task = asyncio.create_task(
                call(
                    pool,
                    chance.randint(1, 500),
                    chance.randint(1, 700),
                    behind=chance.random() < 0.3,
                    **more,
                )
            )
            if chance.random() < 0.3:
                await asyncio.sleep(chance.random() / 100)
                task.cancel()
            await asyncio.wait([task])

        await asyncio.gather(*(one() for _ in range(200)))
        await until(lambda: pool.free() == 1000)
        assert core.most <= 1000 and core.most_calls <= 4
        assert not pool._line and not pool._booked

    asyncio.run(run())


def test_room_returns_at_once_after_a_whole_reply_or_a_refusal(quick):
    """A read reply, a refused connection, an error status and a stream read to [DONE]."""

    async def run():
        core = Core()
        pool = CoreTransport(4, 1000, core)
        assert (await call(pool, 200, 300)).status_code == 200
        assert pool.free() == 1000
        core.answer = lambda body: httpx.Response(500, json={"error": "other"})
        assert (await call(pool, 200, 300)).status_code == 500
        assert pool.free() == 1000 and len(core.bodies) == 2

        def refuse(body):
            raise httpx.ConnectError("refused")

        core.answer = refuse
        with pytest.raises(httpx.ConnectError):
            await call(pool, 200, 300)
        assert pool.free() == 1000
        core.answer, core.gate = None, asyncio.Event()
        async with httpx.AsyncClient(base_url=BASE, transport=pool) as client:
            body = dict(prompt=200, max_tokens=300, stream=True)
            async with client.stream("POST", core_pool.CHAT, json=body) as reply:
                async for part in reply.aiter_bytes():
                    if part.endswith(core_pool.END):
                        break
                # The reply is still open, as while the caller goes on to its next call.
                assert pool.free() == 1000

    asyncio.run(run())


def test_a_reply_left_early_keeps_its_room_until_core_has_stopped(quick):
    """llama.cpp notices a closed connection only later; until then its tokens are in use."""

    async def run():
        core = Core()
        core.gate = asyncio.Event()
        pool = CoreTransport(4, 1000, core)
        async with httpx.AsyncClient(base_url=BASE, transport=pool) as client:
            body = dict(prompt=200, max_tokens=300, stream=True)
            async with client.stream("POST", core_pool.CHAT, json=body) as reply:
                async for _ in reply.aiter_bytes():
                    break
        assert pool.free() == 500
        await until(lambda: pool.free() == 1000)

        task = asyncio.create_task(call(pool, 200, 300))
        await until(lambda: pool.free() == 500)
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.wait([task])
        assert pool.free() == 500
        await until(lambda: pool.free() == 1000)

    asyncio.run(run())


def test_people_go_first_and_a_whole_call_is_not_overtaken(quick):
    """The line: people before background work, then as they came."""

    async def run():
        core = Core()
        core.gate = asyncio.Event()
        pool = CoreTransport(4, 1000, core)
        order = []

        async def named(name, *sizes, **more):
            await call(pool, *sizes, **more)
            order.append(name)

        tasks = [asyncio.create_task(named("first", 200, 200))]
        await until(lambda: core.calls == 1)
        tasks.append(asyncio.create_task(named("reading", 300, 300, behind=True)))
        await until(lambda: len(pool._line) == 1)
        tasks.append(asyncio.create_task(named("whole", 500, 900)))
        await until(lambda: len(pool._line) == 2)
        # It would fit beside the first one, but the whole call waits longer.
        tasks.append(asyncio.create_task(named("later", 150, 150)))
        await until(lambda: len(pool._line) == 3)
        assert core.calls == 1
        core.gate.set()
        await asyncio.gather(*tasks)
        assert [json.loads(x.content)["prompt"] for x in core.bodies] == [
            200,
            500,
            150,
            300,
        ]

    asyncio.run(run())


def test_a_small_call_passes_the_first_of_the_line_only_for_a_short_time(
    quick, monkeypatch
):
    """A closed question is answered while a large call waits, and cannot starve it."""

    async def run():
        core = Core()
        core.gate = asyncio.Event()
        pool = CoreTransport(4, 1000, core)
        first = asyncio.create_task(call(pool, 400, 400))
        await until(lambda: core.calls == 1)
        whole = asyncio.create_task(call(pool, 500, 500))
        await until(lambda: pool._line)
        small = asyncio.create_task(call(pool, 40, 40))
        await until(lambda: core.calls == 2)
        monkeypatch.setattr(core_pool, "PASS_SECONDS", 0)
        late = asyncio.create_task(call(pool, 41, 40))
        await until(lambda: len(pool._line) == 2)
        assert core.calls == 2
        core.gate.set()
        await asyncio.gather(first, whole, small, late)
        prompts = [json.loads(x.content)["prompt"] for x in core.bodies]
        assert prompts == [400, 40, 500, 41]

    asyncio.run(run())


def test_a_person_makes_background_work_give_its_room_back(quick):
    """Asked once with what is lacking; nobody is asked for a call of background work."""

    async def run():
        core = Core()
        core.gate = asyncio.Event()
        pool = CoreTransport(4, 1000, core)
        holder, asked, changed = object(), [], []
        reading = asyncio.create_task(call(pool, 400, 200, behind=holder))
        await until(lambda: core.calls == 1)
        assert pool.held(holder) == 600 and pool.held(object()) == 0

        def short(tokens):
            asked.append(tokens)
            reading.cancel()

        pool.on_short = short
        pool.on_change = lambda: changed.append(pool.free())
        other = asyncio.create_task(call(pool, 400, 200, behind=True))
        await until(lambda: pool._line)
        assert not asked
        person = asyncio.create_task(call(pool, 300, 300))
        await asyncio.wait([reading])
        another = asyncio.create_task(call(pool, 100, 100))
        await until(lambda: core.calls == 2)
        # 600 and the 100 kept for small calls, where 400 are free.
        assert asked == [300] and changed
        core.gate.set()
        await asyncio.gather(person, other, another)

    asyncio.run(run())


def test_a_call_that_core_broke_is_sent_once_more_with_the_whole_memory(quick):
    """Another program filled the memory: the answer comes, and a second failure is told."""

    async def run():
        core = Core()
        pool = CoreTransport(4, 1000, core)
        booked = []

        def broken(body):
            booked.append(1000 - pool.free())
            return httpx.Response(500, json=FULL) if len(booked) == 1 else None

        core.answer = broken
        assert (await call(pool, 100, 100)).status_code == 200
        assert booked == [200, 1000] and pool.free() == 1000
        core.answer = lambda body: httpx.Response(500, json=FULL)
        core.bodies.clear()
        assert (await call(pool, 100, 100)).status_code == 500
        assert len(core.bodies) == 2 and pool.free() == 1000

    asyncio.run(run())


def test_what_cannot_be_counted_books_everything(quick, caplog):
    """No output limit, or no count from CORE: the call runs alone."""

    async def run():
        core = Core()
        core.gate = asyncio.Event()
        pool = CoreTransport(4, 1000, core)
        async with httpx.AsyncClient(base_url=BASE, transport=pool) as client:
            open_end = asyncio.create_task(
                client.post(core_pool.CHAT, json=dict(prompt=10))
            )
            await until(lambda: core.calls == 1)
            assert pool.free() == 0
            core.gate.set()
            await open_end
        core.gate, core.counted = asyncio.Event(), False
        uncounted = asyncio.create_task(call(pool, 10, 10))
        await until(lambda: core.calls == 1)
        assert pool.free() == 0
        core.gate.set()
        await uncounted

    asyncio.run(run())
    assert "core_room_uncounted" in caplog.text


def test_a_count_below_what_core_used_is_logged_without_text(quick, caplog):
    """The alarm of the whole booking: CORE read more than was booked."""

    async def run():
        pool = CoreTransport(4, 1000, Core())
        await call(pool, 100, 100, used=100)
        assert "core_room_short" not in caplog.text
        await call(pool, 100, 100, used=130)

    asyncio.run(run())
    assert "core_room_short booked=100 used=130" in caplog.text


def test_waiting_is_told_to_the_turn_and_ends_with_a_pool_timeout(quick, monkeypatch):
    """The turn can say what it waits for; the limit is an httpx error, as callers expect."""

    async def run():
        core = Core()
        core.gate = asyncio.Event()
        pool = CoreTransport(4, 1000, core)
        first = asyncio.create_task(call(pool, 500, 500))
        await until(lambda: core.calls == 1)
        turn = {"waits": None}
        core_pool.TURN.set(turn)
        waiting = asyncio.create_task(call(pool, 100, 100))
        await until(lambda: turn["waits"] == "inference")
        waiting.cancel()
        await asyncio.wait([waiting])
        assert turn["waits"] is None and not pool._line
        monkeypatch.setattr(core_pool, "WAIT_SECONDS", 0.05)
        with pytest.raises(httpx.PoolTimeout) as raised:
            await call(pool, 100, 100)
        assert core_pool.no_room(raised.value)
        assert not pool._line and pool.free() == 0
        # The old gateway wraps it: the person must still read "busy", not "unavailable".
        gateway = LlamaGateway(BASE, "m", Known(pool))
        with pytest.raises(GatewayError) as raised:
            await gateway.complete([{"role": "user", "content": "x"}])
        assert core_pool.no_room(raised.value)
        assert not core_pool.no_room(GatewayError("other"))
        # Waiting for room before a short clock only gives up; it is no error.
        started = time.monotonic()
        assert await pool.room(100) is False
        assert time.monotonic() - started >= 0.04
        core.gate.set()
        await first
        monkeypatch.setattr(core_pool, "KEPT_SECONDS", 0.05)
        # Kept for the next call from here, and given back when none comes.
        assert await pool.room(100) is True and pool.free() == 900
        await until(lambda: pool.free() == 1000)

    asyncio.run(run())


def test_room_for_an_inference_without_a_pool_never_waits():
    """Test inferences and one place: nothing to wait for."""

    class Plain:
        transport = None

    async def run():
        assert await core_pool.room(None, 5) and await core_pool.room(Plain(), 5)

    asyncio.run(run())


def test_other_addresses_pass_at_once(quick):
    """/v1/models and /tokenize book nothing."""

    async def run():
        core = Core()
        pool = CoreTransport(4, 1000, core)
        async with httpx.AsyncClient(base_url=BASE, transport=pool) as client:
            assert (await client.get("/v1/models")).json() == {"path": "/v1/models"}
            assert (await client.post("/tokenize", json={})).status_code == 200
            assert core.seen == ["/v1/models", "/tokenize"]

    asyncio.run(run())


def test_the_pool_goes_through_real_connections_and_keeps_none(quick):
    """httpx itself: a whole reply, a stream left early, and a server that is gone."""

    async def run():
        pages = {}

        async def serve(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            size = int(head.lower().split("content-length: ")[1].split("\r\n")[0])
            body = json.loads(await reader.readexactly(size))
            path = head.split(" ")[1]
            pages[path] = pages.get(path, 0) + 1
            if path == core_pool.COUNT:
                text = b'{"input_tokens":100}'
            elif body.get("stream"):
                writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
                writer.write(b"6\r\ndata: \r\n")
                await writer.drain()
                await reader.read()
                writer.close()
                return
            else:
                text = b'{"usage":{"prompt_tokens":100}}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(text)}\r\n\r\n".encode()
                + text
            )
            await writer.drain()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        pool = CoreTransport(4, 1000)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", transport=pool, trust_env=False
        ) as client:
            reply = await client.post(core_pool.CHAT, json=dict(max_tokens=50))
            assert reply.json()["usage"]["prompt_tokens"] == 100
            assert pool.free() == 1000
            body = dict(max_tokens=50, stream=True)
            async with client.stream("POST", core_pool.CHAT, json=body) as reply:
                async for part in reply.aiter_bytes():
                    assert part == b"data: " and pool.free() == 850
                    break
            assert pool.free() == 850
            await until(lambda: pool.free() == 1000)
            assert pages == {core_pool.COUNT: 2, core_pool.CHAT: 2}
            assert not pool.inner._pool.connections
            server.close()
            with pytest.raises(httpx.ConnectError):
                await client.post(core_pool.CHAT, json=dict(max_tokens=50))
            assert pool.free() == 1000
        await pool.shutdown()

    asyncio.run(run())


def test_calls_that_build_their_own_client_are_booked_while_the_app_runs(monkeypatch):
    """The old chat route, the media check and page reading; afterwards all is as before."""
    seen = []

    async def reading(image_base64, *, transport=None, **options):
        seen.append(transport)

    for module in (files, document_ocr):
        monkeypatch.setattr(module, "transcribe_image", reading)
    before = [LlamaGateway.__init__, CoreVisionChatAdapter.__init__]

    async def run():
        async with core_pool.shared_memory(4) as pool:
            gateway = chat.LlamaGateway(base_url=BASE, model_id="m")
            assert gateway.transport is pool
            assert CoreVisionChatAdapter().transport is pool
            own = httpx.MockTransport(lambda request: httpx.Response(200))
            assert LlamaGateway(BASE, "m", own).transport is own
            await files.transcribe_image("", max_tokens=1)
            await document_ocr.transcribe_image("", transport=None, profile="core")
            await files.transcribe_image("", transport=own)
            assert seen == [pool, pool, own]
        assert LlamaGateway(BASE, "m").transport is None
        assert files.transcribe_image is reading

    asyncio.run(run())
    assert before == [LlamaGateway.__init__, CoreVisionChatAdapter.__init__]


def test_with_one_place_there_is_no_pool_and_nothing_is_bound():
    """The way back: PLACES = 1 leaves every client as it was."""
    before = LlamaGateway.__init__

    async def run():
        async with core_pool.shared_memory(1) as pool:
            assert pool is None and LlamaGateway.__init__ is before
            assert LlamaGateway(BASE, "m").transport is None

    asyncio.run(run())
