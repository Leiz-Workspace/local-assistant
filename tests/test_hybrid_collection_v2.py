"""The hybrid `_v2` collection (ADR-221 PR 5c): contract, adapters and fused search.

An in-memory Qdrant (tests/fake_qdrant.py) stands in for the server; vectors come from a
deterministic fake encoder. Nothing here touches Qdrant, Qwen or owner data.
"""

import asyncio
import copy
import hashlib
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from src.application.services import sparse_terms as st
from src.application.services.document_chunks import CHUNK_VERSION
from src.application.services.document_chunks_v2 import CHUNKER_V2
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
    HarnessRetrievalService,
)
from src.application.services.ingestion_contract import (
    HYBRID_CONFIG,
    hybrid_selection,
    is_hybrid,
    plan_ingestion,
    validate_model_contract,
)
from src.infrastructure.qdrant_ingestion import QdrantIngestion
from src.infrastructure.qdrant_retrieval import QdrantRetrieval
from tests.fake_qdrant import FakeQdrant

ROOT = Path(__file__).resolve().parents[1]
SELECTED = ROOT / "configs/embedding-selected.json"
V1 = json.loads(SELECTED.read_text())
V2 = hybrid_selection(V1)
OWNER = UUID("00000000-0000-0000-0000-000000000001")
OTHER = UUID("00000000-0000-0000-0000-000000000002")
BACKUP = UUID(int=0x61)
INVOICE = UUID(int=0x62)
FILES = {
    BACKUP: (
        "# Sao lưu\n\nSao lưu cơ sở dữ liệu mỗi đêm vào ổ dự phòng bằng công cụ chuẩn.\n"
        * 6
    ).encode(),
    INVOICE: (
        "# Hóa đơn\n\nMã hóa đơn HD-7731 thanh toán cho nhà cung cấp điện lực.\n" * 6
    ).encode(),
}


def embed(text):
    """A deterministic unit vector from hashed character trigrams of the text."""
    values = [0.0] * 1024
    folded = text.casefold()
    for start in range(max(1, len(folded) - 2)):
        gram = folded[start : start + 3]
        values[
            int.from_bytes(hashlib.sha256(gram.encode()).digest()[:2], "big") % 1024
        ] += 1
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return [value / norm for value in values]


