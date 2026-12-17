"""ADR-224 offline rerank benchmark: metrics, report shape and an end-to-end run with fakes."""

import hashlib
import json
import math

import numpy as np
import pytest

from benchmarks import rag_rerank_offline as bench
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.qwen_embedding import EncodedBatch

SECRET = "zebra-secret-passage"


def test_committed_manifests_load():
    totals = {}
    for path in bench.MANIFESTS:
        manifest, digest = bench.load_manifest(bench.ROOT / path)
        totals[path] = (len(manifest["questions"]), len(manifest.get("off_topic", ())))
        assert len(digest) == 64
    assert sum(q for q, _ in totals.values()) == 240
    assert sum(o for _, o in totals.values()) == 280


def test_manifest_with_duplicate_ids_is_refused(tmp_path):
    manifest = {
        "documents": [{"key": "a", "path": "x"}],
        "questions": [{"id": "q", "split": "dev", "expected": "a", "text": "t"}],
        "off_topic": [{"id": "q", "split": "dev", "text": "t"}],
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="duplicate_item_id"):
        bench.load_manifest(path)


def test_ranking_metrics_boundaries():
    assert (
        bench.hit_at([False, True], 1) == 0.0 and bench.hit_at([False, True], 2) == 1.0
    )
    assert bench.mrr_at([False, False, True]) == pytest.approx(1 / 3)
    assert bench.mrr_at([False] * 10 + [True]) == 0.0
    assert bench.ndcg_at([True, False]) == 1.0
    assert bench.ndcg_at([False, True]) == pytest.approx(1 / math.log2(3))
    assert bench.ndcg_at([]) == 0.0 and bench.ndcg_at([False]) == 0.0


def test_auroc_counts_ties_as_half():
    assert bench.auroc([0.9, 0.8], [0.1]) == 1.0
    assert bench.auroc([0.5], [0.5]) == 0.5
    assert bench.auroc([], [0.1]) is None


def row(expected, dense, rerank=None, outcome="reranked", **extra):
    return {
        "corpus": "c",
        "split": "dev",
        "expected": expected,
        "dense": dense,
        "rerank": rerank,
        "outcome": outcome,
        **extra,
    }


def test_rerank_order_and_failed_rerank_keeps_dense_order():
    dense = [("b", 0.9), ("a", 0.8), ("a", 0.7)]
    assert bench.rerank_order(row("a", dense, [0.1, 0.9, 0.5])) == [1, 2, 0]
    assert bench.rerank_order(row("a", dense, None, "rerank_timeout")) == [0, 1, 2]
    # Only the first len(rerank) hits move; the tail keeps its place.
    assert bench.rerank_order(row("a", dense, [0.1, 0.9])) == [1, 0, 2]


def test_summary_counts_wins_and_losses():
    rows = [
        row("a", [("b", 0.9), ("a", 0.8)], [0.1, 0.9]),
        row("a", [("a", 0.9), ("b", 0.8)], [0.1, 0.9]),
        row("a", [("a", 0.9), ("b", 0.8)], None, "rerank_token_limit"),
    ]
    summary = bench.summarize_ranking(rows)
    assert summary["n"] == 3
    assert summary["hit@1"] == {"dense": 0.6667, "rerank": 0.6667, "delta": 0.0}
    assert summary["mrr_wins"] == 1 and summary["mrr_losses"] == 1


def test_separation_bootstrap_is_seeded_and_detects_a_clear_gain():
    questions = [row("a", [("a", 0.6 + i / 100)], [0.9]) for i in range(20)]
    absent = [row(None, [("a", 0.6 + i / 100)], [0.1]) for i in range(20)]
    first = bench.separation(questions, absent, rounds=200)
    assert first == bench.separation(questions, absent, rounds=200)
    assert first["rerank_top1"] == 1.0 and first["cosine_top1"] == 0.5
    assert first["ci_above_zero"] is True and first["delta_ci95"][0] > 0
    assert first["ci_below_zero"] is False
    # Rows without rerank scores are left out of both signals.
    failed = [row(None, [("a", 0.99)], None, "rerank_failed")]
    assert bench.separation(questions, absent + failed, rounds=10)["n_absent"] == 20


def test_separation_gate_is_false_when_the_rerank_is_significantly_worse():
    # Answerable items: high cosine, low rerank; absent items the reverse.
    questions = [row("a", [("a", 0.9 + i / 1000)], [0.1]) for i in range(20)]
    absent = [row(None, [("a", 0.6 + i / 1000)], [0.9]) for i in range(20)]
    result = bench.separation(questions, absent, rounds=200)
    assert result["delta_rerank_minus_cosine"] == -1.0
    assert result["delta_ci95"] == [-1.0, -1.0]
    assert result["ci_above_zero"] is False and result["ci_below_zero"] is True
    report = bench.score(questions, absent)
    assert report["gates_report_only"]["auroc_gain_ci_above_zero"] is False
    assert report["gates_report_only"]["auroc_gain_ci95"] == [-1.0, -1.0]
    assert "auroc_ci_excludes_zero" not in report["gates_report_only"]


