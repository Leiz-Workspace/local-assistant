"""Passive retrieval measurement (ADR-209 §10.4): hit@5 and false inclusion at a threshold τ.

The manifest (JSON, committed with its SHA-256 recorded before the first live run) names the
documents and the questions:

    {"documents": [{"key": "doc1", "path": "<file>"}],
     "questions": [{"id": "q1", "text": "...", "split": "dev|heldout", "expected": "doc1"}],
     "off_topic": [{"id": "o1", "text": "...", "split": "dev|heldout"}]}

Offline (default) the script only checks the manifest. ``--live`` indexes the documents under
a dedicated benchmark owner in a private state directory under ~/.cache, runs every question
through the same retrieval path as passive retrieval (top_k 4, file scope = all documents),
chooses τ on the dev split only, scores the held-out split at that τ, deletes the benchmark
vectors and writes raw results outside git. A live run writes to the shared Qdrant and needs
owner authorization. No question text or passage text is logged.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.services import passive_retrieval  # noqa: E402

LOGGER = logging.getLogger("rag_passive_hit_at_k")
BENCHMARK_OWNER = UUID("00000000-0000-4000-8000-00000000209c")
K = 5
HIT_GATE = 0.8
FALSE_INCLUSION_GATE = 0.10
TAU_CANDIDATES = tuple(round(0.05 * step, 2) for step in range(0, 20))


def load_manifest(path):
    """Read and validate a manifest; return (manifest, sha256)."""
    raw = Path(path).read_bytes()
    manifest = json.loads(raw)
    keys = [item["key"] for item in manifest["documents"]]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate_document_key")
    for item in manifest["questions"]:
        if item["split"] not in {"dev", "heldout"} or item["expected"] not in keys:
            raise ValueError(f"invalid_question {item.get('id')}")
    for item in manifest.get("off_topic", ()):
        if item["split"] not in {"dev", "heldout"}:
            raise ValueError(f"invalid_off_topic {item.get('id')}")
    return manifest, hashlib.sha256(raw).hexdigest()


def included(hits, tau, k=K):
    """The hits passive retrieval would include at τ (best first, at most MAX_HITS)."""
    return passive_retrieval.select_hits(list(hits)[:k], min_score=tau)


def hit_rate(results, tau):
    """Share of questions whose expected document is among the included hits at τ."""
    if not results:
        return 0.0
    hits = sum(
        any(hit["file_key"] == row["expected"] for hit in included(row["hits"], tau))
        for row in results
    )
    return hits / len(results)


def false_inclusion(results, tau):
    """Share of off-topic questions that would get any block at τ."""
    if not results:
        return 0.0
    return sum(bool(included(row["hits"], tau)) for row in results) / len(results)


def choose_tau(questions, off_topic, candidates=TAU_CANDIDATES):
    """τ on the dev split: best hit rate with false inclusion within the gate; ties take the higher τ."""
    best = None
    for tau in candidates:
        if false_inclusion(off_topic, tau) > FALSE_INCLUSION_GATE:
            continue
        key = (hit_rate(questions, tau), tau)
        if best is None or key > best:
            best = key
    return None if best is None else best[1]


def score(results, off_topic):
    """Choose τ on dev, then report both splits at that τ and the pre-registered gates."""
    dev = [row for row in results if row["split"] == "dev"]
    held = [row for row in results if row["split"] == "heldout"]
    off_dev = [row for row in off_topic if row["split"] == "dev"]
    off_held = [row for row in off_topic if row["split"] == "heldout"]
    tau = choose_tau(dev, off_dev)
    if tau is None:
        return {"tau": None, "passed": False, "reason": "no_tau_within_false_inclusion"}
    report = {
        "tau": tau,
        "dev_hit_at_5": hit_rate(dev, tau),
        "heldout_hit_at_5": hit_rate(held, tau),
        "dev_false_inclusion": false_inclusion(off_dev, tau),
        "heldout_false_inclusion": false_inclusion(off_held, tau),
        "counts": {
            "dev": len(dev),
            "heldout": len(held),
            "off_dev": len(off_dev),
            "off_heldout": len(off_held),
        },
    }
    report["passed"] = (
        report["heldout_hit_at_5"] >= HIT_GATE
        and report["heldout_false_inclusion"] <= FALSE_INCLUSION_GATE
    )
    return report


async def live(manifest, state_dir):
    """Index the documents for the benchmark owner, run every question, then delete the vectors."""
    from src.application.services.harness_index import (
        HarnessIndexService,
        HarnessRetrievalService,
    )
    from src.infrastructure.artifact_store import ArtifactStore
    from src.infrastructure.rag_deployment import create_harness_rag

    store = ArtifactStore(state_dir / "artifacts")
    deployment, readiness = create_harness_rag(store, str(state_dir))
    if deployment is None or not readiness.ready:
        raise SystemExit(f"rag_not_ready reasons={','.join(readiness.reasons)}")
    plans = []

    class Recording(HarnessIndexService):
        async def _run(self, plan, row, record):
            plans.append(plan)
            return await super()._run(plan, row, record)

    index = Recording(
        store,
        str(state_dir),
        selection=deployment.selection,
        encoder=deployment.encoder,
        vectors=deployment.vectors,
        namespace_id=readiness.namespace_id,
    )
    retrieval = HarnessRetrievalService(index)
    keys = {}
    try:
        for document in manifest["documents"]:
            path = Path(document["path"])
            row = store.put(
                BENCHMARK_OWNER, path.read_bytes(), name=path.name, kind="files"
            )
            file_id = UUID(str(row["id"]))
            await index.index(BENCHMARK_OWNER, file_id)
            keys[str(file_id)] = document["key"]
        scope = [UUID(value) for value in keys]

        async def ask(item):
            query = passive_retrieval.query_text(item["text"])
            async with retrieval.operation(
                BENCHMARK_OWNER, query, top_k=K, file_ids=scope
            ) as (payload, _):
                return [
                    {
                        "file_key": keys.get(hit["file_id"]),
                        "score": hit["score"],
                        "text": "x",
                    }
                    for hit in payload["hits"]
                ]

        results = [{**item, "hits": await ask(item)} for item in manifest["questions"]]
        off_topic = [
            {**item, "hits": await ask(item)} for item in manifest.get("off_topic", ())
        ]
        return results, off_topic
    finally:
        for plan in plans:
            try:
                await deployment.vectors.delete(plan)
            except Exception as error:
                LOGGER.error(
                    "benchmark_vector_delete_failed code=%s",
                    getattr(error, "code", type(error).__name__),
                )
        await index.close()
        await deployment.shutdown()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--state-dir", default=str(Path.home() / ".cache/aevra-rag-passive-bench")
    )
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    manifest, digest = load_manifest(args.manifest)
    summary = {
        "manifest_sha256": digest,
        "documents": len(manifest["documents"]),
        "questions": len(manifest["questions"]),
        "off_topic": len(manifest.get("off_topic", ())),
    }
    if not args.live:
        print(json.dumps(summary, indent=2))
        return 0
    state_dir = Path(args.state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    results, off_topic = asyncio.run(live(manifest, state_dir))
    report = {**summary, **score(results, off_topic)}
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
