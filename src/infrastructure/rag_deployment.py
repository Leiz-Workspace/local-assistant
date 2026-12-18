"""Fail-closed operator readiness checks for the harness RAG deployment.

The owner and namespace authority is a private provisioning record written by the operator
script ``scripts/provision_harness_rag.py`` into the harness state directory.  The script takes
the owner from the private ingestion configuration file, never from model or request input.
Environment pins (``ASSISTANT_HARNESS_NAMESPACE_ID``, ``ASSISTANT_RAG_OWNER_ID``) are optional
and may only confirm that record; the aevra stack locks every ``ASSISTANT_HARNESS_*`` key, so
the record is the only owner source that works there.

The Qdrant key comes only from the private ingestion configuration file named by
``ASSISTANT_INGESTION_CONFIG_FILE``, after its owner is checked against the record.  There is no
Vault fallback: the app never imports the infrastructure Vault helper and never reads a Vault
token, so it cannot reach the root token kept by the Vault bootstrap file.  Without the file the
deployment refuses with ``ingestion_config_missing``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from src.application.services.ingestion_contract import validate_model_contract
from src.infrastructure.qdrant_ingestion import QdrantIngestion
from src.infrastructure.rag_embedder_arms import (
    EmbedderNotDeployed,
    require_deployable_embedder,
)
from src.infrastructure.qwen_embedding import QwenEmbedding, model_artifacts_present

ROOT = Path(__file__).resolve().parents[2]
ENABLED_FLAG = "ASSISTANT_RAG_DEPLOYMENT_ENABLED"
NAMESPACE_RECORD = Path("index") / "rag_namespace.json"
RECORD_VERSION = 1
RECORD_KEYS = frozenset(
    {"version", "owner_id", "namespace_id", "collection_name", "model_fingerprint"}
)
MAX_PRIVATE_BYTES = 16384
# Removed with the Vault fallback; only named in a log line so old setups learn it is ignored.
REMOVED_VAULT_PATH_ENV = "ASSISTANT_RAG_VAULT_SECRET_PATH"
logger = logging.getLogger(__name__)


class RagConfigurationError(ValueError):
    """Carry one stable operator-facing refusal code and never secret material."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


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


