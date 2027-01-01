"""Book room in the one memory that the places of CORE share, before every model call (ADR-258).

With several places and one memory (``--parallel 4 --kv-unified``) llama.cpp gives every call the
whole context size and checks nothing at the start. When the running calls fill the memory
together, it ends all of them with "Context size has been exceeded." (server-context.cpp
``decode``). So the app itself keeps the sum of prompt and output of the running calls within it.

A wait for room is no work: it puts off the time bounds around it that were entered with
``working`` or ``moving``, each for a limited time in all, so that nobody waits for ever.
"""

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import re

import httpx

from apps.api.runtime.presets import CONTEXT_SIZE
from apps.api.services import document_ocr, files
from apps.api.services.llama_gateway import LlamaGateway
from src.application.services import turn_record
from src.infrastructure.inference.coding_reasoning import CodingReasoningAdapter
from src.infrastructure.inference.core_vision_chat import CoreVisionChatAdapter
from src.infrastructure.inference.structured_excerpt_adapter import (
    StructuredExcerptAdapter,
)
from src.infrastructure.inference.structured_profile import StructuredProfileAdapter

LOGGER = logging.getLogger(__name__)
# How many answers CORE writes at once: --parallel of both stacks (tests/test_stack_compose.py).
PLACES = 4
POOL_TOKENS = CONTEXT_SIZE
# CORE counts the prompt itself, so this is only a margin.
SPARE_TOKENS = 32
# A closed question: its message, 1,024 tokens of answer and the margin.
SMALL_TOKENS = 3072
# What a prompt for a picture, a clip or a song needs at most; for ``room`` before its clock.
WRITING_TOKENS = 8192
# A question about a picture: a whole page is 3,814 tokens, its answer at most 1,024.
PICTURE_TOKENS = 6144
# A small call may go before a large one that waits, but not for longer than this.
PASS_SECONDS = 10
# The longest answer, 16,384 tokens, takes 224 s at 73 tokens a second.
WAIT_SECONDS = 240
# By how much all waits together put one time bound off at most: two whole waits here and some
# for the graphics card.
PUT_OFF_SECONDS = 600
# How long room that ``room`` found is kept for the call it was asked for.
KEPT_SECONDS = 5
# llama.cpp looks for a lost connection every second and cannot stop inside a picture (2.24 s).
CLOSED_SECONDS = 4
COUNT_SECONDS = 10
CHAT = "/v1/chat/completions"
COUNT = "/v1/chat/completions/input_tokens"
HEALTH = "/health"
HEALTH_SECONDS = 5
# CORE is gone, or not there yet: never a timeout, which says nothing of that (ADR-259).
LOST = (
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)
FULL = b"Context size has been exceeded."
END = b"data: [DONE]\n\n"
TAIL_BYTES = 2048
PROMPT_TOKENS = re.compile(rb'"prompt_tokens":(\d+)')
# True, or what names the holder, in background work: its calls wait behind those of people.
BEHIND = contextvars.ContextVar("core_behind", default=False)
# The dict of a turn: "waits" says for what it waits now, so that the page can be told.
TURN = contextvars.ContextVar("core_turn", default=None)
# The time bounds around what runs now, from the outside in.
CLOCKS = contextvars.ContextVar("work_clocks", default=())
# The room that ``room`` keeps for the next call from here.
KEPT = contextvars.ContextVar("core_kept", default=None)


class _Clock:
    """One time bound that counts work alone, for all tasks that run inside it."""

    def __init__(self, bound, call=None):
        self.bound, self.call = bound, call
        # How many waits hold it now, since when, and by how much they may still put it off.
        self.waits, self.since, self.left = 0, None, PUT_OFF_SECONDS
        self.ends, self.closed = None, False

    def _running(self):
        return self.bound.when() is not None and not self.bound.expired()

    def stop(self):
        """Begin a wait; False when there is nothing to put off."""
        if self.closed or not (self.waits or self._running()):
            # One that has run out already is on its way to its task.
            return False
        if not self.waits:
            self.since, self.ends = asyncio.get_running_loop().time(), self.bound.when()
            self.bound.reschedule(self.ends + self.left)
        self.waits += 1
        return True

    def go_on(self):
        """End a wait; the bound counts again when no other task inside it waits."""
        self.waits -= 1
        if not self.waits and not self.closed:
            self._move()

    def close(self):
        """Leave the bound alone from now on: a task may outlive it."""
        if self.waits:
            self._move()
        self.closed = True

    def _move(self):
        waited = min(asyncio.get_running_loop().time() - self.since, self.left)
        self.left -= waited
        if self.call is not None and self.call.ends is not None:
            self.call.ends += waited
        if self._running():
            self.bound.reschedule(self.ends + waited)