class Encoder:
    async def encode(self, plan):
        from src.infrastructure.qwen_embedding import validate_encoding

        return validate_encoding(
            plan,
            dict(
                model_fingerprint=plan.model_fingerprint,
                counts=[min(512, len(point.text) // 4 + 1) for point in plan.points],
                vectors=[embed(point.text) for point in plan.points],
            ),
        )


class QueryEncoder:
    async def encode(self, query):
        return embed(query)


class Library:
    def __init__(self, files):
        self.files = files

    def owned(self, owner, kind, file_id):
        return {
            "name": "ghi-chu.md",
            "sha256": hashlib.sha256(self.files[file_id]).hexdigest(),
        }

    def open(self, owner, file_id, kind):
        return None, io.BytesIO(self.files[file_id])


def services(tmp_path, server, owner=OWNER, files=FILES):
    client = server.client()
    v1_vectors = QdrantIngestion(V1, owner, client=client)
    v2_vectors = QdrantIngestion(V2, owner, client=client)
    store = Library(files)
    v1 = HarnessIndexService(
        store,
        tmp_path / str(owner),
        selection=V1,
        encoder=Encoder(),
        vectors=v1_vectors,
        namespace_id=owner,
    )
    v2 = HarnessIndexService(
        store,
        tmp_path / str(owner),
        selection=V2,
        encoder=Encoder(),
        vectors=v2_vectors,
        namespace_id=owner,
        journal_store=v1.journal_store,
        chunker=CHUNKER_V2,
    )
    return v1, v2


def retrieval(service):
    result = HarnessRetrievalService.__new__(HarnessRetrievalService)
    result.index, result.closing = service, False
    result._admission = asyncio.Lock()
    result.encoder = QueryEncoder()
    result.vectors = QdrantRetrieval(service.vectors)
    return result


async def hits(service, query, owner=OWNER, file_ids=None):
    async with retrieval(service).operation(owner, query, file_ids=file_ids) as (
        result,
        _,
    ):
        return result["hits"]


async def ready(server, *services_):
    for service in services_:
        await service.vectors.ensure()


# Contract -------------------------------------------------------------------------------


def test_the_v2_selection_is_derived_without_changing_the_approved_file():
    before = hashlib.sha256(SELECTED.read_bytes()).hexdigest()
    derived = hybrid_selection(json.loads(SELECTED.read_text()))
    assert hashlib.sha256(SELECTED.read_bytes()).hexdigest() == before
    model = V1["collection"]["model_fingerprint"]
    collection = derived["collection"]
    assert collection["collection_name"] == f"la_chunks_{model}_v2"
    assert collection["create"]["vectors"] == V1["collection"]["create"]["vectors"]
    assert collection["create"]["sparse_vectors"] == {
        "bm25": {"index": {"on_disk": False}}
    }
    assert collection["payload_indexes"] == {
        **V1["collection"]["payload_indexes"],
        "bm25_terms": "integer",
    }
    assert collection["hybrid"]["chunker"] == CHUNKER_V2
    assert collection["source_text_in_payload"] is False
    assert is_hybrid(derived) and not is_hybrid(V1)
    assert validate_model_contract(derived) == model
    assert (
        json.loads(HYBRID_CONFIG.read_text())["sparse"]["version"] == st.SPARSE_VERSION
    )


@pytest.mark.parametrize(
    "path,value",
    [
        (("schema",), "retrieval-hybrid-v3"),
        (("chunker",), CHUNK_VERSION),
        (("collection_suffix",), "_v1"),
        (("sparse", "k1"), 1.5),
        (("sparse", "idf"), "server"),
        (("sparse_vectors", "bm25", "index", "on_disk"), True),
        (("fusion", "prefetch_limit"), 1000),
        (("fusion", "prefetch_limit"), 50.0),
        (("sparse", "bigrams"), 1),
        (("source_text_in_payload",), True),
    ],
)
def test_a_hybrid_config_that_differs_from_the_pinned_design_is_refused(path, value):
    config = json.loads(HYBRID_CONFIG.read_text())
    target = config
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(ValueError):
        hybrid_selection(V1, config)


def test_the_contract_refuses_mixed_or_unpinned_hybrid_collections():
    with pytest.raises(ValueError):
        hybrid_selection(V2)
    broken = []
    sparse_v1 = copy.deepcopy(V1)
    sparse_v1["collection"]["create"]["sparse_vectors"] = {"bm25": {}}
    broken.append(sparse_v1)
    bare_v2 = copy.deepcopy(V1)
    bare_v2["collection"]["collection_name"] = V2["collection"]["collection_name"]
    broken.append(bare_v2)
    for field, value in (
        (("hybrid", "chunker"), CHUNK_VERSION),
        (("payload_indexes", "bm25_terms"), "keyword"),
        (("create", "sparse_vectors"), {"bm25": {"modifier": "idf"}}),
    ):
        changed = copy.deepcopy(V2)
        changed["collection"][field[0]][field[1]] = value
        broken.append(changed)
    # Same value in Python, different in the pinned JSON schema (True == 1, 50 == 50.0).
    float_limit = copy.deepcopy(V2)
    float_limit["collection"]["hybrid"]["fusion"]["prefetch_limit"] = 50.0
    broken.append(float_limit)
    int_flag = copy.deepcopy(V2)
    int_flag["collection"]["create"]["sparse_vectors"]["bm25"]["index"]["on_disk"] = 0
    broken.append(int_flag)
    for selection in broken:
        with pytest.raises(StoragePolicyError) as error:
            validate_model_contract(selection)
        assert error.value.code == "ingestion_model_contract_mismatch"


def test_a_v2_plan_needs_the_chunker_its_collection_pins(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    source = v2._source(OWNER, BACKUP)
    plan = plan_ingestion(source, OWNER, OWNER, v2._make_view(OWNER, source, 2048), V2)
    assert plan.collection_name == V2["collection"]["collection_name"]
    with pytest.raises(StoragePolicyError) as error:
        plan_ingestion(source, OWNER, OWNER, v1._make_view(OWNER, source, 2048), V2)
    assert error.value.code == "ingestion_input_invalid"


def test_a_v2_service_needs_chunker_v2_and_a_shared_journal(tmp_path):
    server = FakeQdrant()
    v1, _ = services(tmp_path, server)
    vectors = QdrantIngestion(V2, OWNER, client=server.client())
    for chunker, store in (
        (CHUNK_VERSION, v1.journal_store),
        (CHUNKER_V2, None),
    ):
        with pytest.raises(ValueError) as error:
            HarnessIndexService(
                Library(FILES),
                tmp_path / "x",
                selection=V2,
                encoder=Encoder(),
                vectors=vectors,
                namespace_id=OWNER,
                journal_store=store,
                chunker=chunker,
            )
        assert str(error.value) == "chunker_collection"


# Ingestion adapter -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_v2_creates_its_own_collection_and_leaves_v1_unchanged(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    creates = {
        path: body
        for method, path, body in server.calls
        if method == "PUT" and path.count("/") == 2
    }
    v1_body = creates["/collections/" + V1["collection"]["collection_name"]]
    v2_body = creates["/collections/" + V2["collection"]["collection_name"]]
    assert "sparse_vectors" not in v1_body
    assert v1_body["metadata"]["application"] == "local-assistant-ingestion-v1"
    assert v2_body["sparse_vectors"] == {"bm25": {"index": {"on_disk": False}}}
    assert v2_body["metadata"] == {
        "application": "local-assistant-ingestion-v2",
        "owner_id": str(OWNER),
        "model_fingerprint": V1["collection"]["model_fingerprint"],
        "sparse_version": st.SPARSE_VERSION,
    }
    schema = server.collections[V2["collection"]["collection_name"]]["schema"]
    assert schema["bm25_terms"] == {"data_type": "integer"}


@pytest.mark.parametrize(
    "sparse",
    [
        None,
        {},
        {"bm25": {"modifier": "idf"}},
        {"bm25": {"index": {"on_disk": True}}},
        {"bm25": {}, "x": {}},
    ],
)
@pytest.mark.asyncio
async def test_a_v2_collection_with_another_sparse_schema_is_not_owned(
    tmp_path, sparse
):
    server = FakeQdrant()
    _, v2 = services(tmp_path, server)
    await v2.vectors.ensure()
    params = server.collections[V2["collection"]["collection_name"]]["params"]
    if sparse is None:
        params.pop("sparse_vectors")
    else:
        params["sparse_vectors"] = sparse
    with pytest.raises(StoragePolicyError) as error:
        await v2.vectors.owned()
    assert error.value.code == "ingestion_collection_not_owned"


@pytest.mark.asyncio
async def test_v2_points_carry_hashed_terms_and_sparse_vectors_but_no_text(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    row = await v2.index(OWNER, BACKUP)
    assert row["state"] == "active" and row["chunker"] == CHUNKER_V2
    points = server.collections[V2["collection"]["collection_name"]]["points"]
    assert points
    for point in points.values():
        assert set(point["vector"]) == {"dense", "bm25"}
        assert point["payload"]["bm25_terms"] == point["vector"]["bm25"]["indices"]
        assert point["payload"]["state"] == "active"
        flat = json.dumps(point["payload"], ensure_ascii=False)
        assert "Sao lưu" not in flat and "sao" not in flat
    # The v1 collection was not touched by the v2 run.
    assert not server.collections[V1["collection"]["collection_name"]]["points"]


@pytest.mark.asyncio
async def test_a_tampered_sparse_vector_fails_verification(tmp_path):
    server = FakeQdrant()
    _, v2 = services(tmp_path, server)
    await v2.vectors.ensure()
    real = server.handle

    def tamper(request):
        response = real(request)
        if request.url.path.endswith("/points/scroll"):
            data = json.loads(response.content)
            for point in data["result"]["points"]:
                point["vector"]["bm25"]["values"][0] += 0.5
            return type(response)(200, json=data)
        return response

    server.handle = tamper
    v2.vectors.client = server.client()
    with pytest.raises(HarnessIndexError):
        await v2.index(OWNER, BACKUP)
    assert (await v2.journal.get(OWNER, BACKUP))["state"] == "failed"


# Fused search ----------------------------------------------------------------------------


def query_bodies(server):
    return [
        body for method, path, body in server.calls if path.endswith("/points/query")
    ]


def count_bodies(server):
    return [
        body for method, path, body in server.calls if path.endswith("/points/count")
    ]


@pytest.mark.asyncio
async def test_fused_search_filters_every_prefetch_and_count_and_keeps_cosine(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    for file_id in FILES:
        await v1.index(OWNER, file_id)
        await v2.index(OWNER, file_id)
    server.calls.clear()
    found = await hits(v2, "mã HD-7731")
    assert found and found[0]["file_id"] == str(INVOICE)
    (body,) = query_bodies(server)
    outer = body["filter"]
    keys = [condition["key"] for condition in outer["must"]]
    assert keys == [
        "owner_id",
        "namespace_id",
        "model_fingerprint",
        "visibility",
        "content_trust",
        "state",
    ]
    assert len(body["prefetch"]) == 2
    for prefetch in body["prefetch"]:
        assert prefetch["filter"] == outer
        assert prefetch["limit"] == 50
    assert body["query"] == {"fusion": "rrf"} and body["with_vector"] == ["dense"]
    assert body["prefetch"][1]["using"] == "bm25"
    counts = count_bodies(server)
    assert counts
    for count in counts:
        assert count["filter"]["must"][:6] == outer["must"]
        assert count["exact"] is True
    # score stays the dense cosine; no vector leaves the adapter.
    for hit in found:
        assert (
            -1 <= hit["score"] <= 1 and "vector" not in hit and "fused_score" not in hit
        )
    dense = await hits(v1, "mã HD-7731")
    assert dense and dense[0]["file_id"] == str(INVOICE)


@pytest.mark.asyncio
async def test_the_file_narrowing_reaches_every_prefetch_but_not_the_idf_counts(
    tmp_path,
):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    for file_id in FILES:
        await v2.index(OWNER, file_id)
    server.calls.clear()
    found = await hits(v2, "hóa đơn HD-7731 sao lưu", file_ids=[BACKUP])
    assert found and {hit["file_id"] for hit in found} == {str(BACKUP)}
    (body,) = query_bodies(server)
    narrowing = {"key": "file_id", "match": {"any": [str(BACKUP)]}}
    assert narrowing in body["filter"]["must"]
    assert all(narrowing in prefetch["filter"]["must"] for prefetch in body["prefetch"])
    assert all(
        narrowing not in count["filter"]["must"] for count in count_bodies(server)
    )


@pytest.mark.asyncio
async def test_idf_is_counted_per_owner(tmp_path):
    # A collection belongs to one installation owner (its metadata names it), so another
    # owner's points can only appear by mistake or tampering; they must not move IDF.
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    await v2.index(OWNER, INVOICE)
    points = server.collections[V2["collection"]["collection_name"]]["points"]
    for identifier, point in list(points.items()):
        points[identifier] = copy.deepcopy(point)
        points[identifier]["payload"]["owner_id"] = str(OTHER)
    await v2.index(OWNER, BACKUP)
    server.calls.clear()
    await hits(v2, "điện lực sao lưu", owner=OWNER)
    for count in count_bodies(server):
        assert {"key": "owner_id", "match": {"value": str(OWNER)}} in count["filter"][
            "must"
        ]
    # The other owner's invoice terms are unknown to this owner: they are dropped, so the
    # fused query carries only terms this owner has.
    (body,) = query_bodies(server)
    sparse = body["prefetch"][1]["query"]["indices"]
    assert st.term_index("điện") not in sparse
    assert st.term_index("sao") in sparse
    await v1.close()
    await v2.close()


@pytest.mark.asyncio
async def test_a_query_without_known_terms_falls_back_to_dense(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    await v2.index(OWNER, BACKUP)
    server.calls.clear()
    await hits(v2, "zzqx")
    (body,) = query_bodies(server)
    assert "prefetch" not in body and body["using"] == "dense"
    server.calls.clear()
    await hits(v2, "!!!")
    assert not count_bodies(server)


@pytest.mark.asyncio
async def test_v1_search_is_unchanged_and_never_counts(tmp_path):
    server = FakeQdrant()
    v1, _ = services(tmp_path, server)
    await v1.vectors.ensure()
    await v1.index(OWNER, BACKUP)
    server.calls.clear()
    await hits(v1, "sao lưu")
    (body,) = query_bodies(server)
    assert set(body) == {
        "query",
        "using",
        "filter",
        "limit",
        "with_payload",
        "with_vector",
    }
    assert body["with_vector"] is False and not count_bodies(server)
    with pytest.raises(StoragePolicyError) as error:
        await QdrantRetrieval(v1.vectors).search(
            OWNER, OWNER, embed("x"), top_k=5, query_text="x"
        )
    assert error.value.code == "retrieval_input_invalid"


@pytest.mark.parametrize(
    "change",
    [
        "zero_score",
        "big_score",
        "no_vector",
        "short_vector",
        "zero_vector",
        "foreign_owner",
    ],
)
@pytest.mark.asyncio
async def test_hostile_fused_replies_fail_closed(tmp_path, change):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    await v2.index(OWNER, BACKUP)
    real = server.handle

    def hostile(request):
        response = real(request)
        body = json.loads(request.content) if request.content else {}
        if request.url.path.endswith("/points/query") and "prefetch" in body:
            data = json.loads(response.content)
            point = data["result"]["points"][0]
            if change == "zero_score":
                point["score"] = 0
            elif change == "big_score":
                point["score"] = 1.5
            elif change == "no_vector":
                point.pop("vector")
            elif change == "short_vector":
                point["vector"]["dense"] = [1.0]
            elif change == "zero_vector":
                point["vector"]["dense"] = [0.0] * 1024
            else:
                point["payload"]["owner_id"] = str(OTHER)
            return type(response)(200, json=data)
        return response

    server.handle = hostile
    v2.vectors.client = server.client()
    with pytest.raises(StoragePolicyError) as error:
        await hits(v2, "sao lưu dữ liệu")
    assert error.value.code == "retrieval_candidates_invalid"


@pytest.mark.asyncio
async def test_a_df_above_n_from_a_race_raises_n_instead_of_failing(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    await v2.index(OWNER, BACKUP)
    real = server.handle

    def inflated(request):
        response = real(request)
        body = json.loads(request.content) if request.content else {}
        if (
            request.url.path.endswith("/points/count")
            and len(body["filter"]["must"]) > 6
        ):
            return type(response)(200, json={"result": {"count": 10**6}})
        return response

    server.handle = inflated
    v2.vectors.client = server.client()
    server.calls.clear()
    assert await hits(v2, "sao lưu")
    (body,) = query_bodies(server)
    values = body["prefetch"][1]["query"]["values"]
    assert values == [pytest.approx(st.idf(10**6, 10**6))] * len(values)


def active_points(server, owner=OWNER):
    points = server.collections[V2["collection"]["collection_name"]]["points"]
    return [
        point
        for point in points.values()
        if point["payload"]["owner_id"] == str(owner)
        and point["payload"]["state"] == "active"
    ]


@pytest.mark.asyncio
async def test_sparse_query_weights_are_this_owners_bm25_idf(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    for file_id in FILES:
        await v2.index(OWNER, file_id)
    query = "sao lưu hóa đơn HD-7731 zzqx"
    server.calls.clear()
    await hits(v2, query)
    (body,) = query_bodies(server)
    sparse = body["prefetch"][1]["query"]
    owned = active_points(server)
    total = len(owned)
    expected = {}
    for index in st.query_indices(query):
        frequency = sum(index in point["payload"]["bm25_terms"] for point in owned)
        if frequency:
            expected[index] = st.idf(total, frequency)
    assert st.term_index("zzqx") not in expected
    assert sparse["indices"] == sorted(expected)
    assert sparse["values"] == [pytest.approx(expected[i]) for i in sorted(expected)]
    assert len(expected) >= 4 and all(value > 0 for value in expected.values())


@pytest.mark.asyncio
async def test_the_adapter_restores_cosine_and_keeps_the_fused_order(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    for file_id in FILES:
        await v2.index(OWNER, file_id)
    real = server.handle

    def reversed_fusion(request):
        response = real(request)
        body = json.loads(request.content) if request.content else {}
        if request.url.path.endswith("/points/query") and "prefetch" in body:
            data = json.loads(response.content)
            data["result"]["points"].reverse()
            return type(response)(200, json=data)
        return response

    server.handle = reversed_fusion
    v2.vectors.client = server.client()
    query = "hóa đơn HD-7731 sao lưu"
    vector = embed(query)
    server.calls.clear()
    found = await QdrantRetrieval(v2.vectors).search(
        OWNER, OWNER, vector, top_k=10, query_text=query
    )
    stored = server.collections[V2["collection"]["collection_name"]]["points"]
    assert len(found) >= 2
    for point in found:
        assert set(point) == {"id", "version", "score", "payload"}
        dense = stored[point["id"]]["vector"]["dense"]
        assert point["score"] == pytest.approx(
            sum(a * b for a, b in zip(vector, dense))
            / math.sqrt(sum(b * b for b in dense)),
            abs=1e-6,  # the query vector is float32 in the adapter
        )
    # The adapter returns the server's (here reversed) fused order, not a cosine sort.
    scores = [point["score"] for point in found]
    assert scores != sorted(scores, reverse=True)
    harness = await hits(v2, query)
    assert [hit["score"] for hit in harness] == [
        point["score"] for point in found[: len(harness)]
    ]


@pytest.mark.asyncio
async def test_a_failed_df_count_cancels_the_other_counts(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    await v2.index(OWNER, BACKUP)
    cancelled, started = [], []

    async def handle(request):
        body = json.loads(request.content) if request.content else {}
        if (
            request.url.path.endswith("/points/count")
            and len(body["filter"]["must"]) > 6
        ):
            started.append(1)
            if len(started) == 1:
                await asyncio.sleep(0.05)
                return httpx.Response(500, json={"status": {"error": "boom"}})
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(1)
                raise
        return server.handle(request)

    v2.vectors.client = httpx.AsyncClient(
        base_url="http://127.0.0.1:6333", transport=httpx.MockTransport(handle)
    )
    with pytest.raises(StoragePolicyError) as error:
        await asyncio.wait_for(hits(v2, "sao lưu cơ sở dữ liệu"), 5)
    assert error.value.code == "ingestion_vector_unavailable"
    assert len(started) > 1 and len(cancelled) == len(started) - 1


@pytest.mark.asyncio
async def test_deleting_a_v2_generation_removes_its_sparse_terms(tmp_path):
    server = FakeQdrant()
    v1, v2 = services(tmp_path, server)
    await ready(server, v1, v2)
    await v2.index(OWNER, BACKUP)
    source = v2._source(OWNER, BACKUP)
    plan = plan_ingestion(source, OWNER, OWNER, v2._make_view(OWNER, source, 2048), V2)
    plan = SimpleNamespace(**{**plan.__dict__})
    row = await v2.journal.get(OWNER, BACKUP)
    plan.generation, plan.job_id = row["generation"], UUID(row["job_id"])
    await v2.vectors.delete(plan)
    assert not server.collections[V2["collection"]["collection_name"]]["points"]
    server.calls.clear()
    await hits(v2, "sao lưu")
    (body,) = query_bodies(server)
    assert "prefetch" not in body
