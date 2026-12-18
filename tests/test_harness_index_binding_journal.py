"""Journal rows per (owner, file, binding): ADR-221 §7.2, PR 5a.

Indexing a file under a second binding (a `_v2` collection) must leave the row that search
under the first binding relies on, so `_v1` keeps answering for that file. Fakes only: no
Qdrant, no Qwen and no owner data. The D22 model contract still pins the `_v1` collection
name (PR 5c extends it), so the `v2_contract` fixture lets a `_v2` name through.
"""

import asyncio
import copy
import hashlib
import io
import json
from uuid import UUID

import pytest

from src.application.services import ingestion_contract
from src.application.services.document_chunks import CHUNK_VERSION
from src.application.services.harness_index import (
    BINDING_SEPARATOR,
    HarnessIndexError,
    HarnessIndexService,
    HarnessRetrievalService,
    IngestionJournal,
    binding_id,
    bind_rows,
    row_binding,
)
from tests.test_harness_index_chunk_ladder import (
    DENSE,
    FITTING,
    SELECTION,
    Encoder,
    Preflight,
    Store,
)

OWNER = UUID("00000000-0000-0000-0000-000000000001")
OTHER = UUID("00000000-0000-0000-0000-000000000002")
FILE = UUID(int=0x51)
SECOND = UUID(int=0x52)
V1 = SELECTION
V2 = copy.deepcopy(SELECTION)
V2["collection"]["collection_name"] = SELECTION["collection"]["collection_name"] + "_v2"


@pytest.fixture(autouse=True)
def v2_contract(monkeypatch):
    """Check a `_v2` selection against the pinned contract under its `_v1` name."""
    real = ingestion_contract._model_contract

    def contract(selection):
        name = selection["collection"]["collection_name"]
        if name.endswith("_v1_v2"):
            selection = copy.deepcopy(selection)
            selection["collection"]["collection_name"] = name[: -len("_v2")]
        return real(selection)

    monkeypatch.setattr(ingestion_contract, "_model_contract", contract)


def binding_of(selection):
    collection = selection["collection"]
    return {
        "collection_name": collection["collection_name"],
        "model_fingerprint": collection["model_fingerprint"],
        "chunker": CHUNK_VERSION,
    }


def key_of(owner, file_id, selection):
    return f"{owner}:{file_id}{BINDING_SEPARATOR}{binding_id(binding_of(selection))}"


class Library:
    """Fixed-id markdown files by id, so chunk ids are reproducible across runs."""

    def __init__(self, files):
        self.files = files

    def owned(self, owner, kind, file_id):
        data = self.files[file_id]
        return {"name": "ghi-chu.md", "sha256": hashlib.sha256(data).hexdigest()}

    def open(self, owner, file_id, kind):
        return None, io.BytesIO(self.files[file_id])


class Collection:
    """A fake collection: upsert and activate record points, search returns all of them."""

    def __init__(self):
        self.points = []

    async def upsert(self, plan, batch):
        return None

    async def activate(self, plan, batch):
        self.points = [
            point for point in self.points if point["file_id"] != str(plan.file_id)
        ] + [
            {
                "file_id": str(plan.file_id),
                "source_sha256": plan.source_sha256,
                "index_generation": plan.generation,
                "chunk_id": point.chunk_id,
            }
            for point in plan.points
        ]
        return [point.point_id for point in plan.points]

    async def search(self, owner, namespace, vector, *, top_k, file_ids):
        return [
            {"score": 0.9, "payload": dict(point)}
            for point in self.points
            if file_ids is None or UUID(point["file_id"]) in set(file_ids)
        ][:top_k]


