"""MODEL-EVAL-002 runner and embedder arm clients (ADR-224 §11), with fakes only."""

import asyncio
import json
import math
from pathlib import Path

import pytest

from benchmarks import measurement_lock as mlock
from benchmarks import rag_embed_arms as arms
from benchmarks import rag_model_eval_002 as ev

FAKE_EMBED = (
    Path(__file__).resolve().parents[2] / "tests/fixtures/fake_rag_embed_worker.py"
)


# Metrics against hand-computed values.


def test_document_order_keeps_the_first_chunk_of_each_document():
    passages = [dict(doc=d) for d in ("a", "b", "a", "c", "b")]
    assert ev.document_order([2, 0, 4, 3, 1], passages) == ["a", "b", "c"]


def test_metrics_hand_values():
    order = ["x", "a", "y", "b"]
    values = ev.metrics(order, ["a", "b"])
    assert values["r@10"] == 1.0 and values["hit@1"] == 0.0 and values["hit@5"] == 1.0
    assert values["mrr@10"] == 0.5
    dcg = 1 / math.log2(3) + 1 / math.log2(5)
    ideal = 1 + 1 / math.log2(3)
    assert values["ndcg@10"] == pytest.approx(dcg / ideal)
    assert ev.recall_at(["x"] * 0 + list("cdefghijkla"), ["a", "b"]) == 0.0
    assert ev.recall_at(list("cdefghijka"), ["a", "b"]) == 0.5


def test_ndcg_boundaries():
    assert ev.ndcg_at(["a"], ["a"]) == 1.0
    assert ev.ndcg_at([], ["a"]) == 0.0
    assert ev.ndcg_at(list("bcdefghijka"), ["a"]) == 0.0


def test_nearest_rank_p95():
    assert ev.nearest_rank(list(range(1, 101)), 0.95) == 95
    assert ev.nearest_rank([None, 2.0], 0.95) == 2.0
    assert ev.nearest_rank([], 0.95) is None


def test_paired_bootstrap_is_deterministic_and_brackets_the_mean():
    diffs = [0.1, 0.0, 0.05, 0.2, -0.05] * 8
    first = ev.paired_bootstrap(diffs)
    assert first == ev.paired_bootstrap(diffs)
    mean, (low, high) = first
    assert mean == pytest.approx(0.06) and low < mean < high
    assert ev.paired_bootstrap([0.0] * 10) == (0.0, (0.0, 0.0))
    assert ev.paired_bootstrap([]) == (None, (None, None))


def test_dense_and_reranked_order():
    order, scores = ev.dense_order([1.0, 0.0], [[0.0, 1.0], [1.0, 0.0], [0.6, 0.8]])
    assert order == [1, 2, 0] and scores == [0.0, 1.0, 0.6]
    # Ties keep the lower index (the dense rank).
    assert ev.dense_order([1.0], [[0.5], [0.5]])[0] == [0, 1]
    assert ev.reranked_order([5, 6, 7, 8], [0.1, 0.9, 0.1]) == [6, 5, 7, 8]


def test_slice_unit_is_the_mrl_arm():
    vector = [0.6, 0.8, 0.0, 0.0]
    assert ev.slice_unit(vector, 1) == [1.0]
    passages, queries = ev.derived({"c": [vector]}, {"q": (vector, 0.5)}, 2)
    assert passages == {"c": [[0.6, 0.8]]} and queries == {"q": ([0.6, 0.8], 0.5)}


# Gates.


def arm_row(r10, ndcg, query=0.5, rerank=None, outcome="dense"):
    return dict(
        metrics={
            "r@10": r10,
            "ndcg@10": ndcg,
            "mrr@10": ndcg,
            "hit@1": 0.0,
            "hit@5": r10,
        },
        query_seconds=query,
        rerank_seconds=rerank,
        outcome=outcome,
    )


def rows_for(arm_values, count=40):
    rows = []
    for index in range(count):
        group = "vi" if index % 2 else "en"
        rows.append(
            dict(
                id=f"q{index}",
                corpus="c",
                groups={"lang": group, "split": "dev"},
                arms={name: value(index) for name, value in arm_values.items()},
            )
        )
    return rows


def test_gates_pass_for_a_clear_gain_and_report_the_winner():
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E1@2048xR0": lambda i: arm_row(1.0, 0.6 if i % 4 else 0.55),
            "E0xR1": lambda i: arm_row(
                1.0, 0.6, query=1.0, rerank=0.5, outcome="reranked"
            ),
        }
    )
    report, winner = ev.evaluate(rows, ["E0xR0", "E1@2048xR0", "E0xR1"])
    assert report["E0xR0"]["passed"] is False  # the baseline has no gain over itself
    assert report["E1@2048xR0"]["passed"] is True
    assert report["E0xR1"]["passed"] is True
    # Same gain 0.1 vs 0.0875: E0xR1 has the larger gain.
    assert winner == "E0xR1"


