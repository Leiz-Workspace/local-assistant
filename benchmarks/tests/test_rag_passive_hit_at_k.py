"""Offline checks of the passive retrieval measurement's scoring and τ choice (ADR-209 §10.4)."""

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
