"""ADR-224 offline Stage A rerank measurement: dense vs dense + reranker arms.

Every committed passive hit@k corpus (``benchmarks/fixtures/rag_hit5``, ``rag_hit5_v2``,
``rag_hit5_v3``; ADR-209, ADR-216) is indexed exactly like the harness does it (the same
``HarnessIndexService`` chunk ladder, sandboxed PDF/Office readers, Qwen3-Embedding-0.6B
ingestion encoder and token preflight) into a private in-memory vector store, so no Qdrant
point is written and no shared service is touched. Each question and off-topic item then
goes through ``HarnessRetrievalService.operation`` (top_k = passive TOP_K, scope = every
document of its corpus, the source/ACL fences included) once, and the same revalidated hits
are reranked by every arm with the production hook ``retrieval_rerank.rerank_hits`` over
the real CPU worker (``RerankWorker``). An arm is one reranker profile (``--profile``,
repeatable; default the committed Qwen3-Reranker-0.6B profile): another model kind, or the
same model at another thread count. A failed rerank keeps the dense order, as in production.

Relevance is document level, as in the hit@k manifests: a hit is relevant when it comes from
the item's ``expected`` document. Reported per arm, corpus, split and group (lang,
cross_lingual, style), dense vs rerank:

- ``ranking`` (tool path, unfiltered): hit@1/3/4/5/10, MRR@10 and nDCG@10 over the whole
  retrieved pool, the order ``knowledge.search`` / ``file.search`` return;
- ``passive`` (the production passive selection): ``passive_retrieval.floor_hits`` over the
  dense hits against ``floor_hits(reranked hits, ranked=True)``, i.e. the S1 floor and the S2
  window still on the cosine score, then MAX_HITS in rerank order; hit@1/3/4 and MRR over the
  kept hits (``Selection.hits``), so a passage the rerank lifts from outside the S2 window
  counts as no gain, exactly as in production.

The answerable-vs-absent signal is report only: AUROC of the top-1 cosine, the top-1
rerank score and the rerank top-1 minus top-2 margin (questions positive, off-topic items
negative, also per off-topic kind), with a stratified bootstrap 95% interval of the AUROC
difference rerank minus cosine (the gate needs the interval above 0, not merely excluding
it). Latency: per-query rerank wall time p50/p95/max at the arm's threads (calls that waited
for a worker start are counted as ``cold``), pair token counts, refusals, worker starts and
retirements, and the worker's peak RSS and address space. Every worker is started before the
first item, so the first measured call is warm.

Offline (default) the script only checks the manifests and profiles. ``--live`` runs the
measurement on the CPU only (the workers clear CUDA_VISIBLE_DEVICES) and writes raw rows
(ids, document keys, scores, token counts; never question or passage text) to ``--output``
outside git. Nothing chooses a threshold or switches a flag: this is a measurement, not a
selection.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.services import passive_retrieval  # noqa: E402
from src.application.services import retrieval_rerank  # noqa: E402

LOGGER = logging.getLogger("rag_rerank_offline")
BENCHMARK_OWNER = UUID("00000000-0000-4000-8000-00000000224a")
NAMESPACE = UUID("00000000-0000-4000-8000-00000000224b")
MANIFESTS = (
    "benchmarks/fixtures/rag_hit5/manifest.json",
    "benchmarks/fixtures/rag_hit5_v2/manifest.json",
    "benchmarks/fixtures/rag_hit5_v3/manifest.json",
)
KS = (1, 3, 4, 5, 10)
NDCG_K = 10
BOOTSTRAP = 2000
SEED = 224
# Plan gates (report only here; ADR-224 §5): rerank p95 for 10-12 pairs.
P95_GATE_SECONDS = 4.0
GROUP_KEYS = ("lang", "cross_lingual", "style")
MEASURE_SECONDS = 600.0
INDEX_ATTEMPTS = 3
TRANSIENT_INDEX_CODES = ("index_token_preflight_failed", "index_busy", "index_failed")


def load_manifest(path):
    """Read one hit@k manifest; return (manifest, sha256) after the fields this run uses."""
    raw = Path(path).read_bytes()
    manifest = json.loads(raw)
    keys = {item["key"] for item in manifest["documents"]}
    if len(keys) != len(manifest["documents"]):
        raise ValueError("duplicate_document_key")
    for item in manifest["questions"]:
        if item["split"] not in {"dev", "heldout"} or item["expected"] not in keys:
            raise ValueError(f"invalid_question {item.get('id')}")
    for item in manifest.get("off_topic", ()):
        if item["split"] not in {"dev", "heldout"}:
            raise ValueError(f"invalid_off_topic {item.get('id')}")
    ids = [item["id"] for item in manifest["questions"] + manifest.get("off_topic", [])]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate_item_id")
    return manifest, hashlib.sha256(raw).hexdigest()


# Ranking metrics over one ordered list of relevance flags (document level).


def hit_at(flags, k):
    return 1.0 if any(flags[:k]) else 0.0


def mrr_at(flags, k=NDCG_K):
    for rank, flag in enumerate(flags[:k], 1):
        if flag:
            return 1.0 / rank
    return 0.0


def ndcg_at(flags, k=NDCG_K):
    """Binary nDCG@k; the ideal ranking puts every relevant hit of the pool first."""
    dcg = sum(1.0 / math.log2(rank + 1) for rank, f in enumerate(flags[:k], 1) if f)
    ideal = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(sum(flags), k) + 1))
    return dcg / ideal if ideal else 0.0


def ranking(flags):
    """All ranking metrics of one list."""
    values = {f"hit@{k}": hit_at(flags, k) for k in KS}
    values["mrr@10"] = mrr_at(flags)
    values["ndcg@10"] = ndcg_at(flags)
    return values


def rerank_order(row):
    """Indexes of the row's dense hits in rerank order; the dense order on a failed rerank."""
    count = len(row["dense"])
    scores = row.get("rerank")
    if row.get("outcome") != "reranked" or not scores:
        return list(range(count))
    head = retrieval_rerank.rank_order(scores)
    return head + list(range(len(scores), count))


