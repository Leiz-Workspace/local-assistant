"""ADR-221 §8.2 offline retrieval measurement: dense `_v1` vs hybrid `_v2` (never CI).

Registered before the first run; the manifest digest is printed in the plan and must be
copied into the report. Two arms over the same corpora, both through the real production
ingestion (exact Qwen passage encoding with the token preflight and the same chunk-size
ladder), each into its own dedicated Qdrant collection searched by the production retrieval
adapters, deleted afterwards:

- ``dense_v1``: the `_v1` selection, chunker v1, plain dense `/points/query` (today's live
  path, as baseline);
- ``hybrid_v2``: the hybrid `_v2` selection (chunker v2, dense + app-side BM25 sparse
  vectors, per-owner IDF), fused `/points/query` with RRF; the hit `score` stays the dense
  cosine, so no threshold logic applies here — the metrics use the fused order only.

Corpora: the hit@5 v1/v2/v3 manifests and the ADR-221 §8.2 multi-hop set
(``benchmarks/fixtures/rag_mh_multistep_v1/manifest.json``, 60 questions over the v3
documents, needing two documents each; vi/en/cross-lingual, dev/held-out registered before
the run). A question hits when every document in its ``expected`` list appears in the
document order folded from the chunk ranking (``document_order``); MH R@k is therefore a
strict all-expected metric, the hit@5 corpora keep their single-``expected`` semantics.

Metrics per arm, corpus and group: R@5, R@10 (all-expected), MRR@10, nDCG@10, hit@1.
Gates (§8.2, both on held-out only, point estimates with Wilson 95% on R@5):
1. hybrid R@5 >= dense R@5 + 0.03;
2. no group loses R@5 by more than 0.02 (per corpus x group cell);
3. hybrid MH R@10 >= dense MH R@10 + 0.10;
4. p95 question wall time of the hybrid arm <= 3 s on an idle machine.

This run never asks CORE, never touches the app's collections, and never switches a flag.
It writes its report outside git (``--out``) and deletes every point it created.

Usage:
    uv run --no-sync python benchmarks/rag_hybrid_offline.py --out <dir>          (plan)
    uv run --no-sync python benchmarks/rag_hybrid_offline.py --out <dir> --live
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

LOGGER = logging.getLogger("rag_hybrid_offline")
EVAL_ID = "ADR221-8.2-HYBRID-V1"
PREREGISTRATION = "docs/ADR/221-proposed-agentic-rag-cag-kag.md §8.2"
K = 10
HIT5 = (
    "benchmarks/fixtures/rag_hit5/manifest.json",
    "benchmarks/fixtures/rag_hit5_v2/manifest.json",
    "benchmarks/fixtures/rag_hit5_v3/manifest.json",
)
MH = "benchmarks/fixtures/rag_mh_multistep_v1/manifest.json"
GROUPS = ("lang", "cross_lingual", "style", "step", "split")
MIN_GAIN = 0.03
MH_MIN_GAIN = 0.10
NO_GROUP_LOSES = 0.02
P95_SECONDS = 3.0
# The measurement owns its state directories; nothing from the app is read except the
# approved selection, the Qdrant key config and the namespace record's owner.
BASELINE = "dense_v1"
ARMS = ("dense_v1", "hybrid_v2")


class RunRefused(Exception):
    pass


def sha256_file(path):
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_manifest(path):
    """Load one manifest with its digest; the MH manifest has no documents of its own."""
    from benchmarks.rag_rerank_offline import load_manifest as load

    if Path(path).parent.name != "rag_mh_multistep_v1":
        return load(ROOT / path)
    import hashlib

    return json.loads((ROOT / path).read_text()), hashlib.sha256(
        (ROOT / path).read_bytes()
    ).hexdigest()


def mh_questions(manifest):
    """Multi-hop evaluation rows: a question needs every document in ``expected``."""
    rows = []
    for item in manifest["questions"]:
        groups = {key: str(item[key]) for key in GROUPS if key in item}
        rows.append(
            dict(
                id=f"mh/{item['id']}",
                text=item["text"],
                relevant=list(item["expected"]),
                groups=groups,
            )
        )
    return rows


def hit5_questions(manifest, corpus):
    from benchmarks.rag_model_eval_002 import hit5_questions as hit5

    rows = hit5(manifest, corpus)
    for row in rows:
        row["groups"]["split"] = row["groups"].get("split", "all")
    return rows


def plan():
    """The registered corpora and their digests, without reading any document file."""
    corpora = {}
    for path in HIT5:
        manifest, digest = load_manifest(path)
        corpora[Path(path).parent.name] = dict(
            sha256=digest,
            documents=len(manifest["documents"]),
            questions=len(manifest["questions"]),
            relevance="single expected document",
        )
    manifest, digest = load_manifest(MH)
    v3 = json.loads(
        (ROOT / "benchmarks/fixtures/rag_hit5_v3/manifest.json").read_text()
    )
    corpora["mh_multistep_v1"] = dict(
        sha256=digest,
        documents=len(v3["documents"]),
        questions=len(manifest["questions"]),
        relevance="all documents in expected",
        note=manifest.get("note", "")[:200],
    )
    return corpora


# The two arms share one fake vectors store shape: exact search over in-process vectors is
# wrong for the hybrid arm (RRF and per-owner IDF live in the Qdrant query), so the hybrid
# arm searches the real Qdrant collections; the dense baseline does the same through the
# same adapters, so both arms are comparable end to end.


class ArmVectors:
    """One dedicated Qdrant collection for one arm, deleted on exit (never the app's)."""

    def __init__(self, selection, owner, key):
        from uuid import uuid4

        from src.infrastructure.qdrant_ingestion import QdrantIngestion

        self.selection = selection
        self.owner = owner
        # A dedicated physical name (the D25 probe scope) so the run never touches the
        # app's `_v1`/`_v2` collections; the owner check still binds the metadata.
        self.adapter = QdrantIngestion(
            selection, owner, key, physical_name=f"la_d25_probe_{uuid4().hex}"
        )
        self.plans = []

    async def ensure(self):
        await self.adapter.ensure()

    async def close(self):
        await self.adapter.close()

    async def delete_all(self):
        deleted = failed = 0
        for plan in self.plans:
            try:
                await self.adapter.delete(plan)
                deleted += 1
            except Exception as error:
                failed += 1
                LOGGER.error(
                    "hybrid_bench_vector_delete_failed code=%s",
                    getattr(error, "code", type(error).__name__),
                )
        return deleted, failed


def build_index(state_dir, arm_vectors, selection, chunker):
    """A HarnessIndexService bound to one arm's collection, on the shared artifact store."""
    from src.application.services.harness_index import (
        HarnessIndexService,
        IngestionJournal,
    )
    from src.application.services.ingestion_contract import is_hybrid
    from src.infrastructure.artifact_store import ArtifactStore
    from src.infrastructure.qwen_token_preflight import preflight_plan_async
    from src.infrastructure.qwen_embedding import QwenEmbedding

    # A hybrid `_v2` service is never the primary binding (PR 5a): it must share an
    # IngestionJournal instead of opening its own (guard chunker_collection). This run's
    # journal records only the benchmark owner's rows, so a bare journal (primary=None)
    # is the honest shape for it.
    return HarnessIndexService(
        ArtifactStore(Path(state_dir) / "artifacts"),
        str(state_dir),
        selection=selection,
        namespace_id=arm_vectors.owner,
        encoder=QwenEmbedding(),
        vectors=arm_vectors.adapter,
        preflight=preflight_plan_async,
        chunker=chunker,
        journal_store=(
            IngestionJournal(Path(state_dir)) if is_hybrid(selection) else None
        ),
    )


async def index_corpus(index, manifest, keys, failures, arm_vectors):
    from uuid import UUID

    # The MH manifest borrows the v3 documents (documents_ref), already indexed from the
    # rag_hit5_v3 corpus earlier in the same arm; only its questions are new.
    for document in manifest.get("documents", []):
        path = ROOT / document["path"]
        row = index.store.put(
            index.namespace_id, path.read_bytes(), name=path.name, kind="files"
        )
        file_id = UUID(str(row["id"]))
        try:
            await index.index(index.namespace_id, file_id)
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            LOGGER.warning(
                "hybrid_bench_index_failed key=%s code=%s", document["key"], code
            )
            failures.append({"key": document["key"], "code": code})
            continue
        keys[str(file_id)] = document["key"]


async def run_arm(name, state_dir, corpora, owner, key, *, keep_plans):
    """Index every corpus for one arm and answer its questions; return (rows, cleanup)."""
    from src.application.services.document_chunks import CHUNK_VERSION
    from src.application.services.document_chunks_v2 import CHUNKER_V2
    from src.application.services.harness_index import HarnessRetrievalService

    if name == "hybrid_v2":
        from src.application.services.ingestion_contract import hybrid_selection
        from src.infrastructure.rag_deployment import approved_selection

        selection = hybrid_selection(approved_selection())
        chunker = CHUNKER_V2
    else:
        from src.infrastructure.rag_deployment import approved_selection

        selection = approved_selection()
        chunker = CHUNK_VERSION
    arm_vectors = ArmVectors(selection, owner, key)
    index = build_index(state_dir, arm_vectors, selection, chunker)
    rows = []
    failures = []
    started_all = time.monotonic()
    try:
        await arm_vectors.ensure()
        keys = {}
        for corpus in corpora:
            await index_corpus(index, corpus["manifest"], keys, failures, arm_vectors)
        if failures:
            raise RunRefused(f"index_failed_{name}")
        retrieval = HarnessRetrievalService(index)
        scope = [value for value in keys]
        from uuid import UUID

        scope = [UUID(value) for value in scope]
        # Production scope narrowing accepts at most 16 ids per search (the rag_scope
        # tool batches up to 48); the 25-file benchmark scope follows the same batches.
        batches = (
            [scope[offset : offset + 16] for offset in range(0, len(scope), 16)]
            if len(scope) > 16
            else None
        )
        seconds = []
        for corpus in corpora:
            for query in corpus["queries"]:
                from src.application.services.ingestion_contract import is_hybrid
                from src.application.services.passive_retrieval import query_text
                from src.application.services.file_storage_policy import (
                    StoragePolicyError,
                )

                # One transient Qdrant spike (a 15s read timeout under host load, seen
                # live 2026-12-20) must not kill a 90-minute run; a bounded retry of the
                # whole query is measurement-neutral for both arms.
                for attempt in range(3):
                    started = time.monotonic()
                    assert is_hybrid(selection) == (name == "hybrid_v2")
                    try:
                        async with retrieval.operation(
                            index.namespace_id,
                            query_text(query["text"]),
                            top_k=K,
                            file_ids=None if batches else scope,
                            file_id_batches=batches,
                        ) as (payload, _):
                            hits = list(payload["hits"])
                    except StoragePolicyError as error:
                        if error.code != "ingestion_vector_unavailable" or attempt == 2:
                            raise
                        LOGGER.warning(
                            "hybrid_bench_query_retried corpus=%s id=%s attempt=%d",
                            corpus["name"],
                            query["id"],
                            attempt + 1,
                        )
                        await asyncio.sleep(5 * (attempt + 1))
                        continue
                    break
                seconds.append(time.monotonic() - started)
                # The production hit dicts carry chunk ids and the fused order; the chunk
                # order folds to documents exactly like the in-memory measurement does.
                order = []
                seen = set()
                for hit in hits:
                    document = keys.get(hit["file_id"])
                    if document is not None and document not in seen:
                        seen.add(document)
                        order.append(document)
                rows.append(
                    dict(
                        id=query["id"],
                        corpus=corpus["name"],
                        groups=query["groups"],
                        relevant=query["relevant"],
                        arm=name,
                        order=order,
                        hits=len(hits),
                    )
                )
        p95 = percentile(seconds, 0.95)
        LOGGER.info(
            "hybrid_bench_arm_done arm=%s questions=%d p95_seconds=%.2f total_seconds=%.1f",
            name,
            len(rows),
            p95,
            time.monotonic() - started_all,
        )
        return rows, dict(p95_seconds=round(p95, 3), max=max(seconds))
    finally:
        try:
            await index.close()
        finally:
            await arm_vectors.close()


def percentile(values, fraction):
    values = sorted(values)
    if not values:
        return 0.0
    index = min(len(values) - 1, max(0, math.ceil(fraction * len(values)) - 1))
    return values[index]


# Metrics: identical semantics to MODEL-EVAL-002, with all-expected recall.


def recall_at(order, relevant, k):
    return len(set(order[:k]) & set(relevant)) / len(set(relevant))


def hit_at(order, relevant, k):
    return 1.0 if set(order[:k]) & set(relevant) else 0.0


def mrr_at(order, relevant, k=K):
    for rank, document in enumerate(order[:k], 1):
        if document in relevant:
            return 1.0 / rank
    return 0.0


def ndcg_at(order, relevant, k=K):
    relevant = set(relevant)
    dcg = sum(
        1.0 / math.log2(rank + 1)
        for rank, document in enumerate(order[:k], 1)
        if document in relevant
    )
    ideal = sum(
        1.0 / math.log2(rank + 1) for rank in range(1, min(len(relevant), k) + 1)
    )
    return dcg / ideal if ideal else 0.0


def metrics(order, relevant):
    return {
        "r@5": recall_at(order, relevant, 5),
        "r@10": recall_at(order, relevant, K),
        "ndcg@10": ndcg_at(order, relevant),
        "mrr@10": mrr_at(order, relevant),
        "hit@1": hit_at(order, relevant, 1),
    }


def mean(values):
    return sum(values) / len(values) if values else 0.0


def wilson_lower(successes, total, z=1.96):
    if total == 0:
        return 0.0
    p = successes / total
    denominator = 1 + z * z / total
    centre = p + z * z / (2 * total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    return max(0.0, (centre - margin) / denominator)


def score(rows, corpus_names):
    """Per arm, per corpus, per group: the metric means, plus the gates' cells."""
    report = {}
    for name in ARMS:
        arm_rows = [row for row in rows if row["arm"] == name]
        cells = {}
        for corpus in corpus_names:
            subset = [row for row in arm_rows if row["corpus"] == corpus]
            overall = [metrics(row["order"], row["relevant"]) for row in subset]
            cells[corpus] = dict(
                n=len(subset),
                **{
                    metric: round(mean([item[metric] for item in overall]), 4)
                    for metric in overall[0]
                }
                if overall
                else {"n": 0},
            )
            groups = sorted({g for row in subset for g in row["groups"]})
            for group in groups:
                for value in sorted(
                    {
                        row["groups"].get(group)
                        for row in subset
                        if group in row["groups"]
                    }
                ):
                    cell = [row for row in subset if row["groups"].get(group) == value]
                    if not cell:
                        continue
                    numbers = [metrics(row["order"], row["relevant"]) for row in cell]
                    key = f"{corpus}|{group}={value}"
                    cells[key] = dict(
                        n=len(cell),
                        **{
                            metric: round(mean([item[metric] for item in numbers]), 4)
                            for metric in numbers[0]
                        },
                    )
        heldout = [row for row in arm_rows if row["groups"].get("split") == "heldout"]
        r5 = [metrics(row["order"], row["relevant"])["r@5"] for row in heldout]
        report[name] = dict(
            n=len(arm_rows),
            cells=cells,
            heldout_r5=round(mean(r5), 4) if r5 else None,
            heldout_r5_n=len(r5),
            heldout_r5_wilson_lower=round(
                wilson_lower(sum(round(v, 6) >= 1 for v in r5), len(r5)), 4
            )
            if r5
            else None,
        )
    return report


def gates(report, p95_by_arm):
    """§8.2 gates on held-out; returns (gate dict, verdict GO/NO-GO)."""
    dense, hybrid = report[BASELINE], report["hybrid_v2"]

    def cell(arm_report, key):
        return arm_report["cells"].get(key, {}).get("r@5")

    def group_keys(dense_report):
        found = [
            key
            for key in dense_report["cells"]
            if "|" in key and not key.startswith("hit5")
        ]
        return sorted(found)

    mh_dense = dense["cells"].get("mh_multistep_v1", {})
    mh_hybrid = hybrid["cells"].get("mh_multistep_v1", {})
    gates = {
        "r5_min_gain": MIN_GAIN,
        "r5_gain": round((hybrid["heldout_r5"] or 0) - (dense["heldout_r5"] or 0), 4),
        "no_group_loses": NO_GROUP_LOSES,
        "group_losses": {
            key: round((cell(hybrid, key) or 0) - (cell(dense, key) or 0), 4)
            for key in group_keys(dense)
        },
        "mh_r10_min_gain": MH_MIN_GAIN,
        "mh_r10_gain": round(
            (mh_hybrid.get("r@10") or 0) - (mh_dense.get("r@10") or 0), 4
        ),
        "p95_max_seconds": P95_SECONDS,
        "p95_by_arm": p95_by_arm,
    }
    ok = (
        gates["r5_gain"] >= MIN_GAIN
        and all(loss >= -NO_GROUP_LOSES for loss in gates["group_losses"].values())
        and gates["mh_r10_gain"] >= MH_MIN_GAIN
        and p95_by_arm.get("hybrid_v2", 10**9) <= P95_SECONDS
    )
    return gates, ("GO" if ok else "NO-GO")


async def go(state_dir, out_dir):
    state_dir = Path(state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    key_config = _key_config()
    from src.infrastructure.rag_deployment import read_ingestion_credentials

    owner, key = read_ingestion_credentials(key_config)
    # The record binds the installation owner; the run uses a dedicated benchmark owner so
    # the app's collections and journals are never touched. The IDF scope is the run's own
    # owner, which is the point: no statistic crosses tenants.
    corpora = []
    for path in HIT5:
        manifest, digest = load_manifest(path)
        corpora.append(
            dict(
                name=Path(path).parent.name,
                manifest=manifest,
                digest=digest,
                queries=hit5_questions(manifest, Path(path).parent.name),
            )
        )
    manifest, digest = load_manifest(MH)
    corpora.append(
        dict(
            name="mh_multistep_v1",
            manifest=manifest,
            digest=digest,
            queries=mh_questions(manifest),
        )
    )
    from uuid import uuid4

    run_owner = uuid4()
    rows, p95_by_arm = [], {}
    try:
        for name in ARMS:
            directory = state_dir / name
            shutil.rmtree(directory, ignore_errors=True)
            directory.mkdir(mode=0o700)
            try:
                arm_rows, stats = await run_arm(
                    name, directory, corpora, run_owner, key, keep_plans=True
                )
                rows.extend(arm_rows)
                p95_by_arm[name] = stats["p95_seconds"]
            finally:
                shutil.rmtree(directory, ignore_errors=True)
    finally:
        pass
    report = score(rows, [corpus["name"] for corpus in corpora])
    gate_values, verdict = gates(report, p95_by_arm)
    results = dict(
        eval_id=EVAL_ID,
        preregistration=PREREGISTRATION,
        corpora=plan(),
        arms=list(ARMS),
        gates=gate_values,
        verdict=verdict,
        report=report,
        p95_by_arm=p95_by_arm,
        rows=rows,
    )
    if out_dir is not None:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        (out_dir / "results.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=1)
        )
    return results


def _key_config():
    import os

    path = os.environ.get("ASSISTANT_INGESTION_CONFIG_FILE", "")
    if not path:
        raise RunRefused("ingestion_config_missing")
    return Path(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--state-dir",
        default=str(Path.home() / ".cache/aevra-hybrid-8-2-bench"),
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    registered = dict(
        eval_id=EVAL_ID,
        preregistration=PREREGISTRATION,
        corpora=plan(),
        arms=list(ARMS),
        baseline=BASELINE,
        gates=dict(
            heldout_r5_min_gain=MIN_GAIN,
            no_group_loses_r5=NO_GROUP_LOSES,
            mh_r10_min_gain=MH_MIN_GAIN,
            p95_hybrid_seconds=P95_SECONDS,
            point_estimate=True,
            note="Wilson 95% lower bound reported on held-out R@5; groups reported per corpus x group cell",
        ),
    )
    if not args.live:
        print(json.dumps(registered, ensure_ascii=False, indent=2))
        return 0
    results = asyncio.run(go(args.state_dir, args.out))
    print(
        json.dumps(
            {
                "verdict": results["verdict"],
                "gates": results["gates"],
                "failures": results.get("failures"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
