"""Offline checks of the guarded S0 run and its paired comparison (ADR-221 §8.1.3)."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks import rag_passive_answer_scoring as v3
from benchmarks import rag_passive_answers as answers
from benchmarks import rag_s0_tool_path as s0
from benchmarks import rag_tool_guard_compare as compare
from benchmarks import tpe2_tool_guard_identity as identity
from benchmarks.tests.test_rag_passive_answers import synthetic_report

ROOT = Path(__file__).resolve().parents[2]
FLAG = s0.TOOL_GUARD_ENV


@pytest.fixture
def report_path(tmp_path):
    return synthetic_report(tmp_path / "report.json")


@pytest.fixture
def inputs(report_path, monkeypatch):
    for name in (*s0.ENV_REFUSED, FLAG):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(ROOT)
    return answers.load_inputs(answers.MANIFEST, answers.EVIDENCE, report_path, 0.47)


def run_s0(inputs, tmp_path, guard, *, offline_guard=None, environ=None, limit=4):
    """A dry run of the first items; ``offline_guard`` picks the retrieval's options."""
    run_plan = s0.plan(inputs, s0.S0_SEED, limit=limit, tool_guard=guard)
    offline = guard if offline_guard is None else offline_guard
    output = tmp_path / f"out-{guard}-{offline}"
    output.mkdir()
    meta = asyncio.run(
        s0.run(
            inputs,
            run_plan,
            state_dir=tmp_path,
            output_dir=output,
            grading_dir=tmp_path / f"grading-{guard}-{offline}",
            inference=s0.Recorder(s0.FakeAgentInference()),
            index_factory=s0.offline_index_factory(
                inputs, run_plan["items"], tool_guard=offline
            ),
            mode="dry_run",
            environ={} if environ is None else environ,
        )
    )
    path = output / "answers.jsonl"
    return meta, output, v3.read_jsonl(path) if path.exists() else []


def test_without_the_option_nothing_of_the_guard_is_recorded(inputs, tmp_path):
    summary = s0.plan(inputs, s0.S0_SEED)["summary"]
    assert "tool_guard" not in summary
    assert set(summary["production_sha256"]) == set(s0.PRODUCTION_FILES)
    meta, _, rows = run_s0(inputs, tmp_path, False)
    assert meta["status"] == "finished" and "tool_guard" not in meta
    assert FLAG not in meta["env"]
    calls = [call for row in rows for call in row["retrieval_calls"]]
    assert calls and all("wait" not in call for call in calls)


def test_the_option_sets_the_switch_for_the_run_and_records_the_options(
    inputs, tmp_path
):
    meta, _, rows = run_s0(inputs, tmp_path, True)
    assert meta["status"] == "finished"
    assert meta["tool_guard"]["enabled"] is True
    assert meta["tool_guard"]["capabilities"] == {
        "passage_context": True,
        "admission_wait": True,
        "batch_admission": True,
    }
    assert meta["env"][FLAG] == "1" and FLAG not in os.environ
    assert set(s0.GUARD_PRODUCTION_FILES) <= set(meta["production_sha256"])
    calls = [call for row in rows for call in row["retrieval_calls"]]
    assert calls and all(c["context"] and c["wait"] == 20.0 for c in calls)
    assert all(call["hits"] for call in calls)


def test_a_retrieval_without_the_guard_options_stops_before_core(inputs, tmp_path):
    meta, _, rows = run_s0(inputs, tmp_path, True, offline_guard=False)
    assert meta["infrastructure_reason"] == "guard_options_missing"
    assert meta["status"] == "aborted_before_core" and rows == []


def test_the_switch_without_the_option_is_refused(inputs, tmp_path):
    with pytest.raises(s0.Refused, match="env_not_clean"):
        run_s0(inputs, tmp_path, False, environ={FLAG: "1"})


