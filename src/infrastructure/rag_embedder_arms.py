"""Embedder arms of MODEL-EVAL-002 and the parallel-collection naming of a later re-index (ADR-224 §10).

``ASSISTANT_RAG_EMBEDDER`` names the embedder the harness RAG deployment indexes and searches
with. Only ``qwen3-0.6b`` (the owner-approved selection, ``configs/embedding-selected.json``)
is deployable; it is the default, and unset or ``qwen3-0.6b`` leaves every path byte for byte
unchanged. Any other value, a known evaluation arm included, makes ``approved_selection``
refuse with ``rag_embedder_not_deployed``: the RAG deployment stays off instead of mixing
vectors of two models in one collection, and nothing writes Qdrant. The evaluation arms run
only inside ``benchmarks/rag_model_eval_002.py`` against an in-memory store.

A winning arm is re-indexed later (owner decision 2026-12-18: approved if Nemotron wins
MODEL-EVAL-002; the ``_v1`` collection of Qwen-0.6B is kept) into a parallel collection
``la_chunks_{model_fingerprint}_v1`` next to the current one. Per ADR-221 PR 5a the
ingestion journal keys rows by binding ``(collection_name, model_fingerprint, chunker)``, so
the new binding gets its own rows (``journal-bindings.json``) and switching ``primary`` back
is the rollback. ``parallel_binding`` computes that binding and its id without touching any
store.
"""

import os
import re

EMBEDDER_ENV = "ASSISTANT_RAG_EMBEDDER"
DEFAULT_EMBEDDER = "qwen3-0.6b"
# id -> registered arm facts. ``deployable`` is True only for the approved selection.
EMBEDDERS = {
    "qwen3-0.6b": dict(
        arm="E0",
        deployable=True,
        repository="Qwen/Qwen3-Embedding-0.6B",
        dimensions=(1024,),
        runtime="qwen-cpu-worker",
    ),
    "nemotron-3-embed-1b": dict(
        arm="E1",
        deployable=False,
        repository="nvidia/Nemotron-3-Embed-1B-BF16",
        dimensions=(2048, 1024),
        runtime="scripts/rag_embed_worker_nemotron.py",
        profile="configs/embedding-nemotron-3-embed-1b.json",
    ),
    "qwen3-embedding-4b-q8": dict(
        arm="E2",
        deployable=False,
        repository="Qwen/Qwen3-Embedding-4B-GGUF",
        dimensions=(2560,),
        runtime="llama-server --embedding --pooling last",
    ),
}
FINGERPRINT = re.compile(r"[0-9a-f]{64}")
CHUNKER = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class EmbedderNotDeployed(ValueError):
    """ASSISTANT_RAG_EMBEDDER names an embedder that production does not run."""

    code = "rag_embedder_not_deployed"


def embedder_setting(environ=None):
    """The selected embedder id; unset or empty means the default, an unknown value None."""
    environ = os.environ if environ is None else environ
    value = environ.get(EMBEDDER_ENV, "") or DEFAULT_EMBEDDER
    return value if value in EMBEDDERS else None


def require_deployable_embedder(environ=None):
    """Return the default id, or raise EmbedderNotDeployed for any other (or unknown) value."""
    value = embedder_setting(environ)
    if value is None or not EMBEDDERS[value]["deployable"]:
        raise EmbedderNotDeployed(EmbedderNotDeployed.code)
    return value


def parallel_collection_name(model_fingerprint):
    """The collection a model fingerprint indexes into (the qdrant_ingestion naming rule)."""
    if not isinstance(model_fingerprint, str) or not FINGERPRINT.fullmatch(
        model_fingerprint
    ):
        raise ValueError("embedder_fingerprint_invalid")
    return f"la_chunks_{model_fingerprint}_v1"


def parallel_binding(model_fingerprint, chunker, *, current=None):
    """The journal binding of a re-index into the parallel collection, and its binding id.

    ``current`` (the active selection's binding) must differ: a re-index never reuses the
    live collection or its journal rows.
    """
    from src.application.services.harness_index import BINDING_FIELDS, binding_id

    if not isinstance(chunker, str) or not CHUNKER.fullmatch(chunker):
        raise ValueError("embedder_chunker_invalid")
    binding = dict(
        collection_name=parallel_collection_name(model_fingerprint),
        model_fingerprint=model_fingerprint,
        chunker=chunker,
    )
    if set(binding) != set(BINDING_FIELDS):
        raise ValueError("embedder_binding_fields_changed")
    if current is not None and (
        current.get("collection_name") == binding["collection_name"]
        or current.get("model_fingerprint") == model_fingerprint
    ):
        raise ValueError("embedder_binding_not_parallel")
    return binding, binding_id(binding)