def test_a_group_loss_fails_even_with_a_pooled_gain():
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E2xR0": lambda i: arm_row(0.0 if i == 1 else 1.0, 0.9),
        }
    )
    report, winner = ev.evaluate(rows, ["E0xR0", "E2xR0"])
    gates = report["E2xR0"]["gates"]
    assert gates["no_group_loses_r@10"] is False
    assert "c/lang=vi" in report["E2xR0"]["group_losses"]
    assert "split" not in json.dumps(report["E2xR0"]["groups_r@10"])
    assert winner is None


@pytest.mark.parametrize(
    ("gain", "passes"), [(0.03, True), (0.0299, False), (-0.1, False)]
)
def test_gain_threshold_boundary(gain, passes):
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E2xR0": lambda i: arm_row(1.0, 0.5 + gain),
        }
    )
    report, _ = ev.evaluate(rows, ["E0xR0", "E2xR0"])
    assert report["E2xR0"]["gates"]["ndcg@10_gain_family_ci_above_zero"] is passes


def test_an_interval_touching_zero_fails():
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E2xR0": lambda i: arm_row(1.0, 1.0 if i == 0 else 0.5),
        },
        count=10,
    )
    report, _ = ev.evaluate(rows, ["E0xR0", "E2xR0"])
    assert report["E2xR0"]["ndcg@10_gain"] == pytest.approx(0.05)
    assert report["E2xR0"]["ndcg@10_gain_ci95"][0] == 0.0
    assert report["E2xR0"]["gates"]["ndcg@10_gain_family_ci_above_zero"] is False


def test_the_gain_gate_uses_the_bonferroni_family_interval():
    """Review 2026-12-18: 19 comparisons; an arm that clears only the uncorrected 95% fails."""
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E2xR0": lambda i: arm_row(1.0, 0.4 if i < 12 else 0.6),
        }
    )
    report, winner = ev.evaluate(rows, ["E0xR0", "E2xR0"])
    arm = report["E2xR0"]
    assert arm["ndcg@10_gain"] == pytest.approx(0.04)
    assert arm["ndcg@10_gain_ci95"][0] > 0
    assert arm["ndcg@10_gain_ci_family"][0] <= 0
    assert arm["gates"]["ndcg@10_gain_family_ci_above_zero"] is False
    assert winner is None
    # The family interval contains the 95% one; the baseline has none.
    low, high = arm["ndcg@10_gain_ci95"]
    family_low, family_high = arm["ndcg@10_gain_ci_family"]
    assert family_low <= low and high <= family_high
    assert report["E0xR0"]["ndcg@10_gain_ci_family"] == [None, None]


def test_paired_bootstrap_default_level_is_the_registered_95_percent():
    diffs = [((i * 7) % 11 - 5) / 10 for i in range(30)]
    gain, (low, high) = ev.paired_bootstrap(diffs)
    rng = ev.random.Random(ev.SEED)
    means = sorted(
        sum(diffs[rng.randrange(30)] for _ in range(30)) / 30 for _ in range(ev.ROUNDS)
    )
    assert (low, high) == (means[50], means[1949])
    assert ev.FAMILY_ALPHA == pytest.approx(0.05 / 19)
    assert ev.FAMILY_COMPARISONS == len(ev.arm_names()) - 1


def test_gain_by_split_is_reported_per_split():
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E2xR0": lambda i: arm_row(1.0, 0.6),
        },
        count=4,
    )
    rows[0]["groups"]["split"] = "heldout"
    del rows[1]["groups"]["split"]
    report, _ = ev.evaluate(rows, ["E0xR0", "E2xR0"])
    split = report["E2xR0"]["ndcg@10_gain_by_split"]
    assert set(split) == {"dev", "heldout", "none"}
    assert split["dev"]["questions"] == 2 and split["heldout"]["questions"] == 1
    assert split["heldout"]["gain"] == pytest.approx(0.1)


def test_warm_rerank_p95_and_cold_calls_are_reported_beside_the_gate():
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E0xR1": lambda i: dict(
                arm_row(1.0, 0.6, query=1.0, rerank=9.0 if i < 3 else 1.0),
                cold_start=i < 3,
            ),
        }
    )
    report, _ = ev.evaluate(rows, ["E0xR0", "E0xR1"])
    arm = report["E0xR1"]
    assert arm["cold_calls"] == 3
    assert arm["p95_rerank_seconds"] == 9.0
    assert arm["p95_rerank_seconds_warm"] == 1.0
    # The registered gate still uses every call.
    assert arm["gates"]["p95_rerank_under_4s"] is False


