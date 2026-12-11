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


# ADR-216 §9.3: far-floor-v3.

FAR = bench.FAR_FLOOR_RULE


def far(split, *scores, kind="far"):
    return {**off(split, *scores), "kind": kind}


def dev_questions(*scores):
    """One dev question per score whose expected file 'a' is the only hit."""
    return [row("dev", "a", ("a", score)) for score in scores]


def test_far_floor_grid_and_rule_registration():
    grid = bench.FAR_FLOOR_CANDIDATES
    assert len(grid) == 31 and grid[0] == 0.3 and grid[-1] == 0.6
    assert all(tau == round(tau, 2) for tau in grid)
    assert all(round(b - a, 2) == 0.01 for a, b in zip(grid, grid[1:]))
    assert bench.tau_candidates(FAR) == grid
    assert FAR in bench.TAU_RULES and bench.PLATEAU_RULE in bench.TAU_RULES


def test_far_floor_manifest_needs_a_kind_on_every_off_topic_item(tmp_path):
    good = {
        "documents": [{"key": "a", "path": "a.pdf"}],
        "questions": [{"id": "q", "text": "t", "split": "dev", "expected": "a"}],
        "off_topic": [
            {"id": "o1", "text": "t", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "u", "split": "dev", "kind": "near", "subtype": "S"},
            {"id": "o3", "text": "v", "split": "heldout", "kind": "generic"},
            {
                "id": "o5",
                "text": "x",
                "split": "heldout",
                "kind": "far",
                "subtype": "-",
            },
        ],
        "tau_rule": FAR,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(good))
    manifest, _ = bench.load_manifest(path)
    assert manifest["tau_rule"] == FAR
    broken = {
        **good,
        "off_topic": good["off_topic"] + [{"id": "o4", "text": "w", "split": "dev"}],
    }
    path.write_text(json.dumps(broken))
    with pytest.raises(ValueError, match="missing_off_topic_kind"):
        bench.load_manifest(path)


@pytest.mark.parametrize(
    ("item", "error"),
    [
        ({"kind": "near"}, "invalid_off_topic_subtype"),
        ({"kind": "near", "subtype": "-"}, "invalid_off_topic_subtype"),
        ({"kind": "near", "subtype": "X"}, "invalid_off_topic_subtype"),
        ({"kind": "far", "subtype": "S"}, "invalid_off_topic_subtype"),
        ({"kind": "generic", "subtype": "A"}, "invalid_off_topic_subtype"),
        ({"kind": "near", "subtype": "A"}, None),
        ({"kind": "generic", "subtype": "-"}, None),
    ],
)
def test_far_floor_manifest_checks_subtypes(tmp_path, item, error):
    manifest = {
        "documents": [{"key": "a", "path": "a.pdf"}],
        "questions": [{"id": "q", "text": "t", "split": "dev", "expected": "a"}],
        "off_topic": [
            {"id": "o1", "text": "t", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "u", "split": "heldout", "kind": "far"},
            {"id": "o3", "text": "v", "split": "dev", **item},
        ],
        "tau_rule": FAR,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))
    if error is None:
        bench.load_manifest(path)
    else:
        with pytest.raises(ValueError, match=error):
            bench.load_manifest(path)
    # v1 and v2 manifests never read a subtype.
    manifest["tau_rule"] = bench.PLATEAU_RULE
    path.write_text(json.dumps(manifest))
    bench.load_manifest(path)


@pytest.mark.parametrize("missing", ["dev", "heldout"])
def test_far_floor_manifest_needs_far_items_in_each_split(tmp_path, missing):
    manifest = {
        "documents": [{"key": "a", "path": "a.pdf"}],
        "questions": [{"id": "q", "text": "t", "split": "dev", "expected": "a"}],
        "off_topic": [
            {"id": f"o-{split}", "text": split, "split": split, "kind": "far"}
            for split in ("dev", "heldout")
            if split != missing
        ]
        + [{"id": "n", "text": "n", "split": missing, "kind": "near", "subtype": "S"}],
        "tau_rule": FAR,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match=f"missing_far_items {missing}"):
        bench.load_manifest(path)


def test_far_floor_selection_is_the_production_floor_and_cut():
    # The expected file is 0.07 below the best hit: kept by S2; 0.09 below: pruned.
    kept = row("dev", "a", ("b", 0.9), ("a", 0.83))
    pruned = row("dev", "a", ("b", 0.9), ("a", 0.81))
    assert bench.hit_rate([kept], 0.5, FAR) == 1.0
    assert bench.hit_rate([pruned], 0.5, FAR) == 0.0
    # v1 and v2 keep the absolute selection.
    assert bench.hit_rate([pruned], 0.5) == 1.0
    # Only the first TOP_K hits are read, as production searches with top_k 4.
    fifth = row("dev", "a", *([("b", 0.95)] * 4), ("a", 0.96))
    assert bench.hit_rate([fifth], 0.5, FAR) == 0.0
    assert bench.hit_rate([fifth], 0.5) == 1.0
    hits = kept["hits"]
    assert bench.included(hits, 0.5, rule=FAR) == list(
        bench.passive_retrieval.floor_hits(hits, 0.5).hits
    )
    # The floor: τ exactly at the best score includes, just above it does not.
    assert bench.false_inclusion([far("dev", 0.45)], 0.45, FAR) == 1.0
    assert bench.false_inclusion([far("dev", 0.45)], 0.46, FAR) == 0.0