def services(tmp_path, files=None, preflight=None):
    """A `_v1` service and a `_v2` service sharing one journal store, as PR 5c will."""
    store = Library(files or {FILE: FITTING})
    v1_vectors, v2_vectors = Collection(), Collection()
    v1 = HarnessIndexService(
        store,
        tmp_path / "state",
        selection=V1,
        encoder=Encoder(),
        vectors=v1_vectors,
        namespace_id=OWNER,
        preflight=preflight,
    )
    v2 = HarnessIndexService(
        store,
        tmp_path / "state",
        selection=V2,
        encoder=Encoder(),
        vectors=v2_vectors,
        namespace_id=OWNER,
        preflight=preflight,
        journal_store=v1.journal_store,
    )
    return v1, v2, v1_vectors, v2_vectors


def retrieval_for(service, collection):
    retrieval = HarnessRetrievalService.__new__(HarnessRetrievalService)
    retrieval.index, retrieval.closing = service, False
    retrieval._admission = asyncio.Lock()

    class QueryEncoder:
        async def encode(self, query):
            return [0.0]

    retrieval.encoder, retrieval.vectors = QueryEncoder(), collection
    return retrieval


async def search(retrieval, file_ids=None):
    async with retrieval.operation(OWNER, "sao lưu postgres", file_ids=file_ids) as (
        result,
        _,
    ):
        return result["hits"]


def stored(tmp_path):
    """journal.json: the primary binding's rows, one per file, at bare keys."""
    return json.loads((tmp_path / "state" / "index" / "journal.json").read_text())


def other_bindings(tmp_path):
    """journal-bindings.json: rows of the other bindings, or None when never written."""
    path = tmp_path / "state" / "index" / "journal-bindings.json"
    return json.loads(path.read_text()) if path.exists() else None