@pytest.mark.parametrize(
    ("query", "rerank", "gate", "passes"),
    [
        (2.99, 0.1, "p95_query_under_3s", True),
        (3.0, 0.1, "p95_query_under_3s", False),
        (1.0, 3.99, "p95_rerank_under_4s", True),
        (1.0, 4.0, "p95_rerank_under_4s", False),
        (1.0, None, "p95_rerank_under_4s", False),
    ],
)
def test_latency_gate_boundaries(query, rerank, gate, passes):
    rows = rows_for(
        {
            "E0xR0": lambda i: arm_row(1.0, 0.5),
            "E0xR3": lambda i: arm_row(1.0, 0.6, query=query, rerank=rerank),
        }
    )
    report, _ = ev.evaluate(rows, ["E0xR0", "E0xR3"])
    assert report["E0xR3"]["gates"][gate] is passes


# The run with fake arms and rerankers.


class FakeEmbedder:
    """Vectors from a fixed table: text -> vector; counts calls; can fail at start."""

    def __init__(self, table, fail=False, dims=2):
        self.table, self.fail, self.dims = table, fail, dims
        self.closed = False

    async def start(self):
        if self.fail:
            raise arms.ArmError("embed_arm_unavailable")

    async def encode(self, role, texts):
        return [list(self.table[t]) for t in texts], [1] * len(texts)

    async def close(self):
        self.closed = True


class FakeReranker:
    def __init__(self, prefer=None, fail=False, prewarm=True, hang=False):
        self.prefer, self.fail, self.ok, self.hang = prefer, fail, prewarm, hang
        self.closed = False
        self.calls = 0

    async def prewarm(self):
        return self.ok

    async def score_with_tokens(self, query, texts):
        self.calls += 1
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail:
            from src.application.services.file_storage_policy import StoragePolicyError

            raise StoragePolicyError("rerank_unavailable", 503)
        return [1.0 if t == self.prefer else 0.1 for t in texts], [3] * len(texts)

    async def close(self):
        self.closed = True


CORPUS = dict(
    name="mini",
    sha256="0" * 64,
    passages=[
        dict(id="mini/1", doc="a", text="alpha"),
        dict(id="mini/2", doc="b", text="beta"),
        dict(id="mini/3", doc="a", text="alpha two"),
    ],
    queries=[
        dict(id="mini/q1", text="find beta", relevant=["b"], groups={"group": "en"}),
        dict(id="mini/q2", text="find alpha", relevant=["a"], groups={"group": "vi"}),
    ],
)
TABLE = {
    "alpha": (1.0, 0.0),
    "beta": (0.0, 1.0),
    "alpha two": (0.8, 0.6),
    "find beta": (1.0, 0.0),  # dense puts beta last
    "find alpha": (1.0, 0.0),
}


def factories(failing=(), rerankers=None):
    made = {}

    def embed(name):
        made[name] = FakeEmbedder(TABLE, fail=name in failing)
        return made[name]

    def rerank(model):
        made[model] = (rerankers or {}).get(model) or FakeReranker(prefer="beta")
        return made[model]

    return embed, rerank, made


def test_run_measures_every_arm_and_rerank_lifts_the_relevant_passage():
    embed, rerank, made = factories()
    rows, measured, failures = asyncio.run(ev.run([CORPUS], embed, rerank))
    assert failures == {} and measured == ev.arm_names()
    q1 = rows[0]["arms"]
    assert q1["E0xR0"]["order"] == ["a", "b"] and q1["E0xR0"]["metrics"]["hit@1"] == 0.0
    assert q1["E0xR1"]["order"] == ["b", "a"] and q1["E0xR1"]["metrics"]["hit@1"] == 1.0
    assert q1["E0xR1"]["outcome"] == "reranked"
    assert q1["E0xR1"]["query_seconds"] >= q1["E0xR0"]["query_seconds"]
    # The 1024 arm is derived from the 2048 pass, not a second worker.
    assert "E1@1024" not in made
    assert all(made[name].closed for name in made)
    assert "text" not in json.dumps(rows)


def test_a_failed_embedder_drops_only_its_arms():
    embed, rerank, _ = factories(failing=("E2",))
    rows, measured, failures = asyncio.run(ev.run([CORPUS], embed, rerank))
    assert failures == {"E2": "embed_arm_unavailable"}
    assert not any(arm.startswith("E2x") for arm in measured)
    assert len(measured) == 15


