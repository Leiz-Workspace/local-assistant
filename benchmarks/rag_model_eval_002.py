"""MODEL-EVAL-002: RAG embedder x reranker arms, pre-registered in ADR-224 §11. Never run by CI.

Arms: embedders E0 Qwen3-Embedding-0.6B (production), E1 Nemotron-3-Embed-1B at 2048 and at
the MRL 1024 slice, E2 Qwen3-Embedding-4B Q8_0 GGUF; each with rerankers R0 none, R1
Qwen3-Reranker-0.6B, R2 Qwen3-VL-Reranker-2B, R3 llama-nemotron-rerank-1b-v2, R4
Nemotron-3.5-Rerank-1B. The baseline is E0 x R0 (production today). One run per arm.

Corpora (answerable questions only; document-level relevance):

- ``rag_hit5`` v1/v2/v3: chunked once by the production harness chunk ladder (the E0 index
  pass of ``rag_rerank_offline.memory_index``, in memory, no Qdrant); every arm embeds the
  same chunk texts;
- D24 ``tests/fixtures/embedding/retrieval.json`` and ADR-038
  ``tests/fixtures/retrieval/d27-corpus.json``: one passage per document.

Per query and embedder: exact cosine search over the corpus' passages, the chunk order
folded to a document order (first chunk wins); a reranker reorders the top ``max_candidates``
(12) chunks by its score, the rest keep the dense order, and a refused or failed rerank keeps
the dense order (counted). Metrics: R@10, nDCG@10 (binary, multi-relevant), MRR@10, hit@1/5,
per corpus and group (hit5: lang, cross_lingual, style; D24 and ADR-038: group). Latency:
p95 query = query encode + search + rerank, p95 rerank = the reranker call.

Gates (all four, every arm against E0 x R0, over the pooled questions):

1. no group loses R@10 (every corpus and every corpus x group value: arm >= baseline);
2. nDCG@10 mean gain >= 0.03 and its paired bootstrap 95% interval (2000 rounds, seed 2002,
   resampling questions) excludes 0 (lower bound > 0);
3. p95 query < 3 s; 4. p95 rerank < 4 s (R0: not applicable, passes).

The best passing arm (largest nDCG@10 gain; ties to the lower p95 query) is reported as the
winner. Nothing switches a flag or writes Qdrant: a Nemotron re-index into a parallel
collection follows only from the owner's standing decision after this report.

Default is a dry run (plan, corpus hashes, arms, gates). ``--live`` needs 8 GiB of free VRAM
next to the (idle, not paused) CORE, holds the ADR-228 CORE measurement lock for the whole
run, samples GPU memory, MemAvailable and swap, and writes
raw rows (ids, document keys, scores, timings; never question or passage text) to a new
directory outside git.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import random
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks import measurement_lock as mlock  # noqa: E402

LOGGER = logging.getLogger("rag_model_eval_002")
EVAL_ID = "MODEL-EVAL-002"
PREREGISTRATION = "docs/ADR/224-proposed-rag-stage-a-reranker.md §11"
HIT5 = (
    "benchmarks/fixtures/rag_hit5/manifest.json",
    "benchmarks/fixtures/rag_hit5_v2/manifest.json",
    "benchmarks/fixtures/rag_hit5_v3/manifest.json",
)
D24 = "tests/fixtures/embedding/retrieval.json"
ADR038 = "tests/fixtures/retrieval/d27-corpus.json"
EMBEDDERS = ("E0", "E1@2048", "E1@1024", "E2")
RERANKERS = {
    "R0": None,
    "R1": "qwen3-reranker-0.6b",
    "R2": "qwen3-vl-reranker-2b",
    "R3": "llama-nemotron-rerank-1b-v2",
    "R4": "nemotron-3.5-rerank-1b",
}
BASELINE = "E0xR0"
CANDIDATES = 12
K = 10
SEED = 2002
ROUNDS = 2000
MIN_GAIN = 0.03
P95_QUERY_SECONDS = 3.0
P95_RERANK_SECONDS = 4.0
HIT5_GROUPS = ("lang", "cross_lingual", "style")
RERANK_SECONDS = 120.0
LOCK_SECONDS = 6 * 3600
# E2 (4B Q8_0, about 4.5 GiB) and the largest GPU reranker (R2, 2B bf16) run one at a time
# next to an idle CORE, which is never paused: the run needs this much free VRAM to start.
MIN_FREE_GPU_MIB = 8192
EPSILON = 1e-9


class RunRefused(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def arm_names():
    return [f"{e}x{r}" for e in EMBEDDERS for r in RERANKERS]


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# Corpora.


def hit5_questions(manifest, corpus):
    """Answerable questions of one hit@5 manifest as evaluation rows (no off-topic)."""
    rows = []
    for item in manifest["questions"]:
        groups = {key: str(item[key]) for key in HIT5_GROUPS if key in item}
        groups["split"] = item["split"]
        rows.append(
            dict(
                id=f"{corpus}/{item['id']}",
                text=item["text"],
                relevant=[item["expected"]],
                groups=groups,
            )
        )
    return rows


def flat_corpus(path, name):
    """D24 / ADR-038: one passage per document; the query's ``group`` is its group."""
    data = json.loads((ROOT / path).read_text())
    keys = [doc["id"] for doc in data["documents"]]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate_document")
    passages = [
        dict(id=f"{name}/{doc['id']}", doc=doc["id"], text=doc["text"])
        for doc in data["documents"]
    ]
    queries = []
    for item in data["queries"]:
        if not item["relevant"] or not set(item["relevant"]) <= set(keys):
            raise ValueError(f"invalid_query {item['id']}")
        queries.append(
            dict(
                id=f"{name}/{item['id']}",
                text=item["text"],
                relevant=list(item["relevant"]),
                groups={"group": str(item["group"])},
            )
        )
    return dict(
        name=name,
        sha256=sha256_file(ROOT / path),
        passages=passages,
        queries=queries,
    )