def flags_of(row, order):
    return [row["dense"][index][0] == row["expected"] for index in order]


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def arm_rows(rows, name):
    """Flat rows of one arm: the shared dense fields plus that arm's rerank fields."""
    flat = []
    for row in rows:
        base = {key: value for key, value in row.items() if key != "arms"}
        base.update(row.get("arms", {}).get(name, {}))
        flat.append(base)
    return flat


def summarize_ranking(rows):
    """Mean dense and rerank metrics, their difference, and per-question wins and losses."""
    if not rows:
        return {"n": 0}
    dense = [ranking(flags_of(row, range(len(row["dense"])))) for row in rows]
    reranked = [ranking(flags_of(row, rerank_order(row))) for row in rows]
    result = {"n": len(rows)}
    for name in dense[0]:
        before = mean(item[name] for item in dense)
        after = mean(item[name] for item in reranked)
        result[name] = {
            "dense": round(before, 4),
            "rerank": round(after, 4),
            "delta": round(after - before, 4),
        }
    result["mrr_wins"] = sum(b["mrr@10"] > a["mrr@10"] for a, b in zip(dense, reranked))
    result["mrr_losses"] = sum(
        b["mrr@10"] < a["mrr@10"] for a, b in zip(dense, reranked)
    )
    return result


def auroc(positives, negatives):
    """Mann-Whitney AUROC (ties count one half); None when a side is empty."""
    if not positives or not negatives:
        return None
    wins = 0.0
    for p in positives:
        for n in negatives:
            wins += 1.0 if p > n else 0.5 if p == n else 0.0
    return wins / (len(positives) * len(negatives))


def signals(row):
    """The report-only answerable signals of one row (None when absent)."""
    cosine = max((score for _, score in row["dense"]), default=None)
    scores = row.get("rerank") if row.get("outcome") == "reranked" else None
    return {
        "cosine_top1": cosine,
        "rerank_top1": max(scores) if scores else None,
        "rerank_margin": retrieval_rerank.margin(scores) if scores else None,
    }


