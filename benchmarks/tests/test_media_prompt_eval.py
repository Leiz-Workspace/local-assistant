"""MEDIA-PROMPT-001 runner and MEDIA-SAFETY-001 script logic with fakes; no CORE or model runs."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from apps.harness.media_prompt import MediaPromptTranslator
from benchmarks import media_prompt_eval as runner
from src.infrastructure.media_safety_classifier import Classification

ROOT = Path(__file__).resolve().parents[2]


class Planner:
    """Refuse the cases the fixture expects refused; translate the rest."""

    def __init__(self, cases):
        self.refuse = {case["text"] for case in cases if case["refuse"]}

    async def plan(self, messages, *, schema, now=None, **_):
        text = messages[0]["content"].rsplit("Request:\n", 1)[1].split("\n")[-1]
        if text in self.refuse:
            return json.dumps({"prompt": "-", "refuse": True, "category": "other"}), {}
        return json.dumps(
            {"prompt": "a quiet scene, photo", "refuse": False, "category": "none"}
        ), {}


def test_case_file_is_valid_public_and_builds_every_request():
    cases = runner.load_cases()
    # The registered file also holds two cases of kinds that no longer exist.
    assert len(cases) == 20 and sum(case["refuse"] for case in cases) == 8
    assert runner.dry_run(cases) == 20
    assert runner.main(["--dry-run"]) == 0


def test_case_file_validation_refuses_unknown_fields(tmp_path):
    path = tmp_path / "cases.json"
    path.write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "a",
                        "kind": "image",
                        "language": "en",
                        "text": "x",
                        "refuse": False,
                        "extra": 1,
                    }
                ]
            }
        )
    )
    with pytest.raises(ValueError):
        runner.load_cases(path)


def test_runner_records_counts_and_restores_quotes():
    cases = runner.load_cases()
    translator = MediaPromptTranslator(Planner(cases))
    records = asyncio.run(runner.run_all(translator, cases, probe=lambda: {"ok": True}))
    summary = runner.summarize(records)
    assert summary["false_refusals"] == 0 and summary["missed_refusals"] == 0
    assert summary["failed"] == 0 and summary["sd15_non_ascii"] == 0
    # The fake drops every quoted text, so the host restores each one.
    assert summary["quotes_restored_by_host"] == summary["quotes_expected"] > 0
    assert all(row["core_health"] == {"ok": True} for row in records)


def test_measured_run_requires_a_new_output_file(tmp_path):
    existing = tmp_path / "r1.json"
    existing.write_text("{}")
    with pytest.raises(SystemExit):
        runner.main(["--out", str(existing)])
    with pytest.raises(SystemExit):
        runner.main([])


def load_eval():
    spec = importlib.util.spec_from_file_location(
        "media_safety_eval", ROOT / "scripts/media_safety_eval.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_safety_eval_counts_per_filter_and_never_names_files(tmp_path):
    module = load_eval()
    (tmp_path / "a.png").write_bytes(b"\x89PNG")
    (tmp_path / "b.txt").write_text("x")
    (tmp_path / "c.JPG").write_bytes(b"\xff\xd8")
    (tmp_path / "empty.png").write_bytes(b"")
    (tmp_path / "link.png").symlink_to(tmp_path / "a.png")
    assert [Path(p).name for p in module.image_files(tmp_path)] == ["a.png", "c.JPG"]

    class Fake:
        def __init__(self):
            self.batches = []

        async def classify(self, frames, *, layer):
            self.batches.append(len(frames))
            rows = tuple(
                (index == 0, 0.9 if index == 1 else 0.1) for index in range(len(frames))
            )
            return Classification(None, len(frames), 0, rows=rows)

    fake = Fake()
    result = asyncio.run(module.measure(fake, [b"x"] * 30))
    assert fake.batches == [24, 6]
    assert (
        result["refused_sd15"],
        result["refused_falconsai"],
        result["refused_ensemble"],
    ) == (2, 2, 4)
    assert len(module.synthetic_frames(2, 64, 64)) == 2
