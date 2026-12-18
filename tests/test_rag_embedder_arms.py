"""ADR-224 §10: ASSISTANT_RAG_EMBEDDER and the parallel-collection binding of a re-index."""

import pytest

from src.application.services.harness_index import (
    CHUNK_VERSION,
    binding_id,
    selection_binding,
)
from src.infrastructure import rag_deployment
from src.infrastructure import rag_embedder_arms as arms

NEMOTRON = "a" * 64


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "qwen3-0.6b"),
        ("", "qwen3-0.6b"),
        ("qwen3-0.6b", "qwen3-0.6b"),
        ("nemotron-3-embed-1b", "nemotron-3-embed-1b"),
        ("qwen3-embedding-4b-q8", "qwen3-embedding-4b-q8"),
        ("Qwen3-0.6B", None),
        ("bge-m3", None),
    ],
)
def test_embedder_setting(value, expected):
    environ = {} if value is None else {arms.EMBEDDER_ENV: value}
    assert arms.embedder_setting(environ) == expected


def test_only_the_approved_embedder_is_deployable():
    assert [k for k, v in arms.EMBEDDERS.items() if v["deployable"]] == ["qwen3-0.6b"]
    assert arms.require_deployable_embedder({}) == "qwen3-0.6b"
    for value in ("nemotron-3-embed-1b", "qwen3-embedding-4b-q8", "x"):
        with pytest.raises(arms.EmbedderNotDeployed):
            arms.require_deployable_embedder({arms.EMBEDDER_ENV: value})


def test_default_leaves_the_approved_selection_unchanged(monkeypatch):
    monkeypatch.delenv(arms.EMBEDDER_ENV, raising=False)
    unset = rag_deployment.approved_selection()
    monkeypatch.setenv(arms.EMBEDDER_ENV, "qwen3-0.6b")
    assert rag_deployment.approved_selection() == unset


@pytest.mark.parametrize("value", ["nemotron-3-embed-1b", "qwen3-embedding-4b-q8", "x"])
def test_another_embedder_keeps_rag_off(monkeypatch, value):
    monkeypatch.setenv(arms.EMBEDDER_ENV, value)
    with pytest.raises(rag_deployment.RagConfigurationError) as error:
        rag_deployment.approved_selection()
    assert error.value.code == "rag_embedder_not_deployed"


def test_harness_rag_reports_the_refusal_and_builds_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv(rag_deployment.ENABLED_FLAG, "1")
    monkeypatch.setenv(arms.EMBEDDER_ENV, "nemotron-3-embed-1b")
    built = []
    monkeypatch.setattr(rag_deployment, "QdrantIngestion", lambda *a: built.append(a))
    monkeypatch.setattr(rag_deployment, "qdrant_key", lambda *a: built.append(a))
    deployment, readiness = rag_deployment.create_harness_rag(tmp_path, tmp_path)
    assert deployment is None and built == []
    assert "rag_embedder_not_deployed" in str(readiness)


def test_parallel_collection_follows_the_ingestion_naming_rule():
    assert arms.parallel_collection_name(NEMOTRON) == f"la_chunks_{NEMOTRON}_v1"
    for bad in ("A" * 64, "a" * 63, "", None, "../" + "a" * 61):
        with pytest.raises(ValueError):
            arms.parallel_collection_name(bad)


def test_parallel_binding_is_a_new_journal_binding():
    current = selection_binding(rag_deployment.approved_selection())
    binding, identifier = arms.parallel_binding(
        NEMOTRON, CHUNK_VERSION, current=current
    )
    assert binding == {
        "collection_name": f"la_chunks_{NEMOTRON}_v1",
        "model_fingerprint": NEMOTRON,
        "chunker": CHUNK_VERSION,
    }
    assert identifier == binding_id(binding) != binding_id(current)
    # The live collection or model can never be the target of a re-index.
    with pytest.raises(ValueError, match="embedder_binding_not_parallel"):
        arms.parallel_binding(
            current["model_fingerprint"], CHUNK_VERSION, current=current
        )
    with pytest.raises(ValueError, match="embedder_chunker_invalid"):
        arms.parallel_binding(NEMOTRON, "Bad Chunker")
