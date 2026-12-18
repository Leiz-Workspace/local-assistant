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
    assert report["E2xR0"]["gates"]["ndcg@10_gain_ci_above_zero"] is passes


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
    assert report["E2xR0"]["gates"]["ndcg@10_gain_ci_above_zero"] is False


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