def plan():
    """The registered corpora (manifests and hashes) without reading any document file."""
    from benchmarks.rag_rerank_offline import load_manifest

    corpora = {}
    for path in HIT5:
        manifest, digest = load_manifest(ROOT / path)
        name = Path(path).parent.name
        corpora[name] = dict(
            sha256=digest,
            documents=len(manifest["documents"]),
            questions=len(manifest["questions"]),
            chunking="harness chunk ladder (E0 index pass, in memory)",
        )
    for path, name in ((D24, "d24"), (ADR038, "adr038")):
        corpus = flat_corpus(path, name)
        corpora[name] = dict(
            sha256=corpus["sha256"],
            documents=len(corpus["passages"]),
            questions=len(corpus["queries"]),
            chunking="one passage per document",
        )
    return corpora


def capturing_vectors(model):
    """The in-memory store of rag_rerank_offline that also keeps each chunk's text."""
    from benchmarks.rag_rerank_offline import MemoryVectors

    class Capturing(MemoryVectors):
        def __init__(self, model):
            super().__init__(model)
            self.texts = {}

        async def upsert(self, plan, batch):
            await super().upsert(plan, batch)
            for point in plan.points:
                self.texts[str(point.point_id)] = point.text

    return Capturing(model)


async def chunk_hit5(path, state_dir):
    """Index one hit@5 manifest with the production pipeline in memory; return its corpus."""
    from benchmarks import rag_rerank_offline as offline

    manifest, digest = offline.load_manifest(ROOT / path)
    from src.infrastructure.rag_deployment import approved_selection

    name = Path(path).parent.name
    model = approved_selection()["collection"]["model_fingerprint"]
    vectors = capturing_vectors(model)
    async with offline.memory_index(manifest, state_dir, vectors=vectors) as (
        _,
        keys,
        failures,
    ):
        passages = []
        for point_id in sorted(vectors.texts):
            _, payload = vectors.points[point_id]
            document = keys.get(payload["file_id"])
            if document is not None and payload.get("state") == "active":
                passages.append(
                    dict(
                        id=f"{name}/{point_id}",
                        doc=document,
                        text=vectors.texts[point_id],
                    )
                )
    if failures:
        raise RunRefused(f"index_failed_{name}")
    return dict(
        name=name,
        sha256=digest,
        passages=passages,
        queries=hit5_questions(manifest, name),
    )


# Metrics.


def document_order(chunk_order, passages):
    """Fold a chunk order (indexes into ``passages``) to distinct documents, first wins."""
    seen, order = set(), []
    for index in chunk_order:
        doc = passages[index]["doc"]
        if doc not in seen:
            seen.add(doc)
            order.append(doc)
    return order


def recall_at(order, relevant, k=K):
    return len(set(order[:k]) & set(relevant)) / len(set(relevant))


