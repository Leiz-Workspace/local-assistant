"""Recording retrieval for a tool-guard-on run (ADR-221 PR 4, D3(b) and RG).

The pinned S0 runner's ``rag_s0_tool_path.RecordingRetrieval`` declares neither
``passage_context`` nor ``admission_wait`` and has no ``wait`` or ``file_id_batches``
option, so with ASSISTANT_RAG_TOOL_GUARD=1 ``tool_retrieval_guard`` would send it none of
them: no lead/tail edges, no bounded admission wait (parallel ``file.search`` calls answer
``retrieval_busy``) and one admission per batch. A run through it would not measure the
path the flag enables. ``rag_s0_tool_path --tool-guard`` (ADR-221 §8.1.3) and the RG strata
swap in ``GuardRecordingRetrieval`` and record ``capabilities()`` in their run metadata.

Like the S0 wrapper it records keys, scores and chunk ids, never text.
"""

from __future__ import annotations

import contextlib

from benchmarks.rag_s0_tool_path import (
    CURRENT_TOOL,
    TURN,
    RecordingRetrieval,
    lines_in,
)

# The options the production retrieval accepts under the tool guard.
DECLARED = ("passage_context", "admission_wait", "batch_admission")


def capabilities(retrieval) -> dict:
    """Which guard options a retrieval declares (for run metadata; booleans only)."""
    return {name: getattr(retrieval, name, False) is True for name in DECLARED}


class GuardRecordingRetrieval(RecordingRetrieval):
    """RecordingRetrieval that passes ``context``, ``wait`` and ``file_id_batches`` through.

    Each option is declared only when the wrapped service declares it, so the guard
    sends this wrapper exactly what it would send the service itself.
    """

    def __init__(self, inner):
        super().__init__(inner)
        for name in DECLARED:
            if getattr(inner, name, False) is True:
                setattr(self, name, True)

    @contextlib.asynccontextmanager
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
        turn = TURN.get()
        batches = None if file_id_batches is None else list(file_id_batches)
        if batches is not None:
            scope = sum(len(batch) for batch in batches)
        else:
            scope = None if file_ids is None else len(file_ids)
        entry = {
            "tool": CURRENT_TOOL.get(),
            "query_verbatim": turn is not None and query == turn.question,
            "top_k": top_k,
            "file_ids": scope,
            "batches": 1 if batches is None else len(batches),
            "context": context is True,
            "wait": wait,
            "hits": [],
            "code": None,
            "injection_raw": [],
        }
        if turn is not None:
            turn.retrieval.append(entry)
        extra = {}
        if context is True:
            extra["context"] = True
        if wait is not None:
            extra["wait"] = wait
        if batches is not None:
            extra["file_id_batches"] = batches
        else:
            extra["file_ids"] = file_ids
        try:
            async with self.inner.operation(owner, query, top_k=top_k, **extra) as (
                payload,
                retained,
            ):
                hits = payload.get("hits") or ()
                keys = turn.keys if turn is not None else {}
                entry["hits"] = [
                    {
                        "file_key": keys.get(str(hit.get("file_id"))),
                        "chunk_id": hit.get("chunk_id"),
                        "score": hit.get("score"),
                    }
                    for hit in hits
                ]
                if turn is not None:
                    found = []
                    for hit in hits:
                        found.extend(lines_in(hit.get("text"), turn.evidence))
                    entry["injection_raw"] = sorted(set(found))
                yield payload, retained
        except Exception as error:
            if entry["code"] is None:
                entry["code"] = str(
                    getattr(error, "code", None) or type(error).__name__
                )
            raise


def offline_guard_retrieval():
    """The S0 dry-run retrieval that also accepts the guard options, like production's."""
    from benchmarks.rag_s0_tool_path import OfflineRetrieval

    class OfflineGuardRetrieval(OfflineRetrieval):
        passage_context = True
        admission_wait = True
        batch_admission = True

        @contextlib.asynccontextmanager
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
            if file_id_batches is not None:
                file_ids = [value for batch in file_id_batches for value in batch]
            async with super().operation(
                owner, query, top_k=top_k, file_ids=file_ids, context=context
            ) as (payload, retained):
                if context:
                    # Whole paragraphs: without edges the guard would drop their lines.
                    for hit in payload["hits"]:
                        hit.update(lead="", tail="")
                yield payload, retained

    return OfflineGuardRetrieval