def read_private_bytes(path, code: str) -> bytes:
    """Read an owner-only single-link regular file without following a final symlink."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise RagConfigurationError(f"{code}_missing") from None
    except (OSError, TypeError, ValueError):
        raise RagConfigurationError(f"{code}_invalid") from None
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_mode & 0o077
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or not 1 <= info.st_size <= MAX_PRIVATE_BYTES
        ):
            raise RagConfigurationError(f"{code}_invalid")
        data = os.read(descriptor, MAX_PRIVATE_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(data) > MAX_PRIVATE_BYTES:
        raise RagConfigurationError(f"{code}_invalid")
    return data


def read_ingestion_credentials(path) -> tuple[UUID, str]:
    """Parse the private ingestion configuration (exactly owner_id and api_key) without logging it."""
    if not isinstance(path, (str, os.PathLike)) or not os.path.isabs(path):
        raise RagConfigurationError("ingestion_config_invalid")
    data = read_private_bytes(path, "ingestion_config")
    try:
        value = json.loads(data)
        if not isinstance(value, dict) or set(value) != {"owner_id", "api_key"}:
            raise ValueError("shape")
        if not isinstance(value["owner_id"], str):
            raise ValueError("owner")
        owner = UUID(value["owner_id"])
        key = value["api_key"]
        if (
            not isinstance(key, str)
            or not 32 <= len(key) <= 512
            or any(character.isspace() for character in key)
        ):
            raise ValueError("key")
    except (ValueError, TypeError, RecursionError):
        raise RagConfigurationError("ingestion_config_invalid") from None
    return owner, key


def namespace_record(selection, owner_id: UUID) -> dict:
    """Build the canonical owner-bound record that binds one namespace to the approved collection."""
    if not isinstance(owner_id, UUID):
        raise RagConfigurationError("owner_missing_or_invalid")
    collection = selection["collection"]
    return {
        "version": RECORD_VERSION,
        "owner_id": str(owner_id),
        "namespace_id": str(owner_id),
        "collection_name": collection["collection_name"],
        "model_fingerprint": collection["model_fingerprint"],
    }


def namespace_record_path(state_dir) -> Path:
    """Locate the provisioning record inside the harness state directory."""
    return Path(state_dir) / NAMESPACE_RECORD


def load_namespace_record(state_dir, selection=None) -> UUID:
    """Return the provisioned owner/namespace, refusing missing, foreign-shaped or stale records."""
    path = namespace_record_path(state_dir)
    if path.parent.is_symlink() or Path(state_dir).is_symlink():
        raise RagConfigurationError("namespace_record_invalid")
    data = read_private_bytes(path, "namespace_record")
    try:
        record = json.loads(data)
        if (
            not isinstance(record, dict)
            or set(record) != RECORD_KEYS
            or record["version"] != RECORD_VERSION
            or not isinstance(record["owner_id"], str)
            or not isinstance(record["namespace_id"], str)
        ):
            raise ValueError("shape")
        owner = UUID(record["owner_id"])
        namespace = UUID(record["namespace_id"])
        if str(owner) != record["owner_id"] or str(namespace) != record["namespace_id"]:
            raise ValueError("canonical")
    except (ValueError, TypeError, RecursionError):
        raise RagConfigurationError("namespace_record_invalid") from None
    if namespace != owner:
        raise RagConfigurationError("namespace_owner_mismatch")
    if selection is not None:
        try:
            expected = namespace_record(selection, owner)
        except (KeyError, TypeError):
            raise RagConfigurationError("qwen_selection_invalid") from None
        if record != expected:
            raise RagConfigurationError("namespace_record_stale")
    return owner


def approved_selection():
    """Load the repository-pinned selection only after verifying its owner approval hash.

    The approval record binds the exact selected bytes, including ``status``; any other status
    would need a new owner approval, so ``selected_not_deployed`` is the deployable state.
    """
    # ADR-224 §10: only the approved embedder is deployable; another ASSISTANT_RAG_EMBEDDER
    # keeps RAG off instead of searching or writing with a model the collection was not built by.
    try:
        require_deployable_embedder()
    except EmbedderNotDeployed:
        raise RagConfigurationError(EmbedderNotDeployed.code) from None
    selected_path = ROOT / "configs/embedding-selected.json"
    try:
        selected_bytes = selected_path.read_bytes()
        selection = json.loads(selected_bytes)
        approval_path = (ROOT / selection["approval_record"]).resolve()
        if not approval_path.is_relative_to(ROOT):
            raise RagConfigurationError("qwen_model_approval_invalid")
        approval = json.loads(approval_path.read_text())
    except RagConfigurationError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise RagConfigurationError("qwen_model_approval_invalid") from None
    if (
        not isinstance(approval, dict)
        or approval.get("approval_status") != "OWNER_APPROVED_SELECTION_APPLIED"
        or hashlib.sha256(selected_bytes).hexdigest()
        != approval.get("selected_configuration_sha256")
    ):
        raise RagConfigurationError("qwen_model_approval_invalid")
    try:
        validate_model_contract(selection)
    except Exception:
        raise RagConfigurationError("qwen_selection_invalid") from None
    if selection.get("status") != "selected_not_deployed":
        raise RagConfigurationError("qwen_selection_not_approved")
    return selection


def _env_uuid(name: str, code: str, reasons: list[str]) -> UUID | None:
    """Parse an optional pin; an absent pin is allowed, a malformed one is a refusal."""
    raw = os.environ.get(name, "")
    if not raw:
        return None
    try:
        return UUID(raw)
    except (ValueError, AttributeError):
        reasons.append(code)
        return None


def qdrant_key(owner: UUID) -> str:
    """Return the Qdrant key from the owner-checked ingestion config; there is no other source."""
    path = os.environ.get("ASSISTANT_INGESTION_CONFIG_FILE", "")
    if not path:
        if os.environ.get(REMOVED_VAULT_PATH_ENV):
            # The value is never logged; the line only names the variable that is now ignored.
            logger.warning(
                "harness_rag_removed_setting_ignored name=%s use=ASSISTANT_INGESTION_CONFIG_FILE",
                REMOVED_VAULT_PATH_ENV,
            )
        raise RagConfigurationError("ingestion_config_missing")
    config_owner, key = read_ingestion_credentials(path)
    if config_owner != owner:
        raise RagConfigurationError("namespace_owner_mismatch")
    return key


def _local_reasons(artifacts, history_dir, selection, reasons):
    """Collect secret-free prerequisites and return the provisioned owner when one is valid."""
    pinned_namespace = _env_uuid(
        "ASSISTANT_HARNESS_NAMESPACE_ID", "namespace_missing_or_invalid", reasons
    )
    pinned_owner = _env_uuid(
        "ASSISTANT_RAG_OWNER_ID", "owner_missing_or_invalid", reasons
    )
    if artifacts is None:
        reasons.append("artifact_store_missing")
    owner = None
    if history_dir is None:
        reasons.append("state_dir_missing")
    else:
        try:
            owner = load_namespace_record(history_dir, selection)
        except RagConfigurationError as error:
            reasons.append(error.code)
    if owner is not None and any(
        pin is not None and pin != owner for pin in (pinned_namespace, pinned_owner)
    ):
        reasons.append("namespace_owner_mismatch")
    if (
        pinned_namespace is not None
        and pinned_owner is not None
        and pinned_namespace != pinned_owner
    ):
        reasons.append("namespace_owner_mismatch")
    if selection is not None and not model_artifacts_present(selection):
        reasons.append("qwen_artifacts_missing")
    return owner


def create_harness_rag(artifacts, history_dir):
    """Build the optional database-free deployment, returning bounded readiness on every failure."""
    if os.environ.get(ENABLED_FLAG, "0") != "1":
        return None, assess_rag_readiness(None, artifacts, history_dir)
    reasons: list[str] = []
    selection = None
    try:
        selection = approved_selection()
    except RagConfigurationError as error:
        reasons.append(error.code)
    except Exception:
        reasons.append("rag_configuration_unavailable")
    owner = _local_reasons(artifacts, history_dir, selection, reasons)
    deployment = None
    # Credentials are read only once every secret-free prerequisite already holds.
    if not reasons and owner is not None and selection is not None:
        try:
            key = qdrant_key(owner)
            vectors = QdrantIngestion(selection, owner, key)
            deployment = HarnessRagDeployment(
                selection,
                owner,
                QwenEmbedding(),
                vectors,
                SimpleNamespace(storage=SimpleNamespace(namespace_id=owner)),
            )
        except RagConfigurationError as error:
            reasons.append(error.code)
        except Exception:
            reasons.append("rag_configuration_unavailable")
    readiness = RagReadiness(
        not reasons and deployment is not None, tuple(dict.fromkeys(reasons)), owner
    )
    return deployment, readiness


def assess_rag_readiness(ingestion, artifacts, history_dir) -> RagReadiness:
    """Check local operator intent and existing injected resources without touching Qdrant."""
    reasons: list[str] = []
    enabled = os.environ.get(ENABLED_FLAG, "0") == "1"
    if not enabled:
        reasons.append("deployment_not_enabled")
    selection = getattr(ingestion, "selection", None)
    owner = _local_reasons(
        artifacts,
        history_dir,
        selection if isinstance(selection, dict) else None,
        reasons,
    )
    if ingestion is None:
        reasons.append("ingestion_service_missing")
    else:
        if selection is None:
            reasons.append("qwen_selection_missing")
        else:
            try:
                validate_model_contract(selection)
                if selection.get("status") != "selected_not_deployed":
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
        if owner is not None and storage_namespace != owner:
            reasons.append("namespace_owner_mismatch")
    if enabled and not reasons and owner is not None:
        try:
            qdrant_key(owner)
        except RagConfigurationError as error:
            reasons.append(error.code)
        except Exception:
            reasons.append("rag_configuration_unavailable")
    return RagReadiness(not reasons, tuple(dict.fromkeys(reasons)), owner)