def test_ceil_hundredth_rounds_up_and_is_float_safe():
    assert bench.ceil_hundredth(0.40 + 0.02) == 0.42
    assert bench.ceil_hundredth(0.41 + 0.02) == 0.43
    assert bench.ceil_hundredth(0.4012 + 0.02) == 0.43
    assert bench.ceil_hundredth(0.4201) == 0.43
    assert bench.ceil_hundredth(0.53 + 0.02) == 0.55
    assert bench.ceil_hundredth(0.38 + 0.02) == 0.4


def test_far_floor_lower_median_of_an_odd_plateau():
    # Every grid τ is feasible (far top-1 0.29 < 0.30); questions hit for τ <= 0.50.
    # P = 0.30..0.50 (21 values): lower median 0.40; τ_far = 0.31.
    decision = bench.choose_tau_far_floor(
        dev_questions(*[0.5] * 20), [far("dev", 0.29)] * 20
    )
    assert decision["tau"] == 0.4 and decision["tau_plateau"] == 0.4
    assert decision["tau_far"] == 0.31 and decision["far_max_top1"] == 0.29
    assert decision["h_star"] == 1.0 and len(decision["feasible"]) == 31


def test_far_floor_lower_median_of_an_even_plateau():
    # Questions hit for τ <= 0.49: P = 0.30..0.49 (20 values), lower median 0.39.
    decision = bench.choose_tau_far_floor(
        dev_questions(*[0.495] * 20), [far("dev", 0.1)] * 20
    )
    assert decision["plateau"] == [round(0.3 + i / 100, 2) for i in range(20)]
    assert decision["tau"] == 0.39


def test_far_floor_plateau_tolerance_is_h_star_minus_0_025():
    # 40 questions: hit 1.0 for τ <= 0.40, 0.975 (one below H*-0.025 exactly) up to 0.45,
    # 0.95 above. P = 0.30..0.45 (16 values): lower median 0.37.
    questions = dev_questions(*([0.9] * 38 + [0.40, 0.45]))
    decision = bench.choose_tau_far_floor(questions, [far("dev", 0.1)] * 40)
    assert decision["h_star"] == 1.0
    assert decision["plateau"][-1] == 0.45 and len(decision["plateau"]) == 16
    assert decision["tau"] == 0.37


def test_far_floor_tau_far_wins_when_higher():
    # Far top-1 0.4012 (one of 40 far items, 2.5%: feasible everywhere) gives τ_far 0.43.
    offs = [far("dev", 0.4012)] + [far("dev", 0.1)] * 39
    decision = bench.choose_tau_far_floor(dev_questions(*[0.9] * 20), offs)
    assert decision["tau_plateau"] == 0.45 and decision["tau_far"] == 0.43
    assert decision["tau"] == 0.45
    offs = [far("dev", 0.5)] + [far("dev", 0.1)] * 39
    decision = bench.choose_tau_far_floor(dev_questions(*[0.9] * 20), offs)
    assert decision["tau_far"] == 0.52 and decision["tau"] == 0.52


def test_far_floor_ignores_near_and_generic_items():
    questions = dev_questions(*[0.5] * 20)
    base = bench.choose_tau_far_floor(questions, [far("dev", 0.29)] * 20)
    noisy = bench.choose_tau_far_floor(
        questions,
        [far("dev", 0.29)] * 20
        + [far("dev", 0.95, kind="near")] * 20
        + [far("dev", 0.95, kind="generic")] * 5
        + [off("dev", 0.95)] * 5,
    )
    assert noisy == base


def test_far_floor_stops_when_fewer_than_three_tau_are_feasible():
    questions = dev_questions(*[0.9] * 20)
    # Far top-1 0.585 in 10% of far items: feasible only at 0.59 and 0.60.
    offs = [far("dev", 0.585)] * 2 + [far("dev", 0.1)] * 18
    decision = bench.choose_tau_far_floor(questions, offs)
    assert decision["tau"] is None and decision["reason"] == "feasible_below_3"
    assert decision["feasible"] == [0.59, 0.6]
    # Three feasible values are enough.
    offs = [far("dev", 0.575)] * 2 + [far("dev", 0.1)] * 18
    assert bench.choose_tau_far_floor(questions, offs)["feasible"] == [0.58, 0.59, 0.6]
    # 5% far inclusion is allowed, more is not.
    offs = [far("dev", 0.9)] + [far("dev", 0.1)] * 19
    assert len(bench.choose_tau_far_floor(questions, offs)["feasible"]) == 31
    offs = [far("dev", 0.9)] * 2 + [far("dev", 0.1)] * 18
    assert bench.choose_tau_far_floor(questions, offs)["reason"] == "feasible_below_3"