@pytest.mark.asyncio
async def test_v1_still_answers_after_the_file_is_indexed_into_v2(tmp_path):
    v1, v2, v1_vectors, v2_vectors = services(tmp_path)
    first = await v1.index(OWNER, FILE)
    assert first["state"] == "active"
    before = await search(retrieval_for(v1, v1_vectors))
    assert before and {hit["file_id"] for hit in before} == {str(FILE)}

    second = await v2.index(OWNER, FILE)
    assert second["state"] == "active"
    assert second["generation"] != first["generation"]

    # The `_v1` row is untouched and `_v1` search still returns the file's chunks.
    assert await v1.journal.get(OWNER, FILE) == first
    assert await search(retrieval_for(v1, v1_vectors)) == before
    assert await search(retrieval_for(v2, v2_vectors))
    assert v1.active_ids(OWNER, [FILE]) == (FILE,)
    assert v2.active_ids(OWNER, [FILE]) == (FILE,)

    # On disk the primary (`_v1`) row keeps the format of releases before PR 5a; the
    # `_v2` row lives in journal-bindings.json.
    main, extra = stored(tmp_path), other_bindings(tmp_path)
    assert main == {f"{OWNER}:{FILE}": first}
    assert extra == {key_of(OWNER, FILE, V2): second}
    assert row_binding(first) == binding_of(V1)
    assert row_binding(second) == binding_of(V2)
    for row in (first, second):
        assert row["key"] == f"{OWNER}:{FILE}" and row["chunker"] == CHUNK_VERSION

    # Re-indexing under `_v1` reuses its points: no second embedding, no new row.
    assert await v1.index(OWNER, FILE) == first
    assert len(v1.encoder.plans) == 1
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_v2_run_that_fails_or_is_cancelled_leaves_the_v1_row(tmp_path):
    v1, v2, v1_vectors, _ = services(tmp_path)
    first = await v1.index(OWNER, FILE)

    class Broken:
        async def encode(self, plan):
            raise RuntimeError("encoder down")

    v2.encoder = Broken()
    with pytest.raises(Exception):
        await v2.index(OWNER, FILE)
    assert (await v2.journal.get(OWNER, FILE))["state"] == "failed"
    assert await v1.journal.get(OWNER, FILE) == first
    assert await search(retrieval_for(v1, v1_vectors))

    started = asyncio.Event()

    class Slow:
        async def encode(self, plan):
            started.set()
            await asyncio.sleep(30)

    v2.encoder = Slow()
    task = asyncio.create_task(v2.index(OWNER, FILE, cancellable=True))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await v2.journal.get(OWNER, FILE))["state"] == "cancelled"
    assert await v1.journal.get(OWNER, FILE) == first
    assert v1.active_ids(OWNER, [FILE]) == (FILE,)
    assert v2.active_ids(OWNER, [FILE]) == ()
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_marks_and_retries_stay_inside_their_binding(tmp_path):
    v1, v2, _, _ = services(tmp_path, {FILE: FITTING, SECOND: FITTING + b"\n2"})
    await v1.index(OWNER, FILE)
    assert await v2.mark_queued(OWNER, FILE) == "queued"
    assert await v2.mark_failed(OWNER, SECOND, "index_busy") == "failed"
    assert (await v1.journal.get(OWNER, FILE))["state"] == "active"
    assert await v1.journal.get(OWNER, SECOND) is None
    # `_v1` has no row of SECOND: the `_v2` failure is reported as it was before PR 5a
    # (the file's only row), so either binding's sweep may retry it into its own binding.
    failed = (OWNER, SECOND, {"state": "failed", "error": "index_busy"})
    assert v1.retry_candidates() == [failed]
    assert v2.retry_candidates() == [failed]
    v1_status, v2_status = v1.status(OWNER), v2.status(OWNER)
    assert (v1_status["active"], v1_status["failed"]) == (1, 1)
    assert v1_status["owner_items"] == 2
    assert (v2_status["queued"], v2_status["failed"], v2_status["owner_items"]) == (
        1,
        1,
        2,
    )
    # A file indexed in `_v1` only is reported stale by `_v2`, never active.
    await v1.index(OWNER, SECOND)
    assert (await v2.get_status(OWNER, SECOND))["state"] == "failed"
    third = UUID(int=0x53)
    v1.store.files[third] = FITTING + b"\n3"
    await v1.index(OWNER, third)
    rebound = await v2.get_status(OWNER, third)
    assert rebound["state"] == "stale"
    assert rebound["stale_reason"] == "namespace_rebound"
    assert v2.active_ids(OWNER, [third]) == ()
    assert v2.status(OWNER)["stale"] == 1
    assert (await v1.get_status(OWNER, third))["state"] == "active"
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_new_binding_starts_at_the_chunk_size_the_old_one_reached(tmp_path):
    preflight = Preflight(limit=1600)
    v1, v2, _, _ = services(tmp_path, {FILE: DENSE}, preflight)
    row = await v1.index(OWNER, FILE)
    assert row["chunk_max_bytes"] == 1536 and preflight.sizes == [2048, 1536]
    preflight.sizes.clear()
    second = await v2.index(OWNER, FILE)
    assert second["chunk_max_bytes"] == 1536 and preflight.sizes == [1536]
    await v1.close()
    await v2.close()


def legacy_row(selection=V1, **fields):
    collection = selection["collection"]
    return {
        "key": f"{OWNER}:{FILE}",
        "owner_id": str(OWNER),
        "file_id": str(FILE),
        "namespace_id": str(OWNER),
        "collection_name": collection["collection_name"],
        "model_fingerprint": collection["model_fingerprint"],
        "source_sha256": hashlib.sha256(FITTING).hexdigest(),
        "generation": "g-old",
        "job_id": "j-old",
        "state": "active",
        "updated_at": "2026-12-01T00:00:00.000000+00:00",
        "chunks": 2,
        "chunk_max_bytes": 2048,
        **fields,
    }


def write_journal(tmp_path, rows):
    path = tmp_path / "state" / "index" / "journal.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows))