def test_a_failed_baseline_stops_the_run():
    embed, rerank, _ = factories(failing=("E0",))
    with pytest.raises(ev.RunRefused, match="baseline_embedder_failed"):
        asyncio.run(ev.run([CORPUS], embed, rerank))


def test_a_reranker_that_cannot_load_drops_its_arms():
    embed, rerank, made = factories(
        rerankers={"qwen3-vl-reranker-2b": FakeReranker(prewarm=False)}
    )
    _, measured, failures = asyncio.run(ev.run([CORPUS], embed, rerank))
    assert failures == {"R2": "rerank_prewarm_failed"}
    assert not any(arm.endswith("xR2") for arm in measured)
    assert made["qwen3-vl-reranker-2b"].closed


def test_a_failing_rerank_keeps_the_dense_order_and_is_counted():
    embed, rerank, _ = factories(
        rerankers={"llama-nemotron-rerank-1b-v2": FakeReranker(fail=True)}
    )
    rows, _, _ = asyncio.run(ev.run([CORPUS], embed, rerank))
    arm = rows[0]["arms"]["E0xR3"]
    assert arm["outcome"] == "rerank_unavailable" and arm["rerank_scores"] is None
    assert arm["order"] == rows[0]["arms"]["E0xR0"]["order"]


def test_a_timed_out_rerank_keeps_the_dense_order(monkeypatch):
    monkeypatch.setattr(ev, "RERANK_SECONDS", 0.05)
    worker = FakeReranker(hang=True)
    scores, outcome, seconds = asyncio.run(ev.rerank_one(worker, "q", ["a", "b"]))
    assert scores is None and outcome == "rerank_timeout" and seconds >= 0.05


def test_cancelling_the_run_closes_the_worker():
    worker = FakeReranker(hang=True)
    embed, rerank, _ = factories(rerankers={"qwen3-reranker-0.6b": worker})

    async def go():
        task = asyncio.create_task(ev.run([CORPUS], embed, rerank))
        while worker.calls == 0:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert worker.closed


class StartingReranker(FakeReranker):
    """A worker that restarts (like a retirement) before every ``every``-th call."""

    def __init__(self, every=2, **kwargs):
        super().__init__(prefer="beta", **kwargs)
        self.every, self.starts, self.retirements = every, 1, 0
        self.device, self.fingerprint = "cuda", "a" * 64
        self.profile_sha256, self.runtime, self.batches = "c" * 64, "rt", 0

    async def score_with_tokens(self, query, texts):
        if self.calls and self.calls % self.every == 0:
            self.starts += 1
            self.retirements += 1
            self.fingerprint = "b" * 64
        result = await super().score_with_tokens(query, texts)
        self.batches += 1
        return result


class PhaseWatch:
    def __init__(self, name, seen):
        self.name, self.seen = name, seen

    def __enter__(self):
        self.seen.append(("enter", self.name))
        return self

    def __exit__(self, *exc):
        self.seen.append(("exit", self.name))
        return False

    def record(self):
        return dict(phase=self.name)


def test_phases_record_what_produced_each_arm_and_its_cost():
    """Review 2026-12-18: fingerprints, device, starts, retirements, cold calls, CPU, peaks."""
    worker = StartingReranker()
    embed, rerank, made = factories(
        failing=("E2",), rerankers={"llama-nemotron-rerank-1b-v2": worker}
    )
    seen, phases = [], {}
    rows, _, failures = asyncio.run(
        ev.run(
            [CORPUS],
            embed,
            rerank,
            phases=phases,
            phase_watch=lambda name: PhaseWatch(name, seen),
        )
    )
    assert set(phases) == {"E0", "E1@2048", "E2", "R1", "R2", "R3", "R4"}
    assert ("enter", "R3") in seen and ("exit", "R3") in seen
    e0 = phases["E0"]
    assert e0["kind"] == "embedder" and e0["device"] == "cpu"
    assert e0["resources"] == {"phase": "E0"} and e0["wall_seconds"] >= 0
    assert e0["host_cpu_seconds"] >= 0 and e0["reaped_children_cpu_seconds"] >= 0
    assert phases["E2"]["failure"] == "embed_arm_unavailable" == failures["E2"]
    assert phases["E2"]["resources"] == {"phase": "E2"}
    r3 = phases["R3"]
    # 2 questions x 3 embedders = 6 calls; a restart before calls 3 and 5.
    assert r3["calls"] == 6 and r3["cold_calls"] == 2
    assert r3["starts"] == 3 and r3["retirements"] == 2 and r3["batches"] == 6
    assert r3["fingerprints"] == ["a" * 64, "b" * 64]
    assert r3["device"] == "cuda" and r3["profile_sha256"] == "c" * 64
    assert r3["resources"] == {"phase": "R3"}
    cold = [
        row["arms"][f"{e}xR3"]["cold_start"]
        for row in rows
        for e in ("E0", "E1@2048", "E1@1024")
    ]
    assert sum(cold) == 2
    # Fakes without these attributes still record a phase.
    assert phases["R1"]["cold_calls"] == 0 and phases["R1"]["fingerprints"] == []


