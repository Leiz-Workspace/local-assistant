"""Offline checks of the passive retrieval measurement's scoring and τ choice (ADR-209 §10.4)."""

import asyncio
import json

import pytest

from benchmarks import rag_passive_hit_at_k as bench


def row(split, expected, *hits):
    return {
        "split": split,
        "expected": expected,
        "hits": [{"file_key": key, "score": score, "text": "x"} for key, score in hits],
    }


def off(split, *scores):
    return {
        "split": split,
        "hits": [{"file_key": "d", "score": s, "text": "x"} for s in scores],
    }


def test_hit_rate_and_false_inclusion_follow_tau():
    rows = [row("dev", "a", ("a", 0.9)), row("dev", "b", ("a", 0.8), ("b", 0.4))]
    assert bench.hit_rate(rows, 0.3) == 1.0
    assert bench.hit_rate(rows, 0.5) == 0.5
    assert bench.hit_rate([], 0.5) == 0.0
    offs = [off("dev", 0.6), off("dev", 0.2)]
    assert bench.false_inclusion(offs, 0.5) == 0.5
    assert bench.false_inclusion(offs, 0.7) == 0.0


def test_tau_is_chosen_on_dev_only_and_respects_the_false_inclusion_gate():
    results = [row("dev", "a", ("a", 0.9))] * 10 + [
        row("heldout", "a", ("a", 0.1))
    ] * 10
    off_topic = [off("dev", 0.5)] + [off("dev", 0.1)] * 9 + [off("heldout", 0.5)] * 10
    report = bench.score(results, off_topic)
    # 0.5 would include one dev off-topic (10%, allowed); higher τ ties on hit rate and wins.
    assert report["tau"] == 0.9
    assert report["dev_hit_at_5"] == 1.0
    assert report["heldout_hit_at_5"] == 0.0
    assert report["heldout_false_inclusion"] == 0.0
    assert report["passed"] is False


def test_no_tau_when_every_threshold_includes_off_topic():
    report = bench.score([row("dev", "a", ("a", 0.9))], [off("dev", 2.0)])
    assert report == {
        "tau": None,
        "passed": False,
        "reason": "no_tau_within_false_inclusion",
    }


def test_manifest_validation(tmp_path):
    good = {
        "documents": [{"key": "a", "path": "a.pdf"}],
        "questions": [{"id": "q", "text": "t", "split": "dev", "expected": "a"}],
        "off_topic": [{"id": "o", "text": "t", "split": "heldout"}],
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(good))
    manifest, digest = bench.load_manifest(path)
    assert len(digest) == 64 and manifest["documents"][0]["key"] == "a"
    for broken in (
        {**good, "questions": [{**good["questions"][0], "expected": "zz"}]},
        {**good, "questions": [{**good["questions"][0], "split": "test"}]},
        {**good, "documents": good["documents"] * 2},
        {**good, "off_topic": [{"id": "o", "text": "t", "split": "x"}]},
    ):
        path.write_text(json.dumps(broken))
        with pytest.raises(ValueError):
            bench.load_manifest(path)
    path.write_text(json.dumps(good))
    assert bench.main(["--manifest", str(path)]) == 0


def test_wilson_interval_matches_known_values():
    low, high = bench.wilson(16, 20)
    assert round(low, 3) == 0.584 and round(high, 3) == 0.919
    assert bench.wilson(0, 0) == (0.0, 1.0)
    low, high = bench.wilson(20, 20)
    assert high == 1.0 and round(low, 3) == 0.839


def test_breakdown_tau_table_and_raw_rows_carry_no_text():
    results = [
        {**row("dev", "a", ("a", 0.9)), "id": "q1", "lang": "vi", "text": "secret"},
        {**row("heldout", "a", ("b", 0.9)), "id": "q2", "lang": "en", "text": "x"},
    ]
    offs = [{**off("heldout", 0.7), "id": "o1", "lang": "en", "text": "secret"}]
    table = bench.breakdown(results, offs, 0.5)
    assert table["dev/vi"]["hits"] == 1 and table["dev/vi"]["questions"] == 1
    assert table["heldout/en"]["hits"] == 0
    assert table["heldout/en"]["false_inclusions"] == 1
    taus = bench.tau_table(results, offs)
    assert [entry["tau"] for entry in taus] == list(bench.TAU_CANDIDATES)
    assert taus[-1]["heldout_false_inclusion"] == 0.0
    raw = bench.raw_rows(results + offs)
    assert "secret" not in json.dumps(raw)
    assert raw[0] == {
        "id": "q1",
        "split": "dev",
        "lang": "vi",
        "expected": "a",
        "seconds": None,
        "hits": [{"file_key": "a", "score": 0.9}],
    }


