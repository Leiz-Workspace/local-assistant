"""Offline per-file index timing through the production HarnessIndexService (ADR-221 §4.3, PR 2).

Each sample file is put into a fresh ArtifactStore under a throwaway directory and indexed
once with ``HarnessIndexService.index(wait=True)``, the call background jobs make. Reading,
sandboxed PDF/Office extraction, chunking, the ingestion plan and the journal writes are
the production code; the encoder and the vector store are in-process fakes and the exact
token preflight is skipped. The times therefore bound the work before embedding and are
not the end-to-end time of a real index (which adds CPU embedding and Qdrant writes, and
is what the 300 s job ceiling covers). Nothing here calls CORE, Qdrant, Vault or the app.

The report names samples by position, suffix, size and a digest prefix, never by file name
or content. Usage, from the repository root:

    .venv/bin/python -m benchmarks.index_timing [FILE ...] [--text-kib 256] [--json out.json]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from src.application.services.harness_index import (
    INDEX_TYPES,
    HarnessIndexError,
    HarnessIndexService,
)
from src.infrastructure.artifact_store import ArtifactStore

ROOT = Path(__file__).resolve().parents[1]
OWNER = UUID("00000000-0000-4000-8000-00000000d221")
SELECTION_PATH = ROOT / "configs/embedding-selected.json"
# Public fixtures of the repository, one per document reader.
DEFAULT_SAMPLES = (
    ROOT / "tests/fixtures/pdf/native-pages.pdf",
    ROOT / "tests/fixtures/docx/styled-table.docx",
    ROOT / "tests/fixtures/xlsx/styled-formulas.xlsx",
)
MAX_TEXT_KIB = 1024
JOB_CEILING_SECONDS = 300.0


class FakeEncoder:
    """Return a batch carrying the plan's fingerprint without embedding anything."""

    def __init__(self):
        self.chunks = 0

    async def encode(self, plan):
        self.chunks += len(plan.points)
        return SimpleNamespace(model_fingerprint=plan.model_fingerprint)


class FakeVectors:
    """Stage and activate every planned point in memory."""

    def __init__(self):
        self.points = 0

    async def upsert(self, plan, batch):
        self.points += len(plan.points)

    async def activate(self, plan, batch):
        return [point.point_id for point in plan.points]


def synthetic_text(kib):
    """A deterministic Vietnamese markdown sample of about ``kib`` KiB."""
    line = (
        "Mục {n}: Báo cáo tiến độ dự án, chi phí 1.250.000 đồng, "
        "người phụ trách nhóm kỹ thuật, hạn chót ngày {d}/12/2026.\n"
    )
    out, size, number = [], 0, 0
    while size < kib * 1024:
        number += 1
        text = (f"## Phần {number // 20 + 1}\n" if number % 20 == 1 else "") + (
            line.format(n=number, d=number % 28 + 1)
        )
        out.append(text)
        size += len(text.encode())
    return "".join(out).encode()


def samples(paths, text_kib):
    """Return (suffix, bytes) for each sample; the synthetic text sample comes last."""
    found = []
    for path in paths:
        path = Path(path)
        suffix = path.suffix.lower().lstrip(".")
        if suffix not in INDEX_TYPES:
            raise SystemExit(f"index_type_unsupported: .{suffix}")
        found.append((suffix, path.read_bytes()))
    if text_kib:
        if not 0 < text_kib <= MAX_TEXT_KIB:
            raise SystemExit(f"--text-kib must be between 1 and {MAX_TEXT_KIB}")
        found.append(("md", synthetic_text(text_kib)))
    return found


async def measure(items, workdir, *, clock=time.perf_counter):
    """Index each (suffix, data) once in a fresh store under ``workdir``; return one row each."""
    selection = json.loads(SELECTION_PATH.read_text())
    store = ArtifactStore(Path(workdir) / "state", free_reserve_bytes=0)
    encoder, vectors = FakeEncoder(), FakeVectors()
    service = HarnessIndexService(
        store,
        Path(workdir) / "index",
        selection=selection,
        encoder=encoder,
        vectors=vectors,
        namespace_id=OWNER,
    )
    rows = []
    try:
        for number, (suffix, data) in enumerate(items, start=1):
            stored = store.put(
                OWNER,
                data,
                name=f"sample-{number}.{suffix}",
                kind="files",
                source="upload",
            )
            file_id = UUID(str(stored["id"]))
            started = clock()
            error = None
            try:
                record = await service.index(OWNER, file_id, wait=True)
            except HarnessIndexError as refusal:
                record, error = {}, refusal.code
            seconds = clock() - started
            rows.append(
                {
                    "sample": number,
                    "suffix": suffix,
                    "bytes": len(data),
                    "sha256_12": hashlib.sha256(data).hexdigest()[:12],
                    "state": record.get("state", "failed"),
                    "error": error,
                    "chunks": record.get("chunks"),
                    "chunk_max_bytes": record.get("chunk_max_bytes"),
                    "text_truncated": bool(record.get("text_truncated")),
                    "seconds": round(seconds, 4),
                }
            )
    finally:
        await service.close()
        store.close()
    return rows


def report(rows):
    """The full report: method, per-file rows and totals."""
    return {
        "method": "harness_index_offline_v1",
        "encoder": "fake",
        "vectors": "fake",
        "token_preflight": "skipped",
        "measures": "read + sandboxed extraction + chunking + plan + journal, no embedding",
        "job_ceiling_seconds": JOB_CEILING_SECONDS,
        "files": rows,
        "total_seconds": round(sum(row["seconds"] for row in rows), 4),
        "max_seconds": max((row["seconds"] for row in rows), default=0.0),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "files", nargs="*", help="sample files (default: repo fixtures)"
    )
    parser.add_argument(
        "--text-kib", type=int, default=256, help="synthetic text size, 0 to skip"
    )
    parser.add_argument(
        "--workdir",
        type=Path,
        default=Path.home() / ".cache",
        help="parent of the throwaway store (default ~/.cache; /tmp is a small tmpfs)",
    )
    parser.add_argument("--json", type=Path, help="also write the report here")
    args = parser.parse_args(argv)
    items = samples(args.files or DEFAULT_SAMPLES, args.text_kib)
    args.workdir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="aevra-index-timing-", dir=args.workdir
    ) as work:
        result = report(asyncio.run(measure(items, work)))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.json is not None:
        args.json.write_text(text + "\n")
    sys.stdout.write(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