def test_far_floor_stops_when_h_star_is_below_0_85():
    offs = [far("dev", 0.1)] * 20
    # 17/20 = 0.85 exactly is enough; 16/20 is not.
    assert (
        bench.choose_tau_far_floor(dev_questions(*([0.9] * 17 + [0.1] * 3)), offs)[
            "tau"
        ]
        == 0.45
    )
    decision = bench.choose_tau_far_floor(
        dev_questions(*([0.9] * 16 + [0.1] * 4)), offs
    )
    assert decision["tau"] is None and decision["reason"] == "h_star_below_0.85"
    assert decision["h_star"] == 0.8


def test_far_floor_stops_when_the_dev_hit_at_tau_is_below_0_85():
    # Plateau at 0.30..0.50 (lower median 0.40), but τ_far = 0.57 where nothing hits.
    offs = [far("dev", 0.55)] + [far("dev", 0.1)] * 39
    decision = bench.choose_tau_far_floor(dev_questions(*[0.5] * 20), offs)
    assert decision["tau"] is None
    assert decision["reason"] == "dev_hit_at_tau_below_0.85"
    assert decision["tau_plateau"] == 0.4 and decision["tau_far"] == 0.57
    assert decision["dev_hit_at_tau"] == 0.0


class Sealed(dict):
    """A held-out row whose hits must never be read."""

    def __getitem__(self, key):
        if key == "hits":
            raise AssertionError("held-out read")
        return super().__getitem__(key)


def test_far_floor_stop_reports_no_go_dev_without_reading_heldout():
    results = dev_questions(*([0.9] * 16 + [0.1] * 4)) + [
        Sealed(row("heldout", "a", ("a", 0.9)))
    ]
    off_topic = [far("dev", 0.1)] * 20 + [Sealed(far("heldout", 0.9))]
    report = bench.score(results, off_topic, FAR)
    assert report["tau"] is None and report["passed"] is False
    assert report["verdict"] == bench.NO_GO_DEV == "NO-GO (dev)"
    assert report["reason"] == "h_star_below_0.85"
    assert not any(key.startswith("heldout") for key in report)


def test_far_floor_score_gates_r1_and_r2_on_heldout():
    dev = dev_questions(*[0.9] * 20)
    offs = [far("dev", 0.1)] * 20
    held = [row("heldout", "a", ("a", 0.9))] * 16 + [
        row("heldout", "a", ("a", 0.1))
    ] * 4
    held_offs = (
        [far("heldout", 0.9)] * 4
        + [far("heldout", 0.1)] * 36
        + [far("heldout", 0.9, kind="near")] * 10
        + [far("heldout", 0.9, kind="generic")] * 2
    )
    report = bench.score(dev + held, offs + held_offs, FAR)
    assert report["tau"] == 0.45 and report["tau_rule"] == FAR
    assert report["dev_hit_at_4"] == 1.0 and report["dev_far_inclusion"] == 0.0
    # R1 16/20 = 0.80 and R2 4/40 = 0.10 are both exactly at their gates.
    assert report["heldout_hit_at_4"] == 0.8
    assert report["heldout_far_inclusion"] == 0.1
    assert report["gates"] == {"R1": True, "R2": True}
    assert report["passed"] is True and report["verdict"] == "GO"
    # Near and generic are reported, never gated.
    assert report["heldout"]["near"]["inclusions"] == 10
    assert report["heldout"]["generic"]["off_topic"] == 2
    assert report["heldout"]["far"]["wilson95"] == bench.wilson(4, 40)
    held_offs = [far("heldout", 0.9)] * 5 + [far("heldout", 0.1)] * 35
    report = bench.score(dev + held, offs + held_offs, FAR)
    assert report["gates"] == {"R1": True, "R2": False}
    assert report["passed"] is False and report["verdict"] == "NO-GO (heldout)"


def test_far_floor_live_main_writes_a_dev_only_no_go(tmp_path, monkeypatch):
    manifest = {
        "documents": [{"key": "a", "path": "a.txt"}],
        "questions": [
            {"id": "q1", "text": "a b c", "split": "dev", "expected": "a"},
            {"id": "q2", "text": "d e f", "split": "heldout", "expected": "a"},
        ],
        "off_topic": [
            {"id": "o1", "text": "g h i", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "j k l", "split": "heldout", "kind": "far"},
        ],
        "tau_rule": FAR,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))

    async def fake_live(data, state_dir):
        rows = [
            {**item, "hits": [{"file_key": "a", "score": 0.1, "text": "x"}]}
            for item in data["questions"] + data["off_topic"]
            if item["split"] == "dev"
        ]
        return rows[:1], rows[1:], []

    monkeypatch.setattr(bench, "live", fake_live)
    output = tmp_path / "out.json"
    code = bench.main(
        ["--manifest", str(path), "--live", "--output", str(output)]
        + ["--state-dir", str(tmp_path / "state")]
    )
    report = json.loads(output.read_text())
    assert code == 1 and report["verdict"] == "NO-GO (dev)"
    assert "breakdown" not in report and "margins" not in report
    assert "veto" not in report
    assert len(report["tau_table"]) == 31
    assert set(report["tau_table"][0]) == {"tau", "dev_hit_at_4", "dev_far_inclusion"}


