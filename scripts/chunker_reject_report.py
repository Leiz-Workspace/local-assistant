"""Report chunk-size ladder refusals per chunker and size over a harness library (ADR-221 §4.6).

Read-only: it opens the library's files/ manifests and content with O_RDONLY, checks each
file's size and SHA-256 like ArtifactStore.open, and never takes the store lock, writes a
journal, touches Qdrant or calls CORE. Extraction runs through the same sandboxed readers
as the harness index. The output is aggregate counts only (no file names or identifiers).

    uv run --no-sync python scripts/chunker_reject_report.py --state-dir DIR [--preflight]

For each indexable file, chunker (structured-chunks-v1, structured-chunks-v2) and ladder
size it builds the harness chunk view and the ingestion plan, and with --preflight counts
tokens with the offline Qwen tokenizer. It then replays HarnessIndexService._start's ladder:
the first size that fits, or the refusal (chunk_limits_exceeded at the first size,
index_chunk_limit at a smaller one, index_token_limit when no size fits).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import stat
import sys
import tempfile
from collections import Counter
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.application.services.document_chunks import CHUNK_VERSION  # noqa: E402
from src.application.services.document_chunks_v2 import CHUNKER_V2  # noqa: E402
from src.application.services.file_storage_policy import StoragePolicyError  # noqa: E402
from src.application.services.harness_index import (  # noqa: E402
    CHUNK_BYTES_LADDER,
    DEFAULT_CHUNK_BYTES,
    INDEX_TYPES,
    HarnessIndexError,
    HarnessIndexService,
)
from src.application.services.ingestion_contract import plan_ingestion  # noqa: E402
from src.application.services.harness_index import PREFLIGHT_FAULTS  # noqa: E402
from src.infrastructure.artifact_store import (  # noqa: E402
    MAX_MANIFEST_BYTES,
    ArtifactStoreError,
    canonical_uuid,
    validate_manifest,
)

LOGGER = logging.getLogger("chunker_reject_report")
CHUNKERS = (CHUNK_VERSION, CHUNKER_V2)
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# What ArtifactStore.load_manifest skips an entry on.
MANIFEST_FAULTS = (OSError, ValueError, TypeError, KeyError, ArtifactStoreError)
# A file that vanished or changed while the report ran (ArtifactStore.open would refuse it).
CONTENT_FAULTS = (OSError, ValueError, KeyError)


class ReadOnlyFiles:
    """The files/ items of one harness state directory, opened read-only and verified."""

    def __init__(self, state_dir):
        self.base = Path(state_dir) / "files"
        self.items = {}
        self.skipped = 0
        self.owners_unreadable = 0
        for owner_dir in sorted(self.base.iterdir()):
            owner = owner_dir.name
            if canonical_uuid(owner) is None or not owner_dir.is_dir():
                continue
            try:
                names = sorted(os.listdir(owner_dir))
            except OSError:
                # An owner directory that cannot be listed is counted, not silently empty.
                self.owners_unreadable += 1
                continue
            for path in (owner_dir / name for name in names if name.endswith(".json")):
                identifier = path.name[:-5]
                if canonical_uuid(identifier) is None:
                    continue
                try:
                    descriptor = os.open(path, READ_FLAGS)
                    with os.fdopen(descriptor, "rb") as stream:
                        raw = stream.read(MAX_MANIFEST_BYTES + 1)
                    if len(raw) > MAX_MANIFEST_BYTES:
                        raise ValueError("manifest_size")
                    row = validate_manifest(json.loads(raw), owner, "files", identifier)
                    # The content checks of ArtifactStore.load_manifest.
                    info = os.stat(owner_dir / identifier, follow_symlinks=False)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_size != row["size"]
                    ):
                        raise ValueError("content_mismatch")
                except MANIFEST_FAULTS:
                    self.skipped += 1
                    continue
                self.items[UUID(identifier)] = row

    def owners(self):
        return sorted({UUID(row["owner_id"]) for row in self.items.values()})

    def files(self, owner):
        return [
            file_id
            for file_id, row in sorted(self.items.items())
            if row["owner_id"] == str(owner)
        ]

    def owned(self, owner, kind, file_id):
        row = self.items.get(file_id)
        if row is None or row["owner_id"] != str(owner) or kind != "files":
            raise KeyError("file_not_found")
        return row

    def open(self, owner, file_id, kind):
        row = self.owned(owner, kind, file_id)
        descriptor = os.open(self.base / row["owner_id"] / row["id"], READ_FLAGS)
        stream = os.fdopen(descriptor, "rb")
        try:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != row["size"]:
                raise ValueError("content_mismatch")
            digest = hashlib.sha256()
            while block := stream.read(1024 * 1024):
                digest.update(block)
            if digest.hexdigest() != row["sha256"]:
                raise ValueError("content_mismatch")
            stream.seek(0)
        except BaseException:
            stream.close()
            raise
        return row, stream


def attempt(service, owner, row, size, selection, preflight):
    """One (chunker, size) try: ("ok", chunks) or (refusal code, None)."""
    try:
        view = service._make_view(owner, row, size)
        plan = plan_ingestion(row, owner, service.namespace_id, view, selection)
    except (StoragePolicyError, HarnessIndexError) as error:
        return error.code, None
    if preflight is not None:
        # The mapping of HarnessIndexService._fits.
        try:
            preflight(plan)
        except StoragePolicyError as error:
            if error.code == "ingestion_token_limit":
                return "token_over", None
            if error.code == "ingestion_token_busy":
                return "index_busy", None
            if error.code in PREFLIGHT_FAULTS:
                return "index_token_preflight_failed", None
            return error.code, None
        except Exception:
            return "index_token_preflight_failed", None
    return "ok", len(plan.points)


def ladder_outcome(results):
    """Replay HarnessIndexService._start over the per-size results of one file."""
    for size in CHUNK_BYTES_LADDER:
        code, _ = results[size]
        if code == "ok":
            return f"accepted_{size}"
        if code == "chunk_limits_exceeded":
            return (
                "chunk_limits_exceeded"
                if size == DEFAULT_CHUNK_BYTES
                else "index_chunk_limit"
            )
        if code != "token_over":
            return code
    return "index_token_limit"


def report(state_dir, *, selection, preflight=None, namespace_id=None):
    """Return the aggregate report dictionary for one state directory."""
    library = ReadOnlyFiles(state_dir)
    suffixes = Counter()
    per_size = {
        chunker: {size: Counter() for size in CHUNK_BYTES_LADDER}
        for chunker in CHUNKERS
    }
    chunk_totals = {
        chunker: {size: 0 for size in CHUNK_BYTES_LADDER} for chunker in CHUNKERS
    }
    outcomes = {chunker: Counter() for chunker in CHUNKERS}
    unreadable = 0
    with tempfile.TemporaryDirectory(prefix="chunker-report-") as scratch:
        for owner in library.owners():
            service = HarnessIndexService(
                library,
                Path(scratch) / str(owner),
                selection=selection,
                namespace_id=namespace_id or owner,
            )
            for file_id in library.files(owner):
                try:
                    row = service._source(owner, file_id)
                except HarnessIndexError:
                    unreadable += 1
                    continue
                name = row["name"]
                suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if suffix not in INDEX_TYPES:
                    continue
                suffixes[suffix] += 1
                unreadable_file = False
                for chunker in CHUNKERS:
                    # One service keeps the extracted text cached across chunkers.
                    service.chunker = chunker
                    try:
                        results = {
                            size: attempt(
                                service, owner, row, size, selection, preflight
                            )
                            for size in CHUNK_BYTES_LADDER
                        }
                    except CONTENT_FAULTS:
                        # Never a path or an identifier in the output: just count it.
                        unreadable_file = True
                        results = {
                            size: ("unreadable", None) for size in CHUNK_BYTES_LADDER
                        }
                    for size, (code, chunks) in results.items():
                        per_size[chunker][size][code] += 1
                        if chunks is not None:
                            chunk_totals[chunker][size] += chunks
                    outcomes[chunker][ladder_outcome(results)] += 1
                unreadable += unreadable_file
    return {
        "files": sum(suffixes.values()),
        "manifests_skipped": library.skipped,
        "owners_unreadable": library.owners_unreadable,
        "files_unreadable": unreadable,
        "suffixes": dict(sorted(suffixes.items())),
        "preflight": preflight is not None,
        "chunkers": {
            chunker: {
                "per_size": {
                    str(size): dict(sorted(per_size[chunker][size].items()))
                    for size in CHUNK_BYTES_LADDER
                },
                "chunks_when_ok": {
                    str(size): chunk_totals[chunker][size]
                    for size in CHUNK_BYTES_LADDER
                },
                "ladder": dict(sorted(outcomes[chunker].items())),
            }
            for chunker in CHUNKERS
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="count tokens with the offline Qwen tokenizer (qwen_token_preflight)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    # Library and worker logs name files and job ids (a digest of the file identity); the
    # report prints aggregate counts only.
    logging.getLogger("src").setLevel(logging.CRITICAL)
    from src.infrastructure.rag_deployment import approved_selection

    preflight = None
    if args.preflight:
        from src.infrastructure.qwen_token_preflight import preflight_plan

        preflight = preflight_plan
    result = report(args.state_dir, selection=approved_selection(), preflight=preflight)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
