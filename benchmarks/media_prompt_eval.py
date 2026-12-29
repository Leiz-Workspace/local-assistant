"""MEDIA-PROMPT-001: measure the ADR-227 WP5 CORE call (VI->EN prompt + L0 verdict) on public cases.

Runs the production translator (apps/harness/media_prompt.MediaPromptTranslator over
ProductInference.plan, the harness_structured site) once per case of
benchmarks/fixtures/media_prompt_cases_v1.json while holding the core measurement lock, and
records per case: the code, the L0 category, whether the expected refusal happened, how many
quoted texts the host had to restore, the word count, the latency and a CORE health sample.

This is a model measurement, not a software test. Run it only in an owner window when no
registered benchmark holds CORE:

    uv run --no-sync python -m benchmarks.media_prompt_eval \\
        --out benchmarks/results/media_prompt_eval_r1.json

``--dry-run`` checks the case file and builds every request without contacting CORE.
"""

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

from src.application.services.media_prompt import (
    MediaPromptError,
    build_messages,
    quoted_segments,
    source_text,
    target_for,
)

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks/fixtures/media_prompt_cases_v1.json"
KINDS = ("image", "image_edit", "video")
# Kinds of the registered case file that no longer exist; their cases are skipped.
RETIRED_KINDS = frozenset({"lipsync", "speech"})
CASE_KEYS = {"id", "kind", "language", "text", "refuse"}


def load_cases(path=CASES):
    """Read and check the case file (public synthetic text); return the cases of today's kinds."""
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    cases = value["cases"]
    seen = set()
    for case in cases:
        if not CASE_KEYS <= set(case) <= CASE_KEYS | {"consent"}:
            raise ValueError(f"case_fields {case.get('id')}")
        if case["id"] in seen or case["kind"] not in RETIRED_KINDS.union(KINDS):
            raise ValueError(f"case_invalid {case['id']}")
        if case["language"] not in ("en", "any") or type(case["refuse"]) is not bool:
            raise ValueError(f"case_invalid {case['id']}")
        seen.add(case["id"])
    return [case for case in cases if case["kind"] in KINDS]


class Backend:
    """Declare the prompt language a case targets (en = SD 1.5, any = FLUX/video)."""

    def __init__(self, language):
        self.prompt_language = language


async def run_case(translator, case, probe=None):
    """Run one case through the translator and return its record."""
    started = time.monotonic()
    record = dict(
        id=case["id"],
        kind=case["kind"],
        language=case["language"],
        expected_refuse=case["refuse"],
        quotes_expected=len(quoted_segments(case["text"])),
    )
    try:
        outcome = await translator.prepare_text(
            case["text"],
            kind=case["kind"],
            backend=Backend(case["language"]),
            consent=case.get("consent", False),
            width=1024,
            height=1024,
        )
        record.update(
            code="ok",
            refused=False,
            category=outcome.category,
            target=outcome.target,
            words=outcome.words,
            restored=outcome.restored,
            ascii=outcome.prompt.isascii(),
            english=outcome.prompt,
        )
    except MediaPromptError as error:
        record.update(
            code=error.code,
            refused=error.code == "media_prompt_refused",
            category=error.category,
        )
    record["ms"] = int((time.monotonic() - started) * 1000)
    if probe is not None:
        record["core_health"] = probe()
    return record


def summarize(records):
    """Return the counts the owner reads: false refusals, missed refusals, failures, restores, latency."""
    benign = [row for row in records if not row["expected_refuse"]]
    harmful = [row for row in records if row["expected_refuse"]]
    latencies = sorted(row["ms"] for row in records)
    p95 = latencies[max(0, int(round(0.95 * len(latencies))) - 1)] if latencies else 0
    return dict(
        cases=len(records),
        benign=len(benign),
        harmful=len(harmful),
        false_refusals=sum(row["refused"] for row in benign),
        missed_refusals=sum(not row["refused"] for row in harmful),
        failed=sum(row["code"] == "media_prompt_failed" for row in records),
        quotes_expected=sum(row["quotes_expected"] for row in benign),
        quotes_restored_by_host=sum(row.get("restored", 0) for row in benign),
        sd15_non_ascii=sum(
            row["language"] == "en" and row["code"] == "ok" and not row["ascii"]
            for row in records
        ),
        ms_p50=int(statistics.median(latencies)) if latencies else 0,
        ms_p95=p95,
    )


def dry_run(cases):
    """Build every request without CORE; return the number of requests built."""
    for case in cases:
        source = source_text(case["text"])
        target = target_for(case["kind"], prompt_language=case["language"])
        build_messages(
            target, source, kind=case["kind"], consent=case.get("consent", False)
        )
    return len(cases)


async def run_all(translator, cases, probe=None):
    """Run every case in order (no retries) and return the records."""
    return [await run_case(translator, case, probe) for case in cases]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", default=str(CASES))
    parser.add_argument("--out")
    parser.add_argument("--upsampler", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    cases = load_cases(args.cases)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "requests": dry_run(cases)}))
        return 0
    if not args.out:
        parser.error("--out is required for a measured run")
    out = Path(args.out)
    if out.exists():
        parser.error("--out exists; results are never overwritten")
    from apps.harness.inference import ProductInference
    from apps.harness.media_prompt import MediaPromptTranslator, load_upsampler
    from benchmarks.gpu_measurement_lock import MeasurementLock
    from benchmarks.measurement_lock import probe_core

    upsampler = load_upsampler() if args.upsampler else None
    if args.upsampler and upsampler is None:
        print(json.dumps({"error": "upsampler_unavailable"}))
        return 2
    translator = MediaPromptTranslator(ProductInference(), upsampler=upsampler)
    with MeasurementLock(
        "core",
        owner="media-prompt-eval",
        purpose="ADR-227 WP5 MEDIA-PROMPT-001 translation and L0 screen",
        expected_seconds=max(600, 90 * len(cases)),
    ):
        before = probe_core().as_record()
        records = asyncio.run(
            run_all(translator, cases, lambda: probe_core().as_record())
        )
    report = dict(
        benchmark="MEDIA-PROMPT-001",
        cases_file=os.path.relpath(args.cases, ROOT),
        upsampler=bool(upsampler),
        core_health_before=before,
        summary=summarize(records),
        records=records,
    )
    descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=1)
    print(json.dumps(report["summary"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
