"""Encode approved instructed queries through bounded credential-free CPU Qwen workers."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from apps.api.services.files import file_io
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.qdrant_retrieval import search_options
from src.infrastructure.qwen_query_worker import QwenQueryWorker
from src.infrastructure.qwen_token_preflight import preflight_plan

logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]


def query_prefix():
    """Return the approved model's query instruction; passages stay unprefixed."""
    profile = json.loads((ROOT / "configs/embedding-qwen-evaluation.json").read_text())
    if profile["passage_prefix"] != "" or not profile["query_prefix"]:
        raise ValueError("retrieval_query_format_invalid")
    return profile["query_prefix"]


class QwenQueryEmbedding:
    """Encode instructed queries through one resident query worker bound to the approved model."""

    def __init__(self, model, *, worker=None):
        """Bind the model fingerprint; the worker starts lazily on first use or pre-warm."""
        self.model = model
        self.prefix = query_prefix()
        self.worker = QwenQueryWorker(model) if worker is None else worker

    async def encode(self, query):
        """Count and encode the complete instructed input without silent truncation."""
        search_options(query, 1)
        count, vector = await self.worker.encode(self.prefix + query)
        logger.info("retrieval_query_encoded tokens=%d", count)
        return vector

    async def prewarm(self):
        """Start the resident worker in advance; False when it cannot start now."""
        return await self.worker.prewarm()

    async def close(self):
        """Kill and reap the resident worker; later queries are refused."""
        await self.worker.close()


class OneShotQueryEmbedding:
    """Reference two-spawn path (token preflight then ingestion encoder) kept for comparison tests."""

    def __init__(self, encoder, model):
        """Share an ingestion encoder and its admission; not used by production retrieval."""
        self.encoder = encoder
        self.model = model
        self.prefix = query_prefix()

    async def encode(self, query):
        """Count complete instructed input and encode exactly those bytes without silent truncation."""
        search_options(query, 1)
        plan = SimpleNamespace(
            job_id=uuid4(),
            model_fingerprint=self.model,
            points=(SimpleNamespace(text=self.prefix + query),),
        )
        counts = await file_io(preflight_plan, plan)
        batch = await self.encoder.encode(plan)
        if (
            batch.model_fingerprint != self.model
            or batch.counts != counts
            or len(batch.vectors) != 1
        ):
            raise StoragePolicyError("retrieval_encoding_invalid", 503)
        logger.info("retrieval_query_encoded tokens=%d", counts[0])
        return batch.vectors[0]
