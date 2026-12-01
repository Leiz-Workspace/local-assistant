"""Fail-closed operator readiness checks for the harness RAG deployment."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from src.application.services.ingestion_contract import validate_model_contract

ROOT = Path(__file__).resolve().parents[2]
INFRAS_SCRIPTS = ROOT.parent / "infras" / "scripts"


@dataclass(frozen=True)
class RagReadiness:
    """Expose bounded readiness facts and safe operator-facing refusal reasons."""

    ready: bool
    reasons: tuple[str, ...]
    namespace_id: UUID | None = None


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