@contextlib.contextmanager
def moving(bound, call=None):
    """Have waits inside put this entered time bound off, and the end that ``call`` knows of."""
    clock = _Clock(bound, call)
    token = CLOCKS.set((*CLOCKS.get(), clock))
    try:
        yield
    finally:
        CLOCKS.reset(token)
        clock.close()


@contextlib.asynccontextmanager
async def working(seconds):
    """``asyncio.timeout`` that counts work alone, not the waits for CORE or the card inside.

    A call that never got room ends as TimeoutError too; ``no_room`` tells it apart.
    """
    try:
        async with asyncio.timeout(seconds) as bound:
            with moving(bound):
                yield bound
    except httpx.PoolTimeout as error:
        raise TimeoutError from error


@contextlib.contextmanager
def stopped_clocks():
    """Stop the time bounds around the caller while inside, and move them by that time."""
    stopped = [clock for clock in CLOCKS.get() if clock.stop()]
    try:
        yield
    finally:
        for clock in stopped:
            clock.go_on()


class _Call:
    """One model call: how much it needs, for whom, and when its turn comes."""

    def __init__(self, need):
        self.need, self.behind = need, BEHIND.get()
        self.turn = asyncio.get_running_loop().create_future()
        # When it became the first of the line, and whether its connection is already closed.
        self.first = None
        self.closed = False


def _record():
    """The record of the turn this call belongs to, or None; background work has none."""
    return None if BEHIND.get() else turn_record.current()


async def _core_lost(record, reply=None):
    """End the attempt of a recorded turn because CORE is gone; return when it has no record.

    Nobody gets ``reply`` then, so it is closed here: its connection is one all calls share.

    It waits for the cancel and raises nothing of its own: a tool would make a failed step of it,
    and that would be told to the model and kept for every later attempt.
    """
    if record is not None and (record.saved or record.interrupted):
        if reply is not None:
            with contextlib.suppress(httpx.HTTPError):
                await reply.aclose()
        record.interrupt(turn_record.CORE_LOST)
        await record.gone()


def _whole_text(raw):
    """The text of a complete reply of CORE, or None for one that was cut or is none."""
    try:
        text = raw.decode("utf-8")
        reply = json.loads(text)
        choices = reply["choices"]
        cut = any(choice.get("finish_reason") in (None, "length") for choice in choices)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return None if cut or not choices else text


class _Reply(httpx.AsyncByteStream):
    """Pass a reply on and give its room back when CORE has written all of it.

    With ``keep``, a function, a complete reply is given to it as text.
    """

    def __init__(self, stream, pool, call, prompt, record=None, keep=None):
        self.stream, self.pool, self.call, self.prompt = stream, pool, call, prompt
        self.tail, self.ended = b"", False
        self.record, self.keep = record, keep

    async def __aiter__(self):
        parts = []
        try:
            async for part in self.stream:
                self.tail = (self.tail + part)[-TAIL_BYTES:]
                if self.tail.endswith(END):
                    # Whoever reads a stream may stop here and go on to the next call.
                    self._end()
                if self.keep is not None:
                    parts.append(part)
                yield part
        except LOST:
            if not self.ended:
                await _core_lost(self.record)
            raise
        self._end()
        if self.keep is not None and (text := _whole_text(b"".join(parts))):
            self.keep(text)

    def _end(self):
        if self.ended:
            return
        self.ended = True
        used = PROMPT_TOKENS.search(self.tail)
        if used and self.prompt is not None and int(used[1]) > self.prompt:
            LOGGER.error("core_room_short booked=%d used=%d", self.prompt, int(used[1]))
        self.pool.leave(self.call)

    async def aclose(self):
        """Close the connection; a reply left before its end keeps its room a little longer."""
        try:
            await self.stream.aclose()
        finally:
            if not self.ended:
                self.pool.leave_later(self.call)


