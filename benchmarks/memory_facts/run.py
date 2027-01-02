"""Measure what automatic memory saves, and when Aevra looks at earlier chats (ADR-255).

``facts`` sends each message of messages.json through the extractor's own questions, schemas
and host checks, one request at a time: how many stated facts are saved, and in how many
messages without one something is. ``tuned`` does the same for the messages the wording was
worked out on. ``wishes`` asks for the answer in some language, length or form: for this one
message, which is not saved, or for every later answer, which is; ``wishes_tuned`` are those the
wording was worked out on. ``changes`` sends messages that change, extend or repeat a saved entry, or tell
a fact in the middle of a long message: what has to be in the memory afterwards and what may
not. ``notes`` writes the note behind a saved line (ADR-262): what it has to hold of the message,
and a reason only where the message gives one; ``notes_tuned`` are those the wording was worked
out on. ``recall`` asks the closed question on earlier conversations.

This is a model measurement, not a software test; it holds CORE for about a minute. Look first
that nobody else is measuring:

    uv run --no-sync python -m benchmarks.memory_facts.run facts
"""

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from pathlib import Path

from apps.harness.inference import ProductInference
from src.application.services import memory_extractor as extractor
from src.application.services import memory_notes as notes
from src.application.services.memory_policy import fold, forget_intent

MESSAGES = Path(__file__).with_name("messages.json")
# At least so many of the 20 facts saved, and at most so many of the 20 others wrong.
FACTS_SAVED, FACTS_WRONG = 17, 1
# The same for the 18 lasting wishes and the 30 for one answer.
WISHES_SAVED, WISHES_WRONG = 16, 2
CHANGES_RIGHT = 10
# Of the 30 notes, those that hold what the message told and give no reason it did not.
NOTES_RIGHT = 26
RECALL_FOUND, RECALL_WRONG = 18, 2


def entry(number, text):
    """One saved entry, as the store keeps it."""
    row = {"id": f"m{number}", "text": text, "kind": extractor.kind_hint(text)}
    return row | {"origin": "auto", "created_at": "2026", "updated_at": "2026"}


async def planned(inference, text, entries=()):
    """(The store operations of one message, the drop codes), beside the saved entries."""
    parts = extractor.message_parts(text)
    raw, _ = await inference.plan(
        extractor.build_parts_messages(text, parts),
        schema=extractor.build_parts_schema(parts),
        max_output_tokens=extractor.PARTS_OUTPUT_TOKENS,
    )
    told, gone = extractor.told_parts(raw, parts)
    wishes = extractor.wished_parts(raw, parts)
    if wishes:
        raw, _ = await inference.plan(
            extractor.build_wish_messages(text, wishes),
            schema=extractor.build_wish_schema(wishes),
            max_output_tokens=extractor.PARTS_OUTPUT_TOKENS,
        )
        lasting = extractor.lasting_wishes(raw, wishes)
        told = [part for part in told if part not in wishes or part in lasting]
    if not told and not gone and not forget_intent(text):
        return [], []
    aliases = extractor.aliases_for(extractor.select_entries(entries, text))
    editable = extractor.editable_aliases(aliases)
    raw, _ = await inference.plan(
        extractor.build_extract_messages(aliases, "", text, told),
        schema=extractor.build_extract_schema(editable),
        max_output_tokens=extractor.MAX_OUTPUT_TOKENS,
    )
    parsed = extractor.in_typed_words(
        extractor.parse_extract_output(raw, editable), text, told, gone, aliases
    )
    doubtful = extractor.doubtful_deletes(parsed, aliases, told, gone, (text, ""))
    confirmed = frozenset()
    if doubtful:
        raw, _ = await inference.plan(
            extractor.build_confirm_messages(text, doubtful),
            schema=extractor.build_confirm_schema(doubtful),
            max_output_tokens=extractor.PARTS_OUTPUT_TOKENS,
        )
        confirmed = extractor.confirmed_deletes(raw, doubtful)
    return extractor.plan_operations(
        parsed,
        aliases,
        entries,
        [],
        (text, ""),
        told=told,
        gone=gone,
        confirmed=confirmed,
    )


def after(entries, ops):
    """The texts in the memory once the operations are done."""
    texts = {row["id"]: row["text"] for row in entries}
    for number, op in enumerate(ops):
        if op["op"] == "delete":
            del texts[op["entry_id"]]
        else:
            texts[op.get("entry_id", f"new{number}")] = op["text"]
    return list(texts.values())


def change_result(row, texts):
    """Whether the memory holds every fact of ``has`` and none of ``lacks``."""
    text = fold("\n".join(texts))
    return all(re.search(x, text) for x in row["has"]) and not any(
        re.search(x, text) for x in row.get("lacks", ())
    )


def fact_result(row, texts):
    """Whether one message came out right: its fact saved, or nothing without one."""
    if row["fact"] is None:
        return not texts
    return any(re.search(row["fact"], fold(text)) for text in texts)