def separation(questions, absent, seed=SEED, rounds=BOOTSTRAP):
    """AUROC per signal and the bootstrap interval of rerank_top1 minus cosine_top1.

    Rows without a rerank score (a failed rerank) count with the cosine signal only, so
    the comparison uses the rows that have both signals.
    """
    both_q = [s for s in map(signals, questions) if s["rerank_top1"] is not None]
    both_a = [s for s in map(signals, absent) if s["rerank_top1"] is not None]
    result = {"n_answerable": len(both_q), "n_absent": len(both_a)}
    for name in ("cosine_top1", "rerank_top1", "rerank_margin"):
        value = auroc(
            [s[name] for s in both_q if s[name] is not None],
            [s[name] for s in both_a if s[name] is not None],
        )
        result[name] = None if value is None else round(value, 4)
    if not both_q or not both_a:
        return result
    generator = random.Random(seed)
    deltas = []
    for _ in range(rounds):
        sample_q = [generator.choice(both_q) for _ in both_q]
        sample_a = [generator.choice(both_a) for _ in both_a]
        deltas.append(
            auroc(
                [s["rerank_top1"] for s in sample_q],
                [s["rerank_top1"] for s in sample_a],
            )
            - auroc(
                [s["cosine_top1"] for s in sample_q],
                [s["cosine_top1"] for s in sample_a],
            )
        )
    deltas.sort()
    low = deltas[int(0.025 * (rounds - 1))]
    high = deltas[int(math.ceil(0.975 * (rounds - 1)))]
    result["delta_rerank_minus_cosine"] = round(
        result["rerank_top1"] - result["cosine_top1"], 4
    )
    result["delta_ci95"] = [round(low, 4), round(high, 4)]
    # Signed: the gate (ADR-224 §5.3 gate 4) needs the rerank significantly better, so only
    # an interval wholly above 0 passes; one wholly below 0 is a significant loss.
    result["ci_above_zero"] = low > 0
    result["ci_below_zero"] = high < 0
    return result