@pytest.mark.asyncio
async def test_rows_of_the_old_shape_are_read_under_their_binding(tmp_path):
    # The live journal shape: one bare "owner:file" key per file, binding recorded, no chunker.
    row = legacy_row()
    write_journal(tmp_path, {row["key"]: row})
    v1, v2, _, _ = services(tmp_path)
    assert await v1.journal.get(OWNER, FILE) == row
    assert (await v1.get_status(OWNER, FILE))["state"] == "active"
    assert v1.active_ids(OWNER, [FILE]) == (FILE,)
    assert v1.status(OWNER)["active"] == 1 and v1.status(OWNER)["stale"] == 0
    assert await v2.journal.get(OWNER, FILE) is None
    assert v2.active_ids(OWNER, [FILE]) == ()
    # A write keeps the format: one bare row per file, no journal-bindings.json.
    await v1.mark_queued(OWNER, SECOND)
    after = stored(tmp_path)
    assert set(after) == {row["key"], f"{OWNER}:{SECOND}"}
    assert after[row["key"]] == row
    queued = after[f"{OWNER}:{SECOND}"]
    assert row_binding(queued) == binding_of(V1) and queued["state"] == "queued"
    assert other_bindings(tmp_path) is None
    await v1.close()
    await v2.close()


def test_bind_rows_keeps_the_later_row_when_both_shapes_exist():
    old = legacy_row(updated_at="2026-12-01T00:00:00.000000+00:00", state="failed")
    new = legacy_row(updated_at="2026-12-02T00:00:00.000000+00:00")
    target = key_of(OWNER, FILE, V1)
    # journal.json (bare keys) and journal-bindings.json (bound keys) merge by binding.
    rows, bound = bind_rows({old["key"]: old}, {target: new})
    assert rows == {target: new} and bound == 1
    # A row an older release wrote after a rollback is newer and wins.
    rows, bound = bind_rows({old["key"]: new}, {target: old})
    assert rows == {target: new} and bound == 1
    rows, bound = bind_rows({old["key"]: old})
    assert rows == {target: old} and bound == 1
    unbound = {k: v for k, v in old.items() if k not in ("collection_name",)}
    rows, bound = bind_rows({old["key"]: unbound})
    assert rows == {old["key"]: unbound} and bound == 0
    # A bare row displaced to journal-bindings.json comes back under its bare key.
    rows, bound = bind_rows({old["key"]: old}, {old["key"]: unbound})
    assert rows == {target: old, old["key"]: unbound} and bound == 1
    assert row_binding(unbound) is None
    assert row_binding(old) == binding_of(V1)
    assert row_binding({**old, "chunker": 3}) is None


@pytest.mark.asyncio
async def test_an_unbound_row_is_reused_once_and_then_belongs_to_its_binding(tmp_path):
    v1, _, _, _ = services(tmp_path)
    first = await v1.index(OWNER, FILE)
    await v1.close()
    # Rewrite the row as a row written before rows recorded their binding.
    unbound = {
        k: v
        for k, v in first.items()
        if k not in ("collection_name", "model_fingerprint", "chunker")
    }
    write_journal(tmp_path, {unbound["key"]: unbound})
    v1, v2, _, _ = services(tmp_path)
    # Seen through every binding until proven; reported binding_unverified.
    assert (await v1.get_status(OWNER, FILE))["stale_reason"] == "binding_unverified"
    assert (await v2.get_status(OWNER, FILE))["stale_reason"] == "binding_unverified"
    reused = await v1.index(OWNER, FILE)
    assert reused["state"] == "active" and v1.encoder.plans == []
    assert row_binding(reused) == binding_of(V1)
    # The same generation proved the row was `_v1`'s: it now records its binding.
    assert stored(tmp_path) == {unbound["key"]: reused}
    assert other_bindings(tmp_path) is None
    assert await v2.journal.get(OWNER, FILE) is None
    assert (await v2.get_status(OWNER, FILE))["state"] == "stale"
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_an_unbound_row_of_another_generation_is_kept_for_the_other_binding(
    tmp_path,
):
    unbound = {
        k: v
        for k, v in legacy_row().items()
        if k not in ("collection_name", "model_fingerprint")
    }
    write_journal(tmp_path, {unbound["key"]: unbound})
    v1, v2, _, _ = services(tmp_path)
    # `_v2` cannot prove the row is its own (the generation differs): it embeds and keeps it.
    row = await v2.index(OWNER, FILE)
    assert row["state"] == "active"
    assert stored(tmp_path) == {unbound["key"]: unbound}
    assert other_bindings(tmp_path) == {key_of(OWNER, FILE, V2): row}
    assert await v1.journal.get(OWNER, FILE) == unbound
    # The primary then writes its own row: the unbound row moves to
    # journal-bindings.json under its bare key and stays visible to `_v2`'s view.
    own = await v1.index(OWNER, FILE)
    assert own["state"] == "active" and own["generation"] != unbound["generation"]
    assert stored(tmp_path) == {unbound["key"]: own}
    assert other_bindings(tmp_path)[unbound["key"]] == unbound
    v1b, v2b, _, _ = services(tmp_path)
    assert await v1b.journal.get(OWNER, FILE) == own
    assert await v2b.journal.get(OWNER, FILE) == row
    assert v1b.journal_store._rows[unbound["key"]] == unbound
    await v1b.close()
    await v2b.close()
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_owners_never_see_each_others_rows(tmp_path):
    v1, _, _, _ = services(tmp_path)
    await v1.index(OWNER, FILE)
    assert await v1.journal.get(OTHER, FILE) is None
    assert (await v1.get_status(OTHER, FILE))["state"] == "unindexed"
    assert v1.status(OTHER)["owner_items"] == 0
    assert v1.active_ids(OTHER, [FILE]) == ()
    await v1.close()


