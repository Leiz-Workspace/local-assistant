"""Post-turn memory jobs: extraction, debounced summary and the change feed (ADR-207 §7.2).

One worker task runs every job in the background of the single CORE slot: it waits for its
turn, before any other background work, enters ``admission.background()``, and is cancelled
by any foreground request (a new chat message, a stream, OCR, a run). A preempted extraction
goes back in the queue, for at most MAX_TRIES calls however long the slot is held in between.
Nothing here ever delays an answer, and audit lines carry ids, counts and codes only.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from apps.harness.core_pool import working
from apps.harness.inference import IncompleteCompletion
from apps.harness.service import AdmissionBusy, AdmissionPreempted, HarnessError
from src.application.services.harness_memory import MAX_ENTRIES, MAX_ENTRIES_BYTES
from src.application.services.main_profiles import main_profile
from src.application.services.memory_extractor import (
    MAX_AGAIN,
    PARTS_OUTPUT_TOKENS,
    ExtractionFailure,
    aliases_for,
    build_confirm_messages,
    build_confirm_schema,
    build_parts_messages,
    build_parts_schema,
    build_wish_messages,
    build_wish_schema,
    event_ops,
    extract_entries,
    for_this_answer,
    in_typed_words,
    is_duplicate,
    confirmed_deletes,
    doubtful_deletes,
    lasting_wishes,
    message_parts,
    plan_operations,
    same_turn_duplicate,
    select_entries,
    told_parts,
    wished_parts,
    worth_extracting,
)
from src.application.services.memory_groups import (
    CUT,
    GROUP_OUTPUT_TOKENS,
    build_group_messages,
    build_group_schema,
    grouped,
    note_source,
    with_lost_parts,
    without_orders,
)
from src.application.services.memory_notes import write_note
from src.application.services.memory_policy import MemoryError, forget_intent
from src.application.services.memory_summary import (
    MAX_OUTPUT_TOKENS as SUMMARY_TOKENS,
    MIN_ENTRIES,
    SUMMARY_SCHEMA,
    SummaryFailure,
    build_summary_messages,
    entries_to_sum_up,
    parse_summary,
    summary_entries,
    with_typed_entries,
)

LOGGER = logging.getLogger(__name__)
# For a short question beside the two of every job: what to forget, whether a wish lasts, or one
# line once more.
CONFIRM_SECONDS = 6
QUEUE_SIZE = 32
MAX_TRIES = 5
FEED_SIZE = 128
MAX_WAITERS = 4
EXPLICIT_SUMMARY_INTERVAL = 10.0


def _id(value):
    return str(value) if isinstance(value, (UUID, str)) and value else None


def same_turn_proposals(turn, view) -> list[dict]:
    """The pending proposals of this turn (memory.remember or the propose-mode stop)."""
    turn_id = _id(turn.turn_id)
    if turn_id is None:
        return []
    return [
        proposal for proposal in view.proposals if proposal.get("turn_id") == turn_id
    ]


def _proposal_texts(proposals) -> list[str]:
    return [
        op["text"]
        for proposal in proposals
        for op in proposal.get("ops") or ()
        if isinstance(op.get("text"), str)
    ]


def same_turn_texts(turn, view) -> list[str]:
    """What memory.remember already saved in this turn (agent texts and store).

    The texts of this turn's pending proposals are left out: the extractor's grounded save
    wins over such a card, and the card is resolved afterwards
    (``MemoryJobs._resolve_duplicates``).
    """
    proposed = _proposal_texts(same_turn_proposals(turn, view))
    texts = [
        text
        for text in getattr(turn, "agent_texts", ())
        if isinstance(text, str) and text not in proposed
    ]
    turn_id = _id(turn.turn_id)
    if turn_id is None:
        return texts
    for entry in view.entries:
        source = entry.get("source") or {}
        if source.get("turn_id") == turn_id:
            texts.append(entry["text"])
    return texts


@dataclass
class _Job:
    turn: object
    tries: int = 0
    # Of the last call, as the inference port reports it; -1 when it does not.
    output_tokens: int = -1
    # How many parts of the message tell something about the user.
    said: int = 0
    # Those parts by the thing they are about; the note of each is written from its own.
    groups: list = field(default_factory=list)
    # The entries are saved and only their notes are left to write (ADR-262).
    saved: bool = False


class _Feed:
    """One owner's ring of recent memory events and its long-poll wakeup."""

    def __init__(self):
        self.events = deque(maxlen=FEED_SIZE)
        self.seq = 0
        self.waiters = 0
        self.wake = asyncio.Event()

    def notify(self):
        self.wake.set()
        self.wake = asyncio.Event()


