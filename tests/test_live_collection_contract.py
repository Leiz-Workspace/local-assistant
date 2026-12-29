"""The live `_v1` collection stays valid without re-indexing: chunker, ids and metadata.

Every literal below is what the running deployment already stored in its journal and in
Qdrant. A change here means a changed binding id, generation, chunk id or collection
metadata: each file would be embedded again, or the app would refuse its own collection.
An in-memory Qdrant and a deterministic encoder stand in for the services.
"""

import asyncio
import copy
import hashlib
import io
import json
import math
from pathlib import Path
from uuid import UUID

import pytest

from src.application.services.document_chunks import CHUNK_VERSION
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import (
    BINDING_FIELDS,
    LEGACY_CHUNKER,
    HarnessIndexService,
    HarnessRetrievalService,
    binding_id,
    selection_binding,
)
from src.application.services.ingestion_contract import (
    plan_ingestion,
    validate_model_contract,
)
from src.infrastructure.qdrant_ingestion import QdrantIngestion
from src.infrastructure.qdrant_retrieval import QdrantRetrieval
from src.infrastructure.qwen_embedding import validate_encoding
from tests.fake_qdrant import FakeQdrant

ROOT = Path(__file__).resolve().parents[1]
SELECTION = json.loads((ROOT / "configs/embedding-selected.json").read_text())
CHUNKER = "structured-chunks-v1"
MODEL = "77a5716028f187821f9e6aa198b5c5774b5d69b54d95093701a7f2dfaaa0bc9b"
COLLECTION = f"la_chunks_{MODEL}_v1"
OWNER = UUID("00000000-0000-0000-0000-000000000001")
BACKUP = UUID(int=0x61)
INVOICE = UUID(int=0x62)
FILES = {
    BACKUP: (
        "# Sao lưu\n\nSao lưu cơ sở dữ liệu mỗi đêm vào ổ dự phòng bằng công cụ chuẩn.\n"
        * 40
    ).encode(),
    INVOICE: (
        "# Hóa đơn\n\nMã hóa đơn HD-7731 thanh toán cho nhà cung cấp điện lực.\n" * 6
    ).encode(),
}
# Computed with the release before the hybrid, rerank and embedder switches were removed.
BINDING_ID = "cdf299f2e4ce8adeef5875784468d46a"
GENERATION = "1f1d0a8dd4cbad243b5990d4b45a5469b6b465344e9430bb6ae1048227bf046b"
CHUNK_IDS = [
    "chk_765745ccc4a2db5ebecd7e6fa81b05d9f1940642cb6ffccebbbe02e8f987b3ba",
    "chk_d5540f32e089d7bf574ae67d7fd903fa0da17de31777ee625acc33ccc1b6630f",
]
METADATA = {
    "application": "local-assistant-ingestion-v1",
    "owner_id": str(OWNER),
    "model_fingerprint": MODEL,
}


def embed(text):
    """A deterministic unit vector from hashed character trigrams of the text."""
    values = [0.0] * 1024
    folded = text.casefold()
    for start in range(max(1, len(folded) - 2)):
        gram = hashlib.sha256(folded[start : start + 3].encode()).digest()
        values[int.from_bytes(gram[:2], "big") % 1024] += 1
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return [value / norm for value in values]


class Encoder:
    """Embed a plan deterministically and count how many plans were embedded."""

    def __init__(self):
        self.plans = 0

    async def encode(self, plan):
        self.plans += 1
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
    """Fixed-id markdown files, so chunk ids are reproducible."""

    def owned(self, owner, kind, file_id):
        digest = hashlib.sha256(FILES[file_id]).hexdigest()
        return {"name": "ghi-chu.md", "sha256": digest}

    def open(self, owner, file_id, kind):
        return None, io.BytesIO(FILES[file_id])


def service(root, server, selection=SELECTION):
    return HarnessIndexService(
        Library(),
        root / "state",
        selection=selection,
        encoder=Encoder(),
        vectors=QdrantIngestion(selection, OWNER, client=server.client()),
        namespace_id=OWNER,
    )


async def search(index, query):
    view = HarnessRetrievalService.__new__(HarnessRetrievalService)
    view.index, view.closing = index, False
    view._admission = asyncio.Lock()
    view.encoder, view.vectors = QueryEncoder(), QdrantRetrieval(index.vectors)
    async with view.operation(OWNER, query, top_k=5) as (result, _):
        return result


def test_the_binding_keeps_the_chunker_the_live_rows_were_written_with():
    assert CHUNK_VERSION == LEGACY_CHUNKER == CHUNKER
    assert BINDING_FIELDS == ("collection_name", "model_fingerprint", "chunker")
    binding = selection_binding(SELECTION)
    assert binding == {
        "collection_name": COLLECTION,
        "model_fingerprint": MODEL,
        "chunker": CHUNKER,
    }
    assert binding_id(binding) == BINDING_ID


