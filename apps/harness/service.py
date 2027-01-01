"""Coordinate bounded read-only specialist runs with process-local reviews, cancellation and context receipts."""

import asyncio
import contextlib
import hashlib
import itertools
import logging
import time
from collections import Counter
from uuid import UUID, uuid4

from apps.api.services.harness_tools import HarnessToolRun
from apps.api.services.skill_tools import SkillToolRun
from apps.harness.core_pool import BEHIND, PLACES, no_room, working
from src.application.ports.skill_source import SkillLibraryError
from src.application.services import turn_record
from src.application.services.main_profiles import main_profile
from src.application.services.mcp_adapter import canonical
from src.application.services.skill_contract import SkillError, SkillRegistry
from src.infrastructure.harness_history import HistoryError
from src.infrastructure.skill_store import SkillStoreError
from src.infrastructure.context_archive import ContextArchive
from src.infrastructure.summary_cache import SummaryCache
from src.application.services.source_output_contract import SourceContractError, digest
from src.application.services.special_literals import (
    SpecialLiteralsStale,
    require_current_binding,
)

LOGGER = logging.getLogger(__name__)
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
RUN_TERMINAL = TERMINAL | {"interrupted"}
# How long background work that finds CORE paused waits before it may ask again.
PAUSED_WAIT_SECONDS = 1.0
# What one page needs of the shared memory: its picture, 4,096 tokens of text and the question.
PAGE_TOKENS = 9216


class HarnessError(Exception):
    """Carry a finite safe product failure code without leaking underlying payloads."""

    def __init__(self, code, status=409):
        """Keep only the public code and HTTP status for the API boundary."""
        self.code, self.status = code, status
        super().__init__(code)


class CorePausedError(HarnessError):
    """CORE is paused for an exclusive GPU job (ADR-228): 503 core_paused with a Retry-After."""

    def __init__(self, retry_after=None):
        super().__init__("core_paused", 503)
        self.retry_after = retry_after


class AdmissionBusy(RuntimeError):
    """No place of CORE is spare for background work, which yields."""


class AdmissionPreempted(RuntimeError):
    """A foreground request cancelled this background holder of a place of CORE."""


class _Turn:
    """One waiting request of a person: whose it is, and a future that ends with its place."""

    def __init__(self, owner, whole):
        self.owner, self.whole = owner, whole
        # The kept turn it belongs to, if any (ADR-259).
        self.record = turn_record.RECORD.get()
        self.place = asyncio.get_running_loop().create_future()


class _Background:
    """One holder of background work; it names the holder to the memory of CORE too (BEHIND)."""

    def __init__(self):
        self.task, self.stopped = asyncio.current_task(), False