def test_a_reranker_that_cannot_load_still_records_its_phase():
    embed, rerank, _ = factories(
        rerankers={"qwen3-vl-reranker-2b": FakeReranker(prewarm=False)}
    )
    phases = {}
    asyncio.run(ev.run([CORPUS], embed, rerank, phases=phases))
    assert phases["R2"]["failure"] == "rerank_prewarm_failed"
    assert phases["R2"]["calls"] == 0 and phases["R2"]["resources"] is None


def test_group_cpu_seconds_sums_the_group_from_proc(tmp_path):
    def stat(pid, pgrp, utime, stime, cutime=0, cstime=0, name="uv run"):
        rest = ["S", "1", str(pgrp), "1", "0", "-1", "0", "0", "0", "0", "0"]
        rest += [str(utime), str(stime), str(cutime), str(cstime), "20", "0"]
        directory = tmp_path / str(pid)
        directory.mkdir()
        (directory / "stat").write_text(f"{pid} ({name}) " + " ".join(rest))

    stat(100, 100, 50, 10)
    stat(101, 100, 200, 40, 5, 5, name="py (x) y")
    stat(102, 999, 1000, 1000)
    (tmp_path / "self").mkdir()
    (tmp_path / "103").mkdir()  # vanished between listing and reading
    ticks = ev.clock_ticks()
    assert ev.group_cpu_seconds(100, proc=tmp_path) == pytest.approx(310 / ticks)
    assert ev.group_cpu_seconds(None, proc=tmp_path) is None
    assert ev.group_cpu_seconds(0, proc=tmp_path) is None
    assert ev.group_cpu_seconds(4242, proc=tmp_path) == 0


def test_lock_covers_the_worst_case_run_time():
    # ADR-224 §11.5: R1 alone is 1264 CPU batches x 10-17 s = 3.5-6.0 h; total up to ~7.5 h.
    assert 4 * 316 * 17 + (15 + 40 + 10 + 45) * 60 <= ev.LOCK_SECONDS
    assert ev.LOCK_SECONDS <= 12 * 3600


# Corpora.


def test_registered_corpora_and_hashes():
    corpora = ev.plan()
    assert list(corpora) == ["rag_hit5", "rag_hit5_v2", "rag_hit5_v3", "d24", "adr038"]
    assert [corpora[n]["questions"] for n in corpora] == [40, 80, 120, 40, 36]
    assert corpora["d24"]["documents"] == 20 and corpora["adr038"]["documents"] == 24


def test_flat_corpora_refuse_unknown_relevance(tmp_path, monkeypatch):
    data = dict(
        documents=[dict(id="a", text="x")],
        queries=[dict(id="q", text="y", group="g", relevant=["b"])],
    )
    (tmp_path / "c.json").write_text(json.dumps(data))
    monkeypatch.setattr(ev, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="invalid_query"):
        ev.flat_corpus("c.json", "c")


def test_hit5_rows_carry_groups_without_text_leak():
    manifest = dict(
        questions=[
            dict(id="1", text="t", split="dev", lang="vi", expected="k", style="direct")
        ]
    )
    [row] = ev.hit5_questions(manifest, "rag_hit5_v2")
    assert row["relevant"] == ["k"] and row["id"] == "rag_hit5_v2/1"
    assert row["groups"] == {"lang": "vi", "style": "direct", "split": "dev"}


# Entry point.


class Lock:
    def __init__(self, stack, *, owner, purpose, expected_seconds, refuse=None):
        self.args = (stack, owner, purpose, expected_seconds)
        self.refuse = refuse
        self.held = False
        Lock.last = self

    def acquire(self):
        if self.refuse:
            raise mlock.MeasurementLockRefused(self.refuse)
        self.held = True

    def release(self):
        self.held = False


class Sampler:
    def __init__(self, gpu):
        self.gpu = gpu

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def record(self):
        return dict(peak_gpu_used_mib=1, min_mem_available_mib=2, swap_growth_mib=0)


async def mini_loader(state_dir):
    return [CORPUS]


def test_dry_run_prints_the_registration(capsys):
    assert ev.main([]) == 0
    registered = json.loads(capsys.readouterr().out)
    assert registered["eval_id"] == "MODEL-EVAL-002"
    assert len(registered["arms"]) == 20 and registered["baseline"] == "E0xR0"
    assert registered["gates"]["ndcg_at_10_min_gain"] == 0.03


