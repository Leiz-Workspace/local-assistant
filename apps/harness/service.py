"""Coordinate bounded read-only specialist runs with process-local reviews, cancellation and context receipts."""

import asyncio
import contextlib
import hashlib
import logging
from uuid import UUID, uuid4

from apps.api.services.harness_tools import HarnessToolRun
from apps.api.services.skill_tools import SkillToolRun
from src.application.ports.skill_source import SkillLibraryError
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
    """The CORE slot is held or a foreground request waits for it; background work yields."""


class AdmissionPreempted(RuntimeError):
    """A foreground request cancelled the background holder of the CORE slot."""


class PreemptibleAdmission:
    """The single CORE slot (llama-server --parallel 1) with background work that yields.

    Foreground holders (chat, streams, OCR, generation jobs, runs) use it exactly like an
    asyncio.Lock: ``acquire``/``release``/``async with``, FIFO. Background work (ADR-207 memory
    extraction and summary) enters through ``background()`` only when the slot is free and no
    foreground request waits; a later foreground ``acquire`` cancels that holder first, so it
    never waits behind memory work for longer than the cancellation takes.
    """

    def __init__(self):
        self._lock = asyncio.Lock()
        # The tasks waiting in acquire(), in the order the lock serves them.
        self._queue = []
        self._holder = None
        self._preempted = False
        self._idle = asyncio.Event()
        # ADR-228: a callable returning an object with ``retry_after`` while CORE is paused for an
        # exclusive GPU job, else None. None (video and music off) changes nothing.
        self.pause_gate = None

    def paused(self):
        """Return CorePausedError to raise while the pause gate reports CORE paused, else None."""
        gate = self.pause_gate
        if gate is None:
            return None
        state = gate()
        if state is None:
            return None
        return CorePausedError(getattr(state, "retry_after", None))

    def locked(self):
        """True only while a foreground holder has the slot (busy frames, status, switch)."""
        return self._lock.locked() and self._holder is None

    def _changed(self):
        # Wake every wait_idle() caller; each one re-checks the state.
        self._idle.set()
        self._idle = asyncio.Event()

    def _preempt(self):
        holder = self._holder
        if holder is not None and not self._preempted and not holder.done():
            # Cancelled once: a second cancel would read as a shutdown in background().
            self._preempted = True
            holder.cancel()
            LOGGER.info("product_admission_preempted")

    async def acquire(self):
        """Wait FIFO for the slot as a foreground holder, cancelling a background holder.

        While CORE is paused (ADR-228) it raises CorePausedError at once instead of queueing, and
        again after the wait when the pause began meanwhile, releasing the slot first.
        """
        paused = self.paused()
        if paused is not None:
            LOGGER.info("product_admission_core_paused stage=entry")
            raise paused
        waiter = asyncio.current_task()
        self._queue.append(waiter)
        try:
            self._preempt()
            await self._lock.acquire()
        finally:
            self._queue.remove(waiter)
            self._changed()
        try:
            paused = self.paused()
        except BaseException:
            self.release()
            raise
        if paused is not None:
            self.release()
            LOGGER.info("product_admission_core_paused stage=queued")
            raise paused
        return True

    def release(self):
        self._lock.release()
        self._changed()

    async def queue(self, seconds, every):
        """Acquire the slot as ``acquire`` does, yielding how many foreground requests are ahead.

        A free slot yields nothing. Otherwise the count comes at once, on every change, at
        least each ``every`` seconds, and as 0 when the turn comes. The caller holds the slot
        once the iteration ends by itself; closing it earlier gives the place, or the slot,
        back. TimeoutError after ``seconds``; CorePausedError as in ``acquire``.
        """
        loop = asyncio.get_running_loop()
        deadline, due = loop.time() + seconds, loop.time() + every
        task, held, shown = loop.create_task(self.acquire()), False, None
        try:
            # One step lets the task take the free slot or its place in the queue.
            await asyncio.sleep(0)
            while not task.done():
                now = loop.time()
                if now >= deadline:
                    raise TimeoutError
                ahead = self.locked() + self._queue.index(task)
                if now >= due or (ahead and ahead != shown):
                    shown, due = ahead, now + every
                    yield ahead
                    continue
                changed = self._idle
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout_at(min(due, deadline)):
                        await changed.wait()
            task.result()
            if shown:
                yield 0
            held = True
        finally:
            if not held:
                # No await here: a second cancellation could otherwise leak the slot.
                task.cancel()
                task.add_done_callback(self._give_back)

    def _give_back(self, task):
        """Release the slot an abandoned ``queue()`` had already been given."""
        if not task.cancelled() and task.exception() is None:
            self.release()

    async def __aenter__(self):
        await self.acquire()
        return None

    async def __aexit__(self, *exc):
        self.release()
        return False

    async def wait_idle(self):
        """Return once the slot is free and no foreground request waits for it."""
        while self._lock.locked() or self._queue:
            await self._idle.wait()

    @contextlib.asynccontextmanager
    async def background(self):
        """Hold the slot as cancellable background work, or raise AdmissionBusy.

        A held slot refuses at once. While CORE is paused the refusal comes after
        PAUSED_WAIT_SECONDS: wait_idle() returns without suspending when the slot is free, so
        a caller that asks again would otherwise keep the event loop to itself.
        The check and the acquire happen without a suspension (asyncio.Lock's fast path), so
        no foreground request can slip in between. A preemption surfaces as
        AdmissionPreempted; a cancellation from anywhere else stays CancelledError.
        """
        if self._lock.locked() or self._queue:
            raise AdmissionBusy("admission_busy")
        if self.paused() is not None:
            await asyncio.sleep(PAUSED_WAIT_SECONDS)
            raise AdmissionBusy("core_paused")
        task = asyncio.current_task()
        await self._lock.acquire()
        self._holder, self._preempted = task, False
        preempted = False
        try:
            yield
        except asyncio.CancelledError:
            if self._preempted:
                preempted, self._preempted = True, False
                if task.uncancel() == 0:
                    raise AdmissionPreempted("admission_preempted") from None
            raise
        finally:
            if self._preempted:
                # The body swallowed or replaced the preemption; balance its cancel request.
                preempted = True
                task.uncancel()
            self._holder, self._preempted = None, False
            self.release()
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
        self.admission = PreemptibleAdmission()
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
        """Tool authority stays with the literal core profile, whatever AEVRA_PROFILE selects."""
        return self.profile == "core"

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
            async with asyncio.timeout(120):
                async with self.admission:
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
            if isinstance(error, TimeoutError):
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
