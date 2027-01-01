"""Give a turn that runs again what it got from outside the first time (ADR-259).

Nothing of the running loop is saved. The same code runs again from its first line, and every
door to the outside (a call to CORE, a tool, the clock) gives back its recorded answer. The first
call without one is real work. With ``RECORD`` unset every door is as it always was.
"""

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import date, datetime
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from src.application.services import host_clock

LOGGER = logging.getLogger(__name__)
CORE_LOST, CHANGED, STOPPED = "core_lost", "turn_changed", "stopped"
# The TurnRecord of the attempt that runs here, or None.
RECORD = ContextVar("turn_record", default=None)
# The door the code runs in. A question asked again inside a file tool is counted there alone,
# so a tool that is not run a second time shifts nobody else's count.
SCOPE = ContextVar("turn_record_scope", default="")


class TurnInterrupted(RuntimeError):
    """The attempt may not go on, and nobody is there to cancel it."""


class RecordedFailure(RuntimeError):
    """A failure of the first run, with the same finite code."""

    def __init__(self, code, status=None):
        """Keep the code and, where it had one, the HTTP status."""
        self.code, self.status, self.status_code = code, status, status
        super().__init__(code)


def plain(value):
    """``value`` as it comes back from JSON, or None when it cannot be written as JSON."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError, RecursionError):
        return None


def packed(pack, outcome):
    """An outcome as JSON values; None when that fails, which costs the record, not the turn."""
    try:
        return plain(pack(outcome))
    except Exception:
        return None


def digest(value):
    """One short name for a JSON value, whatever the order of its keys."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def open_begins(rows):
    """(the begun steps without an end, the ids of the files that finished steps made)."""
    begun, files = {}, set()
    for row in rows:
        if row["r"] == "begin":
            begun[row["k"]] = row
        elif row["r"] == "done":
            begun.pop(row["k"], None)
            files.update(row.get("files") or ())
    return list(begun.values()), files


def remove_leftovers(rows, owner, artifacts):
    """Delete the files of steps that never ended, which nobody was shown; return their number.

    Disk work. A file the person has used since, or made a copy of, stays.
    """
    begun, files = open_begins(rows)
    if not begun or artifacts is None:
        return 0
    run_id = UUID(rows[0]["run_id"])
    left = [
        row["id"]
        for row in artifacts.of_run(owner, run_id)
        if row["id"] not in files
        and any(row["id"] not in step.get("before", ()) for step in begun)
    ]
    return artifacts.remove_unused(owner, left) if left else 0


def clean_at_start(store, artifacts):
    """Remove the leftovers of every unfinished turn, before the app serves anybody."""
    removed = 0
    for turn in store.turns():
        if turn.finished:
            continue
        try:
            rows = store.read(turn.owner, turn.turn_id)
            removed += remove_leftovers(rows, UUID(turn.owner), artifacts)
        except Exception as error:
            # A record that cannot be read is refused when its turn comes.
            LOGGER.warning(
                "turn_leftovers_unchecked turn_id=%s code=%s",
                turn.turn_id,
                getattr(error, "code", type(error).__name__),
            )
    LOGGER.info("turn_leftovers_removed count=%d", removed)
    return removed