def test_a_service_without_a_selection_sees_unbound_rows_and_reports_the_latest(
    tmp_path,
):
    bound = legacy_row()
    write_journal(tmp_path, {bound["key"]: bound})
    service = HarnessIndexService(
        Store(FITTING), tmp_path / "state", namespace_id=OWNER
    )
    assert service.journal.binding is None
    assert service.journal._rows == {}
    status = asyncio.run(service.get_status(OWNER, FILE))
    assert status == bound
    assert service.status(OWNER)["owner_items"] == 1


@pytest.mark.asyncio
async def test_journal_store_put_keeps_raw_keys(tmp_path):
    journal = IngestionJournal(tmp_path)
    assert await journal.put({"key": "k", "generation": "g", "state": "queued"})
    view = journal.view(binding_of(V1))
    assert view._rows == {"k": {"key": "k", "generation": "g", "state": "queued"}}
    assert await view.put({"key": "k", "generation": "g", "state": "active"})
    assert journal._rows["k"]["state"] == "queued"
    assert journal._rows["k" + view.suffix]["state"] == "active"
    assert view._rows["k"]["state"] == "active"
    assert journal.view(binding_of(V2))._rows["k"]["state"] == "queued"


@pytest.mark.asyncio
async def test_a_rebind_still_marks_bound_rows_stale_and_the_new_binding_requeues(
    tmp_path,
):
    from scripts import provision_harness_rag as script

    v1, _, _, _ = services(tmp_path)
    await v1.index(OWNER, FILE)
    await v1.close()
    state = tmp_path / "state"
    # The operator script reads the journal file directly and keys rows by owner prefix.
    assert script.rebound_keys(script.journal_rows(state), OWNER) == [f"{OWNER}:{FILE}"]
    assert script.invalidate_journal(state, OWNER) == 1
    row = stored(tmp_path)[f"{OWNER}:{FILE}"]
    assert row["state"] == "stale" and "point_ids" not in row
    # After the rebind the app starts with the new selection: the file shows as stale
    # (the "Index cũ" chip, queued again), never as active, exactly like before PR 5a.
    _, v2, _, _ = services(tmp_path)
    status = await v2.get_status(OWNER, FILE)
    assert (status["state"], status["stale_reason"]) == ("stale", "namespace_rebound")
    assert v2.active_ids(OWNER, [FILE]) == ()
    assert v2.status(OWNER)["stale"] == 1
    await v2.close()


def old_release_row(tmp_path, owner, file_id):
    """What a release before PR 5a reads: the row at the bare "owner:file" key."""
    return stored(tmp_path).get(f"{owner}:{file_id}")


