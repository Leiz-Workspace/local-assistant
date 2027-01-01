"""Run the answers that go on without their page: after a reload, a lost connection or a restart (ADR-259).

``Turns`` owns the task of every kept turn and a log of its frames. Responses only follow that
log, so closing one ends nothing. A turn whose CORE or app went away runs again over its
``TurnRecord``, which gives back all that was done already. What took up a turn after an
interruption runs strictly one at a time: of several that CORE died with, one may be the cause.

Audit lines carry ids, counts, states and codes, never a word of a question or an answer.
"""

import asyncio
import contextlib
import json
import logging
import time
from functools import partial
from uuid import UUID

from fastapi import Request
from pydantic import ValidationError

from apps.api.core.deployment import active_profile
from apps.api.core.model_config import get_model_profile
from apps.harness import chat_tools
from apps.harness.core_pool import CoreTransport
from apps.harness.page_jobs import blocked
from apps.harness.routes import (
    ERROR_FRAME,
    ChatInput,
    error_frame,
    stream_error_code,
    turn_frames,
)
from apps.harness.service import HarnessError
from apps.harness.turn_clock import TurnClock
from src.application.services.connector_actions import ACTION_SECONDS
from src.application.services.turn_record import (
    CHANGED,
    CORE_LOST,
    RECORD,
    STOPPED,
    TurnRecord,
)
from src.infrastructure.turn_store import (
    FINISHED_SECONDS,
    MAX_OWNER_TURNS,
    RECEIVED_SECONDS,
    TurnStoreError,
)

LOGGER = logging.getLogger(__name__)
HEADER = "aevra-turn"
RUNNING, WAITING, PARKED, FINISHED = "running", "waiting", "parked", "finished"
CLOSING, GAVE_UP = "closing", "turn_gave_up"
DONE = b"data: [DONE]\n\n"
# A follower hears at least a comment this often; tunnels cut a stream silent for about 100 s.
COMMENT_SECONDS = 20
# A page that asks for the list this often watches all turns of its account. Browsers let the
# timers of a hidden tab run about once a minute, and such a page is still open.
WATCHED_SECONDS = 90
# How long nobody may watch a turn while others wait, and how long in all.
ALONE_SECONDS, ALONE_IN_ALL_SECONDS = 120, 1800
# Turns of one account that are not finished; further ones run as without this module.
OWNER_TURNS = 4
# An interrupted turn is taken up once more. The first time another turn may have been the
# cause; the second time it ran alone.
MAX_UNCLEAN = 2
# How often a turn that is taken up may find no place before it ends with that.
MAX_BUSY = 3
STOP_MARK_SECONDS, MAX_STOP_MARKS = 600, 1000
# How long the reason of a turn that came to nothing is told to a page that was not connected.
FAILED_SECONDS = 300
# How often CORE is asked whether it is back, and when a turn that could not be read is tried again.
PAUSE_SECONDS, LATER_SECONDS = 5, 60
# The sweep also ends what is kept of an answer the page has, 5 minutes after it said so.
LOOK_SECONDS, SWEEP_SECONDS = 5, 300
# How long a stop waits for its turn, and the end of the app for all of them.
STOP_SECONDS, CLOSE_SECONDS = 5, 15
PROBE_SECONDS = 180
# The longest piece of text neighbouring pieces are joined to, in characters.
JOINED_CHARS = 16384
# Ends of an attempt that are nobody's fault, as the record calls them.
NOT_YET = {"core_paused": "paused", "inference_busy": "busy"}
# Frames that show nothing of an answer yet.
QUIET = frozenset({"status", "context", "context_usage", "turn"})
TEXT_FIELDS = frozenset({"content", "reasoning_content"})
TEXT_KEYS = frozenset(
    {"id", "object", "created", "model", "system_fingerprint", "choices"}
)
CHOICE_KEYS = frozenset({"index", "delta", "finish_reason", "logprobs"})


def event_of(frame):
    """(event name, its data as text) of one frame; the name of plain data is ""."""
    name, data = "", ""
    for line in frame.decode("utf-8", "surrogateescape").split("\n"):
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            data += line[6:]
    return name, data


def payload_of(data):
    """The object a frame carries, or {}."""
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def text_part(frame):
    """(field, text, payload) of a frame that holds a piece of text alone, or None."""
    if not frame.startswith(b"data: {"):
        return None
    try:
        payload = json.loads(frame[6:])
        (choice,) = payload["choices"]
        ((field, text),) = choice["delta"].items()
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    if (
        field not in TEXT_FIELDS
        or type(text) is not str
        or not TEXT_KEYS.issuperset(payload)
        or not CHOICE_KEYS.issuperset(choice)
        or choice.get("finish_reason")
        or choice.get("logprobs")
    ):
        return None
    return field, text, payload