def test_live_run_records_an_index_failure_and_still_deletes_its_vectors(
    tmp_path, monkeypatch
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from uuid import UUID, uuid4

    from src.application.services import harness_index
    from src.infrastructure import artifact_store, rag_deployment

    deleted, scopes, names = [], [], {}

    class Store:
        def __init__(self, root):
            pass

        def put(self, owner, data, *, name, kind):
            file_id = uuid4()
            names[file_id] = name
            return {"id": str(file_id)}

    class Vectors:
        async def delete(self, plan):
            deleted.append(plan)

    async def shutdown():
        return None

    deployment = SimpleNamespace(
        selection={}, encoder=object(), vectors=Vectors(), shutdown=shutdown
    )

    class Index:
        def __init__(self, store, root, **kwargs):
            pass

        async def index(self, owner, file_id):
            await self._run(f"plan-{names[file_id]}", None, None)
            if names[file_id] == "bad.txt":
                raise harness_index.HarnessIndexError("index_failed", 503)

        async def _run(self, plan, row, record):
            return plan

        async def close(self):
            return None

    class Retrieval:
        def __init__(self, index):
            pass

        @asynccontextmanager
        async def operation(self, owner, query, *, top_k, file_ids):
            scopes.append(list(file_ids))
            hit = {"file_id": str(file_ids[0]), "score": 0.9}
            yield {"hits": [hit]}, ()

    monkeypatch.setattr(artifact_store, "ArtifactStore", Store)
    monkeypatch.setattr(
        rag_deployment,
        "create_harness_rag",
        lambda store, state: (
            deployment,
            SimpleNamespace(ready=True, reasons=(), namespace_id=uuid4()),
        ),
    )
    monkeypatch.setattr(harness_index, "HarnessIndexService", Index)
    monkeypatch.setattr(harness_index, "HarnessRetrievalService", Retrieval)
    for name in ("good.txt", "bad.txt"):
        (tmp_path / name).write_text("x")
    manifest = {
        "documents": [
            {"key": "good", "path": str(tmp_path / "good.txt")},
            {"key": "bad", "path": str(tmp_path / "bad.txt")},
        ],
        "questions": [
            {"id": "q1", "text": "a b c", "split": "dev", "expected": "good"},
            {"id": "q2", "text": "d e f", "split": "dev", "expected": "bad"},
        ],
        "off_topic": [{"id": "o1", "text": "g h i", "split": "dev"}],
    }
    results, off_topic, failures = asyncio.run(bench.live(manifest, tmp_path))
    assert failures == [{"key": "bad", "code": "index_failed"}]
    assert sorted(deleted) == ["plan-bad.txt", "plan-good.txt"]
    assert all(len(scope) == 1 and isinstance(scope[0], UUID) for scope in scopes)
    assert [hit["file_key"] for row in results for hit in row["hits"]] == [
        "good",
        "good",
    ]
    assert bench.hit_rate(results, 0.5) == 0.5
    assert all(isinstance(row["seconds"], float) for row in results + off_topic)


def dev_rows(expected_score, off_score):
    """One dev question whose expected file scores expected_score; one dev off-topic item."""
    return [row("dev", "a", ("a", expected_score))], [off("dev", off_score)]


def test_plateau_candidates_cover_0_20_to_0_80_in_hundredths():
    grid = bench.PLATEAU_CANDIDATES
    assert len(grid) == 61
    assert grid[0] == 0.2 and grid[-1] == 0.8
    assert all(round(b - a, 2) == 0.01 for a, b in zip(grid, grid[1:]))
    assert bench.tau_candidates(None) == bench.TAU_CANDIDATES
    assert bench.tau_candidates(bench.PLATEAU_RULE) == grid


def test_plateau_rule_takes_the_lower_median_of_the_feasible_plateau():
    # Feasible τ: 0.31..0.80 (the off-topic item scores 0.305); the question hits for τ <= 0.55.
    # P = 0.31..0.55, 25 values, median 0.43.
    questions, offs = dev_rows(0.555, 0.305)
    assert bench.choose_tau_plateau_median(questions, offs) == 0.43
    # P = 0.31..0.54, 24 values: the lower of the two middle values.
    questions, offs = dev_rows(0.545, 0.305)
    assert bench.choose_tau_plateau_median(questions, offs) == 0.42


def test_plateau_rule_with_a_single_point_and_with_no_hit_anywhere():
    questions, offs = dev_rows(0.315, 0.305)
    assert bench.choose_tau_plateau_median(questions, offs) == 0.31
    # Nothing hits in F: H* = 0 and every feasible τ ties; lower median of 0.31..0.80.
    questions, offs = dev_rows(0.1, 0.305)
    assert bench.choose_tau_plateau_median(questions, offs) == 0.55


def test_plateau_rule_allows_five_percent_dev_false_inclusion_and_no_more():
    questions = [row("dev", "a", ("a", 0.555))]
    # 1 of 20 off-topic at 0.705 is 5%: allowed, so F starts at 0.20.
    offs = [off("dev", 0.705)] + [off("dev", 0.1)] * 19
    assert bench.choose_tau_plateau_median(questions, offs) == 0.37
    # 2 of 20 is 10%: F starts at 0.71, where the question no longer hits.
    offs = [off("dev", 0.705)] * 2 + [off("dev", 0.1)] * 18
    assert bench.choose_tau_plateau_median(questions, offs) == 0.75


def test_plateau_rule_handles_gaps_and_unsorted_candidates(monkeypatch):
    rates = {0.25: 0.9, 0.3: 0.7, 0.4: 0.9, 0.41: 0.9, 0.5: 0.8, 0.7: 0.9}
    monkeypatch.setattr(bench, "hit_rate", lambda questions, tau: rates[tau])
    monkeypatch.setattr(bench, "false_inclusion", lambda offs, tau: 0.0)
    # Unsorted, P in input order would be [0.25, 0.7, 0.41, 0.4] with 0.7 at the lower median.
    candidates = (0.25, 0.7, 0.41, 0.4, 0.5, 0.3)
    # Sorted, P = [0.25, 0.4, 0.41, 0.7] (not contiguous): lower median 0.4.
    assert bench.choose_tau_plateau_median([], [], candidates) == 0.4


def test_plateau_rule_keeps_only_the_exact_best_hit_rate(monkeypatch):
    # 0.875 is one question (1/40) below H* = 0.9: it is not on the plateau.
    rates = {0.3: 0.9, 0.4: 0.875, 0.5: 0.9, 0.6: 0.9}
    monkeypatch.setattr(bench, "hit_rate", lambda questions, tau: rates[tau])
    monkeypatch.setattr(bench, "false_inclusion", lambda offs, tau: 0.0)
    # P = [0.3, 0.5, 0.6]: lower median 0.5 (a near-tie tolerance would give 0.4).
    assert bench.choose_tau_plateau_median([], [], tuple(rates)) == 0.5


def test_plateau_rule_returns_none_when_no_tau_is_feasible():
    questions, offs = dev_rows(0.9, 0.95)
    assert bench.choose_tau_plateau_median(questions, offs) is None
    assert bench.score(questions, offs, bench.PLATEAU_RULE) == {
        "tau": None,
        "tau_rule": bench.PLATEAU_RULE,
        "passed": False,
        "reason": "no_tau_within_false_inclusion",
    }


def test_score_without_a_rule_keeps_the_v1_choice_and_report():
    results = [row("dev", "a", ("a", 0.9))] * 10 + [
        row("heldout", "a", ("a", 0.9))
    ] * 10
    off_topic = [{**off("dev", 0.1), "kind": "far"}] * 10 + [
        {**off("heldout", 0.1), "kind": "near"}
    ] * 10
    v1 = bench.score(results, off_topic)
    assert v1["tau"] == bench.choose_tau(results[:10], off_topic[:10]) == 0.9
    assert "tau_rule" not in v1
    assert set(v1) == {
        "tau",
        "dev_hit_at_5",
        "heldout_hit_at_5",
        "dev_false_inclusion",
        "heldout_false_inclusion",
        "counts",
        "passed",
    }
    v2 = bench.score(results, off_topic, bench.PLATEAU_RULE)
    # Every τ in 0.20..0.80 is feasible and hits: lower median of 61 values.
    assert v2["tau"] == 0.5 and v2["tau_rule"] == bench.PLATEAU_RULE
    assert v2["passed"] is True
    with pytest.raises(ValueError):
        bench.score(results, off_topic, "best-guess")


def test_heldout_gates_are_unchanged_under_the_plateau_rule():
    results = [row("dev", "a", ("a", 0.9))] * 10 + [
        row("heldout", "a", ("a", 0.9))
    ] * 10
    off_topic = (
        [off("dev", 0.1)] * 10 + [off("heldout", 0.9)] * 2 + [off("heldout", 0.1)] * 8
    )
    report = bench.score(results, off_topic, bench.PLATEAU_RULE)
    assert report["heldout_hit_at_5"] == 1.0
    assert report["heldout_false_inclusion"] == 0.2
    assert report["passed"] is False


def test_manifest_validates_off_topic_kind_and_tau_rule(tmp_path):
    good = {
        "documents": [{"key": "a", "path": "a.pdf"}],
        "questions": [{"id": "q", "text": "t", "split": "dev", "expected": "a"}],
        "off_topic": [
            {"id": "o1", "text": "t", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "u", "split": "heldout", "kind": "near"},
            {"id": "o3", "text": "v", "split": "heldout"},
        ],
        "tau_rule": "plateau-median-v2",
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(good))
    manifest, _ = bench.load_manifest(path)
    assert manifest["tau_rule"] == bench.PLATEAU_RULE
    for broken in (
        {
            **good,
            "off_topic": [{"id": "o", "text": "t", "split": "dev", "kind": "mid"}],
        },
        {**good, "off_topic": [{"id": "o", "text": "t", "split": "dev", "kind": None}]},
        {**good, "tau_rule": "plateau-median-v3"},
    ):
        path.write_text(json.dumps(broken))
        with pytest.raises(ValueError):
            bench.load_manifest(path)


def test_breakdown_and_raw_rows_report_off_topic_kind_only_when_present():
    results = [{**row("dev", "a", ("a", 0.9)), "id": "q1", "lang": "en"}]
    offs = [
        {**off("dev", 0.7), "id": "o1", "lang": "en", "kind": "near"},
        {**off("dev", 0.1), "id": "o2", "lang": "en", "kind": "far"},
        {**off("heldout", 0.7), "id": "o3", "lang": "en", "kind": "far"},
        {**off("heldout", 0.1), "id": "o4", "lang": "en", "kind": "far"},
    ]
    table = bench.breakdown(results, offs, 0.5)
    assert table["dev/kind:near"]["false_inclusions"] == 1
    assert table["dev/kind:near"]["off_topic"] == 1
    assert table["dev/kind:far"]["false_inclusions"] == 0
    assert table["heldout/kind:far"]["false_inclusions"] == 1
    assert table["heldout/kind:far"]["off_topic"] == 2
    assert table["heldout/kind:near"]["off_topic"] == 0
    assert table["dev/kind:near"]["false_inclusion_wilson95"] == bench.wilson(1, 1)
    assert table["dev/kind:far"]["false_inclusion_wilson95"] == bench.wilson(0, 1)
    assert table["heldout/kind:far"]["false_inclusion_wilson95"] == bench.wilson(1, 2)
    raw = bench.raw_rows(offs)
    assert [item["kind"] for item in raw] == ["near", "far", "far", "far"]
    plain = [
        {key: value for key, value in item.items() if key != "kind"} for item in offs
    ]
    assert not any(
        key.startswith(("dev/kind", "heldout/kind"))
        for key in bench.breakdown(results, plain, 0.5)
    )
    assert all("kind" not in item for item in bench.raw_rows(plain))


def test_margins_per_split():
    results = [
        row("dev", "a", ("b", 0.9), ("a", 0.7), ("a", 0.6)),
        row("dev", "b", ("b", 0.55)),
        row("dev", "a", ("b", 0.8)),
        row("heldout", "a", ("a", 0.4)),
    ]
    offs = [off("dev", 0.5, 0.3), off("dev", 0.45), off("dev"), off("heldout", 0.6)]
    report = bench.margins(results, offs)
    assert report["dev"] == {
        "min_expected_best": 0.55,
        "questions": 3,
        "questions_without_expected": 1,
        "max_off_topic_best": 0.5,
        "off_topic_with_hits": 2,
        "margin": pytest.approx(0.05),
    }
    assert report["heldout"]["min_expected_best"] == 0.4
    assert report["heldout"]["max_off_topic_best"] == 0.6
    assert report["heldout"]["margin"] == pytest.approx(-0.2)
    empty = bench.margins([], [])
    assert empty["dev"]["margin"] is None
    assert empty["dev"]["min_expected_best"] is None


def test_margins_only_look_at_the_first_k_hits():
    hits = [("b", 0.9)] * bench.K + [("a", 0.8)]
    report = bench.margins([row("dev", "a", *hits)], [])
    assert report["dev"]["questions_without_expected"] == 1
    assert report["dev"]["min_expected_best"] is None


def test_live_main_uses_the_manifest_rule_and_writes_margins(tmp_path, monkeypatch):
    manifest = {
        "documents": [{"key": "a", "path": "a.txt"}],
        "questions": [
            {"id": "q1", "text": "a b c", "split": "dev", "expected": "a"},
            {"id": "q2", "text": "d e f", "split": "heldout", "expected": "a"},
        ],
        "off_topic": [
            {"id": "o1", "text": "g h i", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "j k l", "split": "heldout", "kind": "near"},
        ],
        "tau_rule": "plateau-median-v2",
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))

    async def fake_live(data, state_dir):
        scores = {"q1": 0.555, "q2": 0.9, "o1": 0.305, "o2": 0.1}
        rows = [
            {
                **item,
                "hits": [{"file_key": "a", "score": scores[item["id"]], "text": "x"}],
            }
            for item in data["questions"] + data["off_topic"]
        ]
        return rows[:2], rows[2:], []

    monkeypatch.setattr(bench, "live", fake_live)
    output = tmp_path / "out.json"
    code = bench.main(
        [
            "--manifest",
            str(path),
            "--live",
            "--state-dir",
            str(tmp_path / "state"),
            "--output",
            str(output),
        ]
    )
    report = json.loads(output.read_text())
    assert code == 0
    assert report["tau"] == 0.43 and report["tau_rule"] == bench.PLATEAU_RULE
    assert len(report["tau_table"]) == 61
    assert report["margins"]["dev"]["margin"] == pytest.approx(0.25)
    assert report["breakdown"]["heldout/kind:near"]["false_inclusions"] == 0
    assert report["raw"]["off_topic"][0]["kind"] == "far"


