"""Harness-local document indexing with durable, owner-scoped journal state.

The harness keeps indexing independent of Postgres.  Embedding and vector adapters are
injected by the host; absent adapters the service reports ``not_ready`` and never claims
that a file was indexed.  Journal records contain provenance only, never source text.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import math
import os
import tempfile
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from src.application.services.document_chunks import (
    CHUNK_VERSION,
    ChunkSource,
    build_chunks,
    text_unit,
)
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.ingestion_contract import (
    digest,
    plan_ingestion,
)
from src.application.services.page_text import (
    READ,
    SavedPages,
    pack_numbers,
    unpack_numbers,
)
from src.application.services.passage_guard import REPAIR_BYTES
from src.infrastructure.page_store import PAGE_LIMIT, PageStoreError
from src.infrastructure.qdrant_retrieval import QdrantRetrieval, search_options
from src.infrastructure.qwen_query import QwenQueryEmbedding

LOGGER = logging.getLogger(__name__)

MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_QUERY_BYTES = 4096
# Upper bound of operation(wait=...), the bounded admission wait of ADR-221 PR 4.
MAX_ADMISSION_WAIT = 60.0
# Upper bound of operation(file_id_batches=...): a rag_scope of 48 ids in batches of 16.
MAX_ID_BATCHES = 3
# Plain-text sources are read directly (harness-text-v1).
TEXT_TYPES = ("csv", "html", "json", "md", "txt")
# PDF (its native text layer) and Office files go through the sandboxed readers /read uses.
# When the host passes the process-wide extraction slot, an extraction that is not cached
# takes it without waiting and a held slot answers busy (see HarnessIndexService._view).
DOCUMENT_TYPES = ("pdf", "docx", "xlsx", "pptx")
INDEX_TYPES = TEXT_TYPES + DOCUMENT_TYPES
MAX_INDEX_TEXT_BYTES = 1024 * 1024
TEXT_CACHE_ITEMS = 16
# Journal rows record the collection and model they were embedded with.  A row written under
# another binding (for example before ``provision_harness_rag.py --rebind-stale``) is reported
# as stale and re-embedded, never reused as if its points were in the current collection.
BINDING_KEYS = ("collection_name", "model_fingerprint")
# A binding is the collection, the model and the chunker one index generation is written with.
# The journal keeps one row per (owner, file, binding) (ADR-221 §7.2, PR 5a), so indexing a file
# under a new binding (another collection or chunker) never replaces the row that search
# under the old binding still relies on.
BINDING_FIELDS = BINDING_KEYS + ("chunker",)
# The chunker of every row written before rows recorded one (a frozen name, not CHUNK_VERSION,
# so a later chunker never claims those rows).
LEGACY_CHUNKER = "structured-chunks-v1"
# Separates a row's logical key ("owner:file") from its binding id in the journal's storage key.
BINDING_SEPARATOR = "|"
# Rows of bindings other than the primary one (IngestionJournal), next to journal.json.
BINDINGS_NAME = "journal-bindings.json"
# journal-bindings.json may hold every binding's rows for a moment while a primary switch
# moves rows out of it (_persist), so it gets twice the MAX_JOURNAL_BYTES of journal.json.
# Chunk sizes in bytes, tried in order.  The encoder refuses any passage over 512 tokens, and
# dense text (Vietnamese, tables, digits) can pass that at 2048 bytes, so index() keeps the
# first size whose every chunk passes the exact token preflight.  Chunk ids digest the size,
# so the journal row records it and retrieval rebuilds the chunks with the same size.
CHUNK_BYTES_LADDER = (2048, 1536, 1024, 768, 512)
DEFAULT_CHUNK_BYTES = CHUNK_BYTES_LADDER[0]
# Tokenizer preflight codes that mean the count could not run (never "the text is too long").
PREFLIGHT_FAULTS = (
    "ingestion_token_preflight_failed",
    "ingestion_token_runtime_unavailable",
)


def chunk_bytes(row):
    """Return the chunk size a journal row was indexed with, or None when it is not valid.

    Rows written before the ladder have no size and were indexed with 2048 bytes. A row built
    from saved pages keeps its size in "pages" and 0 at the usual place: a release that knows
    nothing of saved pages takes 0 for invalid and skips the row, where it would otherwise not
    find the chunk and refuse the whole search.
    """
    row = row or {}
    pages = row.get("pages")
    if "pages" not in row:
        value = row.get("chunk_max_bytes", DEFAULT_CHUNK_BYTES)
    elif isinstance(pages, dict) and all(
        isinstance(pages.get(key), str) for key in ("numbers", "digest")
    ):
        value = pages.get("max_bytes")
    else:
        value = None
    return value if type(value) is int and value in CHUNK_BYTES_LADDER else None


def _recorded_size(existing, row, binding):
    """The chunk size ``existing`` recorded for the same source bytes, model and chunker."""
    if (
        existing
        and "chunk_max_bytes" in existing
        and existing.get("source_sha256") == row["actual_sha256"]
        and existing.get("model_fingerprint") == binding["model_fingerprint"]
        and existing.get("chunker", LEGACY_CHUNKER) == binding["chunker"]
    ):
        return chunk_bytes(existing)
    return None


def document_text(stream, suffix, saved=None):
    """Extract a PDF's native text layer or an Office file's text through the sandboxed readers.

    ``saved`` (SavedPages) replaces the text of the scanned pages it holds and adds that of
    pictures; without it the text is what it was before pages were saved.
    The same verifier and readers as /read; nothing is parsed in this process. Returns the
    text and whether it was cut: text beyond MAX_INDEX_TEXT_BYTES is cut at a page boundary
    (PDF) or, like /read, after the last whole sheet or slide that fits with the next one cut
    at a line boundary, so an oversized single section is indexed in part, never dropped.
    """
    from apps.harness import office_text
    from apps.harness.attachments import OFFICE_READERS, SOURCE_POLICY
    from src.infrastructure.file_verifier import verify_file
    from src.infrastructure.office_first_part import long_file_passes, read_view

    sections, part = None, False
    try:
        with long_file_passes(suffix):
            verify_file(stream, f"source.{suffix}", policy=SOURCE_POLICY, reading=True)
        stream.seek(0)
        if suffix == "pdf":
            from src.infrastructure.pdf_extractor import (
                MAX_PREFIX_TEXT_BYTES,
                extract_pdf_range,
            )

            # The extractor refuses a budget above MAX_PREFIX_TEXT_BYTES and returns at most
            # one page past the budget; the page loop below keeps the whole-page result
            # within MAX_INDEX_TEXT_BYTES.
            pages, count = extract_pdf_range(
                stream,
                max_file_bytes=SOURCE_POLICY.max_file_bytes,
                first=1,
                text_budget=min(MAX_INDEX_TEXT_BYTES, MAX_PREFIX_TEXT_BYTES),
            )
        else:
            reader, render = OFFICE_READERS[suffix]
            view = read_view(reader, stream, suffix)
            sections, part = list(render(view)), bool(office_text.part_note(view))
            if saved is not None:
                from apps.harness.page_content import with_pictures

                sections = with_pictures(suffix, sections, saved)
    except StoragePolicyError as error:
        raise HarnessIndexError(error.code, error.status_code) from None
    except HarnessIndexError:
        raise
    except Exception:
        raise HarnessIndexError("index_extraction_failed", 502) from None
    if sections is not None:
        text, _, truncated, _ = office_text.fit_sections_detail(
            suffix, sections, MAX_INDEX_TEXT_BYTES
        )
        if truncated:
            LOGGER.warning("harness_index_text_cut suffix=%s", suffix)
        return text, truncated or part
    kept, used = [], 0
    truncated = bool(pages) and pages[-1]["page_number"] < count
    for page in pages:
        body = page["text"].strip()
        if saved is not None and saved.state(page["page_number"]) == READ:
            body = saved.page(page["page_number"], body).text
        if not body:
            continue
        block = f"Trang {page['page_number']}\n{body}"
        cost = len(block.encode("utf-8")) + 2
        if used + cost > MAX_INDEX_TEXT_BYTES:
            truncated = True
            break
        kept.append(block)
        used += cost
    if truncated:
        LOGGER.warning("harness_index_text_cut suffix=pdf kept_pages=%d", len(kept))
    return "\n\n".join(kept), truncated


class _CacheMiss(Exception):
    """A document view needs a sandboxed extraction the caller did not take the slot for."""


class _View(dict):
    """A chunk view; attributes stay outside the dict because the plan digests the dict."""

    truncated = False


def _retrieve(task):
    """Consume the outcome of a view task whose caller was cancelled."""
    if not task.cancelled():
        task.exception()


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


def row_binding(row):
    """Return the binding a journal row records, or None when it records none.

    A row without ``chunker`` was built by LEGACY_CHUNKER, the only chunker before PR 5a.
    """
    if not isinstance(row, dict) or not all(
        isinstance(row.get(key), str) for key in BINDING_KEYS
    ):
        return None
    chunker = row.get("chunker", LEGACY_CHUNKER)
    if not isinstance(chunker, str):
        return None
    return {
        "collection_name": row["collection_name"],
        "model_fingerprint": row["model_fingerprint"],
        "chunker": chunker,
    }


def selection_binding(selection, chunker=CHUNK_VERSION):
    """The binding (collection, model, chunker) an approved selection indexes with, or None."""
    if selection is None:
        return None
    collection = selection["collection"]
    return {
        **{key: collection[key] for key in BINDING_KEYS},
        "chunker": chunker,
    }


def binding_id(binding):
    """A short stable digest of one binding, used in the journal's storage keys."""
    data = json.dumps(
        {key: binding[key] for key in BINDING_FIELDS},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(data).hexdigest()[:32]


def _updated(row):
    value = row.get("updated_at") if isinstance(row, dict) else None
    return value if isinstance(value, str) else ""


def bind_rows(main, extra=None):
    """Merge the two journal files into one map of storage keys; return (rows, bound).

    ``main`` is ``journal.json``: one row per file at its bare "owner:file" key, as every
    release before PR 5a writes it. A row there that records its binding is keyed by that
    binding ("owner:file|<binding id>"); a row that records none keeps its bare key.
    ``extra`` is ``journal-bindings.json``, the rows of the other bindings, already keyed.
    When a key comes from both files the row updated later wins, so rows an older release
    wrote after a rollback count when the newer release starts again. ``bound`` counts the
    rows of ``main`` that were keyed by their binding.
    """
    rows = {}
    for key, row in (extra or {}).items():
        rows[key] = row
    bound = 0
    for key, row in main.items():
        target = key
        if BINDING_SEPARATOR not in key:
            binding = row_binding(row)
            if binding is not None:
                target = f"{key}{BINDING_SEPARATOR}{binding_id(binding)}"
                bound += 1
        current = rows.get(target)
        if current is None or _updated(row) >= _updated(current):
            rows[target] = row
    return rows, bound


class IngestionJournal:
    """Small atomically-replaced JSON journal; malformed state fails closed.

    In memory every row that records a binding is keyed "owner:file|<binding id>" and a
    row that records none keeps its bare key (BindingJournal reads both). On disk the
    primary binding (the binding of the service that opened the store) keeps the format of
    every release before PR 5a: ``journal.json`` holds one row per file at its bare key,
    so a rollback finds every row of the binding it used and nothing more. Rows of other
    bindings, and a bare row that a primary row of the same file displaces, go to
    ``journal-bindings.json``. ``put`` writes the raw storage key ``row["key"]``.
    """

    def __init__(self, root, *, primary=None):
        self.path = Path(root) / "index" / "journal.json"
        self.bindings_path = self.path.with_name(BINDINGS_NAME)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._lock = asyncio.Lock()
        self.primary = None if primary is None else binding_id(primary)
        main = self._load(self.path)
        extra = self._load(self.bindings_path, 2 * MAX_JOURNAL_BYTES)
        # The keys journal-bindings.json holds on disk (see _persist).
        self._extra_keys = set(extra)
        self._rows, bound = bind_rows(main, extra)
        self._index()
        if bound:
            LOGGER.info("index_journal_rows_bound rows=%d", bound)

    def view(self, binding):
        """Return the rows of one binding (None: only rows that record no binding)."""
        return BindingJournal(self, binding)

    def _index(self):
        """Group the storage keys by logical "owner:file" key (file_rows, status)."""
        files = {}
        for key in self._rows:
            files.setdefault(key.partition(BINDING_SEPARATOR)[0], []).append(key)
        self._files = files

    def _load(self, path, limit=None):
        limit = MAX_JOURNAL_BYTES if limit is None else limit
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise HarnessIndexError("index_journal_unavailable", 503) from error
        if len(raw) > limit:
            raise HarnessIndexError("index_journal_too_large", 503)
        try:
            rows = json.loads(raw)
        except (ValueError, TypeError) as error:
            raise HarnessIndexError("index_journal_invalid", 503) from error
        if not isinstance(rows, dict):
            raise HarnessIndexError("index_journal_invalid", 503)
        return rows

    def _split(self, rows):
        """Return (journal.json rows, journal-bindings.json rows, origin) for one map.

        The primary binding's row of a file goes to its bare key in journal.json; a bare
        row (one that records no binding) stays there unless a primary row displaces it.
        Without a primary binding journal.json keeps, per file, its bare row or else the
        row of any binding updated last. ``origin`` maps each journal.json key to the
        in-memory key of its row.
        """
        main, extra, bare, origin = {}, {}, {}, {}
        for key, row in rows.items():
            logical, separator, bound = key.partition(BINDING_SEPARATOR)
            if not separator:
                bare[key] = row
            elif bound == self.primary:
                main[logical], origin[logical] = row, key
            else:
                extra[key] = row
        for key, row in bare.items():
            if key in main:
                extra[key] = row
            else:
                main[key], origin[key] = row, key
        if self.primary is None:
            newest = sorted(
                extra.items(), key=lambda item: _updated(item[1]), reverse=True
            )
            for key, row in newest:
                logical, separator, _ = key.partition(BINDING_SEPARATOR)
                if separator and logical not in main:
                    main[logical], origin[logical] = row, key
                    del extra[key]
        return main, extra, origin

    @staticmethod
    def _encode(rows, limit=None):
        limit = MAX_JOURNAL_BYTES if limit is None else limit
        data = json.dumps(
            rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        if len(data) > limit:
            raise HarnessIndexError("index_journal_too_large", 507)
        return data

    def _persist(self, rows=None):
        """Write both files so that every row is on disk at every step.

        journal-bindings.json is written first, still holding the rows that move from it
        into journal.json (a primary switch); then journal.json; then, only when rows
        moved, journal-bindings.json without them. A crash between two writes leaves a
        row in both files, and bind_rows keeps the row updated later. An empty
        journal-bindings.json is not created.
        """
        rows = self._rows if rows is None else rows
        main, extra, origin = self._split(rows)
        leaving = {
            origin[key]: row
            for key, row in main.items()
            if origin[key] in self._extra_keys
        }
        first = {**extra, **leaving}
        main_data = self._encode(main)
        bound = 2 * MAX_JOURNAL_BYTES
        first_data = self._encode(first, bound)
        extra_data = self._encode(extra, bound) if leaving else first_data
        if first or self.bindings_path.exists():
            # Recorded before the write: a key counted as on disk that is not only adds a
            # copy to a later first write, a key missed could lose a row.
            self._extra_keys |= set(first)
            self._replace(self.bindings_path, first_data)
            self._extra_keys = set(first)
        self._replace(self.path, main_data)
        if leaving:
            self._replace(self.bindings_path, extra_data)
            self._extra_keys = set(extra)

    def _replace(self, path, data):
        fd, temporary = tempfile.mkstemp(prefix=".journal-", dir=path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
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

    def _commit(self, updated):
        self._persist(updated)
        self._rows = updated
        self._index()

    async def put(self, row, *, replace=False, job_id=None):
        """Write one row at the storage key ``row["key"]`` (see _write)."""
        return await self._write(row["key"], row, replace=replace, job_id=job_id)

    async def _write(self, storage, row, *, replace=False, job_id=None, unbound=None):
        """Write one row at ``storage``; return whether it was written.

        Without ``replace`` the write is skipped when the current row has another
        generation; with ``job_id`` it is skipped when another job owns the current row.
        ``unbound`` names the bare key of a row that records no binding: it stands for the
        current row while ``storage`` holds none, and it is removed once a row that records
        a binding and has its generation is written, because the generation digests the
        collection, the model and the chunker, so it proves the old row was this binding's.
        """
        async with self._lock:
            current = self._rows.get(storage)
            legacy = None
            if unbound is not None:
                legacy = self._rows.get(unbound)
                if not isinstance(legacy, dict) or row_binding(legacy) is not None:
                    legacy = None
            if current is None:
                current = legacy
            if (
                not replace
                and current is not None
                and current.get("generation") != row.get("generation")
            ):
                return False
            if (
                job_id is not None
                and current is not None
                and current.get("job_id") != job_id
            ):
                return False
            updated = dict(self._rows)
            updated[storage] = dict(row)
            if (
                legacy is not None
                and row_binding(row) is not None
                and legacy.get("generation") is not None
                and legacy.get("generation") == row.get("generation")
            ):
                del updated[unbound]
            self._commit(updated)
            return True

    def defer_unfinished(self):
        """Mark rows left queued or indexing by an earlier process as deferred; return the count.

        Called once at service start, when no job or index task of this process exists yet, so
        every such row lost its job (a restart, a crash or a dropped queue).
        """
        stale = [
            key
            for key, row in self._rows.items()
            if isinstance(row, dict) and row.get("state") in ("queued", "indexing")
        ]
        if not stale:
            return 0
        updated = dict(self._rows)
        for key in stale:
            updated[key] = {**updated[key], "state": "deferred", "updated_at": _now()}
        self._commit(updated)
        return len(stale)

    def file_keys(self):
        """The logical "owner:file" keys of every row, in every binding."""
        return list(self._files)

    def file_rows(self, owner, file_id):
        """Return (binding id, row copy) for every bound row of one file, in every binding."""
        logical = f"{owner}:{file_id}"
        found = []
        for key in self._files.get(logical, ()):
            _, separator, bound = key.partition(BINDING_SEPARATOR)
            row = self._rows.get(key)
            if separator and isinstance(row, dict):
                found.append((bound, dict(row)))
        return found


class BindingJournal:
    """The rows of one binding of an IngestionJournal, by logical "owner:file" key.

    Each binding (collection, model and chunker) keeps its own row of a file, at
    "owner:file|<binding id>" in memory. A row that records no binding (written before rows
    recorded one) keeps its bare key and is seen through every binding until a row of its
    generation replaces it; HarnessIndexService reports it as ``binding_unverified``.
    With ``binding`` None only such rows are seen and writes use the bare key.
    """

    def __init__(self, store, binding):
        self.store = store
        self.binding = None if binding is None else dict(binding)
        self.suffix = (
            None if binding is None else BINDING_SEPARATOR + binding_id(binding)
        )

    def _row(self, rows, key):
        if self.suffix is not None:
            row = rows.get(key + self.suffix)
            if row is not None:
                return row
        row = rows.get(key)
        return row if isinstance(row, dict) and row_binding(row) is None else None

    def peek(self, owner, file_id):
        """The row of one file without a copy (callers must not change it), or None."""
        return self._row(self.store._rows, f"{owner}:{file_id}")

    @property
    def _rows(self):
        """This binding's rows by logical key, rows that record no binding included."""
        rows = self.store._rows
        found = {}
        for logical in self.store._files:
            row = self._row(rows, logical)
            if row is not None:
                found[logical] = row
        return found

    async def get(self, owner, file_id):
        row = self.peek(owner, file_id)
        return None if row is None else dict(row)

    async def list(self, owner):
        prefix = f"{owner}:"
        return [dict(row) for key, row in self._rows.items() if key.startswith(prefix)]

    async def put(self, row, *, replace=False, job_id=None):
        """Write one row of this binding; ``row["key"]`` is its logical "owner:file" key."""
        if self.suffix is None:
            return await self.store.put(row, replace=replace, job_id=job_id)
        key = row["key"]
        return await self.store._write(
            key + self.suffix, row, replace=replace, job_id=job_id, unbound=key
        )


def _adjacent(first, second):
    """Whether ``second`` continues ``first`` in the same text field (one span each).

    The chunks of one field meet end to start. ``second`` may also start inside ``first``, but
    only after its start.
    """
    return (
        first.get("kind") == second.get("kind") == "text"
        and first.get("locator") == second.get("locator")
        and first["spans"][0]["start"]
        < second["spans"][0]["start"]
        <= first["spans"][0]["end"]
    )


def _before(previous, chunk):
    """The text of ``previous`` that precedes ``chunk`` (all of it when they do not overlap)."""
    return previous["text"][
        : chunk["spans"][0]["start"] - previous["spans"][0]["start"]
    ]


def _after(chunk, following):
    """The text of ``following`` past the end of ``chunk`` (all of it when they do not overlap)."""
    return following["text"][
        chunk["spans"][0]["end"] - following["spans"][0]["start"] :
    ]


def _edge(part):
    return part if len(part.encode("utf-8")) <= REPAIR_BYTES else None


def passage_edges(chunks, index):
    """The text that completes the first and last line of ``chunks[index]`` (ADR-217 §3.1).

    Returns (lead, tail): "" when that edge is already a line boundary, the rest of the
    line from the adjacent chunk when it has at most REPAIR_BYTES UTF-8 bytes, else None
    (too long, or no adjacent chunk). A line break here is "\n" only: the edges are chunk
    boundaries, and passage_guard.LINE_BREAK applies to redaction only. Pure; the view is
    already in memory.
    """
    chunk = chunks[index]
    text = chunk["text"]
    previous = chunks[index - 1] if index > 0 else None
    following = chunks[index + 1] if index + 1 < len(chunks) else None
    if previous is not None and not _adjacent(previous, chunk):
        previous = None
    if following is not None and not _adjacent(chunk, following):
        following = None
    last = index + 1 >= len(chunks) or chunks[index + 1].get("locator") != chunk.get(
        "locator"
    )

    before = None if previous is None else _before(previous, chunk)
    after = None if following is None else _after(chunk, following)
    if chunk["spans"][0]["start"] == 0 or text.startswith("\n"):
        lead = ""
    elif previous is None:
        lead = None
    elif before.endswith("\n"):
        lead = ""
    elif "\n" in before:
        lead = _edge(before.rsplit("\n", 1)[1])
    elif previous["spans"][0]["start"] == 0:
        lead = _edge(before)
    else:
        lead = None

    if last or text.endswith("\n"):
        tail = ""
    elif following is None:
        tail = None
    elif after.startswith("\n"):
        tail = ""
    elif "\n" in after:
        tail = _edge(after.split("\n", 1)[0])
    elif index + 2 >= len(chunks) or chunks[index + 2].get("locator") != chunk.get(
        "locator"
    ):
        tail = _edge(after)
    else:
        tail = None
    return lead, tail


def id_batches(query, top_k, file_ids, file_id_batches):
    """Validate the batches of operation(file_id_batches=...); refused as retrieval_input_invalid.

    ``file_ids`` must be None, there are 1..MAX_ID_BATCHES batches, each passes
    search_options (1..16 UUIDs) and no id appears in two batches.
    """
    if (
        file_ids is not None
        or not isinstance(file_id_batches, (list, tuple))
        or not 1 <= len(file_id_batches) <= MAX_ID_BATCHES
        or any(batch is None for batch in file_id_batches)
    ):
        raise StoragePolicyError("retrieval_input_invalid", 422)
    for batch in file_id_batches:
        search_options(query, top_k, batch)
    seen = [value for batch in file_id_batches for value in batch]
    if len(set(seen)) != len(seen):
        raise StoragePolicyError("retrieval_input_invalid", 422)
    return tuple(tuple(batch) for batch in file_id_batches)


class HarnessRetrievalService:
    """Rehydrate harness-indexed chunks while rechecking owner, namespace and source digest fences."""

    # operation() accepts context=True (lead/tail edges per text hit, ADR-217 §3.1).
    passage_context = True
    # operation() accepts wait=seconds: wait for the admission instead of refusing at once
    # (ADR-221 PR 4, used only under ASSISTANT_RAG_TOOL_GUARD).
    admission_wait = True
    # operation() accepts file_id_batches=(ids, ...): every batch searched inside one
    # admission (ADR-221 §4.5, used only under ASSISTANT_RAG_TOOL_GUARD).
    batch_admission = True
    # Callers inside a bounded admission wait; a caller without wait refuses while any wait.
    _waiting = 0

    def __init__(self, index):
        self.index = index
        self.vectors = QdrantRetrieval(index.vectors)
        # One resident query worker per index service, shared by every retrieval view.
        self.encoder = index.query_encoder()
        self.closing = False
        self._admission = asyncio.Lock()

    async def shutdown(self):
        self.closing = True

    @asynccontextmanager
    async def operation(
        self,
        owner,
        query,
        *,
        top_k=5,
        file_ids=None,
        context=False,
        wait=None,
        file_id_batches=None,
    ):
        """Return bounded untrusted evidence and refuse changed sources before the caller releases it.

        With ``context`` True a text hit also carries ``lead`` and ``tail`` (passage_edges).
        Without ``wait`` a held admission answers retrieval_busy at once; with ``wait``
        seconds (0 < wait <= MAX_ADMISSION_WAIT) the call queues for it and answers
        retrieval_busy only when the wait runs out. A cancelled wait never holds it.
        ``file_id_batches`` (instead of ``file_ids``) searches every batch of disjoint ids
        with one query vector inside this one admission; the hits come batch after batch.
        """
        if file_id_batches is None:
            search_options(query, top_k, file_ids)
            batches = (file_ids,)
        else:
            batches = id_batches(query, top_k, file_ids, file_id_batches)
        if wait is not None and (
            type(wait) not in (int, float)
            or not math.isfinite(wait)
            or not 0 < wait <= MAX_ADMISSION_WAIT
        ):
            raise StoragePolicyError("retrieval_input_invalid", 422)
        if self.closing or self.index._closing:
            raise StoragePolicyError("retrieval_unavailable", 503)
        if wait is None:
            if self._admission.locked() or self._waiting:
                raise StoragePolicyError("retrieval_busy", 429)
            await self._admission.acquire()
        else:
            self._waiting += 1
            try:
                async with asyncio.timeout(wait):
                    await self._admission.acquire()
            except TimeoutError:
                LOGGER.info("harness_retrieval_admission_wait_expired")
                raise StoragePolicyError("retrieval_busy", 429) from None
            finally:
                self._waiting -= 1
            if self.closing or self.index._closing:
                self._admission.release()
                raise StoragePolicyError("retrieval_unavailable", 503)
        try:
            vector = await self.encoder.encode(query)
            candidates = []
            for batch in batches:
                candidates.extend(
                    await self.vectors.search(
                        owner,
                        self.index.namespace_id,
                        vector,
                        top_k=top_k,
                        file_ids=batch,
                    )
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
                size = chunk_bytes(row)
                if size is None:
                    # A row with an unknown chunk size cannot rebuild its chunk ids.
                    LOGGER.warning("harness_retrieval_chunk_size_invalid")
                    continue
                if "pages" in row:
                    source = {**source, "pages": row["pages"]}
                # Off the event loop; with a host slot, a first PDF/Office extraction takes it.
                try:
                    view = await self.index._view(
                        owner,
                        source,
                        StoragePolicyError("retrieval_busy", 429),
                        max_bytes=size,
                    )
                except HarnessIndexError as error:
                    # The page text is not what was indexed, or cannot be read now; the other
                    # files are still searched.
                    if error.code == "index_pages_changed":
                        await self.index.mark_pages_changed(row)
                    elif error.code == "index_pages_unavailable":
                        LOGGER.warning("harness_retrieval_pages_unavailable")
                    else:
                        raise
                    continue
                position = next(
                    (
                        number
                        for number, item in enumerate(view["chunks"])
                        if item["id"] == payload["chunk_id"]
                    ),
                    None,
                )
                if position is None:
                    raise StoragePolicyError("retrieval_source_changed", 409)
                chunk = view["chunks"][position]
                found = {
                    "file_id": str(file_id),
                    "chunk_id": chunk["id"],
                    "score": candidate["score"],
                    "text": chunk["text"],
                }
                if context is True and chunk.get("kind") == "text":
                    found["lead"], found["tail"] = passage_edges(
                        view["chunks"], position
                    )
                hits.append(found)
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
        slot=None,
        preflight=None,
    ):
        # The chunker is part of the binding, so it names the rows and points this service owns.
        self.chunker = CHUNK_VERSION
        self.store = store
        # This service's binding is the primary one: its rows keep the journal.json format of
        # releases before PR 5a. Rows of another binding (another collection or model) may lie
        # beside them; the service reads and writes only its own (IngestionJournal).
        try:
            primary = selection_binding(selection, self.chunker)
        except (KeyError, TypeError):
            # An incomplete selection fails where a binding is needed, as before.
            primary = None
        self.journal_store = IngestionJournal(root, primary=primary)
        try:
            recovered = self.journal_store.defer_unfinished()
        except HarnessIndexError as error:
            LOGGER.warning("index_recovery_failed code=%s", error.code)
        else:
            if recovered:
                LOGGER.info("index_recovered_unfinished rows=%d", recovered)
        self._journal_view = None
        self.selection = selection
        self.encoder = encoder
        self.vectors = vectors
        self.namespace_id = namespace_id
        self._lock = asyncio.Lock()
        # Extracted text by (owner, file, digest): search re-reads chunks of every hit, and
        # re-running a sandboxed PDF/Office extraction per hit would be slow.
        # index() and retrieval build views in worker threads under separate locks.
        self._texts = OrderedDict()
        self._texts_lock = threading.Lock()
        # Whether a file whose pages are all settled has read ones, by owner, digest and
        # creation time of its record (_pages_added).
        self._settled = {}
        # The process-wide extraction slot (attachments.upload_slot) shared with /read, or
        # None when the host does not pass it (extraction then runs outside the slot).
        self._slot = slot
        # Async exact Qwen passage token counter (qwen_token_preflight.preflight_plan_async),
        # awaited before a plan is queued; cancelling it kills the counting worker and frees
        # its admission.  None skips it; the encoder still refuses an oversized passage, but
        # then the chunk size never steps down the ladder.
        self._preflight = preflight
        self._tasks: dict[UUID, asyncio.Task] = {}
        # The embedding task of each "owner:file" key while it runs: a second index() of the
        # same file (a "Thử lại" while a background job embeds it) joins it (ADR-221 §4.3).
        self._inflight: dict[str, asyncio.Task] = {}
        self._closing = False
        self._retrieval = None
        self._query_encoder = None

    @property
    def ready(self):
        return (
            self.store is not None
            and self.selection is not None
            and self.encoder is not None
            and self.vectors is not None
        )

    def _binding(self):
        """Return the collection, model and chunker the current selection indexes with, if any."""
        return selection_binding(self.selection, self.chunker)

    @property
    def journal(self):
        """The journal rows of this service's binding (BindingJournal)."""
        binding = self._binding()
        view = self._journal_view
        if view is None or view.binding != binding:
            view = self._journal_view = self.journal_store.view(binding)
        return view

    def _pages_added(self, row):
        """Whether all scanned pages of a file were read after its typed text was indexed.

        ``status`` asks this for every row, so a file still being read costs two small files:
        pages are read in order, and the last one tells.
        """
        pages = getattr(self.store, "pages", None)
        owner, sha256 = row.get("owner_id"), row.get("source_sha256")
        if pages is None or "pages" in row or not isinstance(sha256, str):
            return False
        try:
            record = pages.record(owner, sha256)
            # A recording is indexed only when all of it is heard.
            if record is None or "seconds" in record:
                return False
            # Figures on typed pages are read only when somebody asks.
            alone = [item["n"] for item in record["items"] if item["why"] != "figure"]
            if not alone:
                return False
            key = (owner, sha256, record["created"])
            if key not in self._settled:
                last = alone[:PAGE_LIMIT][-1]
                if not pages.texts(owner, sha256, [last]):
                    return False
                saved = SavedPages.of(self.store, owner, sha256)
                if saved is None or not saved.complete:
                    return False
                self._settled[key] = bool(saved.numbers(READ))
            return self._settled[key]
        except PageStoreError:
            return False

    def _effective(self, row):
        """The row as status reports it: see _bound, and stale once saved pages can be added.

        Such a row (``pages_added``) is still searched until the file is indexed again.
        """
        row = self._bound(row)
        if row.get("state") == "active" and self._pages_added(row):
            return {**row, "state": "stale", "stale_reason": "pages_added"}
        return row

    def _bound(self, row):
        """Report an active row not proven to be embedded under the current binding as stale.

        A legacy row (written before rows recorded their binding) cannot be checked here, so
        it is reported stale with ``binding_unverified``; ``index()`` reuses its points without
        a new embedding when its generation matches and records the binding.
        """
        binding = self._binding()
        if row.get("state") != "active" or binding is None:
            return row
        if not any(key in row for key in BINDING_KEYS):
            return {**row, "state": "stale", "stale_reason": "binding_unverified"}
        if row_binding(row) == binding:
            return row
        return {**row, "state": "stale", "stale_reason": "namespace_rebound"}

    def _other_rows(self, owner, file_id):
        """Rows of one file kept under bindings other than this service's (copies)."""
        suffix = self.journal.suffix
        own = None if suffix is None else suffix[len(BINDING_SEPARATOR) :]
        return [
            row
            for key, row in self.journal_store.file_rows(owner, file_id)
            if key != own
        ]

    def _rebound(self, owner, file_id):
        """The status of a file this binding never indexed although another binding did.

        Reported as before PR 5a, when the row of the old binding was the file's only row
        (for example after ``provision_harness_rag.py --rebind-stale``): a file that has (or
        had) points under another binding is ``stale``, so it is queued again; a file whose
        latest other row is deferred, failed or cancelled keeps that state and error, so the
        retry path still picks it up. Never ``active``: this binding has no points for it.
        A file only queued or being indexed under another binding is unindexed here.
        Without a binding the latest row is returned as it is.
        """
        others = self._other_rows(owner, file_id)
        if not others:
            return None
        latest = max(others, key=_updated)
        if self.journal.binding is None:
            return latest
        base = {
            "owner_id": str(owner),
            "file_id": str(file_id),
            "updated_at": latest.get("updated_at"),
        }
        if any(row.get("state") in ("active", "stale") for row in others):
            return {**base, "state": "stale", "stale_reason": "namespace_rebound"}
        if latest.get("state") in ("deferred", "failed", "cancelled"):
            found = {**base, "state": latest["state"]}
            if "error" in latest:
                found["error"] = latest["error"]
            return found
        return None

    def active_ids(self, owner, file_ids):
        """Return the ids among ``file_ids`` whose effective index state is active, in order.

        Only rows of this binding count: a file indexed under another binding only has no
        points in the collection this service searches.
        """
        journal = self.journal
        return tuple(
            file_id
            for file_id in file_ids
            if self._bound(journal.peek(owner, file_id) or {}).get("state") == "active"
        )

    def retry_candidates(self):
        """Return (owner, file_id, row) for every deferred or failed file of this binding.

        A file with rows under other bindings only counts as _rebound reports it. The rows
        are copies with the state and error code only; the caller decides which failures
        are worth a retry (ADR-221 §4.3).
        """
        own = self.journal._rows
        rows = list(own.values())
        seen = set(own)
        for key, row in self.journal_store._rows.items():
            logical, separator, _ = key.partition(BINDING_SEPARATOR)
            if not separator or logical in seen or not isinstance(row, dict):
                continue
            seen.add(logical)
            rebound = self._rebound(row.get("owner_id"), row.get("file_id"))
            if rebound is not None:
                rows.append(rebound)
        found = []
        for row in rows:
            if not isinstance(row, dict) or row.get("state") not in (
                "deferred",
                "failed",
            ):
                continue
            try:
                owner, file_id = UUID(row["owner_id"]), UUID(row["file_id"])
            except (KeyError, TypeError, ValueError):
                continue
            found.append(
                (owner, file_id, {"state": row["state"], "error": row.get("error")})
            )
        return found

    def status(self, owner):
        own = self.journal._rows
        rows = [
            self._effective(row)
            for row in own.values()
            if row.get("owner_id") == str(owner)
        ]
        # Files with rows under other bindings only count as get_status reports them.
        others = {
            key.partition(BINDING_SEPARATOR)[0]: row.get("file_id")
            for key, row in self.journal_store._rows.items()
            if isinstance(row, dict)
            and row.get("owner_id") == str(owner)
            and key.partition(BINDING_SEPARATOR)[0] not in own
        }
        for file_id in others.values():
            rebound = self._rebound(owner, file_id)
            if rebound is not None:
                rows.append(rebound)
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
            "queued": sum(row.get("state") == "queued" for row in rows),
            "deferred": sum(row.get("state") == "deferred" for row in rows),
            "failed": sum(row.get("state") == "failed" for row in rows),
            "stale": sum(row.get("state") == "stale" for row in rows),
            "supported_types": list(INDEX_TYPES),
        }

    def query_encoder(self):
        """Return the shared resident query encoder, created lazily without starting a worker."""
        if self._query_encoder is None:
            self._query_encoder = QwenQueryEmbedding(
                self.selection["collection"]["model_fingerprint"]
            )
        return self._query_encoder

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
        if self._query_encoder is not None:
            # Kill and reap the resident query worker with the service.
            await self._query_encoder.close()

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

    def _pages_to_index(self, owner, row):
        """What a journal row records of the saved pages it is built from, or None for no pages.

        They count only once every page read by itself is settled, so a file is not indexed
        again after each page. A recording sent again is heard again, so its row says which
        transcript it was built from.
        """
        document = row["name"].rsplit(".", 1)[-1].lower() in DOCUMENT_TYPES
        saved = SavedPages.of(self.store, owner, row["sha256"])
        if saved is None or not saved.complete:
            return None
        if not saved.recording and not (document and saved.numbers(READ)):
            return None
        return {"numbers": pack_numbers(saved.numbers(READ)), "digest": saved.digest}

    def _indexed_pages(self, owner, row):
        """Exactly the saved pages a row was built from, or refuse with index_pages_changed.

        Pages read since then are left out, so the row keeps its chunks. A page store that
        does not answer says nothing of the row: index_pages_unavailable.
        """
        pages = getattr(self.store, "pages", None)
        try:
            if pages is None:
                raise PageStoreError("page_store_unavailable")
            record = pages.record(owner, row["sha256"])
            texts = pages.texts(owner, row["sha256"])
        except PageStoreError:
            raise HarnessIndexError("index_pages_unavailable", 503) from None
        if record is not None:
            saved = SavedPages(record, texts)
            # The text of a recording is its transcript as it is now, so all of it counts.
            if not saved.recording:
                try:
                    numbers = unpack_numbers(
                        row["pages"]["numbers"], saved.numbers(READ)
                    )
                except ValueError:
                    numbers = []
                saved = saved.only(numbers)
            whole = saved.complete or not saved.recording
            if whole and saved.digest == row["pages"]["digest"]:
                return saved
        raise HarnessIndexError("index_pages_changed", 409)

    async def mark_pages_changed(self, row):
        """Record that a row no longer matches the saved pages it was built from; never raises."""
        LOGGER.warning("harness_index_pages_changed file_id=%s", row["file_id"])
        changed = {
            **row,
            "state": "stale",
            "stale_reason": "pages_changed",
            "updated_at": _now(),
        }
        try:
            await self.journal.put(changed, job_id=row.get("job_id"))
        except HarnessIndexError as error:
            LOGGER.warning("harness_index_mark_failed code=%s", error.code)

    def _extract(self, owner, row, suffix, *, sandboxed=True):
        """Return (text, processor, truncated) for one stored file, bounded and cached by digest.

        A row with "pages" gives the text with exactly those saved pages.
        With sandboxed False a document that is not cached raises _CacheMiss instead of
        running its extraction, because the caller does not hold the extraction slot.
        """
        file_id = _file_uuid(row["id"])
        pages = row.get("pages")
        key = (owner, file_id, row["sha256"], *([pages["digest"]] if pages else []))
        with self._texts_lock:
            cached = self._texts.get(key)
            if cached is not None:
                self._texts.move_to_end(key)
                return cached
        if not sandboxed and suffix in DOCUMENT_TYPES:
            raise _CacheMiss()
        saved = self._indexed_pages(owner, row) if pages else None
        if suffix == "txt" and saved is None:
            heard = SavedPages.of(self.store, owner, row["sha256"])
            if heard is not None and heard.recording and not heard.complete:
                # Its transcript still grows; it is queued again when all of it is there.
                raise HarnessIndexError("index_pages_unread", 409)
        _, stream = self.store.open(owner, file_id, "files")
        with stream:
            if suffix in TEXT_TYPES:
                raw = stream.read(MAX_INDEX_TEXT_BYTES + 1)
                if len(raw) > MAX_INDEX_TEXT_BYTES:
                    raise HarnessIndexError("index_source_too_large", 413)
                processor = "harness-text-v1"
                if saved is not None:
                    processor = f"harness-recording-v1:{pages['digest'][:12]}"
                result = raw.decode("utf-8", "replace"), processor, False
            elif saved is not None:
                text, truncated = document_text(stream, suffix, saved)
                processor = f"harness-{suffix}-pages-v1:{pages['digest'][:12]}"
                result = text, processor, truncated
            else:
                text, truncated = document_text(stream, suffix)
                result = text, f"harness-{suffix}-v1", truncated
        if not result[0].strip():
            known = SavedPages.of(self.store, owner, row["sha256"])
            if known is not None and not known.complete:
                # Not empty: its scanned pages or pictures are still to be read.
                raise HarnessIndexError("index_pages_unread", 409)
            raise HarnessIndexError("index_source_empty", 422)
        with self._texts_lock:
            self._texts[key] = result
            self._texts.move_to_end(key)
            while len(self._texts) > TEXT_CACHE_ITEMS:
                self._texts.popitem(last=False)
        return result

    def _text_view(self, owner, row, max_bytes, *, sandboxed=True):
        name = row["name"]
        suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if suffix not in INDEX_TYPES:
            raise HarnessIndexError("index_type_unsupported", 415)
        file_id = _file_uuid(row["id"])
        decoded, processor, truncated = self._extract(
            owner, row, suffix, sandboxed=sandboxed
        )
        source = ChunkSource(
            owner, self.namespace_id, file_id, row["sha256"], processor
        )
        view = _View(
            {
                "file_id": str(file_id),
                "sha256": row["sha256"],
                "processor": processor,
                "chunker": self.chunker,
                "max_bytes": max_bytes,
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
        )
        view.truncated = truncated
        return view

    def _make_view(self, owner, row, max_bytes=DEFAULT_CHUNK_BYTES, *, sandboxed=True):
        view = self._text_view(owner, row, max_bytes, sandboxed=sandboxed)
        file_id = _file_uuid(row["id"])
        source = ChunkSource(
            owner, self.namespace_id, file_id, row["sha256"], view["processor"]
        )
        text = view.pop("_text")
        unit = text_unit(f"file:{file_id}#text", text)
        built = build_chunks(source, [unit], view["max_bytes"])
        view.update(chunks=built["chunks"], empty_sources=built["empty_sources"])
        return view

    async def _view(self, owner, row, busy, *, max_bytes=DEFAULT_CHUNK_BYTES):
        """Build a view off the event loop; an uncached extraction holds the shared slot.

        A slot that is still held after a short wait raises ``busy``: the page worker gives it
        back after each page, but retrieval runs under the chat admission, and a vision
        extraction may hold the slot while it waits for that admission. A cached view never
        touches the slot.
        """
        from apps.harness.chat_tools import take_slot

        if self._slot is None:
            return await asyncio.to_thread(self._make_view, owner, row, max_bytes)
        try:
            return await asyncio.to_thread(
                self._make_view, owner, row, max_bytes, sandboxed=False
            )
        except _CacheMiss:
            pass
        slot = self._slot
        if not await take_slot(slot):
            raise busy
        try:
            task = asyncio.ensure_future(
                asyncio.to_thread(self._make_view, owner, row, max_bytes)
            )
        except BaseException:
            slot.release()
            raise
        # The sandboxed work cannot be interrupted, so a cancelled caller leaves the slot
        # held until that work has finished.
        task.add_done_callback(lambda _: slot.release())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_retrieve)
            raise

    async def _mark(self, owner, file_id, state, keep, **fields):
        """Set a row's state unless it is in ``keep``; return the effective state."""
        if not isinstance(owner, UUID) or not isinstance(file_id, UUID):
            raise HarnessIndexError("index_input_invalid")
        current = await self.journal.get(owner, file_id)
        if current is not None and current.get("state") in keep:
            return current["state"]
        binding = self._binding()
        journal = self.journal
        own = (
            journal.suffix is not None
            and f"{owner}:{file_id}{journal.suffix}" in journal.store._rows
        )
        if binding is not None and not own:
            # The first row of this binding (no row yet, or only a legacy row that records
            # no binding and is seen through every binding) starts afresh and records the
            # binding: on disk (a bare key of journal.json) it never reads as a legacy
            # row, and the legacy row it does not copy stays for the other bindings.
            row = {**binding, "namespace_id": str(self.namespace_id)}
        else:
            row = dict(current or {})
        row.update(
            key=f"{owner}:{file_id}",
            owner_id=str(owner),
            file_id=str(file_id),
            state=state,
            updated_at=_now(),
            **fields,
        )
        await self.journal.put(row, replace=True)
        return state

    async def mark_queued(self, owner, file_id):
        """Record that a background job will index this file (idempotent, ADR-209 §10.1).

        A row that is already queued, being indexed or active keeps its state, so a repeated
        upload of the same file never hides a finished index.
        """
        return await self._mark(
            owner, file_id, "queued", {"queued", "indexing", "active"}
        )

    async def mark_deferred(self, owner, file_id):
        """Record that background indexing gave up for now (retried later, or "Thử lại")."""
        return await self._mark(
            owner, file_id, "deferred", {"indexing", "active", "failed"}
        )

    async def mark_failed(self, owner, file_id, code):
        """Record a background job refused before embedding (finite code, no text)."""
        return await self._mark(
            owner, file_id, "failed", {"indexing", "active", "failed"}, error=code
        )

    async def index(self, owner, file_id, *, wait=True, cancellable=False):
        """Index one owned file; with ``cancellable`` a cancellation stops the embedding.

        The default path shields the embedding, so a cancelled caller still waits for it.
        With ``cancellable=True`` (background jobs) a cancellation cancels the running job,
        waits until its journal row says ``cancelled`` and re-raises. While an embedding of
        the same file runs, a second call joins it instead of embedding again.
        """
        if self._closing:
            raise HarnessIndexError("index_unavailable", 503)
        if not isinstance(owner, UUID) or not isinstance(file_id, UUID):
            raise HarnessIndexError("index_input_invalid")
        if not self.ready:
            raise HarnessIndexError("index_not_ready", 503)
        async with self._lock:
            row = self._source(owner, file_id)
            running = self._inflight.get(f"{owner}:{file_id}")
            if running is not None and not running.done():
                current = await self.journal.get(owner, file_id)
            else:
                running = None
                queued, task, plan = await self._start(owner, file_id, row)
        if running is not None:
            return current if not wait else await self._join(running, owner, file_id)
        if task is None:
            # An active row of the same generation was reused.
            return queued
        if not wait:
            return queued
        if cancellable:
            try:
                return await task
            except asyncio.CancelledError:
                if not task.done():
                    task.cancel()
                # The job writes its cancelled row before it ends; wait() never raises.
                await asyncio.wait({task})
                raise
            finally:
                self._tasks.pop(plan.job_id, None)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.shield(task)
            raise
        finally:
            self._tasks.pop(plan.job_id, None)

    async def _join(self, task, owner, file_id):
        """Wait for an embedding another call started, without owning or cancelling it.

        A cancelled caller stops waiting and the embedding goes on. When the embedding
        itself was cancelled (its background job was preempted), the current row is returned.
        """
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            this = asyncio.current_task()
            if task.cancelled() and (this is None or not this.cancelling()):
                return await self.journal.get(owner, file_id)
            raise

    async def _start(self, owner, file_id, row):
        """Plan one file under ``self._lock`` and start its embedding task.

        Returns (row, None, None) when an active row of the same generation is reused, else
        (queued row, task, plan).
        """
        binding = self._binding()
        existing = await self.journal.get(owner, file_id)
        if getattr(self.store, "pages", None) is not None:
            pages = await asyncio.to_thread(self._pages_to_index, owner, row)
            if pages is not None:
                row = {**row, "pages": pages}
        sized = self._sized(owner, file_id, existing, row, binding)
        for size in self._ladder(sized, row, binding):
            try:
                view, plan = await self._plan(owner, row, size)
            except HarnessIndexError as error:
                # A smaller size can pass build_chunks' MAX_CHUNKS on a long document;
                # the larger sizes already did not fit, so the ladder ends here.
                if error.code != "chunk_limits_exceeded" or size == DEFAULT_CHUNK_BYTES:
                    raise
                await self._refuse(
                    owner, file_id, row, binding, "index_chunk_limit", 413
                )
            # The generation digests the collection name, the model fingerprint and the
            # chunk size, so an active row is reused only when its points were written to
            # the current collection with these chunks; no preflight is needed then.
            if (
                existing
                and existing.get("source_sha256") == row["actual_sha256"]
                and existing.get("state") == "active"
                and existing.get("generation") == plan.generation
            ):
                if row_binding(existing) != binding:
                    existing = {**existing, **binding}
                    await self.journal.put(existing)
                return existing, None, None
            if await self._fits(plan):
                break
            LOGGER.info(
                "harness_index_chunk_size_too_large file_id=%s max_bytes=%d",
                file_id,
                size,
            )
        else:
            await self._refuse(owner, file_id, row, binding, "index_token_limit", 422)
        if size != DEFAULT_CHUNK_BYTES:
            LOGGER.info(
                "harness_index_chunk_size file_id=%s max_bytes=%d", file_id, size
            )
        queued = {
            "key": f"{owner}:{file_id}",
            "owner_id": str(owner),
            "file_id": str(file_id),
            "namespace_id": str(self.namespace_id),
            **binding,
            "source_sha256": row["actual_sha256"],
            "generation": plan.generation,
            "job_id": str(plan.job_id),
            "state": "queued",
            "updated_at": _now(),
            "chunks": len(plan.points),
            "chunk_max_bytes": size,
        }
        if "pages" in row:
            queued["pages"] = {**row["pages"], "max_bytes": size}
            # See chunk_bytes: a release without saved pages must skip this row.
            queued["chunk_max_bytes"] = 0
        if getattr(view, "truncated", False):
            # The source text passed MAX_INDEX_TEXT_BYTES; only its start is searchable.
            queued["text_truncated"] = True
        await self.journal.put(queued, replace=True)
        task = asyncio.create_task(self._run(plan, row, queued))
        key = queued["key"]
        self._inflight[key] = task
        task.add_done_callback(
            lambda done, key=key: (
                self._inflight.pop(key, None)
                if self._inflight.get(key) is done
                else None
            )
        )
        self._tasks[plan.job_id] = task
        return queued, task, plan

    def _sized(self, owner, file_id, existing, row, binding):
        """The row whose chunk size index() starts from (see _ladder): this binding's row
        when it records a usable size, else the row of another binding updated last that
        does. The same source, model and chunker give the same token counts, so a new
        collection starts at the size the old one reached, also when a job's queued mark
        (which records no size) is this binding's only row."""
        others = sorted(self._other_rows(owner, file_id), key=_updated, reverse=True)
        for candidate in (existing, *others):
            if _recorded_size(candidate, row, binding) is not None:
                return candidate
        return existing

    def _ladder(self, existing, row, binding):
        """Return the chunk sizes to try, starting at the size this source was indexed with.

        A row for the same source bytes, model and chunker keeps its recorded size, so
        re-indexing (for example after a rebind) rebuilds the same chunks without stepping
        down again.
        """
        size = _recorded_size(existing, row, binding)
        start = 0 if size is None else CHUNK_BYTES_LADDER.index(size)
        return CHUNK_BYTES_LADDER[start:]

    async def _plan(self, owner, row, size):
        """Build the chunk view and the ingestion plan for one chunk size."""
        try:
            view = await self._view(
                owner, row, HarnessIndexError("index_busy", 429), max_bytes=size
            )
            # plan_ingestion rechecks owner, namespace, digest, chunk and model fences.
            plan = plan_ingestion(row, owner, self.namespace_id, view, self.selection)
        except StoragePolicyError as error:
            # build_chunks (chunk_limits_exceeded) and plan_ingestion refuse with these.
            raise HarnessIndexError(error.code, error.status_code) from None
        return view, plan

    async def _fits(self, plan):
        """Count every passage with the exact tokenizer; False when one is over the limit.

        The counter is awaited on the event loop, so a cancelled index() (a preempted
        background job) stops it and its shared admission is free when index() returns.
        """
        if self._preflight is None:
            return True
        try:
            await self._preflight(plan)
        except StoragePolicyError as error:
            if error.code == "ingestion_token_limit":
                return False
            if error.code == "ingestion_token_busy":
                raise HarnessIndexError("index_busy", 429) from None
            if error.code in PREFLIGHT_FAULTS:
                raise HarnessIndexError("index_token_preflight_failed", 503) from None
            raise HarnessIndexError(error.code, error.status_code) from None
        except Exception:
            LOGGER.warning(
                "harness_index_token_preflight_error file_id=%s", plan.file_id
            )
            raise HarnessIndexError("index_token_preflight_failed", 503) from None
        return True

    async def _refuse(self, owner, file_id, row, binding, code, status):
        """Record that no chunk size can be indexed, then refuse (finite code, no text)."""
        LOGGER.warning("harness_index_refused file_id=%s code=%s", file_id, code)
        await self.journal.put(
            {
                "key": f"{owner}:{file_id}",
                "owner_id": str(owner),
                "file_id": str(file_id),
                "namespace_id": str(self.namespace_id),
                **binding,
                "source_sha256": row["actual_sha256"],
                "state": "failed",
                "error": code,
                "updated_at": _now(),
            },
            replace=True,
        )
        raise HarnessIndexError(code, status)

    async def _run(self, plan, row, record):
        # The indexing, cancelled and failed writes carry this job's id, so a run that a
        # later plan of the same file superseded never overwrites that plan's row. A record
        # without a job id (older callers) writes unguarded, as before.
        job_id = record.get("job_id")
        record = {**record, "state": "indexing", "updated_at": _now()}
        await self.journal.put(record, job_id=job_id)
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
                {**record, "state": "cancelled", "updated_at": _now()}, job_id=job_id
            )
            raise
        except HarnessIndexError:
            await self.journal.put(
                {**record, "state": "failed", "updated_at": _now()}, job_id=job_id
            )
            raise
        except Exception as error:
            await self.journal.put(
                {
                    **record,
                    "state": "failed",
                    "error": "index_failed",
                    "updated_at": _now(),
                },
                job_id=job_id,
            )
            raise HarnessIndexError("index_failed", 503) from error

    async def get_status(self, owner, file_id):
        row = await self.journal.get(owner, file_id)
        if row:
            return self._effective(row)
        return self._rebound(owner, file_id) or {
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
