"""ADR-217 §3.9: golden bytes of a scoped chat turn and of a search without context.

Both digests were computed at bd96806 (code byte-identical to 2daafc0) before any ADR-217
code change: json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
then SHA-256 of the UTF-8 bytes.
"""

import contextlib
import hashlib
import json
from datetime import datetime
from uuid import UUID

import httpx
import pytest

from apps.harness import routes
from apps.harness.inference import ProductInference
from src.application.services import host_clock
from src.application.services.harness_index import HarnessRetrievalService
from tests import test_harness_index_chunk_ladder as ladder
from tests.test_compact_path_bytes import Backend
from tests.test_product_harness import PREFIX, bearer, product_client  # noqa: F401

# The non-agent /chat answer payload of a RAG-scoped turn (835 bytes).
CHAT_PAYLOAD_SHA256 = "9e0399d0543a2caf029fc5cf5ff6d5831f3d77c87fe8aa4638162742aaaa8bd2"
CHAT_PAYLOAD_BYTES = 835
# The hits operation() returns over the chunk-ladder fixture (4 hits).
LADDER_HITS_SHA256 = "38a02ed918735fa0ba995b2fa4c66771e7dfefa10026855d8650404bb17bd55b"


CLOCK = datetime.fromisoformat("2026-12-14T09:00:00+07:00")
FIRST = "00000000-0000-4000-8000-0000000000a1"
SECOND = "00000000-0000-4000-8000-0000000000a2"
NAMES = {
    FIRST: "homestay_thong_reo_dieu_khoan_dat_phong.txt",
    SECOND: "moss_and_pine_pet_lodge_boarding_terms.md",
}
QUESTION = "Nếu hủy phòng trước 5 ngày thì homestay hoàn bao nhiêu phần trăm tiền cọc?"
HITS = [
    {"file_id": FIRST, "chunk_id": "c3", "score": 0.81, "text": "Hoàn 50% tiền cọc."},
    {"file_id": SECOND, "chunk_id": "c1", "score": 0.76, "text": "Deposit of 25%."},
    {
        "file_id": FIRST,
        "chunk_id": "c9",
        "score": 0.33,
        "text": "Giờ nhận phòng 14:00.",
    },
]


class Retrieval:
    def __init__(self):
        self.calls = 0

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None):
        self.calls += 1
        yield {"hits": [dict(hit) for hit in HITS], "content_trust": "untrusted"}, ()

    async def shutdown(self):
        return None


class Store:
    def owned(self, owner, kind, file_id):
        return {"name": NAMES[str(file_id)]}


def chat_payload(product_client, monkeypatch):  # noqa: F811
    """The llama answer payload of one non-agent /chat turn."""
    client, inference, settings, _ = product_client
    monkeypatch.setattr(host_clock, "host_now", lambda: CLOCK)
    monkeypatch.setattr(
        routes, "rag_scope", lambda request, owner, body: (UUID(FIRST), UUID(SECOND))
    )
    backend = Backend()
    product = ProductInference(transport=httpx.MockTransport(backend))
    monkeypatch.setattr(inference, "complete", product.complete)
    retrieval = Retrieval()
    client.app.state.retrieval_service = retrieval
    client.app.state.artifact_store = Store()
    body = {
        "messages": [{"role": "user", "content": QUESTION}],
        "preset": "balanced",
        "rag_file_ids": [FIRST, SECOND],
    }
    response = client.post(PREFIX + "/chat", headers=bearer(settings), json=body)
    assert response.status_code == 200, response.text
    # A turn that does not use a search tool never searches the indexed files.
    assert retrieval.calls == 0
    (payload,) = [p for p in backend.payloads if not p.get("stream")]
    return payload


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def test_answer_payload_of_a_scoped_turn_is_unchanged(
    product_client,  # noqa: F811
    monkeypatch,
):
    data = canonical(chat_payload(product_client, monkeypatch))
    assert len(data) == CHAT_PAYLOAD_BYTES
    assert hashlib.sha256(data).hexdigest() == CHAT_PAYLOAD_SHA256


async def ladder_hits(tmp_path, **options):
    service, encoder, _ = ladder.service_for(
        tmp_path, ladder.DENSE, ladder.Preflight(limit=1600)
    )
    await service.index(ladder.OWNER, ladder.FILE)
    [plan] = encoder.plans
    retrieval = ladder.retrieval_for(
        service, [ladder.hit(plan, i) for i in range(len(plan.points))]
    )
    try:
        async with retrieval.operation(ladder.OWNER, "sao lưu postgres", **options) as (
            result,
            _,
        ):
            return result["hits"]
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"context": False}], ids=["none", "false"])
async def test_operation_hits_are_unchanged_without_context(tmp_path, options):
    assert HarnessRetrievalService.passage_context is True
    hits = await ladder_hits(tmp_path, **options)
    assert len(hits) == 4
    assert all(set(hit) == {"file_id", "chunk_id", "score", "text"} for hit in hits)
    assert hashlib.sha256(canonical(hits)).hexdigest() == LADDER_HITS_SHA256