class TurnRecord:
    """The record of one turn during one attempt; the next attempt loads a new one.

    ``on_interrupt(reason)`` is called when the attempt must not go on: CORE_LOST or CHANGED. It
    has to cancel the attempt. Until then whoever stands in a door waits there, so no failure
    reaches the model. ``saved`` is False when the turn has no record on disk (any more).
    """

    def __init__(self, rows, *, store=None, log=None, artifacts=None, owner=None):
        """Take the records there are; use ``create`` or ``load``."""
        head = rows[0]
        self.rows, self.store, self.log, self.artifacts = rows, store, log, artifacts
        self.owner, self.saved = owner, log is not None
        self.run_id = UUID(head["run_id"])
        self.conversation_id, self.body = head.get("conversation_id"), head.get("body")
        runs = [row["a"] for row in rows if row["r"] == "run"]
        ended = {row["a"] for row in rows if row["r"] == "yielded"}
        self.attempt = max(runs, default=0) + 1
        # Attempts that ended by a crash or with CORE.
        self.unclean = sum(number not in ended for number in runs)
        self.on_interrupt, self.interrupted, self.over = None, None, False
        # True when a record that had to go could not be deleted.
        self.broken = False
        self.values = {row["k"]: row for row in rows if row["r"] in ("once", "model")}
        self.values |= {row["k"]: row for row in rows if row["r"] in ("read", "done")}
        # Steps an earlier attempt began and did not end: it may have saved something.
        self.begun = {row["k"] for row in open_begins(rows)[0]}
        # What earlier attempts made and this one has not come across yet.
        self.unseen = {
            row["k"] for row in rows if row["r"] == "done" and row.get("made")
        }
        self.counts = {}
        self.replayed, self.made = {}, {}
        self._over = asyncio.Event()
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="turn-record")

    @classmethod
    async def create(
        cls,
        store,
        owner,
        turn_id,
        *,
        conversation_id=None,
        body=None,
        artifacts=None,
    ):
        """Begin the record of a new turn; without a store or room on it, one in memory only.

        ``body`` is the request as the client sent it.
        """
        head = {
            "conversation_id": conversation_id and str(conversation_id),
            "run_id": str(uuid4()),
            "body": body,
        }
        log = None
        if store is not None:
            try:
                log = await asyncio.to_thread(store.create, owner, turn_id, head)
            except Exception as error:
                code = getattr(error, "code", type(error).__name__)
                if code == "turn_exists":
                    raise
                LOGGER.warning("turn_record_unsaved turn_id=%s code=%s", turn_id, code)
        return cls(
            [{"r": "head", **head}],
            store=store,
            log=log,
            artifacts=artifacts,
            owner=owner,
        )

    @classmethod
    async def load(cls, store, owner, turn_id, *, artifacts=None):
        """Open the record of an unfinished turn for its next attempt (TurnStoreError)."""
        rows = await asyncio.to_thread(store.read, owner, turn_id)
        log = store.log(owner, turn_id)
        return cls(rows, store=store, log=log, artifacts=artifacts, owner=owner)

    async def start(self):
        """Remove what a broken-off step left and write that this attempt begins.

        A resumed turn without that line could bring the app down again and again, so there a
        failure is raised; a new turn goes on without a record.
        """
        await self._thread(remove_leftovers, self.rows, self.owner, self.artifacts)
        if not self.saved:
            return
        try:
            await self._thread(self.log.start, self.attempt)
        except Exception as error:
            if self.attempt > 1 or getattr(error, "code", "") == "turn_closed":
                raise
            await self._thread(self._drop, getattr(error, "code", "write"))

    async def _thread(self, function, *arguments):
        """Run disk work after all that was asked before; a cancel does not stop it."""
        future = asyncio.wrap_future(self._writer.submit(function, *arguments))
        # Its failure is for the caller, who may be gone.
        future.add_done_callback(lambda done: done.cancelled() or done.exception())
        return await asyncio.shield(future)

    # Writing -----------------------------------------------------------------------------

    def _append(self, row, sync):
        """Write one line (writer thread); a record that cannot be kept goes altogether."""
        if not self.saved:
            return
        try:
            self.log.append(self.attempt, row, sync)
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            # Closed by a stop or a lost CORE: that attempt says nothing any more.
            if code == "turn_closed":
                self.interrupted = self.interrupted or STOPPED
            else:
                self._drop(code)

    def _drop(self, code):
        """Go on without a record (writer thread)."""
        self.saved = False
        self.log.stop()
        LOGGER.warning("turn_record_dropped turn_id=%s code=%s", self.log.turn_id, code)
        try:
            self.store.delete(self.log.owner, self.log.turn_id)
        except Exception:
            self.broken = True
            LOGGER.error("turn_record_not_deleted turn_id=%s", self.log.turn_id)

    def _post(self, row):
        """Have a line written without waiting for it; it survives a killed app."""
        if self.saved and not self.interrupted and not self.over:
            self._writer.submit(self._append, row, False)

    # The end of an attempt ------------------------------------------------------------------

    def interrupt(self, reason):
        """Close the record for this attempt at once and ask for its cancel."""
        if self.interrupted or self.over:
            return
        # Nothing is asked to be written from here on; what was asked before still is.
        self.interrupted = reason
        if self.log is not None:
            self._writer.submit(self.log.close_attempt)
        LOGGER.warning("turn_interrupted run_id=%s reason=%s", self.run_id, reason)
        if self.on_interrupt is not None:
            self.on_interrupt(reason)

    def stop(self):
        """Close the record for good: the person stopped the answer. The caller cancels it."""
        self.interrupted = STOPPED
        if self.log is not None:
            self.log.stop()

    async def gone(self):
        """Wait in a door until the cancel of the attempt arrives; never return."""
        if not self.over and self.on_interrupt is None and self.interrupted != STOPPED:
            raise TurnInterrupted(self.interrupted)
        await self._over.wait()
        raise asyncio.CancelledError

    async def _alive(self):
        """Go on only while the attempt may."""
        if self.interrupted or self.over:
            await self.gone()

    async def close(self):
        """End this attempt: what was asked for is written, and nobody waits in a door."""
        if self.over:
            return
        self.over = True
        if self.log is not None:
            await self._thread(self.log.close_attempt)
        self._over.set()
        self._writer.shutdown(wait=False)
        LOGGER.info(
            "turn_attempt_closed run_id=%s attempt=%d saved=%s replayed=%s made=%s",
            self.run_id,
            self.attempt,
            self.saved,
            self.replayed,
            self.made,
        )

    async def yielded(self, why):
        """End an attempt that broke off through no fault of its own."""
        if self.saved and not self.over:
            try:
                await self._thread(self.log.yielded, self.attempt, why)
            except Exception as error:
                code = getattr(error, "code", type(error).__name__)
                LOGGER.warning(
                    "turn_yield_unwritten run_id=%s code=%s", self.run_id, code
                )
        await self.close()

    async def finish(self, frames):
        """Keep the frames of the finished answer in place of the record; whether it worked."""
        kept = False
        if self.saved and self.interrupted != STOPPED and not self.over:
            turn = (self.log.owner, self.log.turn_id)
            try:
                await self._thread(
                    self.store.finish, *turn, frames, self.conversation_id
                )
                kept = True
            except Exception as error:
                # The answer is there: it must not be made a second time after a restart.
                await self._thread(self._drop, getattr(error, "code", "write"))
        await self.close()
        return kept

    async def discard(self):
        """Stop the turn and delete all that is kept of it."""
        self.stop()
        if self.saved and not self.over:
            await self._thread(self._drop, "discarded")
        await self.close()

    async def files(self):
        """The manifests of all files this turn made, in every attempt, that are still there."""
        if self.artifacts is None:
            return []
        rows = {row["k"]: row for row in self.rows if row["r"] == "done"}
        rows |= {key: row for key, row in self.values.items() if row["r"] == "done"}
        ids = [name for row in rows.values() for name in row.get("files") or ()]
        found = []
        for name in dict.fromkeys(ids):
            with contextlib.suppress(Exception):
                found.append(
                    await asyncio.to_thread(self.artifacts.get, self.owner, UUID(name))
                )
        return found

    # Doors -------------------------------------------------------------------------------

    def key(self, kind, value):
        """The name of this call: what it asks, where, and how often that was asked before."""
        asked = f"{SCOPE.get()}|{kind}|{digest(value)}"
        self.counts[asked] = count = self.counts.get(asked, 0) + 1
        return hashlib.sha256(f"{asked}|{count}".encode()).hexdigest()[:32]

    def _count(self, counter, kind):
        counter[kind] = counter.get(kind, 0) + 1

    def once(self, name, compute, still=None):
        """A value that every attempt of the turn sees as the first one did.

        When ``still(value)`` says no, what it was made from is gone: it is worked out again.
        """
        row = self.values.get(name)
        if row is not None and still is not None and not still(row["v"]):
            LOGGER.info("turn_record_source_gone name=%s", name)
            row = None
        if row is None:
            value = plain(compute())
            row = self.values[name] = {"r": "once", "k": name, "v": value}
            self._post(row)
        return row["v"]

    def model_reply(self, key):
        """The recorded reply of CORE as text, or None."""
        row = self.values.get(key)
        if row is None:
            self._count(self.made, "model")
            return None
        self._count(self.replayed, "model")
        return row["v"]

    def keep_model(self, key, text):
        """Record a complete reply of CORE."""
        row = self.values[key] = {"r": "model", "k": key, "v": text}
        self._post(row)

    @contextlib.contextmanager
    def _inside(self, key):
        """Count what the tool itself asks apart from the rest."""
        token = SCOPE.set(key)
        try:
            yield
        finally:
            SCOPE.reset(token)

    async def _known(self, key, tool, unpack, failure, still=None):
        """(True, the recorded outcome) or (False, None); a recorded failure is raised."""
        row = self.values.get(key)
        if row is None:
            return False, None
        if still is not None and "v" in row:
            there = still(row["v"])
            if inspect.isawaitable(there):
                there = await there
            if not there:
                # What it was read from is gone; the text must not live on here.
                LOGGER.info("turn_record_source_gone tool=%s", tool)
                return False, None
        self.unseen.discard(key)
        self._count(self.replayed, tool)
        if "f" in row:
            raise failure(*row["f"])
        return True, unpack(row["v"])

    async def _run(self, key, run):
        """(outcome, None) or (None, the failure to record and raise); cancels pass."""
        try:
            with self._inside(key):
                outcome, failed = await run(), None
        except Exception as error:
            outcome, failed = None, error
        # Only the lost CORE or the stop made it fail, or it must not be told any more.
        await self._alive()
        return outcome, failed

    @staticmethod
    def _failure(error):
        """What is kept of a failure: its finite code and status, never its text."""
        status = getattr(error, "status_code", getattr(error, "status", None))
        code = getattr(error, "code", None)
        if type(code) is not str:
            refused = type(error) is ValueError and str(error) == "invalid_tool_args"
            code = "invalid_tool_args" if refused else "tool_failed"
        return [code, status if type(status) is int else None]

    async def read(self, tool, argument, run, *, pack, unpack, failure, still=None):
        """Give the recorded outcome of a tool that only reads, or run it and record it."""
        key = self.key(tool, argument)
        await self._alive()
        known, outcome = await self._known(key, tool, unpack, failure, still)
        if known:
            return outcome
        self._count(self.made, tool)
        outcome, failed = await self._run(key, run)
        row = {"r": "read", "k": key, "t": tool}
        if failed is None:
            row["v"] = packed(pack, outcome)
            if row["v"] is None:
                LOGGER.error("turn_record_not_json tool=%s", tool)
                return outcome
        elif type(getattr(failed, "code", None)) is str:
            row["f"] = self._failure(failed)
        else:
            # Refused arguments and plain faults come again by themselves.
            raise failed
        self.values[key] = row
        self._post(row)
        if failed is not None:
            raise failed
        return outcome

    async def effect(
        self, tool, argument, run, *, pack, unpack, failure, files, made=None
    ):
        """Give the recorded outcome of a tool that makes or saves something, or run it once.

        ``files(outcome)`` are the ids of what it stored, ``made(outcome)`` whether it changed
        anything besides. The begin is on disk before the tool starts and the outcome before
        anybody is told of it.
        """
        key = self.key(tool, argument)
        await self._alive()
        known, outcome = await self._known(key, tool, unpack, failure)
        if known:
            return outcome
        if self.unseen:
            # This run took another way than the one before it: what is made now would stand
            # beside what was made then.
            LOGGER.warning("turn_drifted tool=%s unseen=%d", tool, len(self.unseen))
            self.interrupt(CHANGED)
            await self.gone()
        if self.saved:
            await self._thread(self._begin, key, tool)
            await self._alive()
        if self.broken:
            raise RecordedFailure("turn_store_unavailable", 503)
        self._count(self.made, tool)
        outcome, failed = await self._run(key, run)
        row = {"r": "done", "k": key, "t": tool, "files": []}
        if failed is None:
            row["files"] = [str(item) for item in files(outcome)]
            row["made"] = bool(row["files"] or (made is not None and made(outcome)))
            row["v"] = packed(pack, outcome)
            if row["v"] is None:
                LOGGER.error("turn_record_not_json tool=%s", tool)
                if self.saved:
                    await self._thread(self._drop, "not_json")
                return outcome
        else:
            row["f"] = self._failure(failed)
        self.values[key] = row
        if self.saved:
            await self._thread(self._append, row, True)
            await self._alive()
        if failed is not None:
            raise failed
        return outcome

    def _begin(self, key, tool):
        """Write that a step begins, and which files of this turn were there before it."""
        before = []
        if self.artifacts is not None:
            before = [
                row["id"] for row in self.artifacts.of_run(self.owner, self.run_id)
            ]
        self._append({"r": "begin", "k": key, "t": tool, "before": before}, True)