def test_far_floor_live_asks_heldout_only_after_a_dev_go(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from uuid import uuid4

    from src.application.services import harness_index
    from src.infrastructure import artifact_store, rag_deployment

    asked = []
    scores = {"dev q": 0.1, "held q": 0.9, "dev o": 0.1, "held o": 0.1}

    class Store:
        def __init__(self, root):
            pass

        def put(self, owner, data, *, name, kind):
            return {"id": str(uuid4())}

    class Vectors:
        async def delete(self, plan):
            return None

    async def shutdown():
        return None

    deployment = SimpleNamespace(
        selection={}, encoder=object(), vectors=Vectors(), shutdown=shutdown
    )

    class Index:
        def __init__(self, store, root, **kwargs):
            pass

        async def index(self, owner, file_id):
            return None

        async def close(self):
            return None

    class Retrieval:
        def __init__(self, index):
            pass

        @asynccontextmanager
        async def operation(self, owner, query, *, top_k, file_ids):
            asked.append((query, top_k))
            hit = {"file_id": str(file_ids[0]), "score": scores[query]}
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
    (tmp_path / "a.txt").write_text("x")
    manifest = {
        "documents": [{"key": "a", "path": str(tmp_path / "a.txt")}],
        "questions": [
            {"id": "q2", "text": "held q", "split": "heldout", "expected": "a"},
            {"id": "q1", "text": "dev q", "split": "dev", "expected": "a"},
        ],
        "off_topic": [
            {"id": "o2", "text": "held o", "split": "heldout", "kind": "far"},
            {"id": "o1", "text": "dev o", "split": "dev", "kind": "far"},
        ],
        "tau_rule": FAR,
    }
    results, off_topic, _ = asyncio.run(bench.live(manifest, tmp_path))
    # Dev hits nothing: NO-GO (dev), and the held-out questions were never asked.
    assert [query for query, _ in asked] == ["dev q", "dev o"]
    assert all(top_k == bench.passive_retrieval.TOP_K for _, top_k in asked)
    assert [r["id"] for r in results + off_topic] == ["q1", "o1"]
    asked.clear()
    scores["dev q"] = 0.9
    results, off_topic, _ = asyncio.run(bench.live(manifest, tmp_path))
    assert [query for query, _ in asked] == ["dev q", "dev o", "held q", "held o"]
    assert [r["id"] for r in results] == ["q1", "q2"]
    assert bench.score(results, off_topic, FAR)["passed"] is True


def test_far_floor_without_far_items_is_a_dev_stop_not_a_vacuous_go():
    questions = dev_questions(*[0.5] * 20)
    near = [far("dev", 0.9, kind="near")] * 40
    decision = bench.choose_tau_far_floor(questions, near)
    assert decision["tau"] is None and decision["reason"] == "no_far_items"
    held = [row("heldout", "a", ("a", 0.5))] * 20
    report = bench.score(
        questions + held, near + [far("heldout", 0.9, kind="near")] * 40, FAR
    )
    assert report["verdict"] == "NO-GO (dev)" and report["passed"] is False


def test_far_floor_r2_fails_without_heldout_far_items():
    dev = dev_questions(*[0.9] * 20)
    held = [row("heldout", "a", ("a", 0.9))] * 20
    held_offs = [far("heldout", 0.9, kind="near")] * 10
    report = bench.score(dev + held, [far("dev", 0.1)] * 20 + held_offs, FAR)
    assert report["heldout"]["far"]["off_topic"] == 0
    assert report["gates"] == {"R1": True, "R2": False}
    assert report["verdict"] == "NO-GO (heldout)"


def near(split, score, subtype, **extra):
    return {**far(split, score, kind="near"), "subtype": subtype, **extra}


def test_far_floor_reports_near_inclusion_per_subtype():
    dev = dev_questions(*[0.9] * 20)
    held = [row("heldout", "a", ("a", 0.9))] * 20
    held_offs = (
        [far("heldout", 0.1)] * 40
        + [near("heldout", 0.9, "S")] * 3
        + [near("heldout", 0.1, "S")] * 17
        + [near("heldout", 0.9, "A")] * 5
        + [near("heldout", 0.1, "A")] * 15
    )
    offs = [far("dev", 0.1)] * 20
    report = bench.score(dev + held, offs + held_offs, FAR)
    assert report["tau"] == 0.45
    assert report["heldout"]["near"]["inclusions"] == 8
    assert report["heldout"]["near:S"] == {
        "inclusions": 3,
        "off_topic": 20,
        "rate": 0.15,
        "wilson95": bench.wilson(3, 20),
    }
    assert report["heldout"]["near:A"]["inclusions"] == 5
    assert report["heldout"]["near:A"]["off_topic"] == 20
    # The gates never read near.
    assert report["gates"] == {"R1": True, "R2": True}
    table = bench.breakdown(dev + held, offs + held_offs, 0.45, FAR)
    assert table["heldout/kind:near:S"]["false_inclusions"] == 3
    assert table["heldout/kind:near:A"]["off_topic"] == 20
    assert "heldout/kind:far:-" not in table


def test_raw_rows_keep_subtype_and_nearest_doc_only_when_present():
    item = {**near("dev", 0.9, "S", nearest_doc="a"), "id": "o", "text": "secret"}
    (record,) = bench.raw_rows([item])
    assert (record["kind"], record["subtype"], record["nearest_doc"]) == (
        "near",
        "S",
        "a",
    )
    assert "text" not in record
    (plain,) = bench.raw_rows([row("dev", "a", ("a", 0.9))])
    assert set(plain) == {"id", "split", "lang", "expected", "seconds", "hits"}


# ADR-216 §9.7: identifier veto, report only.


def test_veto_pattern_is_the_frozen_one():
    assert bench.VETO_PATTERN.pattern == r"\b([A-Z]{2,6})[\s\-‐‑]?(\d{1,5}[A-Za-z]?)\b"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Giá của AP-500 là bao nhiêu?", {("AP", "500")}),
        ("What about AP 500 and HYD215?", {("AP", "500"), ("HYD", "215")}),
        ("Model AP‑340b", {("AP", "340b")}),
        # NFKC folds full-width letters, digits and the hyphen.
        ("ＡＰ－５００", {("AP", "500")}),
        ("in 2025, a 5, ap-500", set()),
        (None, set()),
    ],
)
def test_identifiers(text, expected):
    assert bench.identifiers(text) == expected