@pytest.mark.parametrize(
    ("environ", "argv", "code"),
    [
        ({"ASSISTANT_RAG_RERANK": "1"}, [], "unset_assistant_rag_rerank"),
        (
            {"ASSISTANT_RAG_EMBEDDER": "nemotron-3-embed-1b"},
            [],
            "unset_assistant_rag_embedder",
        ),
        ({}, None, "out_required"),
        ({}, ["--port", "8080"], "port_reserved"),
    ],
)
def test_live_refusals(tmp_path, capsys, environ, argv, code):
    args = ["--live"] + ([] if argv is None else ["--out", str(tmp_path / "o")] + argv)
    assert (
        ev.main(args, environ=environ, lock_factory=Lock, gpu_free=lambda g: 9000) == 2
    )
    assert json.loads(capsys.readouterr().out)["code"] == code


def test_live_output_must_be_new_and_outside_git(tmp_path, capsys):
    for out in (ev.ROOT / "out-eval", tmp_path):
        assert (
            ev.main(["--live", "--out", str(out)], environ={}, lock_factory=Lock) == 2
        )
    assert not (ev.ROOT / "out-eval").exists()


def test_lock_refusal_runs_nothing(tmp_path, capsys):
    def refused(*args, **kwargs):
        return Lock(*args, refuse="locked_by_other", **kwargs)

    embed, rerank, made = factories()
    code = ev.main(
        ["--live", "--out", str(tmp_path / "o")],
        environ={},
        embed_factory=embed,
        rerank_factory=rerank,
        corpora_loader=mini_loader,
        lock_factory=refused,
        sampler=Sampler,
        gpu_free=lambda g: 9000,
    )
    assert code == 2 and made == {} and not (tmp_path / "o").exists()


def test_live_run_holds_the_lock_and_writes_results(tmp_path, capsys):
    embed, rerank, _ = factories()
    out = tmp_path / "o"
    code = ev.main(
        ["--live", "--out", str(out)],
        environ={},
        embed_factory=embed,
        rerank_factory=rerank,
        corpora_loader=mini_loader,
        lock_factory=Lock,
        sampler=Sampler,
        gpu_free=lambda g: 9000,
    )
    assert code == 0
    assert Lock.last.args[:2] == ("core", "model-eval-002") and not Lock.last.held
    results = json.loads((out / "results.json").read_text())
    assert (out / "results.json").stat().st_mode & 0o777 == 0o600
    assert results["resources"]["peak_gpu_used_mib"] == 1
    assert Lock.last.args[3] == ev.LOCK_SECONDS == results["registered"]["lock_seconds"]
    assert set(results["phases"]) == {"E0", "E1@2048", "E2", "R1", "R2", "R3", "R4"}
    assert results["phases"]["R1"]["resources"]["peak_gpu_used_mib"] == 1
    assert results["registered"]["gates"]["family_bootstrap"]["comparisons"] == 19
    assert set(results["report"]) == set(ev.arm_names())
    assert "find beta" not in (out / "results.json").read_text()
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["ok"] is True


def test_a_stopped_run_still_releases_and_records(tmp_path, capsys):
    embed, rerank, _ = factories(failing=("E0",))
    out = tmp_path / "o"
    code = ev.main(
        ["--live", "--out", str(out)],
        environ={},
        embed_factory=embed,
        rerank_factory=rerank,
        corpora_loader=mini_loader,
        lock_factory=Lock,
        sampler=Sampler,
        gpu_free=lambda g: 9000,
    )
    assert code == 3 and not Lock.last.held
    assert json.loads((out / "results.json").read_text())["stopped"] == (
        "baseline_embedder_failed"
    )


def test_default_factories_place_each_arm_on_its_registered_device(tmp_path):
    args = ev.parse_args(["--models", str(tmp_path)])
    rerank = ev.default_rerank_factory(args)
    assert rerank("qwen3-reranker-0.6b").device == "cpu"
    for model in ("qwen3-vl-reranker-2b", "llama-nemotron-rerank-1b-v2"):
        worker = rerank(model)
        assert worker.device == "cuda" and worker.gpu_index == 0
        assert worker.worker.name == "rag_reranker_worker_cuda.py"
    assert rerank("nemotron-3.5-rerank-1b").worker.name == (
        "rag_reranker_worker_tf5_cuda.py"
    )
    cpu = ev.default_rerank_factory(ev.parse_args(["--device", "cpu"]))
    assert cpu("nemotron-3.5-rerank-1b").worker.name == "rag_reranker_worker_tf5.py"
    embed = ev.default_embed_factory(args)
    e1 = embed("E1@2048")
    assert e1.device == "cpu" and e1.dims == 2048
    assert embed("E2").spec.port == 18092
    with pytest.raises(ValueError):
        embed("E1@1024")