def hit_at(order, relevant, k):
    return 1.0 if set(order[:k]) & set(relevant) else 0.0


def mrr_at(order, relevant, k=K):
    for rank, doc in enumerate(order[:k], 1):
        if doc in relevant:
            return 1.0 / rank
    return 0.0


def ndcg_at(order, relevant, k=K):
    relevant = set(relevant)
    dcg = sum(
        1.0 / math.log2(rank + 1)
        for rank, doc in enumerate(order[:k], 1)
        if doc in relevant
    )
    ideal = sum(
        1.0 / math.log2(rank + 1) for rank in range(1, min(len(relevant), k) + 1)
    )
    return dcg / ideal if ideal else 0.0


def metrics(order, relevant):
    return {
        "r@10": recall_at(order, relevant),
        "ndcg@10": ndcg_at(order, relevant),
        "mrr@10": mrr_at(order, relevant),
        "hit@1": hit_at(order, relevant, 1),
        "hit@5": hit_at(order, relevant, 5),
    }


def nearest_rank(values, fraction):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    return values[max(0, math.ceil(fraction * len(values)) - 1)]


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else None


def paired_bootstrap(diffs, seed=SEED, rounds=ROUNDS):
    """Mean and percentile 95% interval of the mean of paired differences."""
    if not diffs:
        return None, (None, None)
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(
        sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(rounds)
    )
    low = means[int(0.025 * rounds)]
    high = means[min(rounds - 1, int(math.ceil(0.975 * rounds)) - 1)]
    return sum(diffs) / n, (low, high)


def group_keys(row):
    """Every group a question belongs to: its corpus and corpus x key=value."""
    corpus = row["corpus"]
    yield corpus
    for key, value in sorted(row["groups"].items()):
        if key != "split":
            yield f"{corpus}/{key}={value}"


def group_recall(rows, arm):
    sums = {}
    for row in rows:
        for key in group_keys(row):
            total, count = sums.get(key, (0.0, 0))
            sums[key] = (total + row["arms"][arm]["metrics"]["r@10"], count + 1)
    return {key: total / count for key, (total, count) in sorted(sums.items())}


def evaluate(rows, arms, baseline=BASELINE):
    """Per-arm summary and the four registered gates against the baseline."""
    base_groups = group_recall(rows, baseline)
    report = {}
    for arm in arms:
        values = [row["arms"][arm] for row in rows]
        summary = {
            name: mean(v["metrics"][name] for v in values)
            for name in ("r@10", "ndcg@10", "mrr@10", "hit@1", "hit@5")
        }
        groups = group_recall(rows, arm)
        losses = {
            key: [base_groups[key], value]
            for key, value in groups.items()
            if value < base_groups[key] - EPSILON
        }
        diffs = [
            row["arms"][arm]["metrics"]["ndcg@10"]
            - row["arms"][baseline]["metrics"]["ndcg@10"]
            for row in rows
        ]
        gain, interval = paired_bootstrap(diffs)
        query_p95 = nearest_rank([v["query_seconds"] for v in values], 0.95)
        reranked = [
            v["rerank_seconds"] for v in values if v["rerank_seconds"] is not None
        ]
        rerank_p95 = nearest_rank(reranked, 0.95)
        has_rerank = not arm.endswith("xR0")
        gates = {
            "no_group_loses_r@10": not losses,
            "ndcg@10_gain_ci_above_zero": arm != baseline
            and gain is not None
            and gain >= MIN_GAIN - EPSILON
            and interval[0] is not None
            and interval[0] > 0,
            "p95_query_under_3s": query_p95 is not None
            and query_p95 < P95_QUERY_SECONDS,
            "p95_rerank_under_4s": (not has_rerank)
            or (rerank_p95 is not None and rerank_p95 < P95_RERANK_SECONDS),
        }
        report[arm] = {
            "summary": summary,
            "groups_r@10": groups,
            "group_losses": losses,
            "ndcg@10_gain": gain,
            "ndcg@10_gain_ci95": list(interval),
            "p95_query_seconds": query_p95,
            "p95_rerank_seconds": rerank_p95,
            "rerank_outcomes": outcome_counts(values),
            "gates": gates,
            "passed": all(gates.values()),
        }
    passing = [arm for arm in arms if report[arm]["passed"]]
    winner = min(
        passing,
        key=lambda arm: (
            -report[arm]["ndcg@10_gain"],
            report[arm]["p95_query_seconds"],
        ),
        default=None,
    )
    return report, winner


