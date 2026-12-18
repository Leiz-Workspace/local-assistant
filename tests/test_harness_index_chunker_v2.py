"""The harness index with structured-chunks-v2 (ADR-221 PR 5b): a binding of its own."""

import copy
import json

import pytest

from src.application.services.document_chunks import MAX_SOURCE_BYTES
from src.application.services.document_chunks_v2 import CHUNKER_V2
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
    passage_edges,
)
from src.application.services.ingestion_contract import plan_ingestion
from tests.test_harness_index_binding_journal import (
    FILE,
    OWNER,
    V1,
    V2,
    Collection,
    Encoder,
    Library,
    retrieval_for,
    search,
    v2_contract,  # noqa: F401 - checks `_v2` selections against the pinned contract
)

NOTE = (
    "# Sao lưu\n"
    + "Sao lưu postgres mỗi đêm bằng pg_dump vào ổ dự phòng. " * 30
    + "\n\n## Khôi phục\n"
    + "Khôi phục bằng pg_restore sau khi dừng dịch vụ ghi. " * 30
).encode()


def service(tmp_path, files, chunker, journal_store=None, selection=V1):
    return HarnessIndexService(
        Library(files),
        tmp_path / "state",
        selection=selection,
        encoder=Encoder(),
        vectors=Collection(),
        namespace_id=OWNER,
        journal_store=journal_store,
        chunker=chunker,
    )


def test_an_unknown_chunker_is_refused(tmp_path):
    with pytest.raises(ValueError):
        service(tmp_path, {FILE: NOTE}, "structured-chunks-v9")


@pytest.mark.asyncio
async def test_v2_indexes_under_its_own_binding_beside_v1(tmp_path):
    v1 = service(tmp_path, {FILE: NOTE}, "structured-chunks-v1")
    v2 = service(tmp_path, {FILE: NOTE}, CHUNKER_V2, v1.journal_store, V2)
    first = await v1.index(OWNER, FILE)
    second = await v2.index(OWNER, FILE)
    assert first["state"] == second["state"] == "active"
    assert first["chunker"] == "structured-chunks-v1"
    assert second["chunker"] == CHUNKER_V2
    assert first["generation"] != second["generation"]
    # The v1 row is untouched (PR 5a): each chunker keeps its own row of the file.
    assert await v1.journal.get(OWNER, FILE) == first
    assert await v2.journal.get(OWNER, FILE) == second

    old = await search(retrieval_for(v1, v1.vectors))
    new = await search(retrieval_for(v2, v2.vectors))
    assert old and new
    assert all("meta" not in hit for hit in old)
    assert {hit["meta"]["heading"] for hit in new} <= {"Sao lưu", "Khôi phục"}
    assert {hit["chunk_id"] for hit in old}.isdisjoint(hit["chunk_id"] for hit in new)
    await v1.close()
    await v2.close()


def test_a_v2_view_plans_with_its_chunker_and_overlapping_text(tmp_path):
    v2 = service(tmp_path, {FILE: NOTE}, CHUNKER_V2, selection=V2)
    source = v2._source(OWNER, FILE)
    view = v2._make_view(OWNER, source, 512)
    assert view["chunker"] == CHUNKER_V2 and len(view.meta) == len(view["chunks"])
    plan = plan_ingestion(source, OWNER, OWNER, view, V2)
    assert {
        json.loads(point.payload_json)["chunker_version"] for point in plan.points
    } == {CHUNKER_V2}
    ranges = [(c["spans"][0]["start"], c["spans"][0]["end"]) for c in view["chunks"]]
    assert any(nxt < end for (_, end), (nxt, _) in zip(ranges, ranges[1:]))
    for index in range(len(view["chunks"])):
        passage_edges(view["chunks"], index)
    # A view naming another chunker, or v2 chunks under the v1 name, is refused.
    for chunker in ("structured-chunks-v9", "structured-chunks-v1"):
        foreign = copy.deepcopy(dict(view))
        foreign["chunker"] = chunker
        with pytest.raises(StoragePolicyError) as error:
            plan_ingestion(source, OWNER, OWNER, foreign, V2)
        assert error.value.code == "ingestion_input_invalid"


def test_a_near_limit_source_passes_with_overlap_under_v2_only(tmp_path):
    body = ("Một câu đủ dài để lấp đầy văn bản lớn của tệp ghi chú. " * 17_000)[
        : MAX_SOURCE_BYTES - 50_000
    ]
    data = body.encode()[: MAX_SOURCE_BYTES - 50_000].decode("utf-8", "ignore").encode()
    v2 = service(tmp_path, {FILE: data}, CHUNKER_V2, selection=V2)
    source = v2._source(OWNER, FILE)
    view = v2._make_view(OWNER, source, 8192)
    total = sum(len(chunk["text"].encode()) for chunk in view["chunks"])
    assert total > MAX_SOURCE_BYTES
    plan_ingestion(source, OWNER, OWNER, view, V2)


def test_v2_is_refused_on_the_live_v1_collection(tmp_path):
    v1 = service(tmp_path, {FILE: NOTE}, "structured-chunks-v1")
    for store in (None, v1.journal_store):
        with pytest.raises(ValueError) as error:
            service(tmp_path, {FILE: NOTE}, CHUNKER_V2, store)
        assert str(error.value) == "chunker_collection"
    assert not (tmp_path / "state" / "index" / "journal-bindings.json").exists()


@pytest.mark.asyncio
async def test_a_chunker_changed_later_still_never_writes_into_v1(tmp_path):
    v1 = service(tmp_path, {FILE: NOTE}, "structured-chunks-v1")
    other = service(tmp_path, {FILE: NOTE}, "structured-chunks-v1", v1.journal_store)
    other.chunker = CHUNKER_V2
    for call in (
        other.index(OWNER, FILE),
        other.mark_queued(OWNER, FILE),
        other.mark_deferred(OWNER, FILE),
        other.mark_failed(OWNER, FILE, "index_busy"),
    ):
        with pytest.raises(HarnessIndexError) as error:
            await call
        assert error.value.code == "index_binding_conflict"
    assert (await v1.get_status(OWNER, FILE))["state"] == "unindexed"
    assert v1.journal_store._rows == {} and other.vectors.points == []
    await v1.close()
    await other.close()