@pytest.mark.parametrize("free", [None, 0, 8191])
def test_too_little_free_vram_refuses_before_the_lock(tmp_path, capsys, free):
    embed, rerank, made = factories()
    Lock.last = None
    code = ev.main(
        ["--live", "--out", str(tmp_path / "o")],
        environ={},
        embed_factory=embed,
        rerank_factory=rerank,
        corpora_loader=mini_loader,
        lock_factory=Lock,
        sampler=Sampler,
        gpu_free=lambda g: free,
    )
    assert code == 2 and made == {} and Lock.last is None
    assert json.loads(capsys.readouterr().out)["code"] == "gpu_headroom_insufficient"


# ADR-224 §11.5.1 (owner, 2026-12-18, "Đo khi CORE tắt"): the registered run happens with
# CORE stopped; the runner is unchanged and must not depend on CORE being resident.


def test_live_run_never_probes_core(tmp_path, capsys, monkeypatch):
    """With CORE down, the live path still runs: no health probe, only the stack state dir."""
    from benchmarks import gpu_measurement_lock

    def no_probe(*args, **kwargs):
        raise AssertionError("the MODEL-EVAL-002 runner must not probe CORE or the app")

    for name in ("probe_core", "probe_app", "probe_health"):
        monkeypatch.setattr(mlock, name, no_probe)
    state, runtime = tmp_path / "state", tmp_path / "run"
    (state / mlock.STACK_DIRS["core"]).mkdir(parents=True, mode=0o700)
    runtime.mkdir(mode=0o700)
    made = []

    def real_lock(*args, **kwargs):
        lock = gpu_measurement_lock.MeasurementLock(
            *args, state_root=state, runtime_dir=str(runtime), **kwargs
        )
        made.append(lock)
        return lock

    embed, rerank, _ = factories()
    code = ev.main(
        ["--live", "--out", str(tmp_path / "o")],
        environ={},
        embed_factory=embed,
        rerank_factory=rerank,
        corpora_loader=mini_loader,
        lock_factory=real_lock,
        sampler=Sampler,
        gpu_free=lambda g: 20000,
    )
    assert code == 0 and len(made) == 1 and not made[0].held()
    assert not (state / mlock.STACK_DIRS["core"] / "measurement.lock").exists()
    source = Path(ev.__file__).read_text(encoding="utf-8")
    for marker in ("probe_core", "probe_app", "probe_health", "/health", "HEALTH_URL"):
        assert marker not in source


CORE_MARKERS = (
    "probe_core",
    "probe_app",
    "probe_health",
    "HEALTH_URL",
    "/healthz",
    ":8080",
    ":7090",
)


def core_stopped_section():
    adr = (ev.ROOT / "docs/ADR/224-proposed-rag-stage-a-reranker.md").read_text(
        encoding="utf-8"
    )
    return adr.split("### 11.5.1 ", 1)[1].split("\n### ", 1)[0]