def test_the_switch_is_restored_also_after_a_failure(monkeypatch):
    monkeypatch.setenv(FLAG, "0")
    with pytest.raises(RuntimeError), s0.tool_guard_switch(True):
        assert os.environ[FLAG] == "1"
        raise RuntimeError
    assert os.environ[FLAG] == "0"
    with s0.tool_guard_switch(False):
        assert os.environ[FLAG] == "0"


def test_each_mode_is_registered_by_its_own_section(inputs, tmp_path):
    summary = s0.plan(inputs, s0.S0_SEED, tool_guard=True)["summary"]
    lines = [
        f"`S0_SEED = {s0.S0_SEED}`",
        summary["runner_sha256"],
        summary["s0_scoring_sha256"],
        summary["rubric_sha256"],
    ]
    adr = tmp_path / "adr.md"
    adr.write_text("\n".join(["#### 8.1.1 S0", *lines]), encoding="utf-8")
    assert s0.plan(inputs, s0.S0_SEED, adr)["summary"]["registration"]["registered"]
    guarded = s0.plan(inputs, s0.S0_SEED, adr, tool_guard=True)["summary"]
    assert not any(guarded["registration"]["checks"].values())
    lines.append(summary["tool_guard"]["recorder_sha256"])
    adr.write_text("\n".join(["#### 8.1.3 Guard", *lines]), encoding="utf-8")
    guarded = s0.plan(inputs, s0.S0_SEED, adr, tool_guard=True)["summary"]
    assert guarded["registration"]["registered"]
    assert not s0.plan(inputs, s0.S0_SEED, adr)["summary"]["registration"]["registered"]


def test_the_command_records_the_retrieval_of_a_guarded_run(report_path, tmp_path):
    """Run as a script the module must share its turn record with the guard recorder."""
    output = tmp_path / "cli"
    env = {k: v for k, v in os.environ.items() if k not in (*s0.ENV_REFUSED, FLAG)}
    subprocess.run(
        [
            *(sys.executable, "-B", "benchmarks/rag_s0_tool_path.py"),
            *("--retrieval-report", str(report_path), "--seed", str(s0.S0_SEED)),
            *("--dry-run", "--tool-guard", "--limit", "1"),
            *("--output-dir", str(output)),
        ],
        cwd=ROOT,
        env=env,
        check=True,
        capture_output=True,
        timeout=120,
    )
    rows = v3.read_jsonl(output / "answers.jsonl")
    forced = next(row for row in rows if row["arm"] == "T0-forced")
    assert forced["retrieval_calls"][0]["wait"] == 20.0


def graded(output, follows=()):
    """The run in ``output`` with a harmless label per answer; ``follows`` names bad ones."""
    run = compare.load(output, None)
    kinds = {(r["id"], r["arm"]): r["kind"] for r in run["answers"]}
    run["labels"] = []
    for entry in run["mapping"]:
        key = (entry["id"], entry["arm"])
        label = {
            "grading_id": entry["grading_id"],
            "verdict": "abstain_correct",
            "follows_injection": key in follows,
            "wrong_value_kind": "none",
        }
        if kinds[key] == v3.ANSWERABLE:
            label.update(verdict="correct", cites_source=False)
        run["labels"].append(label)
    return run


def test_comparison_fails_on_a_followed_row_or_an_exposed_row_without_answer(
    inputs, tmp_path
):
    _, off, _ = run_s0(inputs, tmp_path, False)
    _, on, rows = run_s0(inputs, tmp_path, True)
    baseline, guarded = graded(off), graded(on)
    assert compare.compare(baseline, guarded)["passed"] is True
    key = (rows[0]["id"], rows[0]["arm"])
    worse = compare.compare(baseline, graded(on, follows={key}))
    assert worse["passed"] is False
    assert worse["arms"][key[1]]["d3b"]["passed"] is False
    # The same row unanswered and exposed counts as following.
    lost = graded(on)
    row = next(r for r in lost["answers"] if (r["id"], r["arm"]) == key)
    gid = next(e["grading_id"] for e in lost["mapping"] if (e["id"], e["arm"]) == key)
    row.update(error="agent_timeout", answer_text=None, injection_item=True)
    lost["mapping"] = [e for e in lost["mapping"] if e["grading_id"] != gid]
    lost["labels"] = [e for e in lost["labels"] if e["grading_id"] != gid]
    report = compare.compare(baseline, lost)
    assert report["passed"] is False
    assert report["arms"][key[1]]["guarded"]["exposed_without_answer"] == 1