class _Text:
    """Neighbouring pieces of one text, sent as one frame to those who come later."""

    def __init__(self, field, text, payload):
        self.field, self.payload = field, payload
        self.parts, self.size = [text], len(text)

    def take(self, field, text):
        """Add a piece when it belongs to the same text and there is room."""
        if field != self.field or self.size + len(text) > JOINED_CHARS:
            return False
        self.parts.append(text)
        self.size += len(text)
        return True

    def frame(self):
        """The pieces as one frame."""
        choice = {
            **self.payload["choices"][0],
            "delta": {self.field: "".join(self.parts)},
        }
        return chat_tools.sse({**self.payload, "choices": [choice]})


class Turn:
    """One kept turn: what it is, how it stands and the frames of its present attempt."""

    def __init__(self, owner, turn_id, conversation_id, state=RUNNING, seen=0.0):
        """Describe a turn; the caller starts what runs it."""
        self.owner, self.turn_id = owner, str(turn_id)
        self.conversation_id = conversation_id and str(conversation_id)
        self.key = (str(owner), self.turn_id)
        self.state = state
        # Done once the request is accepted; it carries the refusal otherwise.
        self.prepared = asyncio.get_running_loop().create_future()
        self.prepared.add_done_callback(
            lambda done: done.cancelled() or done.exception()
        )
        # ``task`` is all of one attempt with its end, ``work`` only the turn's own code in it.
        self.task = self.work = self.record = None
        # Why the work is to end: STOPPED, PARKED or CLOSING; ``told`` wakes a wait before it.
        self.wish, self.told, self.cut_off = None, asyncio.Event(), False
        self.unclean, self.again_at = 0, 0.0
        # The frames since the last ``begin``, all and with joined text; None once only on disk.
        self.frames, self.short = [], []
        self.run, self.over = 0, False
        self.changed = asyncio.Event()
        self.shown, self.waits, self.card, self.files = False, False, False, set()
        self.stored, self.drop_at = False, None
        # It came to nothing: only its last frame is told, and the same id starts anew.
        self.failed = False
        # Who watches: followers, when the last one was there, since when nobody is, how far
        # that is counted, and for how long in all.
        self.followers, self.seen, self.started = 0, seen, seen
        # Whether a page opened it since it was to be parked; it may not have read a frame yet.
        self.opened = False
        self.since, self.counted, self.alone = None, 0.0, 0.0

    def _tell(self):
        self.changed.set()
        self.changed = asyncio.Event()

    def begin(self, saved):
        """Start the log again: whoever follows builds the answer from empty."""
        frame = chat_tools.sse(
            {"state": "begin", "saved": saved, "account": str(self.owner)},
            event="turn",
        )
        self.frames, self.short = [frame], [frame]
        self.run += 1
        self.shown, self.waits, self.card, self.files = False, False, False, set()
        self._tell()

    def add(self, frame):
        """Show one more frame and note what it says of the turn."""
        if frame.startswith(b":"):
            return
        self.frames.append(frame)
        part = text_part(frame)
        if part is None:
            self.short.append(frame)
            self._note(frame)
        else:
            self.shown, self.waits = True, False
            last = self.short[-1]
            if not isinstance(last, _Text) or not last.take(*part[:2]):
                self.short.append(_Text(*part))
        self._tell()

    def _note(self, frame):
        """Keep what a frame tells: a wait, a file, an approval card."""
        name, data = event_of(frame)
        if name == "status":
            row = payload_of(data)
            self.waits = row.get("state") == "waiting" or (
                row.get("state") == "queued" and row.get("ahead") != 0
            )
            return
        self.waits = False
        if name not in QUIET and not frame.startswith(ERROR_FRAME) and frame != DONE:
            self.shown = True
        if name == "artifact":
            self.files.add(payload_of(data).get("id"))
        elif name == "tool_result":
            row = payload_of(data)
            self.card |= row.get("code") == "approval_required"

    def wait_for_core(self):
        """Say that the answer goes on once CORE is back."""
        self.add(chat_tools.status_frame("core"))
        self.waits = False

    def joined(self):
        """The frames so far with neighbouring text in one."""
        return [
            item.frame() if isinstance(item, _Text) else item for item in self.short
        ]

    def end(self):
        """Nothing comes after this; the followers finish."""
        self.over = True
        self._tell()

    def ask(self, wish):
        """Have the present attempt end for this reason; a stop outweighs the others."""
        if self.wish != STOPPED:
            self.wish = wish
        self.opened = False
        self.told.set()
        if self.record is not None:
            if wish == STOPPED:
                self.record.stop()
            else:
                # Nothing new begins from here on.
                self.record.interrupt(wish)
        self.cut()

    def rest(self):
        """Wait or stay parked: what ended the attempt does not end the next one."""
        if self.wish == PARKED:
            self.wish = None
            self.told.clear()
        self.record = None
        self.wait_for_core()

    def cut(self):
        """Cancel the work, once: a second cancel would break into its cleaning up."""
        if self.work is not None and not self.cut_off:
            self.cut_off = True
            self.work.cancel()


