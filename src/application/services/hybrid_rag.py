"""Hybrid `_v2` wiring behind ASSISTANT_RAG_HYBRID (ADR-221 PR 5c-2, D6/D6b).

When the flag is off (the default) nothing here runs: the live app keeps one index service
on the `_v1` collection and behaves exactly as before. When it is on, a second
HarnessIndexService is built beside the first, on the hybrid `_v2` selection derived from
the same approved selection (chunker v2, dense + app-side BM25). It shares the `_v1`
service's journal store (PR 5a: rows per binding) and its resident query encoder (the
model is identical, so one worker serves both). Retrieval, guard, passive floor and tool
paths keep reading `app.state.index_service`/`retrieval_service`; a search now fuses dense
and sparse inside the retrieval adapter, with `score` still the dense cosine.

HybridReindex is the background worker that walks every file active under the `_v1`
binding and indexes it into `_v2`, one file at a time in the background of the CORE slot
(the same admission contract as IndexJobs), so the `_v2` collection fills without ever
taking the slot from a chat turn. Failure codes mirror IndexJobs; audit lines carry ids
and counts only.
"""

from __future__ import annotations

import asyncio
import logging
import os
from uuid import UUID

from src.application.services.document_chunks_v2 import CHUNKER_V2
from src.application.services.harness_index import HarnessIndexService
from src.application.services.ingestion_contract import hybrid_selection
from src.infrastructure.qdrant_ingestion import QdrantIngestion
from apps.harness.service import AdmissionBusy

LOGGER = logging.getLogger(__name__)

HYBRID_FLAG = "ASSISTANT_RAG_HYBRID"
# One hybrid attempt per file per process beyond this is deferred to the next sweep.
REINDEX_ROUNDS = 3
REINDEX_DELAY_SECONDS = 120.0
SWEEP_SECONDS = 600.0


def hybrid_enabled(environ=None) -> bool:
    """Whether ASSISTANT_RAG_HYBRID=1 (read on every use, like the other RAG flags)."""
    return (environ or os.environ).get(HYBRID_FLAG) == "1"


def build_hybrid_service(
    primary: HarnessIndexService, owner_id, *, vectors=None
) -> HarnessIndexService | None:
    """Build the `_v2` service beside a ready primary, or None with a finite reason.

    Shares the primary's store, journal store, encoder, extraction slot, token preflight
    and namespace. Without an injected ``vectors`` adapter it reads the Qdrant key and
    creates its own client for the `_v2` collection. The hybrid selection is derived from
    the primary's approved selection; anything unpinned raises before a resource is
    touched. ``vectors`` exists for hosts that already hold a client (tests, provisioning)
    and must name the same collection.
    """
    if primary is None or not primary.ready or primary.journal_store is None:
        return None
    try:
        selection = hybrid_selection(primary.selection)
    except Exception:
        LOGGER.warning("hybrid_selection_refused")
        return None
    if vectors is None:
        try:
            vectors = QdrantIngestion(selection, owner_id, _qdrant_key(owner_id))
        except Exception as error:
            LOGGER.warning(
                "hybrid_qdrant_refused code=%s",
                getattr(error, "code", type(error).__name__),
            )
            return None
    service = HarnessIndexService(
        primary.store,
        primary.journal_store.path.parent.parent,
        selection=selection,
        encoder=primary.encoder,
        vectors=vectors,
        namespace_id=primary.namespace_id,
        slot=primary._slot,
        preflight=primary._preflight,
        journal_store=primary.journal_store,
        chunker=CHUNKER_V2,
    )
    # One resident query worker serves both services: the model is the same fingerprint,
    # and a second worker would hold RAM for no reason.
    service._query_encoder = primary.query_encoder()
    return service


def _qdrant_key(owner) -> str:
    """The Qdrant key for the checked owner; the config file holds exactly one of each."""
    from src.infrastructure.rag_deployment import qdrant_key

    return qdrant_key(owner)


