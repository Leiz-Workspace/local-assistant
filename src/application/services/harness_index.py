"""Harness-local document indexing with durable, owner-scoped journal state.

The harness keeps indexing independent of Postgres.  Embedding and vector adapters are
injected by the host; absent adapters the service reports ``not_ready`` and never claims
that a file was indexed.  Journal records contain provenance only, never source text.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from src.application.services.document_chunks import (
    ChunkSource,
    build_chunks,
    text_unit,
)
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.ingestion_contract import digest, plan_ingestion
from src.infrastructure.qdrant_retrieval import QdrantRetrieval, search_options
from src.infrastructure.qwen_query import QwenQueryEmbedding

LOGGER = logging.getLogger(__name__)

MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_QUERY_BYTES = 4096


def _file_uuid(value):
    """Accept the host-derived file id as a UUID or its canonical text form."""
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except ValueError:
        raise HarnessIndexError("index_input_invalid") from None


class HarnessIndexError(Exception):
    def __init__(self, code: str, status: int = 422):
        self.code, self.status = code, status
        super().__init__(code)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


class IngestionJournal:
    """Small atomically-replaced JSON journal; malformed state fails closed."""

    def __init__(self, root):
        self.path = Path(root) / "index" / "journal.json"
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._lock = asyncio.Lock()
        self._rows = self._load()

    def _load(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise HarnessIndexError("index_journal_unavailable", 503) from error
        if len(raw) > MAX_JOURNAL_BYTES:
            raise HarnessIndexError("index_journal_too_large", 503)
        try:
            rows = json.loads(raw)
        except (ValueError, TypeError) as error:
            raise HarnessIndexError("index_journal_invalid", 503) from error
        if not isinstance(rows, dict):
            raise HarnessIndexError("index_journal_invalid", 503)
        return rows

    def _persist(self, rows=None):
        rows = self._rows if rows is None else rows
        data = json.dumps(
            rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        if len(data) > MAX_JOURNAL_BYTES:
            raise HarnessIndexError("index_journal_too_large", 507)
        fd, temporary = tempfile.mkstemp(prefix=".journal-", dir=self.path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise HarnessIndexError("index_journal_unavailable", 503) from None

    async def put(self, row, *, replace=False):
        async with self._lock:
            current = self._rows.get(row["key"])
            if (
                not replace
                and current is not None
                and current.get("generation") != row.get("generation")
            ):
                return False
            updated = dict(self._rows)
            updated[row["key"]] = dict(row)
            self._persist(updated)
            self._rows = updated
            return True

    async def get(self, owner, file_id):
        row = self._rows.get(f"{owner}:{file_id}")
        return None if row is None else dict(row)

    async def list(self, owner):
        prefix = f"{owner}:"
        return [dict(row) for key, row in self._rows.items() if key.startswith(prefix)]


class HarnessRetrievalService:
    """Rehydrate harness-indexed chunks while rechecking owner, namespace and source digest fences."""

    def __init__(self, index):
        self.index = index
        self.vectors = QdrantRetrieval(index.vectors)
        self.encoder = QwenQueryEmbedding(
            index.encoder, index.selection["collection"]["model_fingerprint"]
        )
        self.closing = False
        self._admission = asyncio.Lock()

    async def shutdown(self):
        self.closing = True

    @asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None):
        """Return bounded untrusted evidence and refuse changed sources before the caller releases it."""
        search_options(query, top_k, file_ids)
        if self.closing or self.index._closing:
            raise StoragePolicyError("retrieval_unavailable", 503)
        if self._admission.locked():
            raise StoragePolicyError("retrieval_busy", 429)
        await self._admission.acquire()
        try:
            vector = await self.encoder.encode(query)
            candidates = await self.vectors.search(
                owner, self.index.namespace_id, vector, top_k=top_k, file_ids=file_ids
            )
            hits = []
            for candidate in candidates:
                payload = candidate["payload"]
                file_id = UUID(payload["file_id"])
                row = await self.index.journal.get(owner, file_id)
                if (
                    row is None
                    or row.get("state") != "active"
                    or row.get("source_sha256") != payload.get("source_sha256")
                    or row.get("generation") != payload.get("index_generation")
                ):
                    continue
                try:
                    source = self.index._source(owner, file_id)
                except HarnessIndexError as error:
                    # Quota eviction or removal can delete an indexed artifact; skip the
                    # stale vector instead of failing the whole owner search.
                    if error.code != "file_not_found":
                        raise
                    LOGGER.info("harness_retrieval_stale_candidate_skipped")
                    continue
                if source["actual_sha256"] != payload["source_sha256"]:
                    raise StoragePolicyError("retrieval_source_changed", 409)
                view = self.index._make_view(owner, source)
                chunk = next(
                    (
                        item
                        for item in view["chunks"]
                        if item["id"] == payload["chunk_id"]
                    ),
                    None,
                )
                if chunk is None:
                    raise StoragePolicyError("retrieval_source_changed", 409)
                hits.append(
                    {
                        "file_id": str(file_id),
                        "chunk_id": chunk["id"],
                        "score": candidate["score"],
                        "text": chunk["text"],
                    }
                )
            yield {"hits": hits, "content_trust": "untrusted"}, ()
        finally:
            self._admission.release()


class HarnessIndexService:
    """Index ArtifactStore files using injected Qwen/Qdrant adapters and strict fences."""

    def __init__(
        self,
        store,
        root,
        *,
        selection=None,
        encoder=None,
        vectors=None,
        namespace_id=None,
    ):
        self.store = store
        self.journal = IngestionJournal(root)
        self.selection = selection
        self.encoder = encoder
        self.vectors = vectors
        self.namespace_id = namespace_id
        self._lock = asyncio.Lock()
        self._tasks: dict[UUID, asyncio.Task] = {}
        self._closing = False
        self._retrieval = None

    @property
    def ready(self):
        return (
            self.store is not None
            and self.selection is not None
            and self.encoder is not None
            and self.vectors is not None
        )

    def status(self, owner):
        rows = [
            row
            for row in self.journal._rows.values()
            if row.get("owner_id") == str(owner)
        ]
        missing = (
            "artifact_store"
            if self.store is None
            else "model_selection"
            if self.selection is None
            else "encoder"
            if self.encoder is None
            else "vectors"
            if self.vectors is None
            else None
        )
        return {
            "enabled": self.store is not None,
            "ready": self.ready,
            "state": "ready" if self.ready else "not_ready",
            "reason": "ready" if missing is None else f"missing_{missing}",
            "database": False,
            "owner_items": len(rows),
            "active": sum(row.get("state") == "active" for row in rows),
            "pending": sum(row.get("state") in {"queued", "indexing"} for row in rows),
            "failed": sum(row.get("state") == "failed" for row in rows),
        }

    async def close(self):
        self._closing = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except BaseException:
                pass
        self._tasks.clear()

    def _source(self, owner, file_id):
        """Project an ArtifactStore manifest into the ingestion contract without trusting JSON fields."""
        if self.store is None:
            raise HarnessIndexError("index_not_ready", 503)
        try:
            public = self.store.owned(owner, "files", file_id)
        except Exception as error:
            raise HarnessIndexError("file_not_found", 404) from error
        # ArtifactStore is the byte authority; these fields are host-derived contract values,
        # not caller-controlled metadata.  Keep the public manifest out of the plan boundary.
        return {
            "id": file_id,
            "name": public["name"],
            "owner_id": owner,
            "actual_sha256": public["sha256"],
            "sha256": public["sha256"],
            "state": "ready",
            "deleted_at": None,
            "policy_snapshot": {"_storage_namespace": str(self.namespace_id)},
        }

    def _text_view(self, owner, row):
        suffix = row["name"].rsplit(".", 1)[-1].lower()
        if suffix not in {"txt", "md", "csv", "json", "html"}:
            raise HarnessIndexError("index_processor_unavailable", 503)
        file_id = _file_uuid(row["id"])
        _, stream = self.store.open(owner, file_id, "files")
        try:
            text = stream.read(1024 * 1024 + 1)
        finally:
            stream.close()
        if len(text) > 1024 * 1024:
            raise HarnessIndexError("index_source_too_large", 413)
        decoded = text.decode("utf-8", "replace")
        source = ChunkSource(
            owner, self.namespace_id, file_id, row["sha256"], "harness-text-v1"
        )
        return {
            "file_id": str(file_id),
            "sha256": row["sha256"],
            "processor": "harness-text-v1",
            "chunker": "structured-chunks-v1",
            "max_bytes": 2048,
            "span_unit": "unicode_code_points",
            "content_trust": "untrusted",
            "access": {
                "visibility": "private",
                "principal_id": str(owner),
                # plan_ingestion recomputes exactly this scope from the source identity.
                "scope": digest(source.identity()),
            },
            "chunks": [],
            "empty_sources": [],
            "_text": decoded,
        }

    def _make_view(self, owner, row):
        view = self._text_view(owner, row)
        file_id = _file_uuid(row["id"])
        unit = text_unit(f"file:{file_id}#text", view.pop("_text"))
        built = build_chunks(
            ChunkSource(
                owner,
                self.namespace_id,
                file_id,
                row["sha256"],
                view["processor"],
            ),
            [unit],
            view["max_bytes"],
        )
        view.update(chunks=built["chunks"], empty_sources=built["empty_sources"])
        return view

    async def index(self, owner, file_id, *, wait=True):
        if self._closing:
            raise HarnessIndexError("index_unavailable", 503)
        if not isinstance(owner, UUID) or not isinstance(file_id, UUID):
            raise HarnessIndexError("index_input_invalid")
        if not self.ready:
            raise HarnessIndexError("index_not_ready", 503)
        async with self._lock:
            row = self._source(owner, file_id)
            view = self._make_view(owner, row)
            # plan_ingestion rechecks owner, namespace, digest, chunk and model fences.
            try:
                plan = plan_ingestion(
                    row, owner, self.namespace_id, view, self.selection
                )
            except StoragePolicyError as error:
                raise HarnessIndexError(error.code, error.status_code) from None
            existing = await self.journal.get(owner, file_id)
            if (
                existing
                and existing.get("source_sha256") == row["actual_sha256"]
                and existing.get("state") == "active"
            ):
                return existing
            queued = {
                "key": f"{owner}:{file_id}",
                "owner_id": str(owner),
                "file_id": str(file_id),
                "namespace_id": str(self.namespace_id),
                "source_sha256": row["actual_sha256"],
                "generation": plan.generation,
                "job_id": str(plan.job_id),
                "state": "queued",
                "updated_at": _now(),
                "chunks": len(plan.points),
            }
            await self.journal.put(queued, replace=True)
            task = asyncio.create_task(self._run(plan, row, queued))
            self._tasks[plan.job_id] = task
        if not wait:
            return queued
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise
        finally:
            self._tasks.pop(plan.job_id, None)

    async def _run(self, plan, row, record):
        record = {**record, "state": "indexing", "updated_at": _now()}
        await self.journal.put(record)
        try:
            batch = await self.encoder.encode(plan)
            await self.vectors.upsert(plan, batch)
            current = self._source(plan.owner_id, plan.file_id)
            if current.get("sha256") != plan.source_sha256:
                raise HarnessIndexError("index_source_changed", 409)
            # Upsert stages points as "pending"; retrieval filters on state="active", so the
            # verified generation must be activated (and re-verified) before it is reported.
            point_ids = await self.vectors.activate(plan, batch)
            expected = [str(point.point_id) for point in plan.points]
            if [str(value) for value in point_ids or ()] != expected:
                raise HarnessIndexError("index_activation_incomplete", 503)
            record = {
                **record,
                "state": "active",
                "updated_at": _now(),
                "point_ids": expected,
            }
            await self.journal.put(record)
            return record
        except asyncio.CancelledError:
            await self.journal.put(
                {**record, "state": "cancelled", "updated_at": _now()}
            )
            raise
        except HarnessIndexError:
            await self.journal.put({**record, "state": "failed", "updated_at": _now()})
            raise
        except Exception as error:
            await self.journal.put(
                {
                    **record,
                    "state": "failed",
                    "error": "index_failed",
                    "updated_at": _now(),
                }
            )
            raise HarnessIndexError("index_failed", 503) from error

    async def get_status(self, owner, file_id):
        row = await self.journal.get(owner, file_id)
        return row or {
            "owner_id": str(owner),
            "file_id": str(file_id),
            "state": "unindexed",
        }

    async def search(self, owner, query, *, top_k=5, file_ids=None):
        if not self.ready:
            raise HarnessIndexError("retrieval_not_ready", 503)
        if (
            not isinstance(query, str)
            or not query.strip()
            or len(query.encode()) > MAX_QUERY_BYTES
        ):
            raise HarnessIndexError("retrieval_input_invalid")
        if self._retrieval is None:
            # The ingestion adapter has no search operation; reuse the fenced retrieval path.
            self._retrieval = HarnessRetrievalService(self)
        try:
            async with self._retrieval.operation(
                owner, query, top_k=top_k, file_ids=file_ids
            ) as (result, _):
                return result
        except StoragePolicyError as error:
            raise HarnessIndexError(error.code, error.status_code) from None
