"""Idempotently provision the owner-bound harness RAG namespace record and its Qdrant collection.

Dry run is the default: it reads the approved selection and the private ingestion
configuration, inspects the collection read-only and reports what ``--apply`` would do.
``--apply`` creates or reconciles only the approved, owner-tagged collection (never deletes)
and then writes ``<state-dir>/index/rag_namespace.json`` atomically with mode 0600.

The owner always comes from the ingestion configuration file's ``owner_id``; there is no
owner argument.  An existing record bound to another owner is never replaced.  A record of the
same owner that is stale (the approved selection changed its collection or model fingerprint,
for example after the documented E5 rollback) is replaced only with ``--apply --rebind-stale``;
the old collection and its points stay in Qdrant.  A rebind also marks every journal row of
that owner that was active or in flight (``<state-dir>/index/journal.json``) as ``stale``, so
``/index`` re-embeds each file into the new collection instead of reporting the old record.
Run it while the app is stopped: the app reads the record and the journal only at start.
Credentials are never printed or logged.

Usage (from ``ai/``):
    uv run --no-sync python scripts/provision_harness_rag.py \\
        --state-dir <AEVRA_STATE_DIR>/aevra-core-stack/harness \\
        --ingestion-config <ASSISTANT_INGESTION_CONFIG_FILE> [--apply [--rebind-stale]]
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
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.services.file_storage_policy import StoragePolicyError  # noqa: E402
from src.application.services.harness_index import MAX_JOURNAL_BYTES  # noqa: E402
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


def record_state(state_dir: Path, selection, owner, *, rebind_stale=False) -> str:
    """Classify the existing record as missing, current, stale, or a conflicting binding.

    "stale" is returned only with ``rebind_stale`` and only for a well-formed record of the same
    owner; anything else that does not match the approved selection is refused.
    """
    try:
        recorded = load_namespace_record(state_dir, selection)
    except RagConfigurationError as error:
        if error.code == "namespace_record_missing":
            return "missing"
        if error.code == "namespace_record_stale" and rebind_stale:
            try:
                previous = load_namespace_record(state_dir)
            except RagConfigurationError as again:
                raise ProvisionRefused(again.code) from None
            if previous != owner:
                raise ProvisionRefused("namespace_owner_mismatch") from None
            return "stale"
        raise ProvisionRefused(error.code) from None
    if recorded != owner:
        raise ProvisionRefused("namespace_owner_mismatch")
    return "current"


JOURNAL_NAME = "journal.json"
# Rows in these states either have points in the old collection or will write them there.
REBIND_STATES = frozenset({"active", "queued", "indexing"})


def journal_rows(state_dir: Path):
    """Read the harness index journal strictly; a missing journal has no rows."""
    path = state_dir / "index" / JOURNAL_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise ProvisionRefused("index_journal_unavailable") from None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
    ):
        raise ProvisionRefused("index_journal_invalid")
    if info.st_size > MAX_JOURNAL_BYTES:
        raise ProvisionRefused("index_journal_too_large")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(MAX_JOURNAL_BYTES + 1)
    except OSError:
        raise ProvisionRefused("index_journal_unavailable") from None
    if len(raw) > MAX_JOURNAL_BYTES:
        raise ProvisionRefused("index_journal_too_large")
    try:
        rows = json.loads(raw)
    except (ValueError, TypeError):
        raise ProvisionRefused("index_journal_invalid") from None
    if not isinstance(rows, dict) or not all(
        isinstance(row, dict) for row in rows.values()
    ):
        raise ProvisionRefused("index_journal_invalid")
    return rows


def rebound_keys(rows: dict, owner) -> list:
    """List the owner's journal rows whose points belong to the old binding."""
    prefix = f"{owner}:"
    return sorted(
        key
        for key, row in rows.items()
        if key.startswith(prefix)
        and row.get("owner_id") == str(owner)
        and row.get("state") in REBIND_STATES
    )


def invalidate_journal(state_dir: Path, owner) -> int:
    """Mark the owner's active and in-flight rows stale so every file is embedded again."""
    rows = journal_rows(state_dir)
    keys = rebound_keys(rows, owner)
    if not keys:
        return 0
    now = datetime.now(UTC).isoformat(timespec="microseconds")
    updated = dict(rows)
    for key in keys:
        row = dict(rows[key])
        row.pop("point_ids", None)
        row.update(state="stale", stale_reason="namespace_rebound", updated_at=now)
        updated[key] = row
    data = json.dumps(
        updated, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    if len(data) > MAX_JOURNAL_BYTES:
        raise ProvisionRefused("index_journal_too_large")
    try:
        atomic_write(state_dir / "index" / JOURNAL_NAME, data, ".journal-")
    except OSError:
        raise ProvisionRefused("index_journal_write_failed") from None
    return len(keys)


def write_record(state_dir: Path, record: dict) -> Path:
    """Atomically create the 0600 record inside a 0700 index directory and fsync both."""
    target = namespace_record_path(state_dir)
    data = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    return atomic_write(target, data, ".rag-ns-")


def atomic_write(target: Path, data: bytes, prefix: str) -> Path:
    """Replace one 0600 file inside the 0700 index directory and fsync both."""
    target.parent.mkdir(mode=0o700, exist_ok=True)
    os.chmod(target.parent, 0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=prefix, dir=target.parent)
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
    rebind_stale=False,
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
    existing = record_state(state, selection, owner, rebind_stale=rebind_stale)
    # Read the journal before any mutation so a malformed one refuses the whole rebind.
    stale_rows = (
        len(rebound_keys(journal_rows(state), owner)) if existing == "stale" else 0
    )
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
        if existing == "stale":
            report["journal_rows_rebound"] = stale_rows
        if not apply:
            report["actions"] = [
                "ensure_collection_and_payload_indexes"
                if collection == "missing"
                else "verify_payload_indexes",
                {
                    "missing": "write_namespace_record",
                    "stale": "replace_stale_namespace_record",
                }.get(existing, "keep_record"),
            ]
            if existing == "stale":
                report["actions"].append("mark_index_journal_stale")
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
        if existing == "stale":
            # Invalidate first: if the record write then fails, the old record still refuses
            # readiness and the stale rows are simply embedded again after the next rebind.
            report["journal_rows_rebound"] = invalidate_journal(state, owner)
            report["actions"].append("index_journal_marked_stale")
        if existing in {"missing", "stale"}:
            try:
                write_record(state, record)
            except OSError:
                raise ProvisionRefused("namespace_record_write_failed") from None
            report["actions"].append(
                "namespace_record_written"
                if existing == "missing"
                else "stale_namespace_record_replaced"
            )
            if existing == "stale":
                logger.info(
                    "harness_rag_namespace_record_rebound collection=%s",
                    record["collection_name"],
                )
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
    parser.add_argument(
        "--rebind-stale",
        action="store_true",
        help=(
            "replace a stale record of the same owner after the approved selection changed; "
            "the old collection is kept and the owner's index journal rows are marked stale "
            "so every file is embedded again (dry run reports it without --apply)"
        ),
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
            provision(
                args.state_dir,
                args.ingestion_config,
                apply=args.apply,
                rebind_stale=args.rebind_stale,
            )
        )
    except ProvisionRefused as error:
        logger.warning("harness_rag_provision_refused reason=%s", error.code)
        refusal = {"refused": error.code}
        if error.code == "namespace_record_stale":
            # The selection changed under an existing record of this owner (runbook 2.1).
            refusal["recovery"] = "--apply --rebind-stale"
        print(json.dumps(refusal))
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