def current():
    """The record of the turn that runs here, or None outside of one or after its end."""
    record = RECORD.get()
    return None if record is None or record.over else record


def once(name, compute, still=None):
    """``compute()``, or in a recorded turn the JSON value its first attempt got.

    ``still(value)`` says whether that one may be used yet.
    """
    record = current()
    return compute() if record is None else record.once(name, compute, still)


def turn_time(source):
    """The clock ``source``; in a recorded turn the one moment all of it goes by.

    So the files and the chat agree, also after midnight or after a resume on another day.
    """
    if current() is None:
        return source()

    def read():
        now = source()
        return [now.isoformat(), getattr(now.tzinfo, "key", None)]

    written, zone = once("clock", read)
    moment = datetime.fromisoformat(written)
    return moment if zone is None else moment.astimezone(ZoneInfo(zone))


def today():
    """The date of the host; in a recorded turn the one all of it goes by."""
    if current() is None:
        return date.today()
    return turn_time(host_clock.host_now).date()


def run_id():
    """The run id for the files of this turn; a new one outside of a recorded turn."""
    record = current()
    return uuid4() if record is None else record.run_id


def broken_off():
    """Whether an earlier attempt broke off inside the step that runs here (``effect``)."""
    record = current()
    return record is not None and SCOPE.get() in record.begun


def _same(value):
    """An outcome that is JSON already."""
    return value


async def read(
    tool,
    argument,
    run,
    *,
    pack=_same,
    unpack=_same,
    failure=RecordedFailure,
    still=None,
):
    """Await ``run()``, a reading tool, or give what it gave in an earlier attempt.

    ``pack`` turns the outcome into JSON values and ``unpack`` back; ``failure(code, status)``
    builds the failure to raise again. ``still(packed)`` says whether its source is there yet.
    """
    record = current()
    if record is None:
        return await run()
    return await record.read(
        tool, argument, run, pack=pack, unpack=unpack, failure=failure, still=still
    )


async def effect(
    tool,
    argument,
    run,
    *,
    pack=_same,
    unpack=_same,
    failure=RecordedFailure,
    files=lambda outcome: (),
    made=None,
):
    """Await ``run()``, a tool that makes or saves something, once for all attempts."""
    record = current()
    if record is None:
        return await run()
    return await record.effect(
        tool,
        argument,
        run,
        pack=pack,
        unpack=unpack,
        failure=failure,
        files=files,
        made=made,
    )