class _Summary:
    """One owner's summary schedule: state, due time and the last CORE call (loop time)."""

    def __init__(self):
        self.state = "idle"
        self.due = None
        self.last = None
        self.explicit = False


class MemoryJobs:
    """Frozen interface used by routes and main (ADR-207 §7.2)."""

    def __init__(
        self,
        service,
        store,
        *,
        quiet_seconds=1.0,
        # One extraction asks up to five questions, one after the other, and some lines again.
        call_seconds=40.0 + MAX_AGAIN * CONFIRM_SECONDS,
        summary_delay=30.0,
        summary_min_interval=120.0,
    ):
        self.service, self.store = service, store
        self.quiet_seconds, self.call_seconds = quiet_seconds, call_seconds
        self.summary_delay = summary_delay
        self.summary_min_interval = summary_min_interval
        self.explicit_interval = min(EXPLICIT_SUMMARY_INTERVAL, summary_min_interval)
        self.epoch = str(uuid4())
        self.closed = False
        self._jobs: dict = {}
        self._summaries: dict = {}
        self._feeds: dict = {}
        self._loop = None
        self._worker = None
        # True from _pick until the picked job ends, so IndexJobs also yield to a job in flight.
        self._busy = False
        self._owner = None
        self._wake = None

    # --- scheduling ------------------------------------------------------------------------

    def _ensure_worker(self) -> bool:
        """Start the worker on the running loop; False when called off the loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if self._loop is None:
            self._loop = loop
        if loop is not self._loop:
            return False
        if self._wake is None:
            self._wake = asyncio.Event()
        if self._worker is None or self._worker.done():
            self._worker = loop.create_task(self._run(), name="memory-jobs")
        self._wake.set()
        return True

    def _skipped(self, turn, state, code):
        """The terminal extraction event of a turn the jobs will not run (stops client polls)."""
        if turn.turn_id is not None:
            self.publish(
                turn.owner,
                {
                    "type": "extraction",
                    "conversation_id": _id(turn.conversation_id),
                    "turn_id": _id(turn.turn_id),
                    "ops": [],
                    "state": state,
                    "code": code,
                },
            )

    def turn_completed(self, turn) -> None:
        """Enqueue one completed turn for extraction without blocking."""
        if self.closed:
            return
        try:
            settings = self.store.view(turn.owner).settings
        except MemoryError as error:
            LOGGER.warning(
                "memory_extraction_skipped owner_id=%s code=%s", turn.owner, error.code
            )
            return
        if not settings.get("auto_save") and not turn.explicit:
            self._skipped(turn, "disabled", "auto_save_off")
            return
        if not worth_extracting(turn.user_text, turn.explicit):
            LOGGER.info("memory_extraction_skipped owner_id=%s code=gate", turn.owner)
            self._skipped(turn, "skipped", "gate")
            return
        if not self._ensure_worker():
            LOGGER.warning(
                "memory_extraction_skipped owner_id=%s code=no_loop", turn.owner
            )
            return
        queue = self._jobs.setdefault(turn.owner, deque())
        queue.append(_Job(turn))
        while len(queue) > QUEUE_SIZE:
            dropped = queue.popleft()
            LOGGER.warning("memory_extraction_dropped owner_id=%s", turn.owner)
            self._skipped(dropped.turn, "cancelled", "queue_full")
        LOGGER.info(
            "memory_extraction_queued owner_id=%s queued=%d tainted=%s explicit=%s",
            turn.owner,
            len(queue),
            turn.tainted,
            turn.explicit,
        )

    def _summaries_enabled(self) -> bool:
        """Summaries, like the extractor, run only on a main model."""
        return main_profile(getattr(self.service, "profile", None))

    def entries_changed(self, owner, revision) -> None:
        """Store on_change callback: debounce a summary regeneration."""
        if self.closed or not self._summaries_enabled():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # A store write off the loop (a worker thread): hand the change to the loop.
            if self._loop is not None and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self.entries_changed, owner, revision)
            return
        if not self._ensure_worker():
            return
        state = self._summaries.setdefault(owner, _Summary())
        now = self._loop.time()
        due = now + self.summary_delay
        if state.last is not None:
            due = max(due, state.last + self.summary_min_interval)
        if not state.explicit:
            state.due = due
        state.state = "queued"
        self._wake.set()

    def request_summary(self, owner) -> None:
        """Queue an explicit summary regeneration (at most once per explicit interval)."""
        if self.closed or not self._summaries_enabled() or not self._ensure_worker():
            return
        state = self._summaries.setdefault(owner, _Summary())
        now = self._loop.time()
        due = (
            now if state.last is None else max(now, state.last + self.explicit_interval)
        )
        state.due = due if state.due is None else min(state.due, due)
        state.explicit, state.state = True, "queued"
        self._wake.set()

    def pending(self) -> bool:
        """True while an extraction is queued or running, or a summary is due or running.

        IndexJobs yield to it.
        """
        if self.closed:
            return False
        if self._busy or any(self._jobs.values()):
            return True
        if self._loop is None:
            return False
        now = self._loop.time()
        return any(
            state.due is not None and state.due <= now
            for state in self._summaries.values()
        )

    def writing(self, owner) -> bool:
        """Whether a job of this owner is queued or running, so a note may still come."""
        return not self.closed and (self._owner == owner or bool(self._jobs.get(owner)))

    def summary_state(self, owner) -> str:
        state = self._summaries.get(owner)
        return state.state if state is not None else "idle"

    def _pick(self):
        """The next job: queued extractions first (owners in turn), then due summaries."""
        for owner in list(self._jobs):
            queue = self._jobs.pop(owner)
            if queue:
                # What a message tells comes before the notes of what is saved already.
                job = next((item for item in queue if not item.saved), queue[0])
                queue.remove(job)
                if queue:
                    self._jobs[owner] = queue
                return "extract", owner, job
        now = self._loop.time()
        due = [
            (state.due, owner)
            for owner, state in self._summaries.items()
            if state.due is not None
        ]
        if not due:
            return None, None, None
        moment, owner = min(due, key=lambda item: item[0])
        if moment <= now:
            return "summary", owner, None
        return None, None, moment - now

    async def _run(self):
        while not self.closed:
            kind, owner, job = self._pick()
            if kind is None:
                self._wake.clear()
                try:
                    async with asyncio.timeout(job):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                continue
            self._busy = True
            self._owner = owner if kind == "extract" else None
            try:
                if kind == "extract":
                    await self._extract_job(owner, job)
                else:
                    await self._summary_job(owner)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never let one job end the worker.
                LOGGER.exception("memory_job_failed owner_id=%s kind=%s", owner, kind)
            finally:
                self._busy, self._owner = False, None

    async def _background(self, call):
        """Run ``call()`` in the background of the CORE slot under the call bound."""
        admission = self.service.admission
        while True:
            # No suspension between the turn and background().
            await admission.wait_turn("memory")
            try:
                async with admission.background():
                    async with working(self.call_seconds):
                        return await call()
            except AdmissionBusy:
                continue

    # --- extraction ------------------------------------------------------------------------

    def _extraction_event(self, turn, state, code=None):
        self.publish(
            turn.owner,
            {
                "type": "extraction",
                "conversation_id": _id(turn.conversation_id),
                "turn_id": _id(turn.turn_id),
                "ops": [],
                "state": state,
                "code": code,
            },
        )

    def _unwritten(self, turn):
        """(Entry, the note of the text it replaced, the other texts) without a note yet."""
        changes, _ = self.store.of_turn(turn.owner, _id(turn.turn_id))
        now = {entry["id"]: entry for entry in self.store.view(turn.owner).entries}
        rows, texts = {}, {}
        for op in (op for change in changes for op in change["ops"]):
            entry, after = now.get(op["entry_id"]), op.get("after")
            if not entry or not after or entry["rev"] != after["rev"]:
                continue
            texts[entry["id"]] = entry["text"]
            if not entry["body"] and entry["origin"] != "owner_edit":
                rows[entry["id"]] = entry, (op.get("before") or {}).get("body", "")
        return [
            (*row, tuple(text for key, text in texts.items() if key != entry_id))
            for entry_id, row in rows.items()
        ]

    async def _write_notes(self, owner, job):
        """Write the notes behind what the turn saved; an entry without one is whole as well."""
        turn = job.turn
        inference = getattr(self.service, "inference", None)
        if inference is None or not hasattr(inference, "plan"):
            return

        async def ask(messages, schema, tokens):
            try:
                raw, _ = await self._background(
                    lambda: inference.plan(
                        messages, schema=schema, max_output_tokens=tokens
                    )
                )
            except AdmissionPreempted:
                raise
            except Exception as error:
                # What the other answers give, and the user's own words, still make a note.
                LOGGER.warning(
                    "memory_note_failed owner_id=%s type=%s",
                    owner,
                    type(error).__name__,
                )
                return None
            return raw

        for entry, old, others in self._unwritten(turn):
            line = entry["text"]
            message, beside, parts = note_source(
                line, others, turn.user_text, job.groups
            )
            if not parts and line.endswith(f"{CUT}”"):
                # A quotation of several things has to be whole somewhere too.
                parts = [part for group in job.groups for part in group]
            told = (line, message, turn.previous_user_text, old, beside)
            try:
                note = await write_note(ask, entry["kind"], *told, groups=job.groups)
                note = with_lost_parts(line, note, parts)
                self.store.set_note(owner, entry["id"], entry["rev"], note)
            except AdmissionPreempted:
                job.tries += 1
                queue = self._jobs.setdefault(owner, deque())
                if job.tries < MAX_TRIES and len(queue) < QUEUE_SIZE:
                    queue.append(job)
                LOGGER.info(
                    "memory_note_requeued owner_id=%s tries=%d", owner, job.tries
                )
                return
            except Exception as error:
                LOGGER.warning(
                    "memory_note_failed owner_id=%s type=%s",
                    owner,
                    type(error).__name__,
                )

    async def _extract_job(self, owner, job):
        if job.saved:
            await self._write_notes(owner, job)
            return
        turn = job.turn
        await asyncio.sleep(self.quiet_seconds)
        started = self._loop.time()
        try:
            state, code, counts = await self._background(lambda: self._extract(job))
        except AdmissionPreempted:
            if job.tries < MAX_TRIES:
                queue = self._jobs.setdefault(owner, deque())
                if len(queue) < QUEUE_SIZE:
                    queue.appendleft(job)
                    LOGGER.info(
                        "memory_extraction_requeued owner_id=%s tries=%d",
                        owner,
                        job.tries,
                    )
                    return
            LOGGER.info(
                "memory_extraction_failed owner_id=%s code=preempted tries=%d",
                owner,
                job.tries,
            )
            self._extraction_event(turn, "cancelled", "preempted")
            return
        except TimeoutError:
            state, code, counts = "failed", "timeout", None
        except IncompleteCompletion:
            state, code, counts = "failed", "incomplete", None
        except ExtractionFailure as error:
            state, code, counts = "failed", error.code, None
        except MemoryError as error:
            state, code, counts = "failed", error.code, None
        except HarnessError as error:
            state, code, counts = "failed", error.code, None
        except asyncio.CancelledError:
            raise
        except Exception:
            state, code, counts = "failed", "extraction_failed", None
        elapsed = int((self._loop.time() - started) * 1000)
        if state == "failed":
            LOGGER.warning(
                "memory_extraction_failed owner_id=%s code=%s ms=%d",
                owner,
                code,
                elapsed,
            )
        else:
            added, updated, deleted, dropped = counts
            LOGGER.info(
                "memory_extraction_done owner_id=%s state=%s code=%s output_tokens=%d "
                "said=%d added=%d updated=%d deleted=%d dropped=%d ms=%d",
                owner,
                state,
                code,
                job.output_tokens,
                job.said,
                added,
                updated,
                deleted,
                dropped,
                elapsed,
            )
        self._extraction_event(turn, state, code)
        if state in ("saved", "none"):
            # memory.remember may have saved what the extractor then leaves as a duplicate.
            job.saved, job.tries = True, 0
            await self._write_notes(owner, job)

    async def _lasting(self, inference, text, wishes, parts):
        """The wishes about the answer that hold for later ones too; "answer in English" does not."""
        try:
            async with working(CONFIRM_SECONDS):
                raw, _ = await inference.plan(
                    build_wish_messages(text, wishes),
                    schema=build_wish_schema(wishes),
                    max_output_tokens=PARTS_OUTPUT_TOKENS,
                )
        except AdmissionPreempted:
            raise
        except Exception as error:
            # A wish nobody confirmed is not kept; what else the message told is still saved.
            LOGGER.warning("memory_wish_failed type=%s", type(error).__name__)
            return []
        return lasting_wishes(raw, wishes, parts)

    async def _grouped(self, inference, text, told):
        """What the message tells, by the thing it is about."""
        if len(told) < 2:
            return [list(told)] if told else []
        raw = None
        try:
            async with working(CONFIRM_SECONDS):
                raw, _ = await inference.plan(
                    build_group_messages(text, told),
                    schema=build_group_schema(told),
                    max_output_tokens=GROUP_OUTPUT_TOKENS,
                )
        except AdmissionPreempted:
            raise
        except Exception as error:
            # Each part stands alone then, and all of them are still saved.
            LOGGER.warning("memory_group_failed type=%s", type(error).__name__)
        return grouped(raw, told)

    async def _extract(self, job):
        """Ask what the message tells and save it; returns (state, code, counts).

        ``counts`` are (added, updated, deleted, dropped). What is found is saved at once also
        in a turn that read a file or a web page: only the user's typed words are read here,
        and a text must rest on them (ADR-255; memory.remember still asks with a card).
        """
        turn = job.turn
        job.tries += 1
        owner = turn.owner
        view = self.store.view(owner)
        if not view.settings.get("auto_save") and not turn.explicit:
            return "disabled", "auto_save_off", (0, 0, 0, 0)
        inference = getattr(self.service, "inference", None)
        if inference is None or not hasattr(inference, "plan"):
            raise ExtractionFailure("extractor_unavailable")
        parts = message_parts(turn.user_text)
        raw, report = await inference.plan(
            build_parts_messages(turn.user_text, parts),
            schema=build_parts_schema(parts),
            max_output_tokens=PARTS_OUTPUT_TOKENS,
        )
        job.output_tokens = report.get("output_tokens", -1)
        told, gone = told_parts(raw, parts)
        wishes = wished_parts(raw, parts)
        if wishes and not turn.explicit:
            lasting = await self._lasting(inference, turn.user_text, wishes, parts)
            told = [part for part in told if part not in wishes or part in lasting]
        elif wishes:
            # Asked to remember something, a wish for this answer alone is still no memory.
            told = [x for x in told if x not in wishes or not for_this_answer(x)]
        job.said = len(told)
        if not told and turn.explicit:
            told = parts
        if not told and not gone and not forget_intent(turn.user_text):
            return "none", None, (0, 0, 0, 0)
        told = without_orders(told)
        job.groups = await self._grouped(inference, turn.user_text, told)
        aliases = aliases_for(select_entries(view.entries, turn.user_text))

        async def ask(messages, schema, tokens):
            raw, report = await inference.plan(
                messages, schema=schema, max_output_tokens=tokens
            )
            job.output_tokens = report.get("output_tokens", -1)
            return raw

        async def again(messages, schema, tokens):
            try:
                async with working(CONFIRM_SECONDS):
                    return await ask(messages, schema, tokens)
            except AdmissionPreempted:
                raise
            except Exception as error:
                # The line is kept in the user's words, and the others as they are.
                LOGGER.warning("memory_line_failed type=%s", type(error).__name__)
                return None

        latest = turn.user_text
        parsed = await extract_entries(
            ask, aliases, turn.previous_user_text, latest, job.groups, again
        )
        if parsed.get("kept"):
            LOGGER.warning(
                "memory_lines_kept owner_id=%s lines=%d", owner, parsed["kept"]
            )
        parsed = in_typed_words(parsed, latest, told, gone, aliases, job.groups)
        doubtful = doubtful_deletes(
            parsed, aliases, told, gone, (turn.user_text, turn.previous_user_text)
        )
        confirmed = frozenset()
        if doubtful:
            try:
                async with working(CONFIRM_SECONDS):
                    raw, report = await inference.plan(
                        build_confirm_messages(turn.user_text, doubtful),
                        schema=build_confirm_schema(doubtful),
                        max_output_tokens=PARTS_OUTPUT_TOKENS,
                    )
                confirmed = confirmed_deletes(raw, doubtful)
            except AdmissionPreempted:
                raise
            except Exception as error:
                # Unconfirmed, these stay; what else the message told is still saved.
                LOGGER.warning("memory_confirm_failed type=%s", type(error).__name__)
        # Read again: the owner may have edited or removed entries during the call.
        fresh = self.store.view(owner)
        # A card of this same turn never blocks the grounded save; the card is resolved after
        # it instead (one turn, one item for one fact).
        own = {proposal["id"] for proposal in same_turn_proposals(turn, fresh)}
        proposals = [row for row in fresh.proposals if row["id"] not in own]
        ops, drops = plan_operations(
            parsed,
            aliases,
            fresh.entries,
            proposals,
            (turn.user_text, turn.previous_user_text),
            same_turn=same_turn_texts(turn, fresh),
            told=told,
            gone=gone,
            confirmed=confirmed,
        )
        if not ops:
            return "none", drops[-1] if drops else None, (0, 0, 0, len(drops))
        origin = "explicit" if turn.explicit else "auto"
        source = {"conversation_id": turn.conversation_id, "turn_id": turn.turn_id}
        base = {
            "conversation_id": _id(turn.conversation_id),
            "turn_id": _id(turn.turn_id),
            "origin": origin,
        }
        change = self.store.apply(owner, ops, origin=origin, source=source)
        if change is None:
            full = (
                len(fresh.entries) >= MAX_ENTRIES
                or fresh.usage.get("bytes", 0) >= MAX_ENTRIES_BYTES
            )
            code = "memory_capacity" if full else "store_refused"
            return "none", code, (0, 0, 0, len(drops) + len(ops))
        self.publish(
            owner,
            {
                **base,
                "type": "saved",
                "change_id": change["id"],
                "ops": event_ops(change["ops"]),
                "undoable": True,
            },
        )
        self._resolve_duplicates(turn, base, change)
        count = {"add": 0, "update": 0, "delete": 0}
        for op in change["ops"]:
            count[op["op"]] = count.get(op["op"], 0) + 1
        dropped = len(drops) + len(ops) - len(change["ops"])
        return "saved", None, (count["add"], count["update"], count["delete"], dropped)

    def _resolve_duplicates(self, turn, base, change):
        """Reject this turn's pending cards that only repeat what the extractor just saved.

        A card is resolved when every op adds a text that is a same-turn paraphrase, in
        either language, of a saved text or an existing entry; the page shows it as already
        in memory.
        """
        try:
            view = self.store.view(turn.owner)
        except MemoryError:
            return
        saved = [
            op["after"]["text"]
            for op in change["ops"]
            if isinstance(op.get("after"), dict)
            and isinstance(op["after"].get("text"), str)
        ]
        if not saved:
            return
        entries = [entry["text"] for entry in view.entries]
        for proposal in same_turn_proposals(turn, view):
            ops = proposal.get("ops") or ()
            if not ops or not all(
                op.get("op") == "add"
                and isinstance(op.get("text"), str)
                and (
                    same_turn_duplicate(op["text"], saved)
                    or is_duplicate(op["text"], entries)
                )
                for op in ops
            ):
                continue
            try:
                self.store.reject(turn.owner, proposal["id"])
            except MemoryError as error:
                LOGGER.warning(
                    "memory_duplicate_resolve_failed owner_id=%s code=%s",
                    turn.owner,
                    error.code,
                )
                continue
            LOGGER.info(
                "memory_duplicate_proposal_resolved owner_id=%s proposal_id=%s",
                turn.owner,
                proposal["id"],
            )
            self.publish(
                turn.owner,
                {
                    **base,
                    "type": "rejected",
                    "proposal_id": proposal["id"],
                    "origin": proposal.get("origin") or base["origin"],
                    "code": "duplicate_saved",
                    "ops": event_ops(ops, view.entries),
                },
            )

    # --- summary ---------------------------------------------------------------------------

    async def _summary_job(self, owner):
        state = self._summaries[owner]
        if self._jobs.get(owner):
            # An extraction is queued: it may change the entries, so wait for it.
            state.due = self._loop.time() + self.quiet_seconds
            return
        explicit, state.explicit, state.due = state.explicit, False, None
        try:
            view = self.store.view(owner)
        except MemoryError as error:
            state.state = "failed"
            LOGGER.warning(
                "memory_summary_failed owner_id=%s code=%s", owner, error.code
            )
            return
        if len(summary_entries(view.entries)) < MIN_ENTRIES:
            # Too few entries for a summary: clear it without a CORE call.
            if view.summary.get("text"):
                self.store.set_summary(
                    owner, "", built_from_revision=view.entries_revision
                )
            self._settle(state, "idle")
            return
        if not view.stale and not explicit:
            self._settle(state, "idle")
            return
        inference = getattr(self.service, "inference", None)
        if inference is None or not hasattr(inference, "plan"):
            self._settle(state, "failed")
            return
        started = self._loop.time()

        async def call():
            # Running only once the slot is held; while it waits for idle it stays queued.
            state.state = "running"
            state.last = self._loop.time()
            raw, _ = await inference.plan(
                build_summary_messages(view.entries),
                schema=SUMMARY_SCHEMA,
                max_output_tokens=SUMMARY_TOKENS,
            )
            return raw

        try:
            text = ""
            if entries_to_sum_up(view.entries):
                text = parse_summary(await self._background(call))
            text = with_typed_entries(text, view.entries)
            self.store.set_summary(
                owner, text, built_from_revision=view.entries_revision
            )
        except AdmissionPreempted:
            # Back in the queue; a later idle moment runs it again.
            state.state, state.explicit = "queued", explicit
            state.due = self._loop.time() + self.quiet_seconds
            LOGGER.info("memory_summary_requeued owner_id=%s", owner)
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            code = getattr(error, "code", None)
            if isinstance(error, TimeoutError):
                code = "timeout"
            elif isinstance(error, IncompleteCompletion):
                code = "incomplete"
            elif not isinstance(code, str) or not isinstance(
                error, (SummaryFailure, MemoryError, HarnessError)
            ):
                code = "summary_failed"
            LOGGER.warning("memory_summary_failed owner_id=%s code=%s", owner, code)
            self._settle(state, "failed")
            return
        LOGGER.info(
            "memory_summary_done owner_id=%s revision=%d entries=%d chars=%d ms=%d",
            owner,
            view.entries_revision,
            len(view.entries),
            len(text),
            int((self._loop.time() - started) * 1000),
        )
        self._settle(state, "idle")

    @staticmethod
    def _settle(state, outcome):
        # A change during the run already queued the next summary; keep that state.
        if state.due is None:
            state.state = outcome

    # --- the change feed -------------------------------------------------------------------

    def _feed(self, owner):
        feed = self._feeds.get(owner)
        if feed is None:
            feed = self._feeds[owner] = _Feed()
        return feed

    def publish(self, owner, event: dict) -> dict:
        """Assign a sequence number and wake feed waiters; returns the published event."""
        feed = self._feed(owner)
        feed.seq += 1
        published = {**event, "seq": feed.seq}
        feed.events.append(published)
        feed.notify()
        return published

    def _snapshot(self, feed, after, epoch):
        oldest = feed.events[0]["seq"] if feed.events else feed.seq + 1
        reset = (
            (epoch is not None and epoch != self.epoch)
            or after > feed.seq
            or after < oldest - 1
        )
        events = [] if reset else [item for item in feed.events if item["seq"] > after]
        return {
            "epoch": self.epoch,
            "cursor": feed.seq,
            "reset": reset,
            "events": [dict(item) for item in events],
        }

    async def changes(self, owner, after: int, wait: float, epoch: str | None) -> dict:
        """Return events after ``after`` at once, or wait up to ``wait`` seconds for one."""
        feed = self._feed(owner)
        result = self._snapshot(feed, after, epoch)
        if result["reset"] or result["events"] or wait <= 0 or self.closed:
            return result
        if feed.waiters >= MAX_WAITERS:
            raise HarnessError("memory_feed_busy", 429)
        feed.waiters += 1
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        try:
            while not self.closed:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                wake = feed.wake
                try:
                    async with asyncio.timeout(remaining):
                        await wake.wait()
                except TimeoutError:
                    break
                result = self._snapshot(feed, after, epoch)
                if result["reset"] or result["events"]:
                    return result
        finally:
            feed.waiters -= 1
        return self._snapshot(feed, after, epoch)

    async def close(self) -> None:
        """Cancel and join the worker; queued jobs are dropped and nothing is published."""
        self.closed = True
        self._jobs.clear()
        for state in self._summaries.values():
            state.due = None
        worker, self._worker = self._worker, None
        if worker is not None and not worker.done():
            worker.cancel()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        for feed in self._feeds.values():
            feed.notify()
        LOGGER.info("memory_jobs_closed")
