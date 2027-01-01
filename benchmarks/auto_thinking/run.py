"""Measure whether level Auto may choose the thinking step of Balanced by itself (ADR-250).

Each message gets one closed question: must something be worked out before it can be answered?
The own questions of questions.json say which answer is right. With ``--items`` and ``--answers``
the 64 questions of ADR-250 are asked too, and its stored answers show what Auto would have
given: the Balanced answer where the question said yes, the Fast one where it said no. No
answer is written again, so a run holds CORE for about a minute. Look first that nobody else is
measuring; the stop file is looked at before every request:

    uv run --no-sync python -m benchmarks.auto_thinking.run --stop-file FILE \
        --items thinking_arms_questions.json --answers DIR_OF_OFFICIAL_A
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

from apps.harness.inference import ProductInference
from apps.harness.request_intent import ask

QUESTIONS = Path(__file__).with_name("questions.json")
QUESTION = (
    "Decide how an assistant should answer the user's message. Vietnamese may be typed without "
    "accents. ``reads`` is what the assistant has read for it.\n"
    "work_out: something has to be worked out in several steps first: conditions that must hold "
    "together, a sum with several parts, an order or schedule, a comparison of offers, or "
    "sources that say different things.\n"
    "direct: it can be answered at once: a greeting, a fact, an explanation, a translation, a "
    "rewrite, an idea, or one value that stands in what was read."
)
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string", "enum": ["direct", "work_out"]}},
    "required": ["answer"],
    "additionalProperties": False,
}
# The bar: the wait for every message, how many own questions may go the wrong way, and at least
# half of what thinking on every message won.
MEDIAN_SECONDS = 1.0
SIMPLE_WRONG, HARD_MISSED = 1, 4
SHARE_OF_GAIN = 0.5


class Stopped(Exception):
    """Somebody else needs the model."""


async def decide(inference, text, reads, stop_file):
    """(True for the thinking step, None when nothing usable came, seconds) of one message."""
    if stop_file.exists():
        raise Stopped
    started = time.monotonic()
    data = {"user_message": text, "reads": reads}
    answer = await ask(inference, "thinking", QUESTION, SCHEMA, data)
    seconds = time.monotonic() - started
    return (None if answer is None else answer["answer"] == "work_out"), seconds


def reads_of(item):
    """What the turn of an ADR-250 question had read before its answer."""
    if item["file"] is not None:
        return "a file of the user"
    return "web pages" if item["search_results"] or item["pages"] else "nothing"


def stored(folder):
    """{(arm, repeat, case): (right, seconds)} of the official answers of ADR-250."""
    seconds = {}
    for name in ("official-a1.jsonl", "official-a2.jsonl"):
        for line in (folder / name).read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            seconds[row["arm"], row["repeat"], row["case_id"]] = row["seconds"]
    verdicts = json.loads((folder / "official-a-verdicts.json").read_text("utf-8"))
    return {
        (arm, repeat, case): (right, seconds[arm, repeat, case])
        for arm, repeat, case, right, *_ in verdicts
        if arm in ("fast", "answer-balanced")
    }


def auto_result(chosen, answers):
    """What Auto would have given: right answers beside those of the two levels, and seconds.

    ``even`` is what sending the same share of the messages by chance would have won.
    """
    fast = {key[1:]: value for key, value in answers.items() if key[0] == "fast"}
    thought = {key[1:]: value for key, value in answers.items() if key[0] != "fast"}
    keys = [key for key in fast if key in thought and key[1] in chosen]
    picks = [(thought if chosen[key[1]] else fast)[key] for key in keys]
    low, high = (sum(level[key][0] for key in keys) for level in (fast, thought))
    share = sum(bool(chosen[key[1]]) for key in keys) / max(1, len(keys))
    return {
        "answers": len(keys),
        "fast": low,
        "balanced": high,
        "auto": sum(right for right, _ in picks),
        "even": round(low + share * (high - low), 1),
        "share": round(share, 2),
        "added_seconds": round(
            sum(pick[1] - fast[key][1] for pick, key in zip(picks, keys, strict=True))
            / max(1, len(keys)),
            1,
        ),
    }


def auto_passes(result):
    """Whether the choice is better than chance and keeps half of what thinking won."""
    least = result["fast"] + SHARE_OF_GAIN * (result["balanced"] - result["fast"])
    return result["auto"] >= least and result["auto"] > result["even"]


async def main(argv=None):
    """Ask, print each outcome and the sums; 0 passed, 1 missed the bar, 3 stopped."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--stop-file", type=Path, required=True)
    parser.add_argument("--items", type=Path, help="the 64 questions of ADR-250")
    parser.add_argument("--answers", type=Path, help="folder with its official-a files")
    args = parser.parse_args(argv)
    if (args.items is None) != (args.answers is None):
        parser.error("--items and --answers go together")
    inference, seconds, wrong, chosen = ProductInference(), [], {True: 0, False: 0}, {}
    own = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    items = json.loads(args.items.read_text("utf-8"))["items"] if args.items else []
    try:
        for row in own:
            think, took = await decide(
                inference, row["text"], "nothing", args.stop_file
            )
            seconds.append(took)
            good = bool(think) is row["think"]
            wrong[row["think"]] += not good
            print(row["id"], "ok " if good else "BAD", think, f"{took:.2f}", flush=True)
        for item in items:
            think, took = await decide(
                inference, item["question"], reads_of(item), args.stop_file
            )
            seconds.append(took)
            chosen[item["id"]] = bool(think)
            print(item["id"], think, f"{took:.2f}", flush=True)
    except Stopped:
        print("STOPPED: the stop file is there; no result")
        return 3
    median = statistics.median(seconds)
    passed = (
        median <= MEDIAN_SECONDS
        and wrong[False] <= SIMPLE_WRONG
        and wrong[True] <= HARD_MISSED
    )
    print(f"simple sent to thinking {wrong[False]}, hard missed {wrong[True]}")
    if chosen:
        result = auto_result(chosen, stored(args.answers))
        passed = passed and auto_passes(result)
        print(json.dumps(result))
    print(f"{'PASS' if passed else 'FAIL'} median {median:.2f} s, {sum(seconds):.0f} s")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