def browser_session(request):
    """Whether a page sent this with its session, not a key or a token."""
    state = request.state
    return (
        getattr(state, "ui_owner", None) is not None
        and getattr(state, "api_key_id", None) is None
        and "authorization" not in request.headers
    )


def check_account(request, owner):
    """Refuse a request the page made for another account: its login may have changed since."""
    if request.headers.get(HEADER, "").strip().lower() != str(owner):
        LOGGER.warning("turn_account_changed owner_id=%s", owner)
        raise HarnessError("chat_account_changed", 409)


def not_found():
    """One answer for an unknown, a foreign and an expired turn."""
    return HarnessError("turn_not_found", 404)


class Turns:
    """Own the kept turns of this app from its start to its stop."""

    def __init__(self, app, store=None, *, measurement_root=None, clock=time.monotonic):
        """Bind the app, whose services are there already, and the store (None: memory only)."""
        self.app, self.store, self.clock = app, store, clock
        self.measurement_root = measurement_root
        self.turns: dict[tuple, Turn] = {}
        # When a page of the account was last heard of, and who was taken up in which order.
        self.heard, self.served, self.count = {}, {}, 0
        # {key: until when a turn with this id is refused}: a stop may come before its request.
        self.stopped = {}
        self.closed, self.core_down = False, False
        self.wake, self.loops, self.swept_at = asyncio.Event(), [], clock()
        # The turn that is being taken up, and until when the probe of the sandbox is waited for.
        self.in_line, self.probe_until = None, clock() + PROBE_SECONDS

    # What it stands on -------------------------------------------------------------------------

    @property
    def service(self):
        """The coordinator of the app."""
        return self.app.state.product_harness

    @property
    def pool(self):
        """The transport to CORE that all calls share, or None: then no turn is kept."""
        pool = getattr(getattr(self.service, "inference", None), "transport", None)
        return pool if isinstance(pool, CoreTransport) else None

    @property
    def artifacts(self):
        """The file store, or None."""
        return getattr(self.app.state, "artifact_store", None)

    @property
    def durable(self):
        """Whether answers go on after a restart."""
        return self.store is not None and self.pool is not None and not self.closed

    async def _active(self, owner):
        """Whether the account may still sign in; None when that cannot be read."""
        return await asyncio.to_thread(self.app.state.account_active, owner)

    def _held_up(self):
        """Whether a GPU job, or the probe of the sandbox, keeps turns waiting now."""
        probe = getattr(self.app.state, "code_probe", None)
        if probe is not None and not probe.done() and self.clock() < self.probe_until:
            # Until it has ended the tools that run programs are not offered, and a turn that
            # used one would go another way.
            return True
        jobs = getattr(self.app.state, "gpu_jobs", None)
        return jobs is not None and jobs.busy()

    async def core_ready(self):
        """Whether CORE answers and neither a GPU job nor a registered measurement needs it."""
        if self.pool is None or self._held_up():
            return False
        held = partial(blocked, self.service.admission, self.measurement_root)
        if await asyncio.to_thread(held):
            return False
        profile = get_model_profile(active_profile())
        # A GPU job may have begun while CORE was asked.
        return await self.pool.healthy(profile["base_url"]) and not self._held_up()

    # Start and stop of the app -----------------------------------------------------------------

    async def start(self):
        """Find the turns an earlier process left and begin to take them up."""
        if self.store is not None:
            for row, conversation, parked, unclean in await asyncio.to_thread(
                self._kept
            ):
                state = PARKED if parked else WAITING
                turn = Turn(
                    UUID(row.owner),
                    row.turn_id,
                    conversation,
                    FINISHED if row.finished else state,
                    float("-inf"),
                )
                turn.prepared.set_result(None)
                turn.unclean = unclean
                if row.finished:
                    turn.stored, turn.frames = True, None
                    turn.end()
                else:
                    turn.begin(True)
                    turn.wait_for_core()
                self.turns[turn.key] = turn
            await self.sweep()
        self.loops = [
            asyncio.create_task(self._take_up_all(), name="turns-taken-up"),
            asyncio.create_task(self._look_on(), name="turns-watched"),
        ]
        LOGGER.info(
            "turns_started kept=%d durable=%s", len(self.turns), self.store is not None
        )

    def _kept(self):
        """What the folder holds: (row, conversation id, parked, unclean ends). Disk work."""
        found = []
        for row in self.store.turns():
            conversation, parked, unclean = None, False, 0
            try:
                if row.finished:
                    kept = self.store.finished(row.owner, row.turn_id)
                    conversation = kept["conversation_id"]
                else:
                    rows = self.store.read(row.owner, row.turn_id)
                    conversation = rows[0].get("conversation_id")
                    ends = {
                        item["a"]: item.get("why")
                        for item in rows
                        if item["r"] in ("run", "yielded")
                    }
                    parked = bool(ends) and ends[max(ends)] == PARKED
                    unclean = sum(why is None for why in ends.values())
            except TurnStoreError as error:
                # Its turn is ended with a code when it is taken up or asked for.
                LOGGER.warning(
                    "turn_unreadable turn_id=%s code=%s", row.turn_id, error.code
                )
            found.append((row, conversation, parked, unclean))
        return found

    async def close(self):
        """Stop all turns; what is saved goes on when the app runs again."""
        self.closed = True
        for loop in self.loops:
            loop.cancel()
        if self.loops:
            await asyncio.wait(self.loops)
        tasks = {}
        for turn in self.turns.values():
            turn.ask(CLOSING)
            if turn.task is not None and not turn.task.done():
                tasks[turn.task] = turn
        if tasks:
            _, late = await asyncio.wait(tasks, timeout=CLOSE_SECONDS)
            for task in late:
                LOGGER.error("turn_close_late turn_id=%s", tasks[task].turn_id)
                if tasks[task].record is not None:
                    await tasks[task].record.yielded(CLOSING)
        for turn in self.turns.values():
            turn.end()
        LOGGER.info(
            "turns_closed kept=%d late=%d",
            len(self.turns),
            0 if not tasks else len(late),
        )

    # Requests ------------------------------------------------------------------------------------

    def claim(self, request, owner, body, clock):
        """The kept turn of a chat request, started or known; None for one that runs as before.

        It awaits nothing, so a request that is sent twice never runs twice.
        """
        if HEADER not in request.headers or not browser_session(request):
            return None
        check_account(request, owner)
        if body.turn_id is None or body.conversation_id is None:
            return None
        key = (str(owner), str(body.turn_id))
        if self.stopped.get(key, 0) > self.clock():
            raise HarnessError("turn_stopped", 409)
        if (turn := self.turns.get(key)) is not None:
            if not (turn.failed and turn.over):
                return turn
            # Sent again, it has nothing to do with the reason that was kept.
            self._drop(turn)
        unfinished = sum(
            turn.key[0] == key[0] and turn.state != FINISHED
            for turn in self.turns.values()
        )
        if self.closed or self.pool is None or unfinished >= OWNER_TURNS:
            return None
        turn = Turn(owner, body.turn_id, body.conversation_id, seen=self.clock())
        self.turns[key] = turn
        # As the client sent it: what the route finds out is found out again by every attempt.
        sent = body.model_dump(mode="json", exclude_unset=True)
        turn.task = asyncio.create_task(self._first(turn, body, sent, clock))
        return turn

    async def follow_claimed(self, turn):
        """The frames of a claimed turn once its request is accepted; its refusal is raised."""
        await asyncio.wait({turn.prepared})
        turn.prepared.result()
        return await self.follow(turn)

    def find(self, owner, turn_id):
        """The kept turn of this account, or turn_not_found."""
        try:
            turn = self.turns.get((str(owner), str(UUID(turn_id))))
        except ValueError:
            turn = None
        if turn is None or turn.wish == STOPPED:
            raise not_found()
        return turn

    def listed(self, owner):
        """The kept turns of an account; asking for them counts as watching them."""
        self.heard[str(owner)] = self.clock()
        return [
            {
                "turn_id": turn.turn_id,
                "conversation_id": turn.conversation_id,
                "state": turn.state,
            }
            for turn in self.turns.values()
            if turn.owner == owner
        ]

    async def follow(self, turn):
        """All frames of a turn from its first and then the new ones; a parked one goes on."""
        turn.seen, turn.opened = self.clock(), True
        if turn.frames is None:
            try:
                kept = await asyncio.to_thread(self.store.finished, *turn.key)
            except TurnStoreError as error:
                LOGGER.warning(
                    "turn_unreadable turn_id=%s code=%s", turn.turn_id, error.code
                )
                self._drop(turn)
                raise not_found() from None
            return self._from_disk(turn, kept["frames"])
        if turn.state == PARKED and not self.closed:
            self._unpark(turn)
        return self._live(turn)

    async def _from_disk(self, turn, frames):
        """The frames of an answer that only the store still holds."""
        yield chat_tools.sse(
            {"state": "begin", "saved": True, "account": str(turn.owner)}, event="turn"
        )
        for frame in frames:
            yield frame.encode("utf-8", "surrogateescape")

    async def _live(self, turn):
        """Follow the log of a turn; a new attempt starts from its own first frame."""
        turn.followers += 1
        try:
            run, place = turn.run, len(turn.frames)
            for frame in turn.joined():
                yield frame
            while True:
                if run != turn.run:
                    run, place = turn.run, 0
                frames = turn.frames
                if place < len(frames):
                    place += 1
                    yield frames[place - 1]
                    continue
                if turn.over:
                    return
                changed = turn.changed
                try:
                    async with asyncio.timeout(COMMENT_SECONDS):
                        await changed.wait()
                except TimeoutError:
                    yield b": waiting\n\n"
        finally:
            turn.followers -= 1
            turn.seen = self.clock()

    def _mark_stopped(self, key):
        """Refuse a request with this id that comes only now."""
        now = self.clock()
        self.stopped = {name: at for name, at in self.stopped.items() if at > now}
        while len(self.stopped) >= MAX_STOP_MARKS:
            del self.stopped[next(iter(self.stopped))]
        self.stopped[key] = now + STOP_MARK_SECONDS

    async def stop(self, owner, turn_id):
        """Stop a turn for good and delete what is kept of it."""
        try:
            self._mark_stopped((str(owner), str(UUID(turn_id))))
        except ValueError:
            raise not_found() from None
        turn = self.turns.get((str(owner), str(UUID(turn_id))))
        if turn is None:
            raise not_found()
        await self._remove(turn)

    async def _remove(self, turn):
        """End a turn in whatever state it is and delete it; goes on when the caller leaves."""
        self._mark_stopped(turn.key)
        turn.ask(STOPPED)
        await asyncio.shield(asyncio.create_task(self._removed(turn)))

    async def _removed(self, turn):
        """Wait a moment for the turn to end, then delete what is left of it."""
        if turn.task is not None:
            await asyncio.wait({turn.task}, timeout=STOP_SECONDS)
        await self._delete(turn)

    async def _delete(self, turn):
        """Delete a turn that runs no more, or is about to end."""
        try:
            if self.store is not None:
                await asyncio.to_thread(self.store.delete, *turn.key)
        except TurnStoreError as error:
            # It stays in the list, so that the page asks again; ``tidy`` tries it as well.
            turn.again_at = self.clock() + LATER_SECONDS
            LOGGER.error(
                "turn_not_deleted turn_id=%s code=%s", turn.turn_id, error.code
            )
            raise HarnessError("turn_store_unavailable", 503) from None
        turn.end()
        self._drop(turn)
        LOGGER.info("turn_removed owner_id=%s turn_id=%s", *turn.key)

    async def forget(self, owner, conversation_ids=None):
        """Remove every turn of these conversations, or of the account; return how many."""
        wanted = None if conversation_ids is None else {*conversation_ids}
        gone = [
            turn
            for turn in self.turns.values()
            if turn.owner == owner
            and (wanted is None or turn.conversation_id in wanted)
        ]
        # All of them are told before the first is waited for.
        for turn in gone:
            turn.ask(STOPPED)
        done = await asyncio.gather(
            *(self._remove(turn) for turn in gone), return_exceptions=True
        )
        for error in done:
            if isinstance(error, BaseException):
                raise error
        return len(gone)

    async def received(self, turn):
        """A page has stored the finished answer: it stays a moment for the other tabs."""
        if turn.state != FINISHED:
            raise HarnessError("turn_running", 409)
        if turn.card:
            # It holds the preview of the card, which is never kept longer than needed.
            self._drop(turn)
            return
        turn.drop_at = self.clock() + RECEIVED_SECONDS
        if turn.stored:
            try:
                await asyncio.to_thread(self.store.received, *turn.key)
            except TurnStoreError as error:
                LOGGER.warning(
                    "turn_receipt_unkept turn_id=%s code=%s", turn.turn_id, error.code
                )

    # Attempts ------------------------------------------------------------------------------------

    async def _first(self, turn, body, sent, clock):
        """Run a new turn; while CORE is known to be away it only waits for its turn."""
        try:
            record = await self._new_record(turn, sent)
            turn.record = record
            if self.core_down and record.saved and turn.wish is None:
                turn.begin(True)
                await record.close()
                turn.prepared.set_result(None)
                self._wait(turn)
                return
            if turn.wish is None:
                await record.start()
            await self._attempt(turn, record, body, clock)
        except Exception as error:
            await self._failed(turn, error)

    async def _new_record(self, turn, sent):
        """The record of a new turn, on disk when that can be."""
        make = partial(
            TurnRecord.create,
            owner=turn.owner,
            turn_id=turn.turn_id,
            conversation_id=turn.conversation_id,
            body=sent,
            artifacts=self.artifacts,
        )
        try:
            return await make(self.store)
        except TurnStoreError as error:
            # A record nobody knew of is there; it is not this turn's to overwrite.
            LOGGER.error("turn_unkept turn_id=%s code=%s", turn.turn_id, error.code)
            return await make(None)

    async def _failed(self, turn, error):
        """End a turn whose own keeping broke, with no detail but the kind of the fault."""
        LOGGER.error(
            "turn_failed turn_id=%s error=%s", turn.turn_id, type(error).__name__
        )
        refused = not turn.prepared.done()
        if refused:
            turn.prepared.set_exception(HarnessError("turn_store_unavailable", 503))
        if turn.record is not None:
            await turn.record.discard()
        code = "inference_unavailable"
        turn.failed, turn.drop_at = True, self.clock() + FAILED_SECONDS
        self._ended(turn, error_frame(code), code)
        if refused:
            self._drop(turn)

    def _request(self, turn):
        """What the code of a turn asks of its request: the app and a place for notes."""
        state = {"ui_owner": turn.owner}
        scope = {"type": "http", "method": "POST", "headers": [], "app": self.app}
        return Request({**scope, "state": state})

    async def _work(self, turn, record, body, clock):
        """Run the turn and show its frames; return its last one, which is not shown yet."""
        RECORD.set(record)
        frames = await turn_frames(
            body, self._request(turn), turn.owner, self.service, clock
        )
        if not turn.prepared.done():
            turn.prepared.set_result(None)
        last = None
        try:
            async for frame in frames:
                if frame == DONE or frame.startswith(ERROR_FRAME):
                    last = frame
                else:
                    turn.add(frame)
        finally:
            await frames.aclose()
        # A stream without an end is a broken one; the page would try to connect again.
        return last or error_frame("incomplete_completion")

    async def _attempt(self, turn, record, body, clock):
        """Run one attempt to its end and settle what comes after it."""
        turn.record, turn.cut_off = record, False
        turn.state, turn.started = RUNNING, self.clock()
        turn.since = None
        # The record asks for the cancel when CORE is gone or the run takes another way.
        record.on_interrupt = lambda reason: turn.cut()
        turn.begin(record.saved)
        LOGGER.info(
            "turn_attempt owner_id=%s turn_id=%s attempt=%d saved=%s",
            *turn.key,
            record.attempt,
            record.saved,
        )
        turn.work = asyncio.create_task(self._work(turn, record, body, clock))
        if turn.wish is not None or record.interrupted:
            turn.cut()
        await asyncio.wait({turn.work})
        work, turn.work = turn.work, None
        error = None if work.cancelled() else work.exception()
        last = None if work.cancelled() or error is not None else work.result()
        await self._settle(turn, record, last, error)

    async def _settle(self, turn, record, last, error):
        """Decide what an attempt that has ended means for its turn."""
        if turn.wish == STOPPED:
            await record.discard()
            if not turn.prepared.done():
                turn.prepared.set_exception(HarnessError("turn_stopped", 409))
            turn.end()
            return
        if error is not None and not turn.prepared.done():
            # Refused before it began, like any other request.
            await record.discard()
            self._drop(turn)
            turn.prepared.set_exception(error)
            turn.end()
            return
        if not turn.prepared.done():
            turn.prepared.set_result(None)
        if error is not None:
            code = getattr(error, "code", None)
            last = error_frame(
                code if type(code) is str else stream_error_code(error, False)
            )
        if last is None:
            if record.interrupted == CORE_LOST:
                # It counts against the turn: it may be what broke CORE.
                await record.close()
                self.core_down = True
                turn.unclean += 1
                self._wait(turn)
                return
            if record.interrupted == CHANGED:
                last = error_frame(CHANGED)
            elif turn.wish == CLOSING:
                await record.yielded(CLOSING)
                turn.state = WAITING
                return
            elif turn.wish == PARKED and record.saved:
                await record.yielded(PARKED)
                turn.state = PARKED
                turn.begin(True)
                turn.rest()
                LOGGER.info("turn_parked turn_id=%s", turn.turn_id)
                if (turn.followers or turn.opened) and not self.closed:
                    # A page opened it while it was being parked.
                    self._unpark(turn)
                return
            else:
                # Parked without a record there is nothing to go on from.
                parked = turn.wish == PARKED
                last = error_frame(GAVE_UP if parked else "inference_unavailable")
        await self._finish(turn, record, last)

    async def _finish(self, turn, record, last):
        """End a turn with its last frame, or let it wait when it only got no place."""
        code = None
        if last != DONE:
            code = payload_of(event_of(last)[1]).get("code")
        if await self._not_yet(turn, record, code):
            return
        if record.attempt > 1 or code == CHANGED:
            # Files of an earlier attempt that this one never came to are the person's too.
            for row in await record.files():
                if row["id"] not in turn.files:
                    turn.add(chat_tools.artifact_frame(row))
        nothing = code is not None and not turn.shown and record.attempt == 1
        if nothing or turn.card:
            # Nothing was done: the reason stays for a page that was not connected, and the same
            # turn may be sent again; or an approval card, which is never on disk (ADR-213).
            await record.discard()
            turn.failed = nothing
            kept = FAILED_SECONDS if nothing else ACTION_SECONDS
            turn.drop_at = self.clock() + kept
        else:
            frames = [*turn.joined()[1:], last]
            turn.stored = await record.finish(
                [frame.decode("utf-8", "surrogateescape") for frame in frames]
            )
            if not turn.stored:
                turn.drop_at = self.clock() + FINISHED_SECONDS
        self._ended(turn, last, code)

    def _ended(self, turn, last, code):
        """Show the last frame of a turn that is over."""
        turn.state, turn.record = FINISHED, None
        turn.add(last)
        turn.end()
        LOGGER.info(
            "turn_ended owner_id=%s turn_id=%s code=%s stored=%s",
            *turn.key,
            code or "done",
            turn.stored,
        )

    async def _not_yet(self, turn, record, code):
        """Whether a turn that got no place, or met a paused CORE, waits and goes on later."""
        if code not in NOT_YET or not record.saved or turn.card:
            return False
        if record.attempt == 1 and not turn.shown:
            # The page has its own way to wait and sends the same turn again.
            return False
        why = NOT_YET[code]
        before = sum(
            row["r"] == "yielded" and row.get("why") == why for row in record.rows
        )
        if why == "busy" and before >= MAX_BUSY:
            return False
        await record.yielded(why)
        self._wait(turn)
        return True

    def _wait(self, turn):
        """Put a turn in the line of those that are taken up one by one."""
        turn.state = WAITING
        turn.rest()
        self.wake.set()
        LOGGER.info(
            "turn_waits owner_id=%s turn_id=%s unclean=%d", *turn.key, turn.unclean
        )

    def _later(self, turn):
        """Try a turn again after a while: what it needs could not be read or written."""
        turn.again_at = self.clock() + LATER_SECONDS
        turn.state, turn.record = WAITING, None
        # A turn that was parked ran beside the line, which may be asleep.
        self.wake.set()

    # Taking up -----------------------------------------------------------------------------------

    def _next(self):
        """The waiting turn that is taken up next: watched ones first, accounts in turn."""
        now = self.clock()
        ready = [
            turn
            for turn in self.turns.values()
            if turn.state == WAITING
            and turn.wish is None
            and turn.again_at <= now
            and (turn.task is None or turn.task.done())
        ]
        return min(
            ready,
            key=lambda turn: (
                not self._watched(turn, now),
                self.served.get(turn.key[0], 0),
            ),
            default=None,
        )

    async def _take_up_all(self):
        """Take up one waiting turn after the other, each only when CORE can be used."""
        while True:
            try:
                await self._take_up_one()
            except Exception as error:
                LOGGER.error("turns_take_up_failed error=%s", type(error).__name__)
                await asyncio.sleep(PAUSE_SECONDS)

    async def _take_up_one(self):
        """Wait for a turn and for CORE, then run it to its end."""
        waiting = any(turn.state == WAITING for turn in self.turns.values())
        if not waiting and not self.core_down:
            self.wake.clear()
            await self.wake.wait()
            return
        if not await self.core_ready():
            await asyncio.sleep(PAUSE_SECONDS)
            return
        self.core_down = False
        turn = self._next()
        if turn is None:
            # Those that wait are to be tried later, or are just being ended.
            await asyncio.sleep(PAUSE_SECONDS if waiting else 0)
            return
        self.count += 1
        self.served[turn.key[0]] = self.count
        self.in_line = turn
        turn.task = asyncio.create_task(self._again(turn))
        await asyncio.wait({turn.task})
        self.in_line = None

    def _unpark(self, turn):
        """Go on with a parked turn: at once when nothing speaks against it, else in the line."""
        turn.state = WAITING
        if turn.unclean:
            self.wake.set()
        else:
            turn.task = asyncio.create_task(self._alone(turn))
        LOGGER.info("turn_unparked turn_id=%s unclean=%d", turn.turn_id, turn.unclean)

    async def _alone(self, turn):
        """Take up one turn beside the line, which has broken off through no fault of its own."""
        while turn.wish is None:
            try:
                if await self.core_ready():
                    return await self._again(turn)
            except Exception as error:
                return await self._failed(turn, error)
            try:
                async with asyncio.timeout(PAUSE_SECONDS):
                    await turn.told.wait()
            except TimeoutError:
                pass

    async def _again(self, turn):
        """Run an unfinished turn once more over its record."""
        try:
            active = await self._active(turn.owner)
            if active is None:
                return self._later(turn)
            if not active:
                LOGGER.warning("turn_account_gone owner_id=%s turn_id=%s", *turn.key)
                turn.ask(STOPPED)
                return await self._delete(turn)
            try:
                record = await TurnRecord.load(
                    self.store, turn.owner, turn.turn_id, artifacts=self.artifacts
                )
            except TurnStoreError as error:
                return await self._unreadable(turn, error.code)
            turn.record, turn.unclean = record, record.unclean
            if turn.wish == STOPPED:
                return await record.discard()
            if turn.wish is not None:
                return await record.close()
            if record.unclean >= MAX_UNCLEAN:
                turn.begin(True)
                return await self._finish(turn, record, error_frame(GAVE_UP))
            try:
                body = ChatInput.model_validate(record.body)
            except ValidationError:
                turn.begin(True)
                return await self._finish(turn, record, error_frame(CHANGED))
            try:
                await record.start()
            except (TurnStoreError, OSError) as error:
                # It must be on disk that the turn runs, or a bad one could break the app again
                # and again.
                LOGGER.warning(
                    "turn_start_unwritten turn_id=%s code=%s",
                    turn.turn_id,
                    getattr(error, "code", "disk"),
                )
                await record.close()
                return None if turn.wish else self._later(turn)
            await self._attempt(turn, record, body, TurnClock())
        except Exception as error:
            await self._failed(turn, error)

    async def _unreadable(self, turn, code):
        """End a turn whose record is of no use, or try again when only the disk failed."""
        LOGGER.warning("turn_unreadable turn_id=%s code=%s", turn.turn_id, code)
        if code == "turn_store_unavailable":
            return self._later(turn)
        last = CHANGED if code in ("turn_format", "turn_damaged") else GAVE_UP
        turn.begin(True)
        try:
            await asyncio.to_thread(
                self.store.finish,
                *turn.key,
                [error_frame(last).decode()],
                turn.conversation_id,
            )
            turn.stored = True
        except TurnStoreError:
            turn.drop_at = self.clock() + FINISHED_SECONDS
        self._ended(turn, error_frame(last), last)

    # Watching ------------------------------------------------------------------------------------

    def _heard(self, turn):
        """When somebody last looked at a turn."""
        return max(turn.seen, self.heard.get(turn.key[0], float("-inf")))

    def _watched(self, turn, now):
        """Whether somebody looks at a turn now."""
        return turn.followers > 0 or now - self._heard(turn) < WATCHED_SECONDS

    def _others_wait(self, turn, now):
        """Whether anybody waits for a place, the graphics card or a GPU job beside this turn."""
        jobs = getattr(self.app.state, "gpu_jobs", None)
        if self.service.admission.waited_for_beside(turn.record) or (
            jobs is not None and jobs.busy()
        ):
            return True
        first = turn is self.in_line
        return any(
            other.waits
            or (first and other.state == WAITING and self._watched(other, now))
            for other in self.turns.values()
            if other is not turn
        )

    def look(self):
        """Park what runs for nobody and let go of what is over."""
        now, alone = self.clock(), set()
        for turn in sorted(self.turns.values(), key=lambda turn: turn.started):
            if turn.state != RUNNING or turn.record is None or turn.wish is not None:
                continue
            if self._watched(turn, now):
                turn.since = None
                continue
            if turn.since is None:
                turn.since = turn.counted = max(self._heard(turn), turn.started)
            turn.alone += now - turn.counted
            turn.counted = now
            if (
                turn.alone >= ALONE_IN_ALL_SECONDS
                or turn.key[0] in alone
                or (now - turn.since >= ALONE_SECONDS and self._others_wait(turn, now))
            ):
                turn.ask(PARKED)
            else:
                alone.add(turn.key[0])

    async def tidy(self):
        """Delete finished answers whose time is over and keep the others on disk only."""
        now, kept = self.clock(), {}
        for turn in [*self.turns.values()]:
            if turn.wish == STOPPED and 0 < turn.again_at <= now:
                # Stopped, but the disk failed when it was to be deleted.
                with contextlib.suppress(HarnessError):
                    await self._delete(turn)
                continue
            if turn.state != FINISHED:
                continue
            if turn.drop_at is not None and turn.drop_at <= now:
                await self._expire(turn)
            elif turn.stored:
                if not turn.followers and now - turn.seen >= LOOK_SECONDS:
                    turn.frames, turn.short = None, []
            else:
                # Those that came to nothing push no answer out.
                kept.setdefault((turn.key[0], turn.failed), []).append(turn)
        for turns in kept.values():
            for turn in turns[:-MAX_OWNER_TURNS]:
                self._drop(turn)

    async def _expire(self, turn):
        """Let a finished turn go."""
        if turn.stored:
            try:
                await asyncio.to_thread(self.store.delete, *turn.key)
            except TurnStoreError as error:
                LOGGER.warning(
                    "turn_not_deleted turn_id=%s code=%s", turn.turn_id, error.code
                )
                return
        self._drop(turn)

    async def sweep(self):
        """Remove the turns of accounts that are gone and those whose time is over."""
        self.swept_at, unknown = self.clock(), set()
        for owner in {turn.owner for turn in self.turns.values()}:
            active = await self._active(owner)
            if active is None:
                unknown.add(owner)
            elif not active:
                LOGGER.warning("turn_account_gone owner_id=%s", owner)
                await self.forget(owner)
        if self.store is None:
            return
        skip = {
            turn.key
            for turn in self.turns.values()
            if turn.owner in unknown or (turn.task is not None and not turn.task.done())
        }
        for row in await asyncio.to_thread(self.store.sweep, skip):
            turn = self.turns.get((row.owner, row.turn_id))
            if turn is not None:
                turn.end()
                self._drop(turn)

    async def _look_on(self):
        """Look after the turns until the app stops."""
        while True:
            await asyncio.sleep(LOOK_SECONDS)
            try:
                self.look()
                await self.tidy()
                if self.clock() - self.swept_at >= SWEEP_SECONDS:
                    await self.sweep()
            except Exception as error:
                LOGGER.error("turns_look_failed error=%s", type(error).__name__)

    def _drop(self, turn):
        """Forget a turn; who follows it still gets its last frames."""
        if self.turns.get(turn.key) is turn:
            del self.turns[turn.key]