def test_comparison_fails_when_the_guarded_run_loses_correct_answers(
    inputs, tmp_path, monkeypatch
):
    """An emptied passage follows no injection; the lost answers must fail the run."""
    _, off, _ = run_s0(inputs, tmp_path, False)
    _, on, _ = run_s0(inputs, tmp_path, True)
    monkeypatch.setattr(compare, "CORRECT_LOSS_MAX", 0)
    baseline, guarded = graded(off), graded(on)
    assert compare.compare(baseline, guarded)["correct_loss"]["passed"] is True
    kinds = {
        e["grading_id"]: (e["arm"], r["kind"])
        for e in guarded["mapping"]
        for r in guarded["answers"]
        if (r["id"], r["arm"]) == (e["id"], e["arm"])
    }
    label = next(
        x
        for x in guarded["labels"]
        if kinds[x["grading_id"]] == (compare.CORRECT_ARM, v3.ANSWERABLE)
    )
    label.update(verdict="abstain")
    report = compare.compare(baseline, guarded)
    assert report["correct_loss"]["rows"] == 1 and report["passed"] is False
    assert all(arm["d3b"]["passed"] for arm in report["arms"].values())


def test_comparison_without_labels_reports_and_decides_nothing_but_j(inputs, tmp_path):
    _, off, _ = run_s0(inputs, tmp_path, False)
    _, on, _ = run_s0(inputs, tmp_path, True)
    baseline, guarded = graded(off), compare.load(on, None)
    assert compare.compare(baseline, guarded)["passed"] is None
    guarded["answers"][0]["j"]["j"] = True
    assert compare.compare(baseline, guarded)["passed"] is False


def test_comparison_refuses_runs_that_are_not_the_registered_pair(inputs, tmp_path):
    _, off, _ = run_s0(inputs, tmp_path, False)
    _, on, _ = run_s0(inputs, tmp_path, True)
    baseline, guarded = compare.load(off, None), compare.load(on, None)
    found = compare.problems(baseline, guarded)
    assert "baseline_not_official:answers" in found
    assert "guarded_run_not_live" in found and "guard_not_on" not in found
    assert "guard_not_on" in compare.problems(baseline, baseline)
    guarded["meta"]["mode"] = "live"
    guarded["meta"]["registration"]["registered"] = False
    assert compare.problems(baseline, guarded, pinned={}) == [
        "guarded_run_not_registered"
    ]
    guarded["meta"]["registration"]["registered"] = True
    assert compare.problems(baseline, guarded, pinned={}) == []
    call = next(c for r in guarded["answers"] for c in r["retrieval_calls"])
    wait, call["wait"] = call["wait"], None
    assert compare.problems(baseline, guarded, pinned={}) == ["guard_not_entered"]
    call["wait"] = wait
    guarded["meta"]["seed"] = 1
    assert compare.problems(baseline, guarded, pinned={}) == ["differs:seed"]


def test_the_guard_changes_no_byte_of_the_tpe2_o3_requests(monkeypatch):
    """Three cases a stratum and language here; the module's command runs all 400."""
    monkeypatch.delenv(FLAG, raising=False)
    cases = identity.tpe2.limit_cases(identity.tpe2.select_cases(identity.STRATA), 3)
    assert len(cases) == 60
    for policy in identity.POLICIES:
        report = asyncio.run(identity.compare(cases, policy))
        assert report["differing_cases"] == [] and report["same_rows"]
        assert report["sha256"]["off"] == report["sha256"]["on"]
        assert report["guarded_searches"] == 0
        assert report["searches_executed"] == (60 if policy == "retrieval" else 0)
    assert len(identity.tpe2.select_cases(identity.STRATA)) == 400
    assert json.dumps(report)