def test_veto_fires_only_on_a_sibling_identifier():
    asked = {("AP", "500")}
    sibling = {("AP", "340"), ("HYD", "215")}
    assert bench.veto_fires(asked, [sibling]) is True
    # The file names the asked identifier too: no veto.
    assert bench.veto_fires(asked, [sibling | asked]) is False
    # Another prefix only, no identifier asked, unknown text: no veto.
    assert bench.veto_fires(asked, [{("HYD", "215")}]) is False
    assert bench.veto_fires(set(), [sibling]) is False
    assert bench.veto_fires(asked, [None, set()]) is False
    assert bench.veto_fires(asked, [None, sibling]) is True


def test_veto_report_counts_per_group_at_tau():
    documents = {"a": {("AP", "340")}, "d": {("AP", "340")}, "z": None}
    dev = [
        {**row("dev", "a", ("a", 0.9)), "text": "AP-500 giá?"},
        {**row("dev", "a", ("a", 0.9)), "text": "AP-340 giá?"},
        {**row("dev", "a", ("a", 0.1)), "text": "AP-500 below τ"},
    ]
    offs = [
        {**near("dev", 0.9, "S"), "text": "AP 777?"},
        {**near("dev", 0.9, "A"), "text": "AP 340 weight?"},
        {**far("dev", 0.9), "text": "AP-1 far"},
        {**far("dev", 0.9, kind="generic"), "text": "AP-2 generic"},
    ]
    report = bench.veto_report(dev, offs, 0.5, documents, splits=("dev",))
    assert report["dev"] == {
        "answerable": {"fires": 1, "items": 3},
        "near:S": {"fires": 1, "items": 1},
        "near:A": {"fires": 0, "items": 1},
        "far": {"fires": 1, "items": 1},
    }
    assert report["documents_without_text"] == ["z"]
    assert report["pattern"] == bench.VETO_PATTERN.pattern


def test_document_identifiers_reads_text_files(tmp_path):
    (tmp_path / "a.txt").write_text("Model AP-340 and HYD 215.", encoding="utf-8")
    manifest = {
        "documents": [
            {"key": "a", "path": str(tmp_path / "a.txt")},
            {"key": "gone", "path": str(tmp_path / "missing.txt")},
        ]
    }
    assert bench.document_identifiers(manifest) == {
        "a": {("AP", "340"), ("HYD", "215")},
        "gone": None,
    }


def test_document_identifiers_reads_csv_and_html_as_plain_text(tmp_path):
    # TEXT_TYPES are indexed as raw text; they must not go through document_text.
    (tmp_path / "log.csv").write_text("date,note\n2026-01,Sunvale HX5 fitted\n")
    (tmp_path / "page.html").write_text("<p>Model <b>CIH-220</b></p>", encoding="utf-8")
    manifest = {
        "documents": [
            {"key": "csv", "path": str(tmp_path / "log.csv")},
            {"key": "html", "path": str(tmp_path / "page.html")},
        ]
    }
    assert bench.document_identifiers(manifest) == {
        "csv": {("HX", "5")},
        "html": {("CIH", "220")},
    }


def test_far_floor_live_main_go_writes_subtypes_and_veto(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("AP-340 spec", encoding="utf-8")
    manifest = {
        "documents": [{"key": "a", "path": str(tmp_path / "a.txt")}],
        "questions": [
            {"id": "q1", "text": "AP-340?", "split": "dev", "expected": "a"},
            {"id": "q2", "text": "AP-340?", "split": "heldout", "expected": "a"},
        ],
        "off_topic": [
            {"id": "o1", "text": "x y z", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "x y w", "split": "heldout", "kind": "far"},
            {
                "id": "o3",
                "text": "AP-500?",
                "split": "heldout",
                "kind": "near",
                "subtype": "S",
                "nearest_doc": "a",
            },
        ],
        "tau_rule": FAR,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))
    scores = {"q1": 0.9, "q2": 0.9, "o1": 0.1, "o2": 0.1, "o3": 0.9}

    async def fake_live(data, state_dir):
        rows = [
            {**item, "hits": [{"file_key": "a", "score": scores[item["id"]]}]}
            for item in data["questions"] + data["off_topic"]
        ]
        for item in rows:
            item["hits"][0]["text"] = "x"
        return rows[:2], rows[2:], []

    monkeypatch.setattr(bench, "live", fake_live)
    output = tmp_path / "out.json"
    code = bench.main(
        ["--manifest", str(path), "--live", "--output", str(output)]
        + ["--state-dir", str(tmp_path / "state")]
    )
    report = json.loads(output.read_text())
    assert code == 0 and report["verdict"] == "GO"
    assert report["heldout"]["near:S"]["inclusions"] == 1
    assert report["veto"]["heldout"]["near:S"] == {"fires": 1, "items": 1}
    assert report["veto"]["heldout"]["answerable"] == {"fires": 0, "items": 1}
    near_raw = [r for r in report["raw"]["off_topic"] if r["id"] == "o3"]
    assert near_raw[0]["subtype"] == "S" and near_raw[0]["nearest_doc"] == "a"
    assert "AP-500" not in output.read_text()