def outcome_counts(values):
    counts = {}
    for value in values:
        counts[value["outcome"]] = counts.get(value["outcome"], 0) + 1
    return dict(sorted(counts.items()))


# The run.


def dense_order(query, passage_vectors):
    """Chunk indexes by cosine (unit vectors), ties to the lower index; and the scores."""
    scores = [sum(q * p for q, p in zip(query, vector)) for vector in passage_vectors]
    order = sorted(range(len(scores)), key=lambda i: (-scores[i], i))
    return order, scores


def reranked_order(order, scores):
    """Head reordered by rerank score (ties keep the dense rank), tail unchanged."""
    head = order[: len(scores)]
    ranked = sorted(range(len(head)), key=lambda i: (-scores[i], i))
    return [head[i] for i in ranked] + order[len(scores) :]


def slice_unit(vector, dims):
    head = vector[:dims]
    norm = math.sqrt(sum(v * v for v in head))
    return [v / norm for v in head]


async def embed_all(arm, corpora, clock=time.monotonic):
    """Passage vectors per corpus and per-query (vector, seconds) for one embedder arm."""
    await arm.start()
    passages, queries = {}, {}
    try:
        for corpus in corpora:
            texts = [p["text"] for p in corpus["passages"]]
            vectors = []
            for start in range(0, len(texts), 16):
                part, _ = await arm.encode("passage", texts[start : start + 16])
                vectors.extend(part)
            passages[corpus["name"]] = vectors
            for query in corpus["queries"]:
                started = clock()
                [vector], _ = await arm.encode("query", [query_text(query["text"])])
                queries[query["id"]] = (vector, clock() - started)
    finally:
        await arm.close()
    return passages, queries


def query_text(text):
    from src.application.services.passive_retrieval import query_text as cut

    return cut(text)


def derived(passages, queries, dims):
    """The MRL arm from the full-width pass: slice, then normalize again."""
    return (
        {name: [slice_unit(v, dims) for v in rows] for name, rows in passages.items()},
        {key: (slice_unit(v, dims), s) for key, (v, s) in queries.items()},
    )


async def rerank_one(worker, query, texts, clock=time.monotonic):
    started = clock()
    try:
        scores, _ = await asyncio.wait_for(
            worker.score_with_tokens(query, texts), RERANK_SECONDS
        )
        outcome = "reranked"
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        scores, outcome = None, "rerank_timeout"
    except Exception as error:
        scores, outcome = None, str(getattr(error, "code", type(error).__name__))[:48]
    return scores, outcome, clock() - started


async def run(corpora, embed_factory, rerank_factory, clock=time.monotonic):
    """All embedders, then all rerankers over every embedder's pool.

    Returns (rows, arms measured, failures). An embedder or reranker that cannot start is a
    failure of its arms only (recorded, not retried: one run per arm); the baseline E0 must
    work or the run stops.
    """
    vectors, failures = {}, {}
    for name in EMBEDDERS:
        if name == "E1@1024":
            continue
        LOGGER.info("eval002_embed arm=%s", name)
        try:
            vectors[name] = await embed_all(embed_factory(name), corpora, clock)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            failures[name] = str(getattr(error, "code", type(error).__name__))[:64]
            LOGGER.warning("eval002_embed_failed arm=%s code=%s", name, failures[name])
            continue
        if name == "E1@2048":
            vectors["E1@1024"] = derived(*vectors[name], 1024)
    if "E0" not in vectors:
        raise RunRefused("baseline_embedder_failed")
    embedders = [name for name in EMBEDDERS if name in vectors]
    rows, dense = [], {}
    for corpus in corpora:
        for query in corpus["queries"]:
            row = dict(
                id=query["id"],
                corpus=corpus["name"],
                groups=query["groups"],
                relevant=query["relevant"],
                arms={},
            )
            for embedder in embedders:
                passages, queries = vectors[embedder]
                vector, encode_seconds = queries[query["id"]]
                started = clock()
                order, _ = dense_order(vector, passages[corpus["name"]])
                search_seconds = clock() - started
                dense[(query["id"], embedder)] = order
                docs = document_order(order, corpus["passages"])
                row["arms"][f"{embedder}xR0"] = dict(
                    order=docs[:K],
                    metrics=metrics(docs, query["relevant"]),
                    query_seconds=encode_seconds + search_seconds,
                    encode_seconds=encode_seconds,
                    rerank_seconds=None,
                    outcome="dense",
                )
            rows.append(row)
    rerankers = ["R0"]
    by_id = {(c["name"], q["id"]): (c, q) for c in corpora for q in c["queries"]}
    for reranker, model in RERANKERS.items():
        if model is None:
            continue
        LOGGER.info("eval002_rerank arm=%s", reranker)
        worker = rerank_factory(model)
        try:
            # Load before the first measured call, so no call pays the start.
            if not await worker.prewarm():
                failures[reranker] = "rerank_prewarm_failed"
                continue
            rerankers.append(reranker)
            for row in rows:
                corpus, query = by_id[(row["corpus"], row["id"])]
                for embedder in embedders:
                    row["arms"][f"{embedder}x{reranker}"] = await rerank_arm(
                        worker,
                        corpus,
                        query,
                        dense[(row["id"], embedder)],
                        row["arms"][f"{embedder}xR0"],
                        clock,
                    )
        finally:
            await worker.close()
    arms = [f"{e}x{r}" for e in embedders for r in rerankers]
    return rows, arms, failures