async def measure_facts(inference, rows, least=FACTS_SAVED, most=FACTS_WRONG):
    """Print each message's outcome and return the two numbers, and whether they pass."""
    right = {True: 0, False: 0}
    for row in rows:
        try:
            ops, drops = await planned(inference, row["text"])
            texts = [op["text"] for op in ops if op["op"] != "delete"]
        except Exception as error:
            # As in the app: an unusable answer saves nothing.
            texts, drops = [], [getattr(error, "code", type(error).__name__)]
        good = fact_result(row, texts)
        right[row["fact"] is not None] += good
        print(row["id"], "ok " if good else "BAD", texts, ",".join(drops), flush=True)
    others = sum(row["fact"] is None for row in rows)
    saved, wrong = right[True], others - right[False]
    return (
        f"saved {saved}/{len(rows) - others} wrong {wrong}/{others}",
        saved >= least and wrong <= most,
    )


async def measure_wishes(inference, rows):
    """The same for wishes about the answer, with their own bar."""
    return await measure_facts(inference, rows, WISHES_SAVED, WISHES_WRONG)


async def measure_changes(inference, rows):
    """The same for messages about something the memory holds already."""
    right = 0
    for row in rows:
        entries = [entry(n, text) for n, text in enumerate(row["saved"])]
        try:
            ops, drops = await planned(inference, row["text"], entries)
        except Exception as error:
            ops, drops = [], [getattr(error, "code", type(error).__name__)]
        texts = after(entries, ops)
        good = change_result(row, texts)
        right += good
        print(row["id"], "ok " if good else "BAD", texts, ",".join(drops), flush=True)
    return f"right {right}/{len(rows)}", right >= CHANGES_RIGHT


def note_result(row, note):
    """Whether a note holds what it should, and a reason exactly where the message gives one."""
    found, text = re.search(r"\*\*(?:Vì sao|Why):\*\* (.*)", note), fold(note)
    if row["why"] is None:
        reason = found is None
    else:
        reason = found is not None and bool(re.search(row["why"], fold(found[1])))
    alone = not any(re.search(x, text) for x in row.get("lacks", ()))
    return reason and alone and all(re.search(x, text) for x in row["has"])


async def measure_notes(inference, rows):
    """The same for the notes behind saved lines."""
    right, raws = 0, []

    async def ask(messages, schema, tokens):
        raw, _ = await inference.plan(messages, schema=schema, max_output_tokens=tokens)
        raws.append(raw)
        return raw

    for row in rows:
        raws.clear()
        try:
            note = await notes.write_note(
                ask,
                row.get("kind", "about_user"),
                row["line"],
                row["text"],
                others=row.get("others", ()),
            )
        except Exception as error:
            note = ""
            raws.append(type(error).__name__)
        good = note_result(row, note)
        right += good
        print(row["id"], "ok " if good else "BAD", repr(note), flush=True)
        if not good:
            print("    answer:", *raws, flush=True)
    return f"right {right}/{len(rows)}", right >= NOTES_RIGHT


async def measure_recall(inference, rows):
    """The same for the question whether a message needs an earlier conversation."""
    from apps.harness.request_intent import earlier_chat

    found = wrong = 0
    for row in rows:
        answer = await earlier_chat(inference, row["text"])
        found += answer is not None and row["needs"]
        wrong += answer is not None and not row["needs"]
        good = (answer is not None) is row["needs"]
        print(row["id"], "ok " if good else "BAD", answer, flush=True)
    needing = sum(row["needs"] for row in rows)
    return (
        f"found {found}/{needing} wrong {wrong}/{len(rows) - needing}",
        found >= RECALL_FOUND and wrong <= RECALL_WRONG,
    )


class Timed:
    """ProductInference with the seconds of every call."""

    def __init__(self):
        self.inference, self.seconds = ProductInference(), []

    async def plan(self, *args, **options):
        """One structured call, timed."""
        started = time.monotonic()
        try:
            return await self.inference.plan(*args, **options)
        finally:
            self.seconds.append(time.monotonic() - started)


async def main(argv=None):
    """Run one of the measurements; exit code 1 when it misses its bar."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    choices = ("facts", "tuned", "wishes", "wishes_tuned", "changes", "recall")
    choices += ("notes", "notes_tuned")
    parser.add_argument("what", choices=choices)
    args = parser.parse_args(argv)
    rows = json.loads(MESSAGES.read_text(encoding="utf-8"))[args.what]
    inference = Timed()
    measures = {"recall": measure_recall, "changes": measure_changes}
    measures["wishes"] = measure_wishes
    measures["notes"] = measures["notes_tuned"] = measure_notes
    measure = measures.get(args.what, measure_facts)
    line, passed = await measure(inference, rows)
    seconds = inference.seconds
    print(
        f"{line} {'PASS' if passed else 'FAIL'} "
        f"median {statistics.median(seconds):.2f} s, total {sum(seconds):.0f} s"
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
