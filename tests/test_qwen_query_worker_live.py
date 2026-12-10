"""Compare the resident Qwen query worker with the one-shot preflight+encoder path on the real model."""

import json
import os
import shutil
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.qwen_embedding import QwenEmbedding, model_artifacts_present
from src.infrastructure.qwen_query import (
    ROOT,
    OneShotQueryEmbedding,
    QwenQueryEmbedding,
    query_prefix,
)
from src.infrastructure.qwen_token_preflight import preflight_plan

QUERIES = (
    "Kho lưu trữ dùng gì?",
    "Hạn chót nộp hồ sơ bảo hiểm xã hội là ngày nào?",
    "What is the vacation policy for new employees?",
    "Mã số thuế 0312345678-001 thuộc doanh nghiệp nào",
    "  tài liệu\nnguyên bản  ",
    "Compare Qdrant and pgvector for small deployments.",
)


def selection():
    return json.loads((ROOT / "configs/embedding-selected.json").read_text())


@pytest.fixture
def live_model():
    if os.environ.get("LOCAL_ASSISTANT_EMBEDDING_COMPARE_LIVE") != "1":
        pytest.skip("explicit offline Qwen comparison flag not configured")
    selected = selection()
    if shutil.which("uv") is None or not model_artifacts_present(selected):
        pytest.skip("pinned Qwen artifacts or uv are not present")
    return selected["collection"]["model_fingerprint"]


@pytest.mark.asyncio
async def test_resident_worker_matches_one_shot_path_bit_for_bit(live_model):
    resident = QwenQueryEmbedding(live_model)
    one_shot = OneShotQueryEmbedding(QwenEmbedding(), live_model)
    try:
        for query in QUERIES:
            count, vector = await resident.worker.encode(query_prefix() + query)
            plan = SimpleNamespace(
                job_id=uuid4(),
                model_fingerprint=live_model,
                points=(SimpleNamespace(text=query_prefix() + query),),
            )
            assert (count,) == preflight_plan(plan)
            reference = await one_shot.encode(query)
            # Same tokenizer, same single-text batch, same float32 to float conversion.
            assert vector == reference
            assert await resident.encode(query) == reference
        assert resident.worker.starts == 1
        over = "x " * 2040
        with pytest.raises(StoragePolicyError) as error:
            await resident.encode(over)
        assert error.value.code == "ingestion_token_limit"
        assert resident.worker.pid is not None
        with pytest.raises(StoragePolicyError) as error:
            await one_shot.encode(over)
        assert error.value.code == "ingestion_token_limit"
    finally:
        pid = resident.worker.pid
        await resident.close()
    # The reaped group leader is gone once close() returns.
    assert pid is not None and not os.path.exists(f"/proc/{pid}")
