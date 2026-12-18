"""Run the tiny-model parity checks (tests/rag_rerank_parity.py) in the locked worker envs.

The worker environments come from ``uv sync --offline --frozen --script``; the test is
skipped when uv or a cached environment is missing (no network, no weights). The reviewed
remote-code references are read from ``RAG_PARITY_MODELS`` (default ``models/``); without
them those two comparisons report ``skipped`` and the others still run.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests/rag_rerank_parity.py"
WORKERS = {
    "tf4": ROOT / "scripts/rag_reranker_worker.py",
    "tf5": ROOT / "scripts/rag_reranker_worker_tf5.py",
}
TOL = 2e-5


def environment(script):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv not available")
    result = subprocess.run(
        [uv, "sync", "--offline", "--frozen", "--script", str(script)],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=ROOT,
    )
    for line in (result.stdout + result.stderr).splitlines():
        if line.startswith("Using script environment at: "):
            python = Path(line.split(": ", 1)[1].strip()) / "bin/python"
            if result.returncode == 0 and python.is_file():
                return python
    pytest.skip("worker environment not cached offline")


def run(stack):
    python = environment(WORKERS[stack])
    models = os.environ.get("RAG_PARITY_MODELS") or str(ROOT / "models")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "CUDA_VISIBLE_DEVICES": "",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }
    result = subprocess.run(
        [str(python), "-I", str(SCRIPT), stack, models],
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


def check(report, name, fields):
    section = report[name]
    assert "error" not in section, section
    if "skipped" in section:
        return False
    for field in fields:
        assert section[field] <= TOL, (name, field, section[field])
    return True


@pytest.mark.skipif(sys.platform != "linux", reason="worker envs are Linux only")
def test_transformers_4_57_arms_match_their_references():
    report = run("tf4")
    check(report, "qwen_vl", ["reference_vs_ours", "alone_vs_batch", "sigmoid"])
    if check(
        report,
        "llama_nemotron",
        ["reference_vs_ours", "alone_vs_batch", "hand_vs_ours", "sigmoid"],
    ):
        assert report["llama_nemotron"]["bidirectional"] is True


@pytest.mark.skipif(sys.platform != "linux", reason="worker envs are Linux only")
def test_transformers_5_20_arms_match_their_references():
    report = run("tf5")
    check(
        report,
        "nemotron_mistral3",
        ["reference_vs_ours", "alone_vs_batch", "hand_vs_ours"],
    )
    check(
        report, "nemotron_embed", ["reference_vs_ours", "mrl_hand_vs_ours", "unit_norm"]
    )