def test_generation_and_chunk_ids_are_the_ones_already_stored(tmp_path):
    index = service(tmp_path, FakeQdrant())
    source = index._source(OWNER, BACKUP)
    view = index._make_view(OWNER, source, 2048)
    plan = plan_ingestion(source, OWNER, OWNER, view, SELECTION)
    assert view["chunker"] == index.chunker == CHUNKER
    assert plan.collection_name == COLLECTION and plan.generation == GENERATION
    assert [point.chunk_id for point in plan.points] == CHUNK_IDS
    assert {
        json.loads(point.payload_json)["chunker_version"] for point in plan.points
    } == {CHUNKER}


@pytest.mark.asyncio
async def test_a_restart_reuses_the_collection_and_rows_without_embedding(tmp_path):
    server = FakeQdrant()
    first = service(tmp_path, server)
    await first.vectors.ensure()
    assert set(server.collections) == {COLLECTION}
    assert server.collections[COLLECTION]["metadata"] == METADATA
    created = next(body for method, _, body in server.calls if method == "PUT")
    assert "sparse_vectors" not in created
    rows = {file_id: await first.index(OWNER, file_id) for file_id in FILES}
    assert all(row["state"] == "active" for row in rows.values())
    assert rows[BACKUP]["chunker"] == CHUNKER
    points = copy.deepcopy(server.collections[COLLECTION]["points"])
    assert all(set(point["vector"]) == {"dense"} for point in points.values())
    await first.close()

    again = service(tmp_path, server)
    assert await again.vectors.owned() is not None
    for file_id, row in rows.items():
        assert await again.index(OWNER, file_id) == row
    assert again.encoder.plans == 0
    assert server.collections[COLLECTION]["points"] == points
    await again.close()


@pytest.mark.asyncio
async def test_search_is_one_dense_query_and_the_payload_has_no_extra_key(tmp_path):
    server = FakeQdrant()
    index = service(tmp_path, server)
    await index.vectors.ensure()
    for file_id in FILES:
        await index.index(OWNER, file_id)
    server.calls.clear()
    result = await search(index, "mã hóa đơn điện lực")
    assert set(result) == {"hits", "content_trust"}
    assert result["content_trust"] == "untrusted"
    assert result["hits"][0]["file_id"] == str(INVOICE)
    assert set(result["hits"][0]) == {"file_id", "chunk_id", "score", "text"}
    bodies = [body for _, path, body in server.calls if path.endswith("/points/query")]
    assert not [path for _, path, _ in server.calls if path.endswith("/points/count")]
    (body,) = bodies
    assert set(body) == {
        "query",
        "using",
        "filter",
        "limit",
        "with_payload",
        "with_vector",
    }
    assert body["using"] == "dense" and body["with_vector"] is False
    assert {
        (condition["key"], condition["match"]["value"])
        for condition in body["filter"]["must"]
    } == {
        ("owner_id", str(OWNER)),
        ("namespace_id", str(OWNER)),
        ("model_fingerprint", MODEL),
        ("visibility", "private"),
        ("content_trust", "untrusted"),
        ("state", "active"),
    }
    await index.close()


@pytest.mark.parametrize(
    "change",
    [
        {"application": "local-assistant-ingestion-v2"},
        {"owner_id": str(UUID(int=2))},
        {"model_fingerprint": "0" * 64},
    ],
)
@pytest.mark.asyncio
async def test_a_collection_with_other_metadata_is_not_ours(tmp_path, change):
    server = FakeQdrant()
    index = service(tmp_path, server)
    await index.vectors.ensure()
    server.collections[COLLECTION]["metadata"] = {**METADATA, **change}
    with pytest.raises(StoragePolicyError) as error:
        await index.vectors.owned()
    assert error.value.code == "ingestion_collection_not_owned"


def test_a_hybrid_or_v2_selection_is_refused(tmp_path):
    renamed = copy.deepcopy(SELECTION)
    renamed["collection"]["collection_name"] = f"la_chunks_{MODEL}_v2"
    hybrid = copy.deepcopy(SELECTION)
    hybrid["collection"]["hybrid"] = {"chunker": "structured-chunks-v2"}
    sparse = copy.deepcopy(SELECTION)
    sparse["collection"]["create"]["sparse_vectors"] = {"bm25": {}}
    both = copy.deepcopy(hybrid)
    both["collection"]["collection_name"] = renamed["collection"]["collection_name"]
    for selection in (renamed, hybrid, sparse, both):
        with pytest.raises(StoragePolicyError) as error:
            validate_model_contract(selection)
        assert error.value.code == "ingestion_model_contract_mismatch"
    for selection in (renamed, both):
        with pytest.raises(ValueError, match="qdrant_model_contract"):
            QdrantIngestion(selection, OWNER, client=FakeQdrant().client())


def test_a_view_of_another_chunker_is_refused(tmp_path):
    index = service(tmp_path, FakeQdrant())
    source = index._source(OWNER, BACKUP)
    view = dict(index._make_view(OWNER, source, 2048), chunker="structured-chunks-v2")
    with pytest.raises(StoragePolicyError) as error:
        plan_ingestion(source, OWNER, OWNER, view, SELECTION)
    assert error.value.code == "ingestion_input_invalid"