@pytest.mark.asyncio
async def test_a_release_before_pr5a_still_reads_every_primary_row(tmp_path):
    v1, v2, _, _ = services(tmp_path, {FILE: FITTING, SECOND: FITTING + b"\n2"})
    first = await v1.index(OWNER, FILE)
    await v1.mark_failed(OWNER, SECOND, "index_busy")
    await v2.index(OWNER, FILE)
    old = old_release_row(tmp_path, OWNER, FILE)
    # The row the old release needs: active, `_v1`'s generation, binding and points.
    assert old == first and old["state"] == "active"
    assert old["collection_name"] == binding_of(V1)["collection_name"]
    assert old_release_row(tmp_path, OWNER, SECOND)["state"] == "failed"
    await v1.close()
    await v2.close()
    # A release before PR 5a then writes the bare key again (a rollback); rolling forward,
    # the later row wins for its binding.
    rows = stored(tmp_path)
    rows[f"{OWNER}:{FILE}"] = {
        **first,
        "state": "stale",
        "updated_at": "2999-01-01T00:00:00.000000+00:00",
    }
    write_journal(tmp_path, rows)
    v1, v2, _, _ = services(tmp_path)
    assert (await v1.journal.get(OWNER, FILE))["state"] == "stale"
    assert (await v2.journal.get(OWNER, FILE))["state"] == "active"
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_later_chunker_never_claims_rows_without_a_chunker(tmp_path):
    row = legacy_row()
    write_journal(tmp_path, {row["key"]: row})
    assert row_binding(row)["chunker"] == "structured-chunks-v1"
    v1 = HarnessIndexService(
        Library({FILE: FITTING}),
        tmp_path / "state",
        selection=V1,
        encoder=Encoder(),
        vectors=Collection(),
        namespace_id=OWNER,
    )
    # A later chunker on the same collection (the constructor refuses that pairing for
    # indexing; the journal semantics are what is checked here).
    v1.chunker = "structured-chunks-v2"
    assert v1._binding()["chunker"] == "structured-chunks-v2"
    assert await v1.journal.get(OWNER, FILE) is None
    assert v1.active_ids(OWNER, [FILE]) == ()
    assert (await v1.get_status(OWNER, FILE))["state"] == "stale"
    await v1.close()


@pytest.mark.asyncio
async def test_deferred_and_failed_rows_of_an_old_binding_are_still_retried(tmp_path):
    third = UUID(int=0x53)
    rows = {}
    for file_id, state, error in (
        (FILE, "active", None),
        (SECOND, "deferred", None),
        (third, "failed", "index_busy"),
    ):
        row = legacy_row(V2, key=f"{OWNER}:{file_id}", file_id=str(file_id))
        row["state"] = state
        if error:
            row["error"] = error
        rows[row["key"]] = row
    write_journal(tmp_path, rows)
    # The app restarts on another binding (`_v1` here, after a rebind).
    v1, _, _, _ = services(tmp_path)
    assert (await v1.get_status(OWNER, FILE))["state"] == "stale"
    assert (await v1.get_status(OWNER, SECOND))["state"] == "deferred"
    failed = await v1.get_status(OWNER, third)
    assert (failed["state"], failed["error"]) == ("failed", "index_busy")
    assert sorted(v1.retry_candidates()) == sorted(
        [
            (OWNER, SECOND, {"state": "deferred", "error": None}),
            (OWNER, third, {"state": "failed", "error": "index_busy"}),
        ]
    )
    status = v1.status(OWNER)
    assert (status["stale"], status["deferred"], status["failed"]) == (1, 1, 1)
    assert status["owner_items"] == 3 and status["active"] == 0
    await v1.close()


def primary_on(tmp_path, selection, files):
    """One service opening the store as the primary binding ``selection``."""
    return HarnessIndexService(
        Library(files),
        tmp_path / "state",
        selection=selection,
        encoder=Encoder(),
        vectors=Collection(),
        namespace_id=OWNER,
    )