def test_live_main_without_a_rule_writes_no_margins(tmp_path, monkeypatch):
    manifest = {
        "documents": [{"key": "a", "path": "a.txt"}],
        "questions": [
            {"id": "q1", "text": "a b c", "split": "dev", "expected": "a"},
            {"id": "q2", "text": "d e f", "split": "heldout", "expected": "a"},
        ],
        "off_topic": [
            {"id": "o1", "text": "g h i", "split": "dev"},
            {"id": "o2", "text": "j k l", "split": "heldout"},
        ],
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))

    async def fake_live(data, state_dir):
        scores = {"q1": 0.9, "q2": 0.9, "o1": 0.1, "o2": 0.1}
        rows = [
            {
                **item,
                "hits": [{"file_key": "a", "score": scores[item["id"]], "text": "x"}],
            }
            for item in data["questions"] + data["off_topic"]
        ]
        return rows[:2], rows[2:], []

    monkeypatch.setattr(bench, "live", fake_live)
    output = tmp_path / "out.json"
    code = bench.main(
        [
            "--manifest",
            str(path),
            "--live",
            "--state-dir",
            str(tmp_path / "state"),
            "--output",
            str(output),
        ]
    )
    report = json.loads(output.read_text())
    assert code == 0
    assert "margins" not in report and "tau_rule" not in report
    assert set(report) == {
        "manifest_sha256",
        "documents",
        "questions",
        "off_topic",
        "tau",
        "dev_hit_at_5",
        "heldout_hit_at_5",
        "dev_false_inclusion",
        "heldout_false_inclusion",
        "counts",
        "passed",
        "index_failures",
        "breakdown",
        "tau_table",
        "raw",
    }
    assert len(report["tau_table"]) == len(bench.TAU_CANDIDATES)