def test_separation_gate_with_an_interval_straddling_zero_is_false():
    questions = [row("a", [("a", 0.6 + i / 100)], [0.6 + i / 100]) for i in range(10)]
    absent = [row(None, [("a", 0.55 + i / 100)], [0.55 + i / 100]) for i in range(10)]
    result = bench.separation(questions, absent, rounds=200)
    assert result["delta_rerank_minus_cosine"] == 0.0
    assert result["ci_above_zero"] is False and result["ci_below_zero"] is False


def test_passive_metrics_keep_the_cosine_window():
    # The reviewer's case: the rerank lifts E (cosine 0.70) to the top, but the S2 window is
    # max(0.5, 0.80 - 0.08) = 0.72, so production never shows E: no passive gain.
    dense = [("A", 0.80), ("B", 0.78), ("C", 0.75), ("D", 0.73), ("E", 0.70)]
    lifted = row("E", dense, [0.1, 0.1, 0.1, 0.1, 0.99])
    assert bench.passive_flags(lifted, False) == [False] * 4
    assert bench.passive_flags(lifted, True) == [False] * 4
    tool = bench.summarize_ranking([lifted])
    assert tool["hit@1"]["delta"] == 1.0
    passive = bench.summarize_passive([lifted])
    assert passive["hit@1"] == {"dense": 0.0, "rerank": 0.0, "delta": 0.0}
    assert passive["hit@4"]["delta"] == 0.0 and passive["mrr"]["delta"] == 0.0


def test_passive_metrics_count_a_gain_inside_the_window():
    # Six hits inside the window: the dense block keeps A-D; the rerank brings F (5th by
    # cosine, still in the window) into the four kept hits and to the top.
    dense = [(k, 0.80 - i * 0.01) for i, k in enumerate("ABCDEF")]
    lifted = row("F", dense, [0.1, 0.2, 0.3, 0.4, 0.5, 0.9])
    assert bench.passive_flags(lifted, False) == [False] * 4
    assert bench.passive_flags(lifted, True) == [True, False, False, False]
    passive = bench.summarize_passive([lifted])
    assert passive["hit@1"]["delta"] == 1.0 and passive["hit@4"]["delta"] == 1.0
    assert passive["relevant_kept_changed"] == 1 and passive["empty_block"] == 0
    # A failed rerank is the dense selection; below the S1 floor there is no block.
    failed = row("F", dense, None, "rerank_timeout")
    assert bench.passive_flags(failed, True) == bench.passive_flags(failed, False)
    floor = row("A", [("A", 0.4), ("B", 0.3)], [0.9, 0.1])
    assert bench.passive_flags(floor, True) == [] == bench.passive_flags(floor, False)
    assert bench.summarize_passive([floor])["empty_block"] == 1
    assert bench.summarize_passive([]) == {"n": 0}


def test_report_labels_tool_path_and_passive_metrics():
    questions = [row("a", [("b", 0.8), ("a", 0.79)], [0.1, 0.9])]
    report = bench.score(questions, [])
    assert set(report["metric_scope"]) == {"ranking", "passive"}
    assert "tool path" in report["metric_scope"]["ranking"]
    assert report["passive"]["all"]["hit@1"]["delta"] == 1.0
    assert "c/dev" in report["passive"]


def test_latency_uses_nearest_rank_and_counts_outcomes():
    rows = [
        row("a", [], seconds=float(i), pairs=12, tokens=[100, 200])
        for i in range(1, 21)
    ] + [row("a", [], outcome="skipped")]
    stats = bench.latency(rows)
    assert stats["calls"] == 20 and stats["seconds_p95"] == 19.0
    assert stats["seconds_p50"] == 10.0 and stats["tokens_max"] == 200
    assert stats["outcomes"] == {"reranked": 20, "skipped": 1}
    assert stats["cold_calls"] == 0 and stats["warm_seconds_p95"] == 19.0


def test_latency_separates_cold_calls():
    rows = [row("a", [], seconds=1.0, pairs=12, tokens=[9]) for _ in range(19)]
    rows.append(row("a", [], seconds=30.0, pairs=12, tokens=[9], cold=True))
    stats = bench.latency(rows)
    assert stats["cold_calls"] == 1 and stats["seconds_max"] == 30.0
    assert stats["seconds_p95"] == 1.0 and stats["warm_seconds_p95"] == 1.0


