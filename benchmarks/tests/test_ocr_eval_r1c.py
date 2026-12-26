"""ADR-225 round r1c runner: launch settings, isolation, refusals and gates; no GPU, no model."""

import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.ocr_eval import arms, corpus, llama_server, score
from benchmarks.scripts import ocr_eval_r1c as r1c

ROOT = Path(__file__).resolve().parents[2]


def test_the_server_uses_the_models_own_pixel_bounds_on_loopback():
    argv = llama_server.docker_command(r1c.server_spec(r1c.PIPELINE_ARM, 18091))
    value = {a: b for a, b in zip(argv, argv[1:]) if a.startswith("--")}
    assert int(value["--image-min-tokens"]) * 784 == 112896
    assert int(value["--image-max-tokens"]) * 784 == 1003520
    assert value["--host"] == "127.0.0.1" and value["--ctx-size"] == "16384"
    assert "--offline" in argv and argv[argv.index("-v") + 1].endswith(":ro")


def test_the_worker_gets_no_token_and_stays_offline(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "secret")
    env = r1c.worker_env()
    assert "HF_TOKEN" not in env and env["HF_HUB_OFFLINE"] == "1"


def test_the_worker_receives_the_registered_page_bytes(tmp_path):
    from benchmarks.ocr_eval import paddle_worker

    page = tmp_path / "page.png"
    page.write_bytes(arms.warmup_png())
    assert paddle_worker.page_png(page) == arms.page_png(page)


def test_a_failed_worker_leaves_no_result(tmp_path):
    args = SimpleNamespace(out=tmp_path / "x.json", corpus=tmp_path, reps=1)
    server = SimpleNamespace(base_url="http://127.0.0.1:1")
    with pytest.raises(SystemExit):
        r1c.run_pipeline(
            args, server, run=lambda *a, **k: SimpleNamespace(returncode=1)
        )
    assert list(tmp_path.iterdir()) == []


def arm_file(arm, head, truth, raw="xin chào"):
    rows = [
        {"id": "a", "rep": rep, "fmt": "plain", "raw": raw, "latency_s": 1.0}
        for rep in range(score.REGISTERED_REPS)
    ]
    return {
        "arm": arm,
        "meta": {"head": head, "corpus_truth_sha256": truth},
        "resources": {},
        "results": rows,
    }


@pytest.mark.parametrize("second_head, accepted", [("h", True), ("other", False)])
def test_only_arms_of_one_commit_are_scored(
    tmp_path, monkeypatch, second_head, accepted
):
    cases = [
        dict(id="a", part="X", category="c", text="xin chào", table=None, file="a")
    ]
    truth = corpus.truth_digest(cases)
    monkeypatch.setattr(
        corpus, "load", lambda path: dict(cases=cases, truth_sha256=truth)
    )
    paths = []
    for arm, head in ((score.REFERENCE_ARM, "h"), (r1c.PIPELINE_ARM, second_head)):
        path = tmp_path / f"{arm}.json"
        path.write_text(json.dumps(arm_file(arm, head, truth)))
        paths.append(path)
    args = SimpleNamespace(corpus=tmp_path, arms=paths, out=tmp_path / "report.json")
    if not accepted:
        with pytest.raises(SystemExit):
            r1c.score_round(args)
        return
    r1c.score_round(args)
    report = json.loads(args.out.read_text())
    assert list(report["gates"]) == [r1c.PIPELINE_ARM]


def test_registered_r1c_digests_match_the_adr():
    adr = next((ROOT / "docs/ADR").glob("225-*.md")).read_text(encoding="utf-8")
    table = adr.split("### 12.3", 1)[1].split("### 12.4", 1)[0]
    rows = re.findall(r"^- `([^`]+)`: `([0-9a-f]{64})`$", table, re.M)
    assert len(rows) == 2
    for name, digest in rows:
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest, name