@pytest.mark.asyncio
async def test_journal_json_keeps_one_row_per_file_and_never_doubles(tmp_path):
    rows = {}
    for number in range(200):
        file_id = UUID(int=0x1000 + number)
        row = legacy_row(key=f"{OWNER}:{file_id}", file_id=str(file_id))
        rows[row["key"]] = row
    write_journal(tmp_path, rows)
    before = len((tmp_path / "state" / "index" / "journal.json").read_bytes())
    v1, v2, _, _ = services(tmp_path)
    await v1.mark_queued(OWNER, SECOND)
    main = stored(tmp_path)
    assert len(main) == 201 and other_bindings(tmp_path) is None
    after = len((tmp_path / "state" / "index" / "journal.json").read_bytes())
    assert after - before < 1024
    # A release before PR 5a counts one row per file in status().
    assert sum(row.get("owner_id") == str(OWNER) for row in main.values()) == 201
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_primary_switch_rehomes_rows_on_the_next_write(tmp_path):
    files = {FILE: FITTING, SECOND: FITTING + b"\n2"}
    first = primary_on(tmp_path, V1, files)
    v1_row = await first.index(OWNER, FILE)
    await first.close()
    # The app runs once with `_v2` as its primary binding and indexes the file there.
    switched = primary_on(tmp_path, V2, files)
    v2_row = await switched.index(OWNER, FILE)
    await switched.close()
    assert stored(tmp_path) == {f"{OWNER}:{FILE}": v2_row}
    assert other_bindings(tmp_path) == {key_of(OWNER, FILE, V1): v1_row}
    # Back on `_v1`: a reused row is not written, but any write re-homes every row, so
    # journal.json again holds what a release before PR 5a on `_v1` needs.
    back = primary_on(tmp_path, V1, files)
    assert await back.index(OWNER, FILE) == v1_row
    await back.mark_queued(OWNER, SECOND)
    main = stored(tmp_path)
    assert main[f"{OWNER}:{FILE}"] == v1_row
    assert other_bindings(tmp_path) == {key_of(OWNER, FILE, V2): v2_row}
    await back.close()


@pytest.mark.asyncio
async def test_a_job_queued_mark_keeps_the_chunk_size_hint(tmp_path):
    preflight = Preflight(limit=1600)
    v1, v2, _, _ = services(tmp_path, {FILE: DENSE}, preflight)
    await v1.index(OWNER, FILE)
    preflight.sizes.clear()
    # IndexJobs marks the file queued (no size recorded) before it indexes it.
    assert await v2.mark_queued(OWNER, FILE) == "queued"
    row = await v2.index(OWNER, FILE, cancellable=True)
    assert row["chunk_max_bytes"] == 1536 and preflight.sizes == [1536]
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_crash_during_a_primary_switch_loses_no_row(tmp_path, monkeypatch):
    files = {FILE: FITTING, SECOND: FITTING + b"\n2"}
    first = primary_on(tmp_path, V1, files)
    await first.index(OWNER, FILE)
    await first.close()
    second = primary_on(tmp_path, V2, files)
    v2_row = await second.index(OWNER, FILE)
    await second.close()
    # Back on `_v1`, `_v1`'s row moves from journal-bindings.json into journal.json.
    # The journal.json write dies: every row must still be on disk.
    back = primary_on(tmp_path, V1, files)
    real = IngestionJournal._replace

    def dying(self, path, data):
        if path.name == "journal.json":
            raise HarnessIndexError("index_journal_unavailable", 503)
        return real(self, path, data)

    monkeypatch.setattr(IngestionJournal, "_replace", dying)
    with pytest.raises(HarnessIndexError):
        await back.mark_queued(OWNER, SECOND)
    monkeypatch.setattr(IngestionJournal, "_replace", real)
    await back.close()
    again_v1 = primary_on(tmp_path, V1, files)
    assert (await again_v1.journal.get(OWNER, FILE))["state"] == "active"
    again_v2 = HarnessIndexService(
        Library(files),
        tmp_path / "state",
        selection=V2,
        namespace_id=OWNER,
        journal_store=again_v1.journal_store,
    )
    assert await again_v2.journal.get(OWNER, FILE) == v2_row
    await again_v1.close()