def test_core_stopped_analysis_covers_the_modules_the_live_path_calls():
    """Every module in the §11.5.1 scope table is free of CORE/app probes; the runner imports them."""
    import re

    section = core_stopped_section()
    scope = section.split("**Phạm vi phân tích", 1)[1].split("\n\n- ", 1)[0]
    rows = re.findall(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \|$", scope, re.M)
    paths = [path for path, _ in rows]
    assert len(paths) == len(set(paths)) == 11
    runner = Path(ev.__file__).read_text(encoding="utf-8")
    for entry in (
        "from benchmarks import rag_embed_arms",
        "from benchmarks import rag_rerank_offline",
        "from src.infrastructure.rag_rerank import RerankWorker",
        "from benchmarks.gpu_measurement_lock import MeasurementLock",
    ):
        assert entry in runner
    for path in paths:
        text = (ev.ROOT / path).read_text(encoding="utf-8")
        if path == "benchmarks/measurement_lock.py":
            continue
        for marker in CORE_MARKERS:
            assert marker not in text, (path, marker)


def test_measurement_lock_release_is_logged_before_the_bootstrap(
    tmp_path, capsys, monkeypatch, caplog
):
    """ADR-224 §11.5.1 dates the lock window by the measurement_lock_released log line.

    The runner releases the lock before evaluate() and results.json, so the release line must
    already exist when evaluate() starts, and the acquire line must come first.
    """
    import logging

    from benchmarks import gpu_measurement_lock

    state, runtime = tmp_path / "state", tmp_path / "run"
    (state / mlock.STACK_DIRS["core"]).mkdir(parents=True, mode=0o700)
    runtime.mkdir(mode=0o700)

    def real_lock(*args, **kwargs):
        return gpu_measurement_lock.MeasurementLock(
            *args, state_root=state, runtime_dir=str(runtime), **kwargs
        )

    seen = []
    evaluate = ev.evaluate

    def watched(*args, **kwargs):
        seen.append([record.getMessage() for record in caplog.records])
        assert not (tmp_path / "o" / "results.json").exists()
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(ev, "evaluate", watched)
    caplog.set_level(logging.INFO, logger="measurement_lock")
    embed, rerank, _ = factories()
    code = ev.main(
        ["--live", "--out", str(tmp_path / "o")],
        environ={},
        embed_factory=embed,
        rerank_factory=rerank,
        corpora_loader=mini_loader,
        lock_factory=real_lock,
        sampler=Sampler,
        gpu_free=lambda g: 20000,
    )
    assert code == 0 and len(seen) == 1
    lines = [line.split(" ", 1)[0] for line in seen[0]]
    acquired = lines.index("measurement_lock_acquired")
    released = lines.index("measurement_lock_released")
    assert acquired < released
    assert seen[0][released] == "measurement_lock_released stack=aevra-core-stack"


def test_core_stopped_amendment_pins_the_unchanged_runner():
    """ADR-224 §11.5.1 pins the runner SHA-256 and keeps every registered constant."""
    import hashlib

    adr = (ev.ROOT / "docs/ADR/224-proposed-rag-stage-a-reranker.md").read_text(
        encoding="utf-8"
    )
    section = adr.split("### 11.5.1 ", 1)[1].split("\n### ", 1)[0]
    digest = hashlib.sha256(Path(ev.__file__).read_bytes()).hexdigest()
    assert f"`benchmarks/rag_model_eval_002.py` = `{digest}`" in section
    assert "Đo khi CORE tắt" in section
    assert ev.MIN_FREE_GPU_MIB == 8192 and ev.LOCK_SECONDS == 9 * 3600
    assert ev.FAMILY_COMPARISONS == 19 and ev.FAMILY_ROUNDS == 20000
    assert ev.P95_QUERY_SECONDS == 3.0 and ev.P95_RERANK_SECONDS == 4.0
    block = section.split("```bash\n", 1)[1].split("```", 1)[0]
    down = block.index("aevra-stack down core")
    live = block.index("-m benchmarks.rag_model_eval_002 --live")
    after = block.index("r1-stack-after.json")
    up = block.index("aevra-stack up core")
    assert down < block.index("r1-stack-before.json") < live < after < up
    assert "--out $HOME/.cache/aevra-model-eval-002/r1" in block
    assert "llama-pause" not in block


def test_core_stopped_validity_covers_the_lock_window_not_the_after_snapshot():
    """Review 2026-12-18: validity comes from evidence over the lock window, dated by its log lines.

    The after-snapshot is taken after the runner released the lock (before the bootstrap), so it
    neither proves CORE stayed down nor that it was running during the measurement.
    """
    from scripts import aevra_stack as guard

    section = core_stopped_section()
    block = section.split("```bash\n", 1)[1].split("```", 1)[0]
    down = block.index("aevra-stack down core")
    since = block.index("since=$(date +%s)")
    before = block.index("r1-stack-before.json")
    live = block.index("-m benchmarks.rag_model_eval_002 --live")
    stamped = block.index("r1-runner-stderr.log")
    exited = block.index("r1-exited.txt")
    events = block.index("docker events")
    journal = block.index("journalctl --user")
    up = block.index("aevra-stack up core")
    assert down < since < before < live < stamped < exited < events < journal < up
    assert "--filter container=aevra-llama" in block
    assert f"--unit={guard.unit_name('core')}" in block
    compose = (ev.ROOT / "stacks/base/compose.base.yaml").read_text(encoding="utf-8")
    assert "container_name: aevra-llama" in compose
    assert "measurement_lock_released" in section and "T_nhả" in section
    assert "kể cả khi ảnh chụp sau cho thấy CORE chạy" in section
    assert "Nếu ảnh chụp sau vẫn cho thấy CORE dừng thì CORE dừng suốt" not in section
    # The runner keeps the order the rule relies on: release, then evaluate, then results.json.
    runner = Path(ev.__file__).read_text(encoding="utf-8")
    release = runner.index("        lock.release()\n")
    assert release < runner.index("evaluate(rows, arms)", release)
    assert runner.index("evaluate(rows, arms)", release) < runner.index(
        '"results.json"', release
    )
    assert "logging.basicConfig(level=logging.INFO)" in runner
