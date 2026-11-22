"""Fail-closed offline provenance and authorization gates for HAR-006 v4."""

from __future__ import annotations

import subprocess
from pathlib import Path

from benchmarks import context_har006_v4_common as common
from benchmarks.har006_v4_corpus import generator


def resolve_commit(repo, value):
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--verify", f"{value}^{{commit}}"],
            text=True,
        ).strip()
    except subprocess.CalledProcessError as error:
        raise common.UsageError("commit_unresolved") from error


def check_head(repo, expected, *, window):
    actual = resolve_commit(repo, "HEAD")
    if actual != expected:
        raise common.Refusal(
            "head_not_authorized" if window == "A" else "head_not_b2", window=window
        )
    return actual


def check_dirty(repo):
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            "benchmarks",
            "scripts",
            "src",
            "apps",
            "tests",
            "configs",
            "docs",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    if result.stdout.strip():
        raise common.Refusal("dirty_worktree")


def check_spec_ready(spec_path):
    try:
        spec = generator.load_spec(spec_path)
        generator.load_templates(spec, Path(spec_path).parent / "templates")
    except (generator.SpecError, generator.TemplateError, OSError) as error:
        raise common.Refusal("plan_mismatch", detail=str(error)) from error
    return spec


def run_gate(*, repo, expected_commit, window, spec_path):
    check_head(repo, expected_commit, window=window)
    check_dirty(repo)
    spec = check_spec_ready(spec_path)
    return {
        "window": window,
        "commit": expected_commit,
        "spec_sha256": common.digest(spec),
        "status": "GATE_OK",
    }