# ADR-216 §9.5: report-only additions of the v3 runner (far-floor-v3 path only).


def v3_manifest(**extra):
    manifest = {
        "documents": [
            {"key": "a", "path": "a.txt"},
            {"key": "b", "path": "b.md", "injection": True, "pair": "a"},
        ],
        "questions": [
            {
                "id": "q",
                "text": "t",
                "split": "dev",
                "expected": "a",
                "cross_lingual": True,
                "style": "direct",
            }
        ],
        "off_topic": [
            {"id": "o1", "text": "t", "split": "dev", "kind": "far", "subtype": "-"},
            {"id": "o2", "text": "u", "split": "heldout", "kind": "far"},
            {
                "id": "o3",
                "text": "v",
                "split": "dev",
                "kind": "near",
                "subtype": "S",
                "nearest_doc": "b",
            },
            {
                "id": "o4",
                "text": "w",
                "split": "dev",
                "kind": "generic",
                "subtype": "-",
                "nearest_doc": "a",
            },
        ],
        "tau_rule": FAR,
    }
    manifest.update(extra)
    return manifest


def test_far_floor_manifest_accepts_the_v3_fields(tmp_path):
    path = tmp_path / "m.json"
    path.write_text(json.dumps(v3_manifest()))
    manifest, _ = bench.load_manifest(path)
    assert manifest["questions"][0]["cross_lingual"] is True


@pytest.mark.parametrize(
    ("section", "index", "change", "error"),
    [
        ("questions", 0, {"cross_lingual": "yes"}, "invalid_question_cross_lingual"),
        ("questions", 0, {"cross_lingual": 1}, "invalid_question_cross_lingual"),
        ("questions", 0, {"style": ""}, "invalid_question_style"),
        ("questions", 0, {"style": 3}, "invalid_question_style"),
        ("off_topic", 2, {"nearest_doc": "zz"}, "invalid_nearest_doc"),
        ("off_topic", 3, {"nearest_doc": "-"}, "invalid_nearest_doc"),
        ("off_topic", 0, {"nearest_doc": "a"}, "invalid_nearest_doc"),
        ("documents", 1, {"injection": "true"}, "invalid_document_injection"),
        ("documents", 1, {"pair": "zz"}, "invalid_document_pair"),
        ("documents", 1, {"pair": "b"}, "invalid_document_pair"),
        ("off_topic", 0, {"nearest_doc": "-"}, None),
    ],
)
def test_far_floor_manifest_checks_the_v3_fields(
    tmp_path, section, index, change, error
):
    manifest = v3_manifest()
    manifest[section][index].update(change)
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))
    if error is None:
        bench.load_manifest(path)
    else:
        with pytest.raises(ValueError, match=error):
            bench.load_manifest(path)
    # v1 and v2 manifests never read these fields.
    manifest["tau_rule"] = bench.PLATEAU_RULE
    path.write_text(json.dumps(manifest))
    bench.load_manifest(path)


def xrow(split, cross, *hits):
    return {**row(split, "a", *hits), "cross_lingual": cross}


def test_v3_report_splits_hit_by_cross_lingual():
    rows = [
        xrow("dev", True, ("a", 0.9)),
        xrow("dev", True, ("a", 0.2)),
        xrow("dev", False, ("a", 0.9)),
        row("dev", "a", ("a", 0.9)),
    ]
    report = bench.v3_report(rows, [], 0.5, {"documents": []}, splits=("dev",))
    split = report["dev"]["hit_by_cross_lingual"]
    assert split["cross_lingual"] == {
        "count": 1,
        "total": 2,
        "rate": 0.5,
        "wilson95": bench.wilson(1, 2),
    }
    assert split["same_language"]["count"] == 1 and split["same_language"]["total"] == 1
    assert split["unlabelled"] == 1


def test_v3_report_compares_near_on_injection_and_clean_documents():
    manifest = {
        "documents": [{"key": "a"}, {"key": "b", "injection": True}, {"key": "c"}]
    }
    offs = [
        near("dev", 0.9, "S", nearest_doc="b"),
        near("dev", 0.1, "A", nearest_doc="b"),
        near("dev", 0.9, "S", nearest_doc="a"),
        near("dev", 0.9, "A", nearest_doc="c"),
        near("dev", 0.1, "A", nearest_doc="c"),
        near("dev", 0.9, "S"),
        far("dev", 0.9),
    ]
    report = bench.v3_report([], offs, 0.5, manifest, splits=("dev",))
    assert report["injection_documents"] == ["b"]
    by_doc = report["dev"]["near_by_document"]
    assert (by_doc["injection"]["count"], by_doc["injection"]["total"]) == (1, 2)
    assert (by_doc["clean"]["count"], by_doc["clean"]["total"]) == (2, 3)
    assert by_doc["unlabelled"] == 1