async def rerank_arm(worker, corpus, query, order, dense_arm, clock):
    head = order[:CANDIDATES]
    texts = [corpus["passages"][i]["text"] for i in head]
    scores, outcome, seconds = await rerank_one(
        worker, query_text(query["text"]), texts, clock
    )
    if scores is not None and len(scores) == len(head):
        new = reranked_order(order, scores)
    else:
        new, scores = order, None
        if outcome == "reranked":
            outcome = "rerank_reply_invalid"
    docs = document_order(new, corpus["passages"])
    return dict(
        order=docs[:K],
        metrics=metrics(docs, query["relevant"]),
        query_seconds=dense_arm["query_seconds"] + seconds,
        encode_seconds=dense_arm["encode_seconds"],
        rerank_seconds=seconds,
        rerank_scores=scores,
        outcome=outcome,
    )


# Entry point.


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--device",
        choices=("cuda", "cpu"),
        default="cuda",
        help="device of rerankers R2-R4 (R1 and E0/E1 are CPU, E2 is llama-server GPU)",
    )
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument(
        "--models", type=Path, default=ROOT / "models", help="model root (read only)"
    )
    parser.add_argument("--port", type=int, default=18092)
    parser.add_argument(
        "--state-dir", type=Path, default=Path.home() / ".cache/aevra-model-eval-002"
    )
    return parser.parse_args(argv)


def default_embed_factory(args):
    from benchmarks import rag_embed_arms as arms

    def factory(name):
        if name == "E0":
            return arms.QwenArm()
        if name == "E1@2048":
            # On the CPU, where production embeds (the worker env has the CPU torch build).
            return arms.NemotronArm(
                2048,
                model_dir=args.models / "candidates/rag/nemotron-3-embed-1b-bf16",
            )
        if name == "E2":
            return arms.LlamaEmbedArm(arms.gguf_spec(args.models, args.port))
        raise ValueError(name)

    return factory


def default_rerank_factory(args):
    from src.infrastructure.rag_rerank import RerankWorker, model_profile

    def factory(model):
        path = model_profile(model)
        profile = json.loads(path.read_text())
        directory = args.models / profile["directory"].removeprefix("models/")
        # R1 is the production profile, pinned CPU only; R2-R4 follow --device.
        device = "cpu" if model == "qwen3-reranker-0.6b" else args.device
        return RerankWorker(
            profile=path,
            model_dir=directory,
            device=device,
            gpu_index=args.gpu if device == "cuda" else None,
            idle_seconds=0,
            request_seconds=RERANK_SECONDS,
            restart_on_retire=True,
        )

    return factory


def free_gpu_mib(gpu):
    """memory.total - memory.used of one GPU (MiB) from nvidia-smi, or None."""
    from benchmarks.video_eval import gpu_total_mib, gpu_used_mib

    total, used = gpu_total_mib(gpu), gpu_used_mib(gpu)
    return None if total is None or used is None else total - used