@pytest.mark.asyncio
async def test_a_mark_over_a_legacy_row_records_the_binding_and_keeps_the_row(
    tmp_path,
):
    legacy = {
        k: v
        for k, v in legacy_row(state="failed", error="index_token_limit").items()
        if k not in ("collection_name", "model_fingerprint")
    }
    write_journal(tmp_path, {legacy["key"]: legacy})
    v1, v2, _, _ = services(tmp_path)
    assert await v1.mark_queued(OWNER, FILE) == "queued"
    queued = await v1.journal.get(OWNER, FILE)
    assert row_binding(queued) == binding_of(V1)
    assert "generation" not in queued and "error" not in queued
    assert await v2.journal.get(OWNER, FILE) == legacy
    await v1.close()
    await v2.close()
    # The round trip through disk keeps both rows apart (the restart defers the queued
    # row, as for any job left queued).
    v1, v2, _, _ = services(tmp_path)
    reloaded = await v1.journal.get(OWNER, FILE)
    assert reloaded["state"] == "deferred"
    assert {k: v for k, v in reloaded.items() if k not in ("state", "updated_at")} == {
        k: v for k, v in queued.items() if k not in ("state", "updated_at")
    }
    assert await v2.journal.get(OWNER, FILE) == legacy
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_without_a_primary_journal_json_keeps_the_newest_row(tmp_path):
    journal = IngestionJournal(tmp_path / "state")
    old = legacy_row(updated_at="2026-12-01T00:00:00.000000+00:00")
    new = legacy_row(V2, updated_at="2026-12-09T00:00:00.000000+00:00")
    assert await journal.view(binding_of(V1)).put(old, replace=True)
    assert await journal.view(binding_of(V2)).put(new, replace=True)
    assert stored(tmp_path) == {old["key"]: new}
    assert other_bindings(tmp_path) == {key_of(OWNER, FILE, V1): old}
    reloaded = IngestionJournal(tmp_path / "state")
    assert await reloaded.view(binding_of(V1)).get(OWNER, FILE) == old
    assert await reloaded.view(binding_of(V2)).get(OWNER, FILE) == new


@pytest.mark.asyncio
async def test_a_primary_switch_of_a_large_journal_still_writes(tmp_path, monkeypatch):
    from src.application.services import harness_index

    # Shrink the bound so both files together pass it while each final file fits.
    monkeypatch.setattr(harness_index, "MAX_JOURNAL_BYTES", 40_000)
    journal = IngestionJournal(tmp_path / "state", primary=binding_of(V1))
    for number in range(40):
        file_id = UUID(int=0x2000 + number)
        for selection in (V1, V2):
            row = legacy_row(
                selection,
                key=f"{OWNER}:{file_id}",
                file_id=str(file_id),
                point_ids=[str(UUID(int=n)) for n in range(4)],
            )
            assert await journal.view(binding_of(selection)).put(row, replace=True)
    main = (tmp_path / "state" / "index" / "journal.json").stat().st_size
    extra = (tmp_path / "state" / "index" / "journal-bindings.json").stat().st_size
    assert main <= 40_000 and extra <= 40_000 and main + extra > 40_000
    switched = IngestionJournal(tmp_path / "state", primary=binding_of(V2))
    view = switched.view(binding_of(V2))
    row = await view.get(OWNER, UUID(int=0x2000))
    assert await view.put({**row, "state": "stale"}, replace=True)
    assert len(stored(tmp_path)) == 40 and len(other_bindings(tmp_path)) == 40
    assert all(
        row["collection_name"] == binding_of(V2)["collection_name"]
        for row in stored(tmp_path).values()
    )