def _named(reply, model):
    """A recorded reply under the name of the model that is asked now; callers compare it."""
    try:
        value = json.loads(reply)
    except ValueError:
        return reply
    if not isinstance(value, dict) or value.get("model") in (None, model):
        return reply
    return json.dumps({**value, "model": model}, ensure_ascii=False)


class CoreTransport(httpx.AsyncBaseTransport):
    """Send model calls to CORE, each with room booked in the memory its places share."""

    def __init__(self, places=PLACES, pool=POOL_TOKENS, inner=None):
        self.places, self.pool = places, pool
        # No idle connections: after a restart of CORE none is stale.
        self.inner = inner or httpx.AsyncHTTPTransport(
            trust_env=False, limits=httpx.Limits(max_keepalive_connections=0)
        )
        # on_short(tokens): a person's call lacks that much while background work holds some.
        # on_change(): room may have come back.
        self.on_short = self.on_change = None
        self._line, self._booked, self._asked = [], [], False

    def free(self):
        """How many tokens are not booked."""
        return self.pool - sum(call.need for call in self._booked)

    def held(self, behind):
        """How many tokens the running calls of one holder of background work have booked."""
        return sum(call.need for call in self._booked if call.behind is behind)

    @property
    def people_wait(self):
        """Whether a call that is not background work stands in the line."""
        return any(not call.behind for call in self._line)

    async def room(self, tokens, seconds=None):
        """Wait for so much room and keep it a moment for the next call from here.

        Whether it came within ``seconds`` (WAIT_SECONDS). Without keeping it, the next in the
        line would have it before the caller has written its request.
        """
        call = _Call(min(tokens, self.pool))
        try:
            await self._wait(call, seconds)
        except httpx.PoolTimeout:
            return False
        KEPT.set(call)
        asyncio.get_running_loop().call_later(KEPT_SECONDS, self.leave, call)
        return True

    async def handle_async_request(self, request):
        """Send one request; a model call waits until its prompt and its output have room."""
        record, keep = _record(), None
        if record is not None and request.url.path in (CHAT, COUNT):
            if record.interrupted:
                await record.gone()
            body = json.loads(await request.aread())
            # It can follow the time that is left, so it does not make another question.
            body.pop("max_tokens", None)
            # Nor does the name of the model: after a switch to the other main model the turn
            # goes on from what the first one said (ADR-260).
            model = body.pop("model", None)
            key = record.key(request.url.path, body)
            if (known := record.model_reply(key)) is not None:
                self._give_back_kept()
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    content=_named(known, model).encode("utf-8"),
                )
            if not body.get("stream"):
                keep = functools.partial(record.keep_model, key)
        if request.url.path != CHAT:
            return await self._passed_on(request, record, keep)
        prompt = await self._prompt_tokens(request)
        need = self.pool
        if prompt is not None:
            output = json.loads(request.content).get("max_tokens")
            if type(output) is int and output > 0:
                need = min(self.pool, prompt + output + SPARE_TOKENS)
        reply = await self._send(request, need, prompt, record=record, keep=keep)
        if reply is None:
            # Something else filled the memory. Nothing of the answer was passed on yet, so
            # the call is sent once more, with the whole memory for itself.
            LOGGER.error("core_room_broken tokens=%d", need)
            reply = await self._send(
                request, self.pool, prompt, last=True, record=record, keep=keep
            )
        return reply

    async def _passed_on(self, request, record, keep):
        """Send what needs no place; the size of a prompt is recorded, it shapes what is sent."""
        try:
            reply = await self.inner.handle_async_request(request)
            if reply.status_code == 503:
                # CORE is there and loads its model: the same as no CORE for a kept turn.
                await _core_lost(record, reply)
            if keep is not None and reply.status_code == 200:
                keep((await reply.aread()).decode("utf-8"))
        except LOST:
            await _core_lost(record)
            raise
        return reply

    def _give_back_kept(self):
        """A recorded reply needs no room: give back what ``room`` kept for it."""
        kept = KEPT.get()
        KEPT.set(None)
        if kept in self._booked:
            self.leave(kept)

    async def healthy(self, base_url):
        """Whether CORE answers and its model is loaded; ``base_url`` is that of its profile."""
        request = httpx.Request(
            "GET",
            httpx.URL(base_url).copy_with(path=HEALTH, query=None),
            extensions={"timeout": httpx.Timeout(HEALTH_SECONDS).as_dict()},
        )
        try:
            reply = await self.inner.handle_async_request(request)
            await reply.aclose()
        except httpx.HTTPError:
            return False
        return reply.status_code == 200

    async def aclose(self):
        """Do nothing: each caller closes its own client, and all of them share this."""

    async def shutdown(self):
        """Close the connections when the app stops."""
        await self.inner.aclose()

    async def _prompt_tokens(self, request):
        """The tokens of the prompt as CORE itself counts them, pictures included, or None.

        The same code renders and counts it as for the answer, without needing a place.
        """
        count = httpx.Request(
            "POST",
            request.url.join(COUNT),
            headers={"content-type": "application/json"},
            content=await request.aread(),
            extensions={"timeout": httpx.Timeout(COUNT_SECONDS).as_dict()},
        )
        try:
            reply = await self.inner.handle_async_request(count)
            try:
                tokens = json.loads(await reply.aread())["input_tokens"]
            finally:
                await reply.aclose()
            if type(tokens) is int and tokens >= 0:
                return tokens
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        # Uncounted, a call books everything: it then runs alone and can break nobody.
        LOGGER.warning("core_room_uncounted")
        return None

    async def _send(self, request, need, prompt, last=False, record=None, keep=None):
        """Send a call once it has room; None when CORE ended it because the memory was full."""
        call = _Call(need)
        await self._wait(call)
        try:
            reply = await self.inner.handle_async_request(request)
            if reply.status_code == 500:
                await reply.aread()
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            self.leave(call)
            if isinstance(error, LOST):
                await _core_lost(record)
            raise
        except BaseException as error:
            self.leave_later(call)
            if isinstance(error, LOST):
                await _core_lost(record)
            raise
        if reply.status_code != 200:
            self.leave(call)
            if reply.status_code == 503:
                # Its model is not loaded yet.
                await _core_lost(record, reply)
            if reply.status_code == 500 and not last and FULL in reply.content:
                return None
            return reply
        return httpx.Response(
            200,
            headers=reply.headers,
            stream=_Reply(reply.stream, self, call, prompt, record, keep),
            extensions=reply.extensions,
        )

    def _take_kept(self, call):
        """Give the call what ``room`` kept for it; False when it has to stand in line."""
        kept = KEPT.get()
        KEPT.set(None)
        if kept not in self._booked:
            return False
        if call.need - kept.need > self.free():
            self.leave(kept)
            return False
        self._booked[self._booked.index(kept)] = call
        self._room_back()
        return True

    async def _wait(self, call, seconds=None):
        """Stand in line until the call has its room; httpx.PoolTimeout after WAIT_SECONDS."""
        if self._take_kept(call):
            return
        loop = asyncio.get_running_loop()
        started, turn = loop.time(), TURN.get()
        self._line.append(call)
        self._serve()
        if call.turn.done():
            return
        if turn is not None:
            turn["waits"] = "inference"
        try:
            with stopped_clocks():
                async with asyncio.timeout(
                    WAIT_SECONDS if seconds is None else seconds
                ):
                    await call.turn
        except BaseException as error:
            # It may have been given its room in the same moment.
            self.leave(call)
            if isinstance(error, TimeoutError):
                raise httpx.PoolTimeout("core_room") from None
            raise
        finally:
            if turn is not None:
                turn["waits"] = None
            LOGGER.info(
                "core_room_waited ms=%d tokens=%d free=%d behind=%s",
                (loop.time() - started) * 1000,
                call.need,
                self.free(),
                bool(call.behind),
            )

    def _fits(self, call):
        """Whether a call has room now; beside others a large one leaves some for small ones."""
        if not self._booked:
            return True
        kept = 0 if call.need <= SMALL_TOKENS else SMALL_TOKENS
        return len(self._booked) < self.places and call.need + kept <= self.free()

    def _serve(self):
        """Give room to the calls whose turn it is: people first, then as they came.

        A large call that waits is not overtaken, or it might never run; only small ones may
        pass it, for a short time.
        """
        now = asyncio.get_running_loop().time()
        while self._line:
            head = min(self._line, key=lambda call: bool(call.behind))
            if head.first is None:
                head.first = now
            chosen = head if self._fits(head) else None
            if chosen is None and now - head.first < PASS_SECONDS:
                chosen = next(
                    (
                        call
                        for call in self._line
                        if call.need <= SMALL_TOKENS
                        and bool(call.behind) == bool(head.behind)
                        and self._fits(call)
                    ),
                    None,
                )
            if chosen is None:
                self._ask(head)
                return
            self._line.remove(chosen)
            self._booked.append(chosen)
            if not chosen.turn.done():
                chosen.turn.set_result(None)

    def _ask(self, head):
        """Ask once, until some room is back, that background work makes way for a person."""
        if head.behind or self._asked or self.on_short is None:
            return
        staying = [call for call in self._booked if not call.closed]
        kept = 0 if head.need <= SMALL_TOKENS else SMALL_TOKENS
        lacks = head.need + kept - self.pool + sum(call.need for call in staying)
        lacks = min(lacks, sum(call.need for call in staying))
        if any(call.behind for call in staying) and (
            lacks > 0 or len(staying) >= self.places
        ):
            self._asked = True
            self.on_short(max(lacks, 1))

    def leave(self, call):
        """Take a call out of the line or give its room back; safe to repeat."""
        known = [calls for calls in (self._line, self._booked) if call in calls]
        for calls in known:
            calls.remove(call)
        if known:
            self._room_back()

    def _room_back(self):
        """Serve the line and tell background work after something was given back."""
        self._asked = False
        self._serve()
        if self.on_change is not None:
            self.on_change()

    def leave_later(self, call):
        """Give the room of a call closed before its end back once CORE has surely stopped it."""
        call.closed = True
        asyncio.get_running_loop().call_later(CLOSED_SECONDS, self.leave, call)