def refusal(environ, args):
    """Refuse a run the registration does not allow; None when it may start."""
    if environ.get("ASSISTANT_RAG_RERANK") == "1":
        return "unset_assistant_rag_rerank"
    if environ.get("ASSISTANT_RAG_EMBEDDER", "") not in ("", "qwen3-0.6b"):
        return "unset_assistant_rag_embedder"
    if args.out is None:
        return "out_required"
    out = args.out.resolve()
    if out.is_relative_to(ROOT) or out.exists():
        return "out_must_be_new_and_outside_git"
    if args.port in (8080, 7090):
        return "port_reserved"
    return None


def main(
    argv=None,
    *,
    environ=None,
    embed_factory=None,
    rerank_factory=None,
    corpora_loader=None,
    lock_factory=None,
    sampler=None,
    gpu_free=None,
):
    args = parse_args(argv)
    if gpu_free is None:
        gpu_free = free_gpu_mib
    environ = dict(os.environ if environ is None else environ)
    registered = dict(
        eval_id=EVAL_ID,
        preregistration=PREREGISTRATION,
        corpora=plan(),
        arms=arm_names(),
        baseline=BASELINE,
        candidates=CANDIDATES,
        gates=dict(
            no_group_loses_r_at_10=True,
            ndcg_at_10_min_gain=MIN_GAIN,
            bootstrap=dict(rounds=ROUNDS, seed=SEED, interval="percentile 95%"),
            p95_query_seconds=P95_QUERY_SECONDS,
            p95_rerank_seconds=P95_RERANK_SECONDS,
        ),
        device=args.device,
    )
    if not args.live:
        print(json.dumps(registered, ensure_ascii=False, indent=2))
        return 0
    code = refusal(environ, args)
    if code is not None:
        print(json.dumps({"ok": False, "code": code}))
        return 2
    free = gpu_free(args.gpu)
    if free is None or free < MIN_FREE_GPU_MIB:
        print(json.dumps({"ok": False, "code": "gpu_headroom_insufficient"}))
        return 2
    if lock_factory is None:
        from benchmarks.gpu_measurement_lock import MeasurementLock as lock_factory
    if sampler is None:
        from benchmarks.video_eval import Sampler as sampler
    try:
        lock = lock_factory(
            "core",
            owner="model-eval-002",
            purpose=f"{EVAL_ID} rag embedder x reranker arms",
            expected_seconds=LOCK_SECONDS,
        )
        lock.acquire()
    except mlock.MeasurementLockRefused as refused:
        print(json.dumps({"ok": False, "code": refused.code}))
        return 2
    args.out.mkdir(parents=True, mode=0o700)
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    stop, rows, arms, failures, resources = None, [], [], {}, None
    try:
        with sampler(args.gpu) as watch:
            rows, arms, failures = asyncio.run(
                go(args, embed_factory, rerank_factory, corpora_loader)
            )
        resources = watch.record()
    except RunRefused as refused:
        stop = refused.code
    finally:
        lock.release()
    report, winner = evaluate(rows, arms) if rows else ({}, None)
    results = dict(
        registered=registered,
        started=started,
        finished=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        resources=resources,
        stopped=stop,
        failures=failures,
        report=report,
        winner=winner,
        rows=rows,
    )
    from benchmarks.video_eval import write_new

    write_new(
        args.out / "results.json",
        json.dumps(results, ensure_ascii=False, indent=1).encode(),
    )
    summary = {
        arm: dict(passed=value["passed"], gain=value["ndcg@10_gain"])
        for arm, value in report.items()
    }
    print(
        json.dumps(
            dict(ok=stop is None, winner=winner, failures=failures, arms=summary)
        )
    )
    return 0 if stop is None else 3


async def go(args, embed_factory, rerank_factory, corpora_loader):
    embed_factory = embed_factory or default_embed_factory(args)
    rerank_factory = rerank_factory or default_rerank_factory(args)
    if corpora_loader is None:
        corpora_loader = load_corpora
    corpora = await corpora_loader(args.state_dir)
    return await run(corpora, embed_factory, rerank_factory)


async def load_corpora(state_dir):
    """Chunk the hit@5 manifests (E0 pipeline, in memory) and read D24 and ADR-038."""
    corpora = []
    state_dir = Path(state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in HIT5:
        directory = state_dir / Path(path).parent.name
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(mode=0o700)
        try:
            corpora.append(await chunk_hit5(path, directory))
        finally:
            shutil.rmtree(directory, ignore_errors=True)
    corpora.append(flat_corpus(D24, "d24"))
    corpora.append(flat_corpus(ADR038, "adr038"))
    return corpora


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