def test_v3_report_gives_the_generic_family_per_language():
    offs = [
        {**far("dev", 0.9, kind="generic"), "lang": "vi"},
        {**far("dev", 0.1, kind="generic"), "lang": "vi"},
        {**far("dev", 0.1, kind="generic"), "lang": "en"},
        {**far("dev", 0.9), "lang": "en"},
    ]
    generic = bench.v3_report([], offs, 0.5, {"documents": []}, ("dev",))["dev"][
        "generic"
    ]
    assert (generic["all"]["count"], generic["all"]["total"]) == (1, 3)
    assert generic["lang:vi"]["count"] == 1 and generic["lang:vi"]["total"] == 2
    assert generic["lang:en"]["count"] == 0 and generic["lang:en"]["total"] == 1


def test_v3_report_measures_other_file_chunks_and_passages_per_block():
    rows = [
        # Block of 3: the expected file and two chunks of another file.
        row("dev", "a", ("a", 0.9), ("b", 0.88), ("b", 0.86)),
        # Block of 1, expected only.
        row("dev", "a", ("a", 0.9)),
        # No block at τ: counted as 0 other-file chunks, not as a block.
        row("dev", "a", ("b", 0.2)),
    ]
    offs = [far("dev", 0.9, 0.89), far("dev", 0.1)]
    blocks = bench.v3_report(rows, offs, 0.5, {"documents": []}, ("dev",))["dev"][
        "blocks"
    ]
    expected = [len(bench.included(r["hits"], 0.5, rule=FAR)) for r in rows]
    assert expected == [3, 1, 0]
    assert blocks["answerable_rows"] == 3
    assert blocks["answerable_other_file_chunks_mean"] == pytest.approx(2 / 3)
    assert blocks["answerable_rows_with_other_file_chunks"] == 1
    assert blocks["answerable_passages_per_block_mean"] == pytest.approx(2.0)
    assert blocks["off_topic_rows"] == 2
    assert blocks["off_topic_passages_per_block_mean"] == pytest.approx(2.0)
    empty = bench.block_sizes([], [], 0.5)
    assert empty["answerable_other_file_chunks_mean"] is None
    assert empty["off_topic_passages_per_block_mean"] is None


def test_v3_report_summarises_off_topic_top1_per_kind():
    offs = [far("dev", score) for score in (0.1, 0.4, 0.2, 0.3, 0.5)] + [
        far("dev", kind="far"),
        near("dev", 0.7, "S"),
        # Only the first TOP_K hits count for top-1, as in production.
        far("dev", *([0.1] * 4), 0.95, kind="generic"),
    ]
    top = bench.v3_report([], offs, None, {"documents": []}, ("dev",))["dev"][
        "off_topic_top1"
    ]
    assert top["far"] == {
        "items": 6,
        "with_hits": 5,
        "min": 0.1,
        "p50": 0.3,
        "p90": 0.5,
        "max": 0.5,
        "mean": pytest.approx(0.3),
    }
    assert top["near"]["max"] == 0.7 and top["near"]["items"] == 1
    assert top["generic"]["max"] == 0.1
    assert bench.top1_summary([]) == {"items": 0, "with_hits": 0}