class PreemptibleAdmission:
    """The places of CORE (llama-server --parallel) with background work that yields.

    Foreground holders (chat, streams, OCR, generation jobs, runs) use ``acquire``/``release``,
    ``async with`` or ``queue``. The next place goes to the waiting person who has the fewest,
    otherwise first come, first served, and one person never has all of them: a turn cannot be
    interrupted, so somebody with four tabs would make the next one wait for minutes.
    ``owner=None`` (inner calls) has no such limit. With one place all this is a FIFO lock.

    Background work (memory jobs, index jobs, page reading) enters through ``background()``
    only into a place that ``spare()`` leaves it, and a foreground request that finds no other
    place cancels the newest holder first, so it never waits behind background work for longer
    than the cancellation takes. ``wait_turn()`` is the one order among its kinds.
    """

    def __init__(self, places=1):
        self.places = places
        # The turns that wait, in the order they came.
        self._queue = []
        # How many places people have, how many each owner has, and whether a GPU job has all.
        self._people, self._held, self._whole = 0, Counter(), False
        # The holders of background work, the newest last.
        self._background = []
        self._idle = asyncio.Event()
        # Background work: one [kind] per task in wait_turn() in the order they asked, the kind
        # chosen last, and the number of the last turn each kind really had.
        self._waiting = []
        self._chosen = None
        self._served = {}
        self._turns = itertools.count(1)
        # When people last gave a place back, on the clock of loop.time() (time.monotonic());
        # before the first release any quiet time is over.
        self.last_foreground = float("-inf")
        # ADR-228: a callable returning an object with ``retry_after`` while CORE is paused for an
        # exclusive GPU job, else None. None (video and music off) changes nothing.
        self.pause_gate = None
        # The memory the places share (core_pool.CoreTransport), None with one place.
        self._pool = None

    def join(self, pool):
        """Let the shared memory of CORE stop background work when a person's call lacks room."""
        self._pool = pool
        pool.on_short, pool.on_change = self.step_aside, self._changed

    def paused(self):
        """Return CorePausedError to raise while the pause gate reports CORE paused, else None."""
        gate = self.pause_gate
        if gate is None:
            return None
        state = gate()
        if state is None:
            return None
        return CorePausedError(getattr(state, "retry_after", None))

    def _refuse_paused(self, stage):
        if (paused := self.paused()) is not None:
            LOGGER.info("product_admission_core_paused stage=%s", stage)
            raise paused

    @property
    def taken(self):
        """How many places anybody has, background work included."""
        if self._whole:
            return self.places
        return self._people + len(self._background)

    def locked(self):
        """True only while people have every place (busy frames, status); background makes way."""
        return self._whole or self._people >= self.places

    def in_use(self):
        """Whether at least one person, or a GPU job, has a place."""
        return self._whole or self._people > 0

    def _changed(self):
        # Wake every wait_idle() and wait_turn() caller; each one re-checks the state.
        self._idle.set()
        self._idle = asyncio.Event()

    @property
    def _limit(self):
        """How many places one person can have at most."""
        return max(1, self.places - 1)

    def _order(self):
        """The waiting turns as they are served, each with how many places its owner has by then.

        Nobody passes a turn that waits for every place. With one place nobody has any when
        the next one is chosen, so this is the order in which they came.
        """
        held, part, order = Counter(self._held), 0, []
        for turn in self._queue:
            if turn.place.cancelled():
                # Its task is ending and has not left the line yet.
                continue
            part += turn.whole
            has = 0
            if turn.owner is not None and self.places > 1:
                has = held[turn.owner]
                held[turn.owner] += 1
            order.append((part, has, turn))
            part += turn.whole
        order.sort(key=lambda row: row[:2])
        return [(turn, has) for _, has, turn in order]

    def _serve(self):
        """Give the free places to those whose turn it is, and stop background work they need."""
        lacking = 0
        for turn, has in self._order():
            if turn.whole:
                if self.taken == 0:
                    self._give(turn)
                elif not self._people:
                    lacking = self.places
                break
            if turn.owner is not None and has >= self._limit:
                break
            if self.taken < self.places:
                self._give(turn)
            else:
                lacking += 1
        lacking -= sum(holder.stopped for holder in self._background)
        for holder in reversed(self._background):
            if lacking <= 0:
                break
            if not holder.stopped:
                self._stop(holder)
                lacking -= 1

    def _give(self, turn):
        self._queue.remove(turn)
        if turn.whole:
            self._whole = True
        else:
            self._people += 1
            if turn.owner is not None:
                self._held[turn.owner] += 1
        turn.place.set_result(None)

    def _stop(self, holder):
        if not holder.stopped and not holder.task.done():
            # Cancelled once: a second cancel would read as a shutdown in background().
            holder.stopped = True
            holder.task.cancel()
            LOGGER.info("product_admission_preempted")

    def step_aside(self, tokens):
        """Stop the newest background work until so much of the shared memory comes back."""
        for holder in reversed(self._background):
            if tokens <= 0:
                return
            booked = self._pool.held(holder)
            if booked:
                self._stop(holder)
                tokens -= booked

    def _ask(self, owner, whole=False):
        """Put a turn in the line; ``place`` is done at once when it has its place already."""
        turn = _Turn(owner, whole)
        self._queue.append(turn)
        self._serve()
        self._changed()
        return turn

    def _leave(self, turn):
        """Take a turn out of the line, or give back the place it was given meanwhile."""
        if turn.place.done() and not turn.place.cancelled():
            self.release(turn.owner, turn.whole)
            return
        self._queue.remove(turn)
        self._serve()
        self._changed()

    async def acquire(self, owner=None, whole=False):
        """Wait for a place as a foreground holder, cancelling background work that is in the way.

        ``whole`` takes every place, for a GPU job: it waits until all are empty and nobody who
        comes later passes it. While CORE is paused (ADR-228) it raises CorePausedError at once
        instead of queueing, and again after the wait when the pause began meanwhile, giving the
        place back first.
        """
        self._refuse_paused("entry")
        turn = self._ask(owner, whole)
        try:
            await turn.place
            self._refuse_paused("queued")
        except BaseException:
            self._leave(turn)
            raise
        return True

    def release(self, owner=None, whole=False):
        """Give a place back as a foreground holder and note when people last used one."""
        if whole:
            if not self._whole:
                raise RuntimeError("admission_not_held")
            self._whole = False
        else:
            if not self._people or (owner is not None and not self._held[owner]):
                raise RuntimeError("admission_not_held")
            self._people -= 1
            if owner is not None:
                self._held[owner] -= 1
                if not self._held[owner]:
                    del self._held[owner]
        self.last_foreground = time.monotonic()
        self._serve()
        self._changed()

    def extras(self, owner, limit):
        """Take up to ``limit`` more places at once for an owner who has one; return how many.

        It never waits, stops no background work and leaves one place free. Each place is given
        back with ``release(owner)``.
        """
        if self._queue or self._whole:
            return 0
        more = min(limit, self.places - self.taken - 1, self._limit - self._held[owner])
        if more <= 0:
            return 0
        self._people += more
        self._held[owner] += more
        return more

    def _ahead(self, turn):
        """How many foreground requests are ahead of a waiting turn."""
        order = self._order()
        place, has = next(
            (index, has) for index, (row, has) in enumerate(order) if row is turn
        )
        ahead = place + self.locked()
        if turn.owner is not None and has >= self._limit:
            # It waits for an earlier request of the same person, also beside a free place.
            ahead = max(1, ahead)
        return ahead

    async def queue(self, seconds, every, owner=None):
        """Take a place as ``acquire`` does, yielding how many foreground requests are ahead.

        A free place yields nothing. Otherwise the count comes at once, on every change, at
        least each ``every`` seconds, and as 0 when the turn comes. The caller has the place
        once the iteration ends by itself; closing it earlier gives the position, or the place,
        back. TimeoutError after ``seconds``; CorePausedError as soon as a pause is seen.
        """
        loop = asyncio.get_running_loop()
        deadline, due = loop.time() + seconds, loop.time() + every
        self._refuse_paused("entry")
        turn, held, shown = self._ask(owner), False, None
        try:
            while not turn.place.done():
                # Nobody stays in the line through a whole clip.
                self._refuse_paused("queued")
                now = loop.time()
                if now >= deadline:
                    raise TimeoutError
                ahead = self._ahead(turn)
                if now >= due or (ahead and ahead != shown):
                    shown, due = ahead, now + every
                    yield ahead
                    continue
                changed = self._idle
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout_at(min(due, deadline)):
                        await changed.wait()
            self._refuse_paused("queued")
            if shown:
                yield 0
            held = True
        finally:
            if not held:
                self._leave(turn)

    @property
    def waited_for(self):
        """Whether a foreground request waits for a place."""
        return bool(self._queue)

    def waited_for_beside(self, record):
        """Whether a foreground request waits that is not the kept turn with this record."""
        return any(record is None or turn.record is not record for turn in self._queue)

    async def aside(self, seconds, every, owner=None):
        """Let the requests that wait go first, yielding as ``queue`` does how many are ahead.

        The caller has a place before, and again only when the iteration ends by itself.
        After an error, or when it is closed earlier, the caller no longer has a place and must
        not release it. TimeoutError and CorePausedError come as in ``queue``.
        """
        if not self._queue:
            return
        self.release(owner)
        async with contextlib.aclosing(self.queue(seconds, every, owner)) as places:
            async for ahead in places:
                yield ahead

    @contextlib.asynccontextmanager
    async def held(self, owner):
        """Have a place of this owner while inside."""
        await self.acquire(owner)
        try:
            yield
        finally:
            self.release(owner)

    async def __aenter__(self):
        await self.acquire()
        return None

    async def __aexit__(self, *exc):
        self.release()
        return False

    async def wait_idle(self):
        """Return once every place is free and no foreground request waits for one."""
        while self.taken or self._queue:
            await self._idle.wait()

    def spare(self):
        """How many more places background work may take now.

        One place always stays open for the next person, and beside people one is all it gets:
        each page slows the answers that are being written. None while a call of a person waits
        for room in the shared memory: background work would only stand behind it. With one
        place, that one when nobody is there.
        """
        if self._queue or self._whole:
            return 0
        if self.places == 1:
            return 1 - self.taken
        if self._pool is not None and (
            self._pool.people_wait or self._pool.free() < PAGE_TOKENS
        ):
            return 0
        share = 1 if self._people else self.places - 1
        return max(0, min(share - len(self._background), self.places - self.taken - 1))

    async def wait_turn(self, kind):
        """Return once a place is spare and ``kind`` is the next background work to have it.

        "memory" goes first; among the other kinds, the one whose last turn is longest ago.
        Tasks of one kind go in the order they asked.
        The caller enters ``background()`` with no suspension in between, and only that uses
        the turn up: a caller that lets it go, or is refused by a pause, keeps its place.
        A preempted turn counts, so work that is always preempted cannot hold others back.
        """
        place = [kind]
        self._waiting.append(place)
        try:
            while True:
                while self.spare() <= 0:
                    await self._idle.wait()
                # min() keeps the first of equals, and "is" tells tasks of one kind apart.
                if place is min(
                    self._waiting,
                    key=lambda other: (
                        other[0] != "memory",
                        self._served.get(other[0], 0),
                    ),
                ):
                    self._chosen = kind
                    return
                await self._idle.wait()
        finally:
            # Also when cancelled: the others may have been waiting for this kind only.
            self._waiting = [other for other in self._waiting if other is not place]
            self._changed()

    @contextlib.asynccontextmanager
    async def background(self):
        """Hold a spare place as cancellable background work, or raise AdmissionBusy.

        Without a spare place it refuses at once. While CORE is paused the refusal comes after
        PAUSED_WAIT_SECONDS: wait_turn() returns without suspending when a place is spare, so
        a caller that asks again would otherwise keep the event loop to itself.
        The check and the entry happen without a suspension, so no foreground request can slip
        in between. A preemption surfaces as AdmissionPreempted, and so does a model call whose
        room in the shared memory never came; a cancellation from anywhere else stays
        CancelledError.
        """
        if self.spare() <= 0:
            raise AdmissionBusy("admission_busy")
        if self.paused() is not None:
            await asyncio.sleep(PAUSED_WAIT_SECONDS)
            raise AdmissionBusy("core_paused")
        holder = _Background()
        self._background.append(holder)
        # Its model calls wait behind those of people for room in the memory of CORE.
        behind = BEHIND.set(holder)
        if self._chosen is not None:
            self._served[self._chosen] = next(self._turns)
            self._chosen = None
        preempted = False
        try:
            yield
        except asyncio.CancelledError:
            if holder.stopped:
                preempted, holder.stopped = True, False
                if holder.task.uncancel() == 0:
                    raise AdmissionPreempted("admission_preempted") from None
            raise
        except Exception as error:
            if no_room(error):
                raise AdmissionPreempted("core_room") from None
            raise
        finally:
            if holder.stopped:
                # The body swallowed or replaced the preemption; balance its cancel request.
                preempted = True
                holder.task.uncancel()
            BEHIND.reset(behind)
            # Not release(): background work is not people's activity.
            self._background.remove(holder)
            self._serve()
            self._changed()
            if preempted:
                LOGGER.info("product_admission_background_released preempted=yes")