# End to end through HarnessIndexService and HarnessRetrievalService, with fakes only.


def unit(text):
    vector = np.zeros(1024, dtype=np.float64)
    for word in text.lower().split():
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % 1024] += 1.0
    vector[0] += 0.05
    return tuple(float(v) for v in vector / np.linalg.norm(vector))


class Encoder:
    async def encode(self, plan):
        return EncodedBatch(
            plan.model_fingerprint,
            tuple(3 for _ in plan.points),
            tuple(unit(point.text) for point in plan.points),
        )


class QueryEncoder:
    async def encode(self, query):
        return unit(query)


class Worker:
    """Scores the document with the word 'ferry' highest; records every batch."""

    def __init__(self, error=None, restart_on=()):
        self.error = error
        self.pid = None
        self.batches = []
        self.starts = 0
        self.prewarms = 0
        self.restart_on = set(restart_on)
        self.busy = True

    async def prewarm(self):
        self.prewarms += 1
        self.starts += 1
        return True

    async def score_with_tokens(self, query, texts):
        self.batches.append(list(texts))
        if len(self.batches) in self.restart_on:
            self.starts += 1
        if self.error is not None:
            raise self.error
        return [0.9 if "ferry" in t else 0.2 for t in texts], [10] * len(texts)


def corpus(tmp_path):
    texts = {
        "bus": "bus timetable leaves at seven bus bus",
        "ferry": "the ferry crossing leaves pier three",
        "noise": f"bus noise words {SECRET}",
    }
    documents = []
    for key, text in texts.items():
        path = tmp_path / f"{key}.txt"
        path.write_text(text)
        documents.append({"key": key, "path": str(path)})
    manifest = {
        "documents": documents,
        "questions": [
            {
                "id": "q1",
                "text": "when does the bus ferry leave",
                "split": "dev",
                "lang": "en",
                "expected": "ferry",
            },
        ],
        "off_topic": [
            {"id": "o1", "text": "best pizza recipe", "split": "heldout", "kind": "far"}
        ],
    }
    path = tmp_path / "fixture" / "manifest.json"
    path.parent.mkdir()
    path.write_text(json.dumps(manifest))
    return path


@pytest.mark.asyncio
async def test_end_to_end_with_fakes_reranks_and_writes_no_text(tmp_path):
    path = corpus(tmp_path)
    manifest, _ = bench.load_manifest(path)
    worker = Worker()
    questions, absent, failures, memory = await bench.run(
        [(str(path), manifest)],
        tmp_path / "state",
        {"arm": worker},
        encoder=Encoder(),
        query_encoder=QueryEncoder(),
    )
    assert failures == {"fixture": []} and set(memory) == {"arm"}
    (q,) = bench.arm_rows(questions, "arm")
    # Started before the first item, so no measured call is cold; ``busy`` is never
    # forwarded (the worker says busy, yet the serial measurement still reranks).
    assert worker.prewarms == 1 and q["cold"] is False
    assert q["outcome"] == "reranked" and q["pairs"] == 3 and len(q["rerank"]) == 3
    assert [key for key, _ in q["dense"]][0] == "bus"
    order = bench.rerank_order(q)
    assert q["dense"][order[0]][0] == "ferry"
    report = bench.score_arms(questions, absent, ["arm"])["arm"]
    assert report["ranking"]["all"]["hit@1"]["delta"] == 1.0
    assert absent[0]["kind"] == "far" and absent[0]["split"] == "heldout"
    dumped = json.dumps({"q": questions, "a": absent, "r": report})
    assert SECRET not in dumped and "bus timetable" not in dumped
    assert "when does the bus" not in dumped
    # Passages reached the scorer, and nothing is left in the state directory.
    assert any(SECRET in text for batch in worker.batches for text in batch)
    assert not (tmp_path / "state" / "fixture").exists()


@pytest.mark.asyncio
async def test_call_that_waits_for_a_restart_is_cold_and_cap_is_followed(tmp_path):
    path = corpus(tmp_path)
    manifest, _ = bench.load_manifest(path)
    worker = Worker(restart_on={2})
    worker.max_candidates = 2
    questions, absent, _, _ = await bench.run(
        [(str(path), manifest)],
        tmp_path / "state",
        {"arm": worker},
        encoder=Encoder(),
        query_encoder=QueryEncoder(),
    )
    (q,) = bench.arm_rows(questions, "arm")
    (a,) = bench.arm_rows(absent, "arm")
    assert q["cold"] is False and a["cold"] is True
    assert all(len(batch) == 2 for batch in worker.batches)
    assert q["pairs"] == 2 and len(q["rerank"]) == 2
    report = bench.score_arms(questions, absent, ["arm"])["arm"]
    assert report["latency"]["cold_calls"] == 1


