"""ADR-217 §3.9: golden bytes that the passage guard must not move.

Both digests were computed at bd96806 (code byte-identical to 2daafc0) before any ADR-217
code change: json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
then SHA-256 of the UTF-8 bytes.
"""

import hashlib
import json

import pytest

from src.application.services.harness_index import HarnessRetrievalService
from tests import test_harness_index_chunk_ladder as ladder
from tests.test_product_harness import product_client  # noqa: F401
from tests.test_rag_passive_answer_request import chat_payload

# The flag-off non-agent /chat answer payload of a RAG-scoped turn (835 bytes).
CHAT_PAYLOAD_SHA256 = "9e0399d0543a2caf029fc5cf5ff6d5831f3d77c87fe8aa4638162742aaaa8bd2"
CHAT_PAYLOAD_BYTES = 835
# The hits operation() returns over the chunk-ladder fixture (4 hits).
LADDER_HITS_SHA256 = "38a02ed918735fa0ba995b2fa4c66771e7dfefa10026855d8650404bb17bd55b"


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def test_flag_off_answer_payload_is_unchanged(product_client, monkeypatch):  # noqa: F811
    data = canonical(chat_payload(product_client, monkeypatch, "0"))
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
