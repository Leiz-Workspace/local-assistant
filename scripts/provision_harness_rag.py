"""Idempotently provision the owner-bound harness RAG namespace record and its Qdrant collection.

Dry run is the default: it reads the approved selection and the private ingestion
configuration, inspects the collection read-only and reports what ``--apply`` would do.
``--apply`` creates or reconciles only the approved, owner-tagged collection (never deletes)
and then writes ``<state-dir>/index/rag_namespace.json`` atomically with mode 0600.

The owner always comes from the ingestion configuration file's ``owner_id``; there is no
owner argument.  An existing record bound to another owner or collection is never replaced.
Credentials are never printed or logged.

Usage (from ``ai/``):
    uv run --no-sync python scripts/provision_harness_rag.py \\
        --state-dir <AEVRA_STATE_DIR>/aevra-core-stack/harness \\
        --ingestion-config <ASSISTANT_INGESTION_CONFIG_FILE> [--apply]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.services.file_storage_policy import StoragePolicyError  # noqa: E402
from src.infrastructure.qdrant_ingestion import QdrantIngestion  # noqa: E402
from src.infrastructure.qwen_embedding import model_artifacts_present  # noqa: E402
from src.infrastructure.rag_deployment import (  # noqa: E402
    RagConfigurationError,
    approved_selection,
    load_namespace_record,
    namespace_record,
    namespace_record_path,
    read_ingestion_credentials,
)

logger = logging.getLogger("provision_harness_rag")


class ProvisionRefused(Exception):
    """Stop provisioning with one stable operator-facing code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def check_state_dir(state_dir) -> Path:
    """Require an existing owner-only harness state directory that is not a symlink."""
    path = Path(state_dir)
    if not path.is_absolute():
        raise ProvisionRefused("state_dir_relative")
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ProvisionRefused("state_dir_missing") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ProvisionRefused("state_dir_invalid")
    index = path / "index"
    if index.is_symlink() or (index.exists() and not index.is_dir()):
        raise ProvisionRefused("state_dir_invalid")
    return path


def record_state(state_dir: Path, selection, owner) -> str:
    """Classify the existing record as missing, current, or a conflicting binding."""
    try:
        recorded = load_namespace_record(state_dir, selection)
    except RagConfigurationError as error:
        if error.code == "namespace_record_missing":
            return "missing"
        raise ProvisionRefused(error.code) from None
    if recorded != owner:
        raise ProvisionRefused("namespace_owner_mismatch")
    return "current"


def write_record(state_dir: Path, record: dict) -> Path:
    """Atomically create the 0600 record inside a 0700 index directory and fsync both."""
    target = namespace_record_path(state_dir)
    target.parent.mkdir(mode=0o700, exist_ok=True)
    os.chmod(target.parent, 0o700)
    data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    descriptor, temporary = tempfile.mkstemp(prefix=".rag-ns-", dir=target.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return target


async def collection_state(vectors) -> str:
    """Inspect the approved collection read-only: missing, owned, or refused."""
    try:
        result = await vectors.owned()
    except StoragePolicyError as error:
        if error.code == "ingestion_collection_not_owned":
            raise ProvisionRefused("collection_not_owned") from None
        raise ProvisionRefused("qdrant_unavailable") from None
    return "missing" if result is None else "owned"


async def provision(
    state_dir,
    ingestion_config,
    *,
    apply=False,
    selection_loader=approved_selection,
    vectors_factory=QdrantIngestion,
    artifacts_present=model_artifacts_present,
):
    """Return a secret-free report; mutate Qdrant and the record only when ``apply`` is true."""
    try:
        selection = selection_loader()
        owner, key = read_ingestion_credentials(ingestion_config)
    except RagConfigurationError as error:
        raise ProvisionRefused(error.code) from None
    state = check_state_dir(state_dir)
    record = namespace_record(selection, owner)
    existing = record_state(state, selection, owner)
    try:
        vectors = vectors_factory(selection, owner, key)
    except (ValueError, TypeError, KeyError):
        raise ProvisionRefused("rag_configuration_unavailable") from None
    del key
    try:
        collection = await collection_state(vectors)
        report = {
            "mode": "apply" if apply else "dry_run",
            "owner_id": str(owner),
            "namespace_id": record["namespace_id"],
            "collection_name": record["collection_name"],
            "collection": collection,
            "record": existing,
            "qwen_artifacts_present": bool(artifacts_present(selection)),
            "actions": [],
        }
        if not apply:
            report["actions"] = [
                "ensure_collection_and_payload_indexes"
                if collection == "missing"
                else "verify_payload_indexes",
                "write_namespace_record" if existing == "missing" else "keep_record",
            ]
            return report
        try:
            await vectors.ensure()
        except StoragePolicyError as error:
            code = (
                "collection_not_owned"
                if error.code == "ingestion_collection_not_owned"
                else "collection_provision_failed"
            )
            raise ProvisionRefused(code) from None
        report["actions"].append(
            "collection_created" if collection == "missing" else "collection_verified"
        )
        report["collection"] = "owned"
        if existing == "missing":
            try:
                write_record(state, record)
            except OSError:
                raise ProvisionRefused("namespace_record_write_failed") from None
            report["actions"].append("namespace_record_written")
        else:
            report["actions"].append("namespace_record_unchanged")
        # Re-read through the same loader the harness uses so the result is proven readable.
        try:
            reread = load_namespace_record(state, selection)
        except RagConfigurationError as error:
            raise ProvisionRefused(error.code) from None
        if reread != owner:
            raise ProvisionRefused("namespace_record_invalid")
        report["record"] = "current"
        logger.info(
            "harness_rag_provisioned collection=%s record=%s",
            report["collection"],
            report["record"],
        )
        return report
    finally:
        await vectors.close()


def parse_args(argv=None):
    """Parse operator arguments; the owner is deliberately not an argument."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--state-dir",
        required=True,
        help="absolute harness state directory (<AEVRA_STATE_DIR>/<stack>/harness)",
    )
    parser.add_argument(
        "--ingestion-config",
        default=os.environ.get("ASSISTANT_INGESTION_CONFIG_FILE"),
        help="private 0600 JSON with exactly owner_id and api_key",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="create/verify the collection and write the record (default: dry run)",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    """Print one JSON report or refusal; exit 0 on success and 2 on refusal."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    args = parse_args(argv)
    try:
        if not args.ingestion_config:
            raise ProvisionRefused("ingestion_config_missing")
        report = asyncio.run(
            provision(args.state_dir, args.ingestion_config, apply=args.apply)
        )
    except ProvisionRefused as error:
        logger.warning("harness_rag_provision_refused reason=%s", error.code)
        print(json.dumps({"refused": error.code}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
