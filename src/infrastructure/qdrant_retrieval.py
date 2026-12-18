"""Read bounded owned dense candidates using server-derived tenant filters without vector mutations.

On the hybrid `_v2` collection (ADR-221 D6, D6b) a search with query text fuses a dense and
an app-side BM25 prefetch with RRF. Every prefetch, every document-frequency count and the
outer query carry the same complete tenant filter. A hit keeps the dense cosine as
``score`` (so the passive floor and the model-visible score keep their meaning); the RRF
value never leaves this adapter, and hits stay in fused order.
"""

import asyncio
import logging
import math
from uuid import UUID

import numpy as np

from src.application.services import sparse_terms
from src.application.services.file_storage_policy import StoragePolicyError

logger = logging.getLogger(__name__)


def search_options(query, top_k, file_ids=None):
    """Validate complete query bytes and bounded UUID-only scope narrowing without accepting caller filters."""
    try:
        query_bytes = len(query.encode()) if isinstance(query, str) else 0
    except UnicodeError:
        raise StoragePolicyError("retrieval_input_invalid", 422) from None
    if (
        not isinstance(query, str)
        or not query.strip()
        or query_bytes > 4096
        or type(top_k) is not int
        or not 1 <= top_k <= 10
        or file_ids is not None
        and (
            not isinstance(file_ids, (list, tuple))
            or not 1 <= len(file_ids) <= 16
            or any(not isinstance(value, UUID) for value in file_ids)
            or len(set(file_ids)) != len(file_ids)
        )
    ):
        raise StoragePolicyError("retrieval_input_invalid", 422)
    return max(20, top_k * 5)