def nearest_rank(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def passive_flags(row, rerank):
    """Relevance flags of the production passive selection of one row (dense or rerank).

    The S1/S2 decisions use the cosine score in both arms; with the rerank (only when it
    succeeded, as in production) the kept hits keep the rerank order before the MAX_HITS cut.
    """
    hits = [{"key": key, "score": score, "text": "x"} for key, score in row["dense"]]
    if rerank and row.get("outcome") == "reranked" and row.get("rerank"):
        selection = passive_retrieval.floor_hits(
            [hits[index] for index in rerank_order(row)], ranked=True
        )
    else:
        selection = passive_retrieval.floor_hits(hits)
    return [hit["key"] == row["expected"] for hit in selection.hits]


def passive_metrics(flags):
    """hit@1/3/MAX_HITS and MRR over the kept hits of one passive selection."""
    values = {f"hit@{k}": hit_at(flags, k) for k in (1, 3, passive_retrieval.MAX_HITS)}
    values["mrr"] = mrr_at(flags, passive_retrieval.MAX_HITS)
    return values


def summarize_passive(rows):
    """Production passive selection metrics, dense vs rerank (hit@k over the kept hits)."""
    if not rows:
        return {"n": 0}
    pairs = [(passive_flags(row, False), passive_flags(row, True)) for row in rows]
    dense = [passive_metrics(before) for before, _ in pairs]
    reranked = [passive_metrics(after) for _, after in pairs]
    result = {"n": len(rows)}
    for name in dense[0]:
        before = mean(item[name] for item in dense)
        after = mean(item[name] for item in reranked)
        result[name] = {
            "dense": round(before, 4),
            "rerank": round(after, 4),
            "delta": round(after - before, 4),
        }
    result["empty_block"] = sum(not before for before, _ in pairs)
    result["relevant_kept_changed"] = sum(
        sum(before) != sum(after) for before, after in pairs
    )
    return result


def latency(rows):
    """Rerank wall time and pair token statistics over the rows that called the worker."""
    called = [row for row in rows if row.get("seconds") is not None]
    seconds = [row["seconds"] for row in called]
    tokens = [count for row in called for count in row.get("tokens") or ()]
    outcomes = {}
    for row in rows:
        outcomes[row.get("outcome")] = outcomes.get(row.get("outcome"), 0) + 1
    return {
        "calls": len(called),
        "pairs_p50": nearest_rank([row["pairs"] for row in called], 0.5),
        "seconds_p50": nearest_rank(seconds, 0.5),
        "seconds_p95": nearest_rank(seconds, 0.95),
        "seconds_max": max(seconds, default=None),
        "tokens_p50": nearest_rank(tokens, 0.5),
        "tokens_p95": nearest_rank(tokens, 0.95),
        "tokens_max": max(tokens, default=None),
        "cold_calls": sum(row.get("cold") is True for row in called),
        "warm_seconds_p95": nearest_rank(
            [row["seconds"] for row in called if row.get("cold") is not True], 0.95
        ),
        "outcomes": outcomes,
    }


def groups(rows):
    """Rows by (corpus, split) and by every GROUP_KEYS value inside a split."""
    result = {}
    for row in rows:
        base = f"{row['corpus']}/{row['split']}"
        result.setdefault(base, []).append(row)
        for key in GROUP_KEYS:
            if key in row:
                result.setdefault(f"{base}/{key}={row[key]}", []).append(row)
    return result


METRIC_SCOPE = {
    "ranking": "tool path: the whole retrieved pool in dense or rerank order, unfiltered",
    "passive": "production passive selection: floor_hits S1/S2 on cosine, MAX_HITS in "
    "rerank order (ranked=True) only after a successful rerank",
}


def score(questions, absent):
    """The whole report from raw rows (no text)."""
    report = {
        "metric_scope": METRIC_SCOPE,
        "ranking": {},
        "passive": {},
        "separation": {},
        "latency": latency(questions + absent),
    }
    report["ranking"]["all"] = summarize_ranking(questions)
    report["passive"]["all"] = summarize_passive(questions)
    for name, rows in sorted(groups(questions).items()):
        report["ranking"][name] = summarize_ranking(rows)
        report["passive"][name] = summarize_passive(rows)
    report["separation"]["all"] = separation(questions, absent)
    corpora = sorted({row["corpus"] for row in questions + absent})
    for corpus in corpora:
        for split in ("dev", "heldout"):
            q = [r for r in questions if r["corpus"] == corpus and r["split"] == split]
            a = [r for r in absent if r["corpus"] == corpus and r["split"] == split]
            report["separation"][f"{corpus}/{split}"] = separation(q, a)
    kinds = sorted({str(row.get("kind")) for row in absent})
    for kind in kinds:
        a = [r for r in absent if str(r.get("kind")) == kind]
        report["separation"][f"kind={kind}"] = separation(questions, a)
    lost = [
        name
        for name, summary in report["ranking"].items()
        if summary.get("n") and summary["hit@10"]["delta"] < 0
    ]
    p95 = report["latency"]["seconds_p95"]
    overall = report["separation"]["all"]
    report["gates_report_only"] = {
        "p95_under_4s": None if p95 is None else p95 < P95_GATE_SECONDS,
        "groups_losing_hit@10": lost,
        "auroc_gain_ci_above_zero": overall.get("ci_above_zero"),
        "auroc_gain_ci95": overall.get("delta_ci95"),
    }
    return report


# In-memory vector store with the QdrantRetrieval/QdrantIngestion surface the harness uses.


class MemoryVectors:
    """Hold dense points in process; exact cosine search with Qdrant's filter shape."""

    def __init__(self, model):
        self.model = model
        self.path = "/collections/memory"
        self.points = {}

    async def owned(self):
        return {"status": "memory"}

    async def upsert(self, plan, batch):
        from src.infrastructure.qdrant_ingestion import vector_payload

        if len(batch.vectors) != len(plan.points):
            raise ValueError("memory_batch")
        for point, vector in zip(plan.points, batch.vectors, strict=True):
            self.points[str(point.point_id)] = (
                tuple(float(value) for value in vector),
                vector_payload(point),
            )

    async def activate(self, plan, batch):
        ids = [str(point.point_id) for point in plan.points]
        for identifier in ids:
            vector, payload = self.points[identifier]
            self.points[identifier] = (vector, {**payload, "state": "active"})
        return ids

    async def delete(self, plan):
        for point in plan.points:
            self.points.pop(str(point.point_id), None)

    async def request(self, method, path, body):
        import numpy as np

        if method != "POST" or path != self.path + "/points/query":
            raise ValueError("memory_request")
        query = np.asarray(body["query"], dtype=np.float32)
        found = []
        for identifier, (vector, payload) in self.points.items():
            if all(_match(payload, condition) for condition in body["filter"]["must"]):
                score = float(np.dot(np.asarray(vector, dtype=np.float32), query))
                found.append((score, identifier, payload))
        found.sort(key=lambda item: (-item[0], item[1]))
        points = [
            {"id": identifier, "score": score, "payload": dict(payload)}
            for score, identifier, payload in found[: body["limit"]]
        ]
        return {"result": {"points": points}}


def _match(payload, condition):
    value = payload.get(condition["key"])
    match = condition["match"]
    if "value" in match:
        return value == match["value"]
    return value in match["any"]


class RecordingScorer:
    """Wrap the worker: keep scores and pair token counts and time the call.

    It forwards the worker's ``max_candidates`` but never ``busy``: the measurement is serial
    and waits for a worker (re)start instead of skipping the rerank; such a call is ``cold``.
    """

    def __init__(self, worker):
        self.worker = worker
        self.last = None
        cap = getattr(worker, "max_candidates", None)
        if type(cap) is int:
            self.max_candidates = cap

    async def score(self, query, texts):
        self.last = {"pairs": len(texts), "tokens": None, "seconds": None}
        starts = getattr(self.worker, "starts", None)
        started = time.monotonic()
        try:
            scores, tokens = await self.worker.score_with_tokens(query, texts)
        finally:
            self.last["seconds"] = round(time.monotonic() - started, 4)
            self.last["cold"] = getattr(self.worker, "starts", None) != starts
        self.last["tokens"] = tokens
        return scores


def worker_memory(pid):
    """Peak RSS and address space (KiB) of the worker group's largest process."""
    best = {"vm_hwm_kib": None, "vm_peak_kib": None}
    if pid is None:
        return best
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if int(stat[2]) != pid:
                continue
            fields = dict(
                line.split(":", 1)
                for line in (entry / "status").read_text().splitlines()
                if ":" in line
            )
        except (OSError, ValueError, IndexError):
            continue
        for key, name in (("VmHWM", "vm_hwm_kib"), ("VmPeak", "vm_peak_kib")):
            if key in fields:
                value = int(fields[key].split()[0])
                best[name] = max(best[name] or 0, value)
    return best


@contextlib.asynccontextmanager
async def memory_index(
    manifest, state_dir, *, encoder=None, preflight=None, vectors=None
):
    """Index one manifest's documents into memory; yield (retrieval, keys, failures)."""
    from src.application.services.harness_index import (
        HarnessIndexService,
        HarnessRetrievalService,
    )
    from src.infrastructure.artifact_store import ArtifactStore

    from src.infrastructure.rag_deployment import approved_selection

    selection = approved_selection()
    if encoder is None:
        from src.infrastructure.qwen_embedding import QwenEmbedding
        from src.infrastructure.qwen_token_preflight import preflight_plan_async

        encoder, preflight = QwenEmbedding(), preflight_plan_async
    model = selection["collection"]["model_fingerprint"]
    vectors = MemoryVectors(model) if vectors is None else vectors
    store = ArtifactStore(Path(state_dir) / "artifacts")
    index = HarnessIndexService(
        store,
        str(state_dir),
        selection=selection,
        encoder=encoder,
        vectors=vectors,
        namespace_id=NAMESPACE,
        preflight=preflight,
    )
    keys, failures = {}, []
    try:
        for document in manifest["documents"]:
            path = ROOT / document["path"]
            row = store.put(
                BENCHMARK_OWNER, path.read_bytes(), name=path.name, kind="files"
            )
            file_id = UUID(str(row["id"]))
            code = None
            for attempt in range(1, INDEX_ATTEMPTS + 1):
                try:
                    await index.index(BENCHMARK_OWNER, file_id)
                except Exception as error:
                    code = getattr(error, "code", type(error).__name__)
                    LOGGER.warning(
                        "rerank_bench_index_failed key=%s code=%s attempt=%d",
                        document["key"],
                        code,
                        attempt,
                    )
                    # A worker fault (a cold uv environment, a busy host) is retried;
                    # a refusal such as a token limit is final.
                    if code not in TRANSIENT_INDEX_CODES:
                        break
                else:
                    code = None
                    break
            if code is not None:
                failures.append({"key": document["key"], "code": code})
                continue
            keys[str(file_id)] = document["key"]
        # Always the dense path: the benchmark applies the rerank itself.
        retrieval = HarnessRetrievalService(index)
        retrieval.reranker = None
        yield retrieval, keys, failures
    finally:
        await index.close()


def item_row(corpus, item, kind):
    row = {"corpus": corpus, "id": item["id"], "split": item["split"], "kind": kind}
    for key in ("lang", "cross_lingual", "style", "expected", "subtype"):
        if key in item:
            row[key] = item[key]
    if kind != "answerable":
        row["kind"] = item.get("kind", "off_topic")
    return row


async def measure_item(retrieval, arms, keys, scope, item, row):
    """Dense hits of one item once, then the production rerank hook per arm over them."""
    query = passive_retrieval.query_text(item["text"])
    started = time.monotonic()
    async with retrieval.operation(
        BENCHMARK_OWNER, query, top_k=passive_retrieval.TOP_K, file_ids=scope
    ) as (payload, _):
        hits = list(payload["hits"])
    row["dense_seconds"] = round(time.monotonic() - started, 4)
    row["dense"] = [(keys.get(hit["file_id"]), hit["score"]) for hit in hits]
    row["arms"] = {}
    for name, scorer in arms.items():
        head = min(len(hits), retrieval_rerank.candidate_limit(scorer))
        scorer.last = None
        ranked, outcome = await retrieval_rerank.rerank_hits(
            scorer, query, hits, seconds=MEASURE_SECONDS
        )
        result = {"outcome": outcome}
        if outcome == "reranked":
            by_chunk = {h["chunk_id"]: h.get("rerank_score") for h in ranked[:head]}
            result["rerank"] = [by_chunk[hit["chunk_id"]] for hit in hits[:head]]
        if scorer.last is not None:
            result.update(
                pairs=scorer.last["pairs"],
                tokens=scorer.last["tokens"],
                seconds=scorer.last["seconds"],
                cold=scorer.last["cold"],
            )
        row["arms"][name] = result
    return row


async def run(
    manifests,
    state_root,
    workers,
    *,
    encoder=None,
    preflight=None,
    query_encoder=None,
    limit=None,
):
    """Index, search and rerank every item of every manifest; return raw rows.

    ``workers`` maps an arm name to its rerank worker (a ``RerankWorker`` or a fake).
    """
    questions, absent, failures = [], [], {}
    memory = {name: {} for name in workers}
    arms = {name: RecordingScorer(worker) for name, worker in workers.items()}
    # Load every worker before the first item, so no measured call pays the first start.
    for name, worker in workers.items():
        prewarm = getattr(worker, "prewarm", None)
        if callable(prewarm) and not await prewarm():
            LOGGER.warning("rerank_bench_prewarm_failed arm=%s", name)
    for path, manifest in manifests:
        corpus = Path(path).parent.name
        state_dir = Path(state_root) / corpus
        if state_dir.exists():
            shutil.rmtree(state_dir)
        state_dir.mkdir(mode=0o700, parents=True)
        async with memory_index(
            manifest, state_dir, encoder=encoder, preflight=preflight
        ) as (retrieval, keys, failed):
            if query_encoder is not None:
                retrieval.encoder = query_encoder
            failures[corpus] = failed
            scope = [UUID(value) for value in keys]
            items = [(item, "answerable") for item in manifest["questions"]] + [
                (item, "absent") for item in manifest.get("off_topic", ())
            ]
            if limit is not None:
                items = items[:limit]
            for number, (item, kind) in enumerate(items, 1):
                row = await measure_item(
                    retrieval, arms, keys, scope, item, item_row(corpus, item, kind)
                )
                (questions if kind == "answerable" else absent).append(row)
                if number % 20 == 0:
                    LOGGER.info(
                        "rerank_bench_progress corpus=%s items=%d", corpus, number
                    )
            for name, worker in workers.items():
                memory[name][corpus] = worker_memory(getattr(worker, "pid", None))
        shutil.rmtree(state_dir, ignore_errors=True)
    return questions, absent, failures, memory


def score_arms(questions, absent, names):
    """One full report per arm over the same dense rows."""
    return {
        name: score(arm_rows(questions, name), arm_rows(absent, name)) for name in names
    }


def arm_name(profile, used):
    """A readable unique arm name: profile id and thread count."""
    base = f"{profile.get('id', 'reranker')}@t{profile.get('threads')}"
    name, number = base, 2
    while name in used:
        name, number = f"{base}#{number}", number + 1
    return name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", action="append", default=None)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--output", default=None)
    parser.add_argument(
        "--profile",
        action="append",
        default=None,
        help="reranker profile of one arm (repeatable; default the committed profile)",
    )
    parser.add_argument(
        "--model-dir",
        default=None,
        help="artifact directory override for every arm (default: profile directory)",
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="items per corpus (smoke)"
    )
    parser.add_argument(
        "--state-dir", default=str(Path.home() / ".cache/aevra-rag-rerank-offline")
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    from scripts.rag_reranker_runtime import PROFILE, load_profile

    paths = args.manifest or [str(ROOT / path) for path in MANIFESTS]
    manifests, summary = [], {"manifests": {}, "arms": {}}
    for path in paths:
        manifest, digest = load_manifest(path)
        manifests.append((path, manifest))
        summary["manifests"][Path(path).parent.name] = {
            "sha256": digest,
            "documents": len(manifest["documents"]),
            "questions": len(manifest["questions"]),
            "off_topic": len(manifest.get("off_topic", ())),
        }
    profiles = {}
    for path in args.profile or [str(PROFILE)]:
        profile, digest = load_profile(path)
        name = arm_name(profile, profiles)
        profiles[name] = path
        summary["arms"][name] = {
            "profile": str(path),
            "sha256": digest,
            "kind": profile["kind"],
            "repository": profile["repository"],
            "revision": profile["revision"],
            "threads": profile["threads"],
        }
    if not args.live:
        print(json.dumps(summary, indent=2))
        return 0
    if not args.output:
        parser.error("--live needs --output (outside git)")
    output = Path(args.output).resolve()
    if output.is_relative_to(ROOT):
        parser.error("--output must be outside the repository")
    if os.environ.get(retrieval_rerank.RERANK_ENV) == "1":
        parser.error(
            "unset ASSISTANT_RAG_RERANK: the benchmark applies the rerank itself"
        )
    from src.infrastructure.rag_rerank import RerankWorker

    workers = {
        name: RerankWorker(
            profile=path,
            model_dir=args.model_dir,
            idle_seconds=0,
            request_seconds=MEASURE_SECONDS,
        )
        for name, path in profiles.items()
    }
    state_root = Path(args.state_dir)
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)

    async def go():
        try:
            return await run(manifests, state_root, workers, limit=args.limit)
        finally:
            for worker in workers.values():
                await worker.close()

    started = time.monotonic()
    questions, absent, failures, memory = asyncio.run(go())
    for name, worker in workers.items():
        summary["arms"][name]["fingerprint"] = worker.fingerprint
        summary["arms"][name]["starts"] = worker.starts
        summary["arms"][name]["retirements"] = worker.retirements
        summary["arms"][name]["max_candidates"] = worker.max_candidates
    report = {
        **summary,
        "wall_seconds": round(time.monotonic() - started, 1),
        "index_failures": failures,
        "worker_memory": memory,
        "results": score_arms(questions, absent, list(workers)),
        "raw": {"questions": questions, "absent": absent},
    }
    with tempfile.NamedTemporaryFile(
        "w", dir=output.parent, delete=False, suffix=".tmp"
    ) as handle:
        json.dump(report, handle, indent=1)
    os.replace(handle.name, output)
    print(json.dumps({k: v for k, v in report.items() if k != "raw"}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
