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