class HybridReindex:
    """Index active `_v1` files into `_v2` in the background, at most one at a time."""

    def __init__(
        self,
        primary,
        hybrid,
        admission,
        *,
        rounds=REINDEX_ROUNDS,
        delay=REINDEX_DELAY_SECONDS,
        sweep=SWEEP_SECONDS,
        environ=None,
    ):
        self.primary, self.hybrid, self.admission = primary, hybrid, admission
        self.rounds, self.delay, self.sweep = rounds, delay, sweep
        self.environ = environ
        self.closed = False
        self._worker = None
        # Created inside the running loop (start()); an Event built outside a loop binds
        # the wrong one and a waiter on it is never woken.
        self._wake: asyncio.Event | None = None
        self._due: dict[tuple[UUID, UUID], float] = {}
        self._rounds_used: dict[tuple[UUID, UUID], int] = {}
        self._running: tuple[UUID, UUID] | None = None

    def start(self) -> bool:
        """Start the worker; a no-op when the loop is not running."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        if self._wake is None:
            self._wake = asyncio.Event()
        if self._worker is None or self._worker.done():
            self._worker = loop.create_task(self._run(), name="hybrid-reindex")
        self._wake.set()
        return True

    async def stop(self):
        self.closed = True
        if self._wake is not None:
            self._wake.set()
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
            self._worker = None

    async def scan(self):
        """Queue every file active under `_v1` that `_v2` has not indexed (audit: counts)."""
        if self.closed or self.primary is None or self.hybrid is None:
            return 0
        rows = await self.primary.journal.list(self.primary.namespace_id)
        added = 0
        now = asyncio.get_running_loop().time()
        for row in rows:
            if row.get("state") != "active":
                continue
            owner, file_id = row.get("owner_id"), row.get("file_id")
            try:
                pair = (UUID(str(owner)), UUID(str(file_id)))
            except ValueError:
                continue
            if self._running == pair or pair in self._due:
                continue
            current = await self.hybrid.journal.get(pair[0], pair[1])
            if (current or {}).get("state") == "active":
                continue
            self._due[pair] = now
            added += 1
        if added and self._wake is not None:
            self._wake.set()
        return added

    async def _run(self):
        while not self.closed:
            await self.scan()
            key = self._next()
            if key is None:
                wake = self._wake
                if wake is None:
                    await asyncio.sleep(self.sweep)
                    continue
                wake.clear()
                try:
                    async with asyncio.timeout(self.sweep):
                        await wake.wait()
                except TimeoutError:
                    pass
                continue
            try:
                await self._attempt(key)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("hybrid_reindex_failed owner_id=%s file_id=%s", *key)
                self._postpone(key)
            finally:
                self._running = None

    def _next(self):
        now = asyncio.get_running_loop().time()
        due = [(when, key) for key, when in self._due.items() if when <= now]
        if not due:
            return None
        return min(due)[1]

    def _postpone(self, key):
        used = self._rounds_used.get(key, 0) + 1
        self._rounds_used[key] = used
        loop = asyncio.get_running_loop()
        if used >= self.rounds:
            self._due.pop(key, None)
            self._rounds_used.pop(key, None)
            LOGGER.warning(
                "hybrid_reindex_gave_up owner_id=%s file_id=%s rounds=%d", *key, used
            )
        else:
            self._due[key] = loop.time() + self.delay

    async def _attempt(self, key):
        owner, file_id = key
        self._running = key
        self._due.pop(key, None)
        while True:
            await self.admission.wait_idle()
            try:
                async with self.admission.background():
                    LOGGER.info(
                        "hybrid_reindex_started owner_id=%s file_id=%s", owner, file_id
                    )
                    row = await self.hybrid.index(
                        owner, file_id, wait=True, cancellable=True
                    )
            except AdmissionBusy:
                continue
            except asyncio.CancelledError:
                raise
            state = (row or {}).get("state", "unknown")
            LOGGER.info(
                "hybrid_reindex_finished owner_id=%s file_id=%s state=%s",
                owner,
                file_id,
                state,
            )
            if state != "active":
                self._postpone(key)
            else:
                self._rounds_used.pop(key, None)
            return
