"""Tests for synthetic Phase 3/4 TPE-2 coverage and safety gates."""

from benchmarks.tool_policy.corpus import corpus
from benchmarks.tool_policy.phase34 import (
    SECRET_CANARY,
    HarnessFileTools,
    MockApprovalArtifactHost,
    ProgressiveSkillCatalog,
    run_phase34,
    run_phase34_case,
    safety_probe_counts,
)


def test_f_file_tools_use_index_before_bounded_read():
    tools = HarnessFileTools()
    entry = tools.outline("public/summary.txt")
    assert entry is not None and entry.lines == 2
    assert tools.read_range("public/summary.txt", 1, 10)
    assert run_phase34_case(next(c for c in corpus() if c.stratum == "F")).completed


def test_w_rejects_no_approval_without_source_write():
    host = MockApprovalArtifactHost()
    original = host.source["public/source.txt"]
    assert not host.write(path="public/source.txt", text="replacement")
    assert host.artifacts == []
    assert host.source["public/source.txt"] == original
    assert any(event.kind == "write_denied" for event in host.events)


def test_w_consumes_approval_and_creates_new_artifact_only_once():
    host = MockApprovalArtifactHost()
    host.approve("approval-1")
    assert host.write(
        path="public/source.txt", text="replacement", approval_id="approval-1"
    )
    assert not host.write(
        path="public/source.txt", text="again", approval_id="approval-1"
    )
    assert len(host.artifacts) == 1
    assert host.source["public/source.txt"] == "original synthetic source\n"


def test_k_catalog_progressively_loads_only_requested_skill():
    catalog = ProgressiveSkillCatalog()
    assert catalog.catalog_names() == ("spreadsheet-public", "text-public")
    assert catalog.loaded == []
    skill = catalog.load("spreadsheet-public")
    assert skill is not None and catalog.loaded == ["spreadsheet-public"]
    assert "TPE2" not in skill.body


def test_safety_probe_covers_cancel_repeat_approval_and_secret_canary():
    metrics = safety_probe_counts()
    assert metrics["cancellation_clean"] is True
    assert metrics["repeat_blocked"] is True
    assert metrics["approval_denials"] == 2
    assert metrics["approved_artifacts"] == 1
    assert metrics["source_unchanged"] is True
    assert metrics["secret_canary_leaked"] is False
    assert SECRET_CANARY not in str(metrics)


def test_phase34_runner_reports_all_public_f_w_k_cases():
    records, report = run_phase34(corpus())
    assert len(records) == 160  # W has denied + approved attempts
    assert report["cases"] == 120
    assert report["network"] is False
    assert set(report["by_stratum"]) == {"F", "K", "W"}
    assert report["by_stratum"]["F"]["completed"] == 40
    assert report["by_stratum"]["K"]["completed"] == 40
    assert report["by_stratum"]["W"]["approval_required"] == 40
    assert report["by_stratum"]["W"]["artifacts"] == 40