async def room(inference, tokens, seconds=None):
    """Wait until the next call of ``inference`` has so much room; whether it came.

    For a call inside a short clock of others, which no wait can put off.
    """
    pool = getattr(inference, "transport", None)
    return not isinstance(pool, CoreTransport) or await pool.room(tokens, seconds)


def no_room(error):
    """Whether a call failed only because no room came in time: people see inference_busy."""
    return isinstance(error, httpx.PoolTimeout) or isinstance(
        error.__cause__, httpx.PoolTimeout
    )


def _through(pool, start):
    """An ``__init__`` after which an adapter made without a transport sends through the pool."""

    @functools.wraps(start)
    def started(self, *args, **kwargs):
        start(self, *args, **kwargs)
        if self.transport is None:
            self.transport = pool

    return started


def _reading(pool, transcribe):
    """``transcribe_image`` that sends through the pool when it is given no transport."""

    @functools.wraps(transcribe)
    async def reading(image_base64, *, transport=None, **options):
        return await transcribe(image_base64, transport=transport or pool, **options)

    return reading


@contextlib.contextmanager
def cover(pool):
    """Book the calls of the old API routes and of the media check too, while the app runs.

    They build their own clients, most of them in files that must not change. The reversible
    binding is that of apps/api/voice_admission.py: this one must surround it.
    """
    places = [
        (adapter, "__init__", _through(pool, adapter.__init__))
        for adapter in (
            LlamaGateway,
            CoreVisionChatAdapter,
            StructuredProfileAdapter,
            StructuredExcerptAdapter,
            CodingReasoningAdapter,
        )
    ]
    places += [
        (module, "transcribe_image", _reading(pool, module.transcribe_image))
        for module in (files, document_ocr)
    ]
    before = [(owner, name, getattr(owner, name)) for owner, name, _ in places]
    try:
        for owner, name, covered in places:
            setattr(owner, name, covered)
        yield
    finally:
        for owner, name, original in before:
            setattr(owner, name, original)


@contextlib.asynccontextmanager
async def shared_memory(places=PLACES):
    """The pool for as long as the app runs; None, and nothing changed, with one place."""
    if places == 1:
        yield None
        return
    pool = CoreTransport(places)
    try:
        with cover(pool):
            yield pool
    finally:
        await pool.shutdown()