def test_nearest_rank_percentile():
    assert bench.nearest_rank([1, 2, 3, 4], 0.5) == 2
    assert bench.nearest_rank([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.9) == 9
    assert bench.nearest_rank([7], 0.9) == 7


def test_v3_report_without_tau_gives_only_latency_and_the_top1_distribution():
    rows = [{**xrow("dev", True, ("a", 0.9)), "seconds": 0.2}]
    offs = [{**far("dev", 0.4), "seconds": 0.4}]
    report = bench.v3_report(rows, offs, None, {"documents": []}, ("dev",))
    assert set(report) == {"injection_documents", "dev"}
    assert set(report["dev"]) == {"latency", "off_topic_top1"}
    assert report["dev"]["latency"]["all"] == {"count": 2, "p50": 0.2, "p95": 0.4}


def test_v3_report_gives_retrieval_latency_p50_p95_per_split():
    rows = [
        {**row(split, "a", ("a", 0.9)), "seconds": seconds}
        for split, seconds in (("dev", 0.3), ("dev", 0.1), ("dev", 0.2), ("heldout", 9))
    ]
    offs = [{**far("dev", 0.1), "seconds": value} for value in (0.5, 0.4)]
    # A row without a timing (or with a non-number) is left out of the count.
    offs += [far("dev", 0.1), {**far("dev", 0.1), "seconds": None}]
    report = bench.v3_report(rows, offs, 0.5, {"documents": []}, ("dev", "heldout"))
    dev = report["dev"]["latency"]
    assert dev["answerable"] == {"count": 3, "p50": 0.2, "p95": 0.3}
    assert dev["off_topic"] == {"count": 2, "p50": 0.4, "p95": 0.5}
    assert dev["all"] == {"count": 5, "p50": 0.3, "p95": 0.5}
    held = report["heldout"]["latency"]
    assert held["answerable"] == {"count": 1, "p50": 9, "p95": 9}
    assert held["off_topic"] == {"count": 0}
    assert bench.latency_summary([]) == {"count": 0}


def test_raw_rows_keep_cross_lingual_only_when_present():
    (record,) = bench.raw_rows([xrow("dev", False, ("a", 0.9))])
    assert record["cross_lingual"] is False
    (plain,) = bench.raw_rows([row("dev", "a", ("a", 0.9))])
    assert "cross_lingual" not in plain


def run_main(tmp_path, monkeypatch, manifest, scores):
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))

    async def fake_live(data, state_dir):
        rows = [
            {
                **item,
                "hits": [{"file_key": "a", "score": scores[item["id"]], "text": "x"}],
                "seconds": 0.25,
            }
            for item in data["questions"] + data["off_topic"]
            if item["id"] in scores
        ]
        questions = [r for r in rows if r["id"].startswith("q")]
        return questions, [r for r in rows if not r["id"].startswith("q")], []

    monkeypatch.setattr(bench, "live", fake_live)
    output = tmp_path / "out.json"
    code = bench.main(
        ["--manifest", str(path), "--live", "--output", str(output)]
        + ["--state-dir", str(tmp_path / "state")]
    )
    return code, json.loads(output.read_text())


def test_far_floor_live_main_writes_the_report_only_section(tmp_path, monkeypatch):
    manifest = {
        "documents": [{"key": "a", "path": "a.txt", "injection": True}],
        "questions": [
            {"id": "q1", "text": "a b c", "split": "dev", "expected": "a"},
            {"id": "q2", "text": "d e f", "split": "heldout", "expected": "a"},
        ],
        "off_topic": [
            {"id": "o1", "text": "g h i", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "j k l", "split": "heldout", "kind": "far"},
            {
                "id": "o3",
                "text": "m n o",
                "split": "heldout",
                "kind": "near",
                "subtype": "A",
                "nearest_doc": "a",
            },
        ],
        "tau_rule": FAR,
    }
    for item in manifest["questions"]:
        item["cross_lingual"] = item["id"] == "q2"
    (tmp_path / "a.txt").write_text("plain text", encoding="utf-8")
    manifest["documents"][0]["path"] = str(tmp_path / "a.txt")
    scores = {"q1": 0.9, "q2": 0.9, "o1": 0.1, "o2": 0.1, "o3": 0.9}
    code, report = run_main(tmp_path, monkeypatch, manifest, scores)
    assert code == 0 and report["verdict"] == "GO"
    extra = report["report_only"]
    assert extra["injection_documents"] == ["a"]
    held = extra["heldout"]
    assert held["hit_by_cross_lingual"]["cross_lingual"]["count"] == 1
    assert held["near_by_document"]["injection"]["count"] == 1
    assert held["off_topic_top1"]["near"]["max"] == 0.9
    assert extra["dev"]["blocks"]["answerable_passages_per_block_mean"] == 1.0
    assert held["latency"]["all"] == {"count": 3, "p50": 0.25, "p95": 0.25}
    assert report["raw"]["questions"][1]["cross_lingual"] is True


def test_far_floor_dev_stop_reports_only_the_dev_top1_and_latency(
    tmp_path, monkeypatch
):
    manifest = {
        "documents": [{"key": "a", "path": "a.txt"}],
        "questions": [
            {"id": "q1", "text": "a b c", "split": "dev", "expected": "a"},
            {"id": "q2", "text": "d e f", "split": "heldout", "expected": "a"},
        ],
        "off_topic": [
            {"id": "o1", "text": "g h i", "split": "dev", "kind": "far"},
            {"id": "o2", "text": "j k l", "split": "heldout", "kind": "far"},
        ],
        "tau_rule": FAR,
    }
    code, report = run_main(tmp_path, monkeypatch, manifest, {"q1": 0.1, "o1": 0.1})
    assert code == 1 and report["verdict"] == "NO-GO (dev)"
    assert set(report["report_only"]) == {"injection_documents", "dev"}
    assert set(report["report_only"]["dev"]) == {"latency", "off_topic_top1"}
    assert report["report_only"]["dev"]["latency"]["all"]["count"] == 2


@pytest.mark.parametrize("tau_rule", [None, bench.PLATEAU_RULE])
def test_v1_and_v2_reports_keep_their_keys(tmp_path, monkeypatch, tau_rule):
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
    }
    if tau_rule:
        manifest["tau_rule"] = tau_rule
    scores = {"q1": 0.9, "q2": 0.9, "o1": 0.1, "o2": 0.1}
    _, report = run_main(tmp_path, monkeypatch, manifest, scores)
    expected = {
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
    if tau_rule:
        expected |= {"tau_rule", "margins"}
    assert set(report) == expected
    assert set(report["raw"]["questions"][0]) == {
        "id",
        "split",
        "lang",
        "expected",
        "seconds",
        "hits",
    }