@pytest.mark.asyncio
async def test_arms_share_one_dense_search_and_fail_independently(tmp_path):
    path = corpus(tmp_path)
    manifest, _ = bench.load_manifest(path)
    good, bad = Worker(), Worker(error=StoragePolicyError("rerank_timeout", 503))
    questions, absent, _, _ = await bench.run(
        [(str(path), manifest)],
        tmp_path / "state",
        {"good": good, "bad": bad},
        encoder=Encoder(),
        query_encoder=QueryEncoder(),
    )
    assert len(good.batches) == len(bad.batches) == 2
    assert good.batches == bad.batches
    reports = bench.score_arms(questions, absent, ["good", "bad"])
    assert reports["good"]["ranking"]["all"]["hit@1"]["delta"] == 1.0
    assert reports["bad"]["ranking"]["all"]["hit@1"]["delta"] == 0.0
    assert reports["bad"]["latency"]["outcomes"] == {"rerank_timeout": 2}
    # The dense fields are the same object for both arms.
    (q_good,) = bench.arm_rows(questions, "good")
    (q_bad,) = bench.arm_rows(questions, "bad")
    assert q_good["dense"] == q_bad["dense"] and "arms" not in q_good


@pytest.mark.asyncio
async def test_end_to_end_worker_failure_keeps_dense_order(tmp_path):
    path = corpus(tmp_path)
    manifest, _ = bench.load_manifest(path)
    worker = Worker(error=StoragePolicyError("rerank_token_limit", 422))
    questions, absent, _, _ = await bench.run(
        [(str(path), manifest)],
        tmp_path / "state",
        {"arm": worker},
        encoder=Encoder(),
        query_encoder=QueryEncoder(),
        limit=1,
    )
    (q,) = bench.arm_rows(questions, "arm")
    assert absent == []
    assert q["outcome"] == "rerank_token_limit" and "rerank" not in q
    assert bench.rerank_order(q) == list(range(len(q["dense"])))
    report = bench.score_arms(questions, absent, ["arm"])["arm"]
    assert report["ranking"]["all"]["hit@1"]["delta"] == 0.0


def test_arm_names_are_unique():
    used = {}
    for _ in range(3):
        used[bench.arm_name({"id": "x", "threads": 4}, used)] = True
    assert list(used) == ["x@t4", "x@t4#2", "x@t4#3"]


def test_offline_mode_checks_manifests_and_profiles_only(capsys):
    assert bench.main([]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert set(summary["manifests"]) == {"rag_hit5", "rag_hit5_v2", "rag_hit5_v3"}
    [(name, arm)] = summary["arms"].items()
    assert name == "qwen3-reranker-0.6b-stage-a-cpu@t2"
    assert arm["kind"] == "qwen3_yes_no"
    assert arm["repository"] == "Qwen/Qwen3-Reranker-0.6B"


def test_offline_mode_refuses_an_invalid_arm_profile(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps({"kind": "unknown_kind"}))
    with pytest.raises(ValueError):
        bench.main(["--profile", str(path)])


@pytest.mark.parametrize(
    "args", [["--live"], ["--live", "--output", str(bench.ROOT / "out.json")]]
)
def test_live_refuses_output_inside_git_or_missing(args):
    with pytest.raises(SystemExit):
        bench.main(args)


def test_live_refuses_with_the_production_flag_on(monkeypatch, tmp_path):
    monkeypatch.setenv("ASSISTANT_RAG_RERANK", "1")
    with pytest.raises(SystemExit):
        bench.main(["--live", "--output", str(tmp_path / "o.json")])


class FlakyEncoder(Encoder):
    """Fails the first encoding (a worker fault), then encodes normally."""

    def __init__(self):
        self.calls = 0

    async def encode(self, plan):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("cold worker")
        return await super().encode(plan)


@pytest.mark.asyncio
async def test_transient_index_fault_is_retried(tmp_path):
    path = corpus(tmp_path)
    manifest, _ = bench.load_manifest(path)
    encoder = FlakyEncoder()
    questions, _, failures, _ = await bench.run(
        [(str(path), manifest)],
        tmp_path / "state",
        {"arm": Worker()},
        encoder=encoder,
        query_encoder=QueryEncoder(),
        limit=1,
    )
    assert failures == {"fixture": []} and encoder.calls == 4
    assert {key for key, _ in questions[0]["dense"]} == {"bus", "ferry", "noise"}