class QdrantRetrieval:
    """Treat owned Qdrant results only as bounded untrusted source/generation candidates."""

    def __init__(self, vectors):
        """Reuse the ingestion-owned client/schema identity without owning or creating any resources."""
        self.vectors = vectors

    async def search(
        self, owner, namespace, vector, *, top_k, file_ids=None, query_text=None
    ):
        """Apply trusted conjunctive ACL predicates and reject malformed or foreign server results safely.

        ``query_text`` is used only on a hybrid collection; elsewhere it must be None.
        """
        limit = search_options("validation", top_k, file_ids)
        hybrid = getattr(self.vectors, "hybrid", False) is True
        if query_text is not None and (not hybrid or not isinstance(query_text, str)):
            raise StoragePolicyError("retrieval_input_invalid", 422)
        try:
            if not isinstance(owner, UUID) or not isinstance(namespace, UUID):
                raise ValueError("scope")
            if (
                not isinstance(vector, (tuple, list))
                or len(vector) != 1024
                or any(type(value) not in (int, float) for value in vector)
            ):
                raise ValueError("vector")
            values = np.asarray(vector, dtype=np.float32)
            if not np.isfinite(values).all() or abs(np.linalg.norm(values) - 1) > 1e-5:
                raise ValueError("vector")
            if await self.vectors.owned() is None:
                raise ValueError("collection_missing")
            scope = dict(
                owner_id=str(owner),
                namespace_id=str(namespace),
                model_fingerprint=self.vectors.model,
                visibility="private",
                content_trust="untrusted",
                state="active",
            )
            must = [
                dict(key=key, match=dict(value=value)) for key, value in scope.items()
            ]
            if file_ids is not None:
                must.append(
                    dict(
                        key="file_id",
                        match=dict(any=[str(value) for value in file_ids]),
                    )
                )
            weights = None
            if hybrid and query_text is not None:
                # IDF uses the owner's whole scope, not the file narrowing.
                weights = await self._weights(must[: len(scope)], query_text)
            if weights:
                points = await self._fused(must, vector, values, weights, limit)
            else:
                reply = await self.vectors.request(
                    "POST",
                    self.vectors.path + "/points/query",
                    dict(
                        query=list(vector),
                        using="dense",
                        filter=dict(must=must),
                        limit=limit,
                        with_payload=True,
                        with_vector=False,
                    ),
                )
                points = reply["result"]["points"]
            if not isinstance(points, list) or len(points) > limit:
                raise ValueError("points")
            seen = set()
            for point in points:
                identifier = UUID(point["id"])
                payload, score = point["payload"], point["score"]
                if (
                    identifier in seen
                    or type(score) not in (int, float)
                    or not math.isfinite(score)
                    or not -1.0001 <= score <= 1.0001
                    or not isinstance(payload, dict)
                    or any(payload.get(key) != value for key, value in scope.items())
                    or file_ids is not None
                    and UUID(payload["file_id"]) not in file_ids
                ):
                    raise ValueError("point")
                UUID(payload["file_id"])
                seen.add(identifier)
            if hybrid:
                logger.info(
                    "retrieval_candidates_received count=%d fused=%s",
                    len(points),
                    bool(weights),
                )
            else:
                logger.info("retrieval_candidates_received count=%d", len(points))
            return points
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            logger.warning("retrieval_candidates_rejected")
            raise StoragePolicyError("retrieval_candidates_invalid", 503) from None

    async def _count(self, must):
        """Exact count of points under a complete tenant filter."""
        reply = await self.vectors.request(
            "POST",
            self.vectors.path + "/points/count",
            dict(filter=dict(must=must), exact=True),
        )
        count = reply["result"]["count"]
        if type(count) is not int or count < 0:
            raise ValueError("count")
        return count

    async def _weights(self, scope, query_text):
        """Per-owner BM25 IDF of the query terms present in this owner's active points.

        N and every df are counted under the tenant scope (owner, namespace, model,
        visibility, trust, state) without the file narrowing, so IDF is the owner's own.
        Terms the owner does not have are dropped; an empty result means dense only.
        """
        indices = sparse_terms.query_indices(query_text)
        if not indices:
            return {}
        tasks = []
        try:
            # A failed count cancels the others before search returns.
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(
                        self._count(
                            [
                                *scope,
                                dict(
                                    key=sparse_terms.TERMS_FIELD,
                                    match=dict(value=index),
                                ),
                            ]
                        )
                    )
                    for index in indices
                ]
        except BaseExceptionGroup as error:
            raise error.exceptions[0] from None
        counts = [task.result() for task in tasks]
        total = await self._count(scope)
        # The counts are separate requests: a generation activated or deleted between them
        # can leave a df above N. That is a race, not a hostile reply; N is raised to match.
        total = max([total, *counts])
        if total == 0:
            return {}
        return {
            index: sparse_terms.idf(total, frequency)
            for index, frequency in zip(indices, counts, strict=True)
            if frequency
        }

    async def _fused(self, must, vector, values, weights, limit):
        """RRF over dense and sparse prefetches, each under the complete filter.

        The reply carries the dense vectors only so the host can restore the cosine score;
        they are removed before the points leave this adapter.
        """
        indices = sorted(weights)
        # Never below the outer limit, so fusion offers at least as many as dense alone.
        prefetch_limit = max(
            self.vectors.config["hybrid"]["fusion"]["prefetch_limit"], limit
        )
        reply = await self.vectors.request(
            "POST",
            self.vectors.path + "/points/query",
            dict(
                prefetch=[
                    dict(
                        query=list(vector),
                        using="dense",
                        filter=dict(must=must),
                        limit=prefetch_limit,
                    ),
                    dict(
                        query=dict(
                            indices=indices, values=[weights[i] for i in indices]
                        ),
                        using=sparse_terms.SPARSE_NAME,
                        filter=dict(must=must),
                        limit=prefetch_limit,
                    ),
                ],
                query=dict(fusion="rrf"),
                filter=dict(must=must),
                limit=limit,
                with_payload=True,
                with_vector=["dense"],
            ),
        )
        points = reply["result"]["points"]
        if not isinstance(points, list) or len(points) > limit:
            raise ValueError("points")
        result = []
        for point in points:
            fused = point["score"]
            stored = np.asarray(point["vector"]["dense"], dtype=np.float64)
            norm = float(np.linalg.norm(stored))
            if (
                type(fused) not in (int, float)
                or not math.isfinite(fused)
                or not 0 < fused <= 1
                or stored.shape != (1024,)
                or not np.isfinite(stored).all()
                or norm == 0
            ):
                raise ValueError("point")
            cosine = float(np.dot(values.astype(np.float64), stored) / norm)
            item = {key: value for key, value in point.items() if key != "vector"}
            item["score"] = cosine
            result.append(item)
        return result
