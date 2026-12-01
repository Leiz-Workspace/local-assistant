"""Test fail-closed RAG deployment readiness and namespace ownership fences."""

from types import SimpleNamespace
from uuid import UUID, uuid4
import json
import os
from pathlib import Path

import pytest

from src.infrastructure import rag_deployment


OWNER = UUID("00000000-0000-0000-0000-000000000001")
SELECTION = json.loads(
    (
        Path(__file__).resolve().parents[1] / "configs/embedding-selected.json"
    ).read_text()
)


def resources(namespace=OWNER):
    """Build inert resource doubles without network or Vault access."""
    storage = SimpleNamespace(namespace_id=namespace)
    files = SimpleNamespace(storage=storage)
    ingestion = SimpleNamespace(
        selection=SELECTION,
        encoder=object(),
        vectors=object(),
        files=files,
    )
    return ingestion, object()


def test_readiness_is_explicitly_disabled_by_default(monkeypatch, tmp_path):
    """Do not activate lifecycle services merely because injected adapters exist."""
    monkeypatch.delenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", raising=False)
    monkeypatch.setenv("ASSISTANT_HARNESS_NAMESPACE_ID", str(OWNER))
    ingestion, artifacts = resources()
    result = rag_deployment.assess_rag_readiness(ingestion, artifacts, tmp_path)
    assert not result.ready
    assert result.reasons == ("deployment_not_enabled",)


def test_readiness_reports_missing_prerequisites_without_secret_values(
    monkeypatch, tmp_path
):
    """Return stable refusal reasons and never require a Vault call while disabled."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.delenv("ASSISTANT_HARNESS_NAMESPACE_ID", raising=False)
    result = rag_deployment.assess_rag_readiness(None, None, tmp_path)
    assert not result.ready
    assert set(result.reasons) == {
        "namespace_missing_or_invalid",
        "artifact_store_missing",
        "ingestion_service_missing",
    }


def test_readiness_rejects_foreign_namespace(monkeypatch, tmp_path):
    """Prevent a harness owner from adopting an ingestion resource in another namespace."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_HARNESS_NAMESPACE_ID", str(OWNER))
    ingestion, artifacts = resources(uuid4())
    monkeypatch.setattr(rag_deployment, "_vault_key_available", lambda path: True)
    result = rag_deployment.assess_rag_readiness(ingestion, artifacts, tmp_path)
    assert not result.ready
    assert "namespace_owner_mismatch" in result.reasons


def test_factory_stays_disabled_without_database_or_flag(monkeypatch, tmp_path):
    """The harness deployment remains inert without an explicit deployment flag."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", raising=False)
    deployment, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert deployment is None
    assert readiness.reasons == (
        "deployment_not_enabled",
        "namespace_missing_or_invalid",
        "ingestion_service_missing",
    )


def test_factory_rejects_foreign_owner(monkeypatch, tmp_path):
    """Do not construct adapters when the configured owner differs from the namespace."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_HARNESS_NAMESPACE_ID", str(OWNER))
    monkeypatch.setenv("ASSISTANT_RAG_OWNER_ID", str(uuid4()))
    monkeypatch.setattr(
        rag_deployment, "_vault_secret", lambda path: "secret-not-logged"
    )
    monkeypatch.setattr(rag_deployment, "_approved_selection", lambda: SELECTION)
    deployment, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert deployment is None
    assert "namespace_owner_mismatch" in readiness.reasons


@pytest.mark.asyncio
async def test_factory_closes_owned_qdrant_without_secret_environment(
    monkeypatch, tmp_path
):
    """Construct and close only the owned adapter while keeping credentials out of process env."""
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_HARNESS_NAMESPACE_ID", str(OWNER))
    monkeypatch.delenv("ASSISTANT_RAG_OWNER_ID", raising=False)
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    monkeypatch.setattr(
        rag_deployment, "_vault_secret", lambda path: "secret-not-logged"
    )
    monkeypatch.setattr(rag_deployment, "_approved_selection", lambda: SELECTION)
    closed = []

    class Vectors:
        async def close(self):
            closed.append(True)

    monkeypatch.setattr(rag_deployment, "QdrantIngestion", lambda *args: Vectors())
    deployment, readiness = rag_deployment.create_harness_rag(object(), tmp_path)
    assert readiness.ready
    assert deployment is not None
    assert "QDRANT_API_KEY" not in os.environ
    await deployment.shutdown()
    assert closed == [True]
