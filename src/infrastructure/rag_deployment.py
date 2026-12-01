"""Fail-closed operator readiness checks for the harness RAG deployment."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from src.application.services.ingestion_contract import validate_model_contract
from src.infrastructure.qdrant_ingestion import QdrantIngestion
from src.infrastructure.qwen_embedding import QwenEmbedding

ROOT = Path(__file__).resolve().parents[2]
INFRAS_SCRIPTS = ROOT.parent / "infras" / "scripts"


@dataclass(frozen=True)
class RagReadiness:
    """Expose bounded readiness facts and safe operator-facing refusal reasons."""

    ready: bool
    reasons: tuple[str, ...]
    namespace_id: UUID | None = None


@dataclass
class HarnessRagDeployment:
    """Own harness-only Qwen/Qdrant adapters without database lifecycle dependencies."""

    selection: dict
    owner_id: UUID
    encoder: object
    vectors: object
    files: object

    async def shutdown(self):
        """Close only the client created for this deployment; never mutate remote collections."""
        await self.vectors.close()


def _vault_secret(secret_path: str):
    """Read a Qdrant credential through Vault without returning it to logs or environment."""
    if str(INFRAS_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(INFRAS_SCRIPTS))
    from vault_static_secret import load_vault_connection, read_static_secret

    secret = read_static_secret(load_vault_connection(), "secret", secret_path)
    key = secret.get("api_key") if secret is not None else None
    return key if isinstance(key, str) and key.strip() else None


def _approved_selection():
    """Load the repository-pinned selection only after verifying its owner approval hash."""
    selected_path = ROOT / "configs/embedding-selected.json"
    selected_bytes = selected_path.read_bytes()
    selection = json.loads(selected_bytes)
    approval_path = (ROOT / selection["approval_record"]).resolve()
    if not approval_path.is_relative_to(ROOT):
        raise ValueError("qwen_model_approval_invalid")
    approval = json.loads(approval_path.read_text())
    if approval.get(
        "approval_status"
    ) != "OWNER_APPROVED_SELECTION_APPLIED" or hashlib.sha256(
        selected_bytes
    ).hexdigest() != approval.get("selected_configuration_sha256"):
        raise ValueError("qwen_model_approval_invalid")
    validate_model_contract(selection)
    if selection.get("status") != "selected_not_deployed":
        raise ValueError("qwen_selection_not_approved")
    return selection


def create_harness_rag(artifacts, history_dir):
    """Build the optional database-free deployment, returning bounded readiness on every failure."""
    if os.environ.get("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "0") != "1":
        return None, assess_rag_readiness(None, artifacts, history_dir)
    reasons = []
    namespace = None
    try:
        namespace = UUID(os.environ.get("ASSISTANT_HARNESS_NAMESPACE_ID", ""))
    except (ValueError, AttributeError):
        reasons.append("namespace_missing_or_invalid")
    try:
        owner = UUID(os.environ.get("ASSISTANT_RAG_OWNER_ID", str(namespace)))
    except (ValueError, AttributeError):
        owner = None
        reasons.append("owner_missing_or_invalid")
    if owner is not None and namespace is not None and owner != namespace:
        reasons.append("namespace_owner_mismatch")
    if artifacts is None:
        reasons.append("artifact_store_missing")
    if history_dir is None:
        reasons.append("state_dir_missing")
    deployment = None
    try:
        selection = _approved_selection()
        if owner is None:
            raise ValueError("owner_missing_or_invalid")
        key = _vault_secret(
            os.environ.get("ASSISTANT_RAG_VAULT_SECRET_PATH", "server/qdrant/admin")
        )
        if key is None:
            reasons.append("qdrant_api_key_missing")
        elif not reasons:
            vectors = QdrantIngestion(selection, owner, key)
            deployment = HarnessRagDeployment(
                selection,
                owner,
                QwenEmbedding(),
                vectors,
                type(
                    "Files",
                    (),
                    {"storage": type("Storage", (), {"namespace_id": namespace})()},
                )(),
            )
    except Exception:
        if "qdrant_api_key_missing" not in reasons:
            reasons.append("rag_configuration_unavailable")
    readiness = RagReadiness(
        not reasons and deployment is not None, tuple(dict.fromkeys(reasons)), namespace
    )
    return deployment, readiness


def _vault_key_available(secret_path: str) -> bool:
    """Read only the Qdrant key through the existing Vault helper; never log its value."""
    if str(INFRAS_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(INFRAS_SCRIPTS))
    from vault_static_secret import load_vault_connection, read_static_secret

    secret = read_static_secret(load_vault_connection(), "secret", secret_path)
    key = secret.get("api_key") if secret is not None else None
    return isinstance(key, str) and bool(key.strip())


def assess_rag_readiness(ingestion, artifacts, history_dir) -> RagReadiness:
    """Check local operator intent and existing injected resources without touching Qdrant."""
    reasons: list[str] = []
    namespace = None
    if os.environ.get("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "0") != "1":
        reasons.append("deployment_not_enabled")
    raw_namespace = os.environ.get("ASSISTANT_HARNESS_NAMESPACE_ID", "")
    try:
        namespace = UUID(raw_namespace)
    except (ValueError, AttributeError):
        reasons.append("namespace_missing_or_invalid")
    if history_dir is None:
        reasons.append("state_dir_missing")
    if artifacts is None:
        reasons.append("artifact_store_missing")
    if ingestion is None:
        reasons.append("ingestion_service_missing")
    else:
        if getattr(ingestion, "selection", None) is None:
            reasons.append("qwen_selection_missing")
        else:
            try:
                validate_model_contract(ingestion.selection)
                if ingestion.selection.get("status") != "selected_not_deployed":
                    reasons.append("qwen_selection_not_approved")
            except Exception:
                reasons.append("qwen_selection_invalid")
        if getattr(ingestion, "encoder", None) is None:
            reasons.append("qwen_encoder_missing")
        if getattr(ingestion, "vectors", None) is None:
            reasons.append("qdrant_adapter_missing")
        storage_namespace = getattr(
            getattr(getattr(ingestion, "files", None), "storage", None),
            "namespace_id",
            None,
        )
        if (
            namespace is not None
            and storage_namespace is not None
            and namespace != storage_namespace
        ):
            reasons.append("namespace_owner_mismatch")
    if os.environ.get("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "0") == "1":
        path = os.environ.get("ASSISTANT_RAG_VAULT_SECRET_PATH", "server/qdrant/admin")
        try:
            if not _vault_key_available(path):
                reasons.append("qdrant_api_key_missing")
        except Exception:
            reasons.append("vault_unavailable")
    return RagReadiness(not reasons, tuple(dict.fromkeys(reasons)), namespace)