class ProductHarness:
    """Own a single-admission read-only task coordinator and ephemeral exact skill grants."""

    def __init__(
        self,
        inference,
        workspace=None,
        *,
        history=None,
        skill_store=None,
        profile="core",
        model_status="approved",
        mcp_registry=None,
        skill_library=None,
        connector_runtime=None,
    ):
        """Bind existing host services and restore only persisted skill installations (ADR-202)."""
        self.inference, self.workspace = inference, workspace
        self.profile, self.model_status = profile, model_status
        self.mcp_registry = mcp_registry
        # Native connectors (P8 8.2b, ADR-213 §3): None unless the caller injects one.
        self.connector_runtime = connector_runtime
        # SKILL.md skills for chat (ADR-210 §5.8); the JSON registry below serves /runs only.
        self.skill_library = skill_library
        self.skills = SkillRegistry()
        self.skill_store = skill_store
        if skill_store is not None:
            self.restore_skills()
        self.review_bytes, self.runs, self.tasks = {}, {}, {}
        self.admission = PreemptibleAdmission(PLACES)
        # The outside servers keep one budget and one set of tools: one turn at a time.
        self.mcp_turn = asyncio.Lock()
        self.context_archive = ContextArchive()
        self.summary_cache = SummaryCache()
        self.closed = False
        self.history, self.history_broken = history, False
        if history is not None:
            for record in history.load():
                owner = UUID(record["owner_id"])
                if sum(row["owner"] == owner for row in self.runs.values()) >= 8:
                    raise HistoryError("history_owner_capacity")
                row = {
                    key: record[key]
                    for key in (
                        "id",
                        "workspace_id",
                        "state",
                        "events",
                        "request_sha256",
                        "result_sha256",
                        "context_sha256",
                    )
                }
                row.update(owner=owner, archive_only=True, result_available=False)
                if record["error_code"] is not None:
                    row["error"] = {"code": record["error_code"]}
                if row["state"] not in RUN_TERMINAL:
                    self.event(
                        row, "interrupted", error={"code": "restart_interrupted"}
                    )
                self.runs[UUID(row["id"])] = row
        LOGGER.info("product_harness_initialized")

    def restore_skills(self):
        """Reinstate valid persisted installations; a record that no longer validates is skipped."""
        restored = skipped = 0
        try:
            records = self.skill_store.load()
        except (OSError, SkillStoreError):
            LOGGER.error("product_skills_restore_failed")
            return
        for record in records:
            try:
                self.skills.restore(
                    UUID(record["owner_id"]),
                    UUID(record["workspace_id"]),
                    UUID(record["installation_id"]),
                    record["manifest"].encode("utf-8"),
                    recorded_sha256=record["sha256"],
                )
                restored += 1
            except SkillError:
                skipped += 1
        LOGGER.info("product_skills_restored restored=%d skipped=%d", restored, skipped)

    @property
    def tools_authorized(self):
        """Whether the running model is a main one (ADR-260); any other profile answers text only."""
        return main_profile(self.profile)

    def resolve_skill(self, owner, workspace_id, scope, name):
        """Load one explicitly selected SKILL.md skill (ADR-210 §6.5); raises SkillLibraryError."""
        if self.skill_library is None:
            raise SkillLibraryError("skill_not_found")
        return self.skill_library.get(owner, workspace_id, scope, name)

    def installed(self, owner, workspace, identifier):
        """Resolve an exact current installation owned by this principal and workspace."""
        for installed in self.skills.installed.values():
            if (
                installed.identifier == identifier
                and installed.owner_id == owner
                and installed.workspace_id == workspace
            ):
                self.skills.authorize(
                    owner, workspace, installed, installed.manifest.permissions[0]
                )
                return installed
        raise HarnessError("skill_not_installed", 404)

    def list_skills(self, owner):
        """Return only this owner's installations without exposing instructions by default."""
        return [
            dict(
                installation_id=str(row.identifier),
                workspace_id=str(row.workspace_id),
                id=row.manifest.identifier,
                version=row.manifest.version,
                sha256=row.manifest.raw_sha256,
                permissions=row.manifest.permissions,
            )
            for row in self.skills.installed.values()
            if row.owner_id == owner
        ]

    def review(self, owner, workspace, raw):
        """Retain bounded raw bytes for exactly the existing expiring owner review."""
        review = self.skills.review(owner, workspace, raw)
        self.review_bytes = {
            key: value
            for key, value in self.review_bytes.items()
            if key in self.skills.reviews
        }
        self.review_bytes[review.identifier] = raw
        LOGGER.info("product_skill_reviewed review_id=%s", review.identifier)
        return dict(
            review_id=str(review.identifier),
            sha256=review.manifest_sha256,
            permissions=review.permissions,
            manifest=raw.decode("utf-8"),
            expires_in_seconds=120,
        )

    def install(self, owner, workspace, review_id, digest):
        """Consume an explicit exact-hash owner installation request using the original trust registry."""
        raw = self.review_bytes.get(review_id)
        if raw is None:
            raise HarnessError("review_required", 404)
        installed = self.skills.install(
            owner,
            workspace,
            review_id,
            raw,
            reviewed_sha256=digest,
            explicit_trust=True,
        )
        self.review_bytes.pop(review_id, None)
        if self.skill_store is not None:
            try:
                self.skill_store.save(installed, raw)
            except SkillStoreError:
                # An installation that cannot persist is revoked rather than silently process-local.
                self.skills.uninstall(owner, workspace, installed)
                raise HarnessError("skill_store_unavailable", 503) from None
        return dict(
            installation_id=str(installed.identifier),
            sha256=installed.manifest.raw_sha256,
        )

    def uninstall(self, owner, workspace, installed):
        """Delete the persisted record first, so a revoked skill never returns after a restart."""
        if self.skill_store is not None:
            try:
                self.skill_store.remove(installed.identifier)
            except SkillStoreError:
                raise HarnessError("skill_store_unavailable", 503) from None
        self.skills.uninstall(owner, workspace, installed)

    def get(self, owner, identifier):
        """Hide absent and cross-owner runs behind the same not-found response."""
        row = self.runs.get(identifier)
        if row is None or row["owner"] != owner:
            raise HarnessError("run_not_found", 404)
        return {
            **{key: value for key, value in row.items() if key != "owner"},
            "result_available": "result" in row,
            "archive_only": row.get("archive_only", False),
        }

    def event(self, row, state, **values):
        """Append a bounded metadata-only ordered state transition."""
        candidate = {
            **row,
            **values,
            "state": state,
            "events": row["events"]
            + [dict(sequence=len(row["events"]) + 1, state=state)],
        }
        if self.history is not None:
            if self.history_broken:
                raise HarnessError("history_unavailable", 503)
            try:
                self.history.save(candidate)
            except HistoryError:
                self.history_broken = True
                LOGGER.error("product_history_write_failed run_id=%s", row["id"])
                raise HarnessError("history_unavailable", 503) from None
        row.update(candidate)
        LOGGER.info("product_run_state run_id=%s state=%s", row["id"], state)

    def history_failure(self, row):
        """Expose a nonpersisted failure without publishing a model result or retrying the failed snapshot."""
        row.update(
            state="failed",
            error={"code": "history_unavailable"},
            history_persisted=False,
        )
        row.pop("result", None)
        row.pop("context", None)
        LOGGER.error("product_run_not_persisted run_id=%s", row["id"])

    def start(self, owner, request):
        """Admit finite task input and schedule a bounded worker without accepting write capabilities."""
        if self.closed:
            raise HarnessError("harness_closed", 503)
        if self.history_broken:
            raise HarnessError("history_unavailable", 503)
        require_current_binding()
        if (
            len(self.runs) >= 64
            or sum(row["owner"] == owner for row in self.runs.values()) >= 8
        ):
            raise HarnessError("run_capacity", 429)
        installed = None
        if request.skill is not None:
            installed = self.installed(owner, request.workspace_id, request.skill)
        if request.tools and not self.tools_authorized:
            LOGGER.warning(
                "product_run_tools_refused profile=%s code=tools_not_authorized_for_profile",
                self.profile,
            )
            raise HarnessError("tools_not_authorized_for_profile", 403)
        if request.tools and self.workspace is None:
            raise HarnessError("workspace_unavailable", 503)
        identifier = uuid4()
        row = dict(
            id=str(identifier),
            owner=owner,
            workspace_id=str(request.workspace_id),
            state="created",
            events=[],
            request_sha256=hashlib.sha256(
                request.model_dump_json().encode()
            ).hexdigest(),
        )
        self.event(row, "created")
        self.runs[identifier] = row
        self.tasks[identifier] = asyncio.create_task(
            self.execute(owner, row, request, installed)
        )
        return self.get(owner, identifier)

    async def execute(self, owner, row, request, installed):
        """Run at most four readonly calls then one verified completion, joining all owned work on exit."""
        try:
            async with working(120):
                async with self.admission.held(owner):
                    self.event(row, "running")
                    evidence = []
                    if request.tools:
                        if not self.tools_authorized:
                            raise HarnessError("tools_not_authorized_for_profile", 403)
                        reader = (
                            SkillToolRun(
                                self.skills,
                                installed,
                                self.workspace,
                                owner,
                                request.workspace_id,
                            )
                            if installed is not None
                            else HarnessToolRun(
                                owner,
                                request.workspace_id,
                                profile="core",
                                workspace_service=self.workspace,
                            )
                        )
                        try:
                            for tool in request.tools:
                                evidence.append(
                                    await reader.execute(canonical(tool.model_dump()))
                                )
                        finally:
                            await reader.close()
                    if installed is not None:
                        self.skills.authorize(
                            owner,
                            request.workspace_id,
                            installed,
                            installed.manifest.permissions[0],
                        )
                    result, context = await self.inference.complete(
                        [{"role": "user", "content": request.task}],
                        preset=request.preset,
                        max_tokens=request.max_tokens,
                        skill=installed.manifest if installed is not None else None,
                        evidence=evidence,
                        context_strategy=request.context_strategy,
                        output_contract=request.output_contract,
                        review_target=request.review_target,
                    )
                    if installed is not None:
                        self.skills.authorize(
                            owner,
                            request.workspace_id,
                            installed,
                            installed.manifest.permissions[0],
                        )
                    self.event(row, "succeeded", result=result, context=context)
        except asyncio.CancelledError:
            try:
                self.event(row, "cancelled")
            except HarnessError:
                self.history_failure(row)
            raise
        except Exception as error:
            code = "skill_revoked" if isinstance(error, SkillError) else "run_failed"
            if isinstance(error, TimeoutError) or no_room(error):
                code = "run_timeout"
            diagnostic = {}
            if isinstance(error, SpecialLiteralsStale):
                # The signed history keeps its closed error codes; the CORE request
                # refusal keeps its own code as an unpersisted diagnostic (ADR-195).
                diagnostic["diagnostic"] = {"code": error.code}
            if isinstance(error, SourceContractError):
                diagnostic["diagnostic"] = {"code": error.code}
                if error.raw_result is not None:
                    diagnostic["diagnostic"]["raw_result"] = error.raw_result
                    diagnostic["result_sha256"] = digest(error.raw_result)
            try:
                self.event(row, "failed", error={"code": code}, **diagnostic)
            except HarnessError:
                self.history_failure(row)

    async def cancel(self, owner, identifier):
        """Cancel only the owner's active worker and wait for resource cleanup before returning."""
        self.get(owner, identifier)
        task = self.tasks.get(identifier)
        if task is None:
            if self.runs[identifier]["state"] in RUN_TERMINAL:
                return self.get(owner, identifier)
            raise HarnessError("run_not_active")
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self.runs[identifier]["state"] not in RUN_TERMINAL:
                try:
                    self.event(self.runs[identifier], "cancelled")
                except HarnessError:
                    self.history_failure(self.runs[identifier])
        return self.get(owner, identifier)

    def remove(self, owner, identifier):
        """Release terminal result capacity without cancelling or replaying an active operation."""
        row = self.get(owner, identifier)
        if row["state"] not in RUN_TERMINAL:
            raise HarnessError("run_active")
        if self.history is not None:
            try:
                if self.history_broken:
                    raise HistoryError("history_unavailable")
                self.history.remove(owner, identifier)
            except HistoryError:
                self.history_broken = True
                raise HarnessError("history_unavailable", 503) from None
        self.runs.pop(identifier)
        self.tasks.pop(identifier, None)
        LOGGER.info("product_run_removed run_id=%s", identifier)
        return {"removed": True}

    async def close(self):
        """Join all owned tasks and revoke process-local skills before shared services close."""
        self.closed = True
        for task in self.tasks.values():
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        for identifier, row in self.runs.items():
            if identifier in self.tasks and row["state"] not in RUN_TERMINAL:
                try:
                    self.event(row, "cancelled")
                except HarnessError:
                    self.history_failure(row)
        self.skills.shutdown()
        if self.mcp_registry is not None:
            await self.mcp_registry.close()
        self.review_bytes.clear()
        self.context_archive.close()
        self.summary_cache.close()
        LOGGER.info("product_harness_closed")
