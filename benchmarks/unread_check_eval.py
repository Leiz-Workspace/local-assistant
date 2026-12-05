"""Measure the unread-link check (ADR-203 §20) on a labeled corpus against the running CORE.

Each item is a user message typing two links; the first was read. The check must answer
"skip" when the user does not want the second link opened and "read" otherwise.

    uv run --no-sync python benchmarks/unread_check_eval.py benchmarks/fixtures/unread-check-heldout-v1.json

Prints counts and writes per-item outcomes to benchmarks/results/ (not committed). This is a
model-behaviour measurement on synthetic messages, not a software test.
"""

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

from apps.harness.inference import ProductInference, UNREAD_CHECK, UNREAD_CHECK_SCHEMA

RESULTS = Path(__file__).parent / "results"


def digest(text):
    """SHA-256 of a text, to tie a result to the exact prompt and grammar measured."""
    return hashlib.sha256(text.encode()).hexdigest()


async def run(path):
    """Ask the check once per item and report false skips, misses and latency."""
    corpus = json.loads(Path(path).read_text())
    history = [
        {"tool": "web.fetch", "args": {"url": corpus["read_url"]}, "state": "completed"}
    ]
    inference = ProductInference()
    rows = []
    for item in corpus["items"]:
        messages = [{"role": "user", "content": item["text"]}]
        started = time.monotonic()
        refused = await inference.unread_refused(messages, history)
        rows.append(
            dict(
                label=item["label"],
                decision="skip" if refused else "read",
                seconds=round(time.monotonic() - started, 3),
                text=item["text"],
            )
        )
    reads = [row for row in rows if row["label"] == "read"]
    skips = [row for row in rows if row["label"] == "skip"]
    false_skip = sum(row["decision"] == "skip" for row in reads)
    missed = sum(row["decision"] == "read" for row in skips)
    seconds = sorted(row["seconds"] for row in rows)
    summary = dict(
        corpus=corpus["name"],
        items=len(rows),
        false_skip=f"{false_skip}/{len(reads)}",
        missed=f"{missed}/{len(skips)}",
        median_seconds=seconds[len(seconds) // 2],
        p95_seconds=seconds[int(len(seconds) * 0.95)],
        prompt_sha256=digest(UNREAD_CHECK),
        schema_sha256=digest(json.dumps(UNREAD_CHECK_SCHEMA, sort_keys=True)),
    )
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"{corpus['name']}-{int(time.time())}.json"
    out.write_text(
        json.dumps(dict(summary=summary, rows=rows), ensure_ascii=False, indent=1)
    )
    print(json.dumps(summary, ensure_ascii=False))
    for row in rows:
        if row["label"] != row["decision"]:
            print(f"  {row['label']} -> {row['decision']} | {row['text']}")


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1]))
