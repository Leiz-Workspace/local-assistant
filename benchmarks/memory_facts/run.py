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
out on. ``many`` goes from the message to the notes for messages that tell many facts: nothing
may be lost, and what belongs together is one memory; ``many_tuned`` as above. ``lists`` does the
same for messages that name several things in a row ("dị ứng: tôm, cua, mực"), ``lists_tuned`` as
above. Every line has to be in the language of its message. ``uses`` looks at
how a note says to use its line: about the line alone, naming whom it is about, with nothing of
what the message asked for. ``answers`` answers a message beside saved memories: what does not
bear on it may not be brought up. ``needs`` asks which of them the message needs, the question
before every answer. ``uses_tuned``, ``answers_tuned`` and ``needs_tuned`` as above. ``recall``
asks the closed question on earlier conversations.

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
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from apps.harness.inference import ProductInference
from benchmarks.context_prefix_cache import parse_frames
from src.application.services import memory_extractor as extractor
from src.application.services import memory_groups as together
from src.application.services import memory_notes as notes
from src.application.services.memory_policy import fold, forget_intent, text_language
from src.application.services.memory_prompt import (
    asked_entries,
    render_memory,
    split_memory,
    without_entries,
)

NOW = datetime(2027, 1, 2, 13, 0, tzinfo=UTC)
MESSAGES = Path(__file__).with_name("messages.json")
# At least so many of the 20 facts saved, and at most so many of the 20 others wrong.
FACTS_SAVED, FACTS_WRONG = 17, 1
# The same for the 18 lasting wishes and the 30 for one answer.
WISHES_SAVED, WISHES_WRONG = 16, 2
CHANGES_RIGHT = 10
# Of the 30 notes, those that hold what the message told and give no reason it did not.
NOTES_RIGHT = 26
# Of the 20 messages that tell many facts, those that came out whole, and the share of all their
# details that is kept.
MANY_RIGHT, MANY_HELD = 14, 0.9
RECALL_FOUND, RECALL_WRONG = 18, 2
# Of the 20 lines and the 20 answers, those right.
USES_RIGHT, ANSWERS_RIGHT = 18, 18
ANSWER_TOKENS = 1200
# Of the 45 messages, those without a memory they need, and those with one they do not.
NEEDS_MISSED, NEEDS_EXTRA = 2, 6


def entry(number, text):
    """One saved entry, as the store keeps it."""
    row = {"id": f"m{number}", "text": text, "kind": extractor.kind_hint(text)}
    return row | {"origin": "auto", "created_at": "2026", "updated_at": "2026"}


async def planned(inference, text, entries=(), groups=None):
    """(The store operations of one message, the drop codes), beside the saved entries.

    What the message tells is left in the list ``groups``, by the thing it is about.
    """
    groups = [] if groups is None else groups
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
        lasting = extractor.lasting_wishes(raw, wishes, parts)
        told = [part for part in told if part not in wishes or part in lasting]
    if not told and not gone and not forget_intent(text):
        return [], []
    told = together.without_orders(told)
    if len(told) > 1:
        raw, _ = await inference.plan(
            together.build_group_messages(text, told),
            schema=together.build_group_schema(told),
            max_output_tokens=together.GROUP_OUTPUT_TOKENS,
        )
        groups += together.grouped(raw, told)
        if "-v" in sys.argv:
            print("   ", raw)
    elif told:
        groups.append(list(told))
    aliases = extractor.aliases_for(extractor.select_entries(entries, text))

    async def ask(messages, schema, tokens):
        raw, _ = await inference.plan(messages, schema=schema, max_output_tokens=tokens)
        return raw

    parsed = await extractor.extract_entries(ask, aliases, "", text, groups)
    parsed = extractor.in_typed_words(parsed, text, told, gone, aliases, groups)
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


def many_result(row, saved):
    """(The details held, all details, whether the message came out right as a whole).

    ``saved`` are (line, note) pairs. Each thing the message tells has to stand in one of them
    with all of its details and, where ``why`` is given, with that reason; ``most`` is the
    highest number of them.
    """
    held, right = 0, bool(row["about"]) <= len(saved) <= row["most"]
    for about in row["about"]:
        best, whole = 0, False
        for line, note in saved:
            if not re.search(about["line"], fold(line)):
                continue
            text = fold(f"{line}\n{note}")
            found = sum(bool(re.search(x, text)) for x in about["has"])
            reason = re.search(r"\*\*(?:Vì sao|Why):\*\* (.*)", note)
            reason = fold(reason[1]) if reason else ""
            clean = not any(re.search(x, text) for x in about.get("lacks", ()))
            clean &= not ("badwhy" in about and re.search(about["badwhy"], reason))
            clean &= "why" not in about or bool(re.search(about["why"], reason or text))
            best = max(best, 1 + found)
            whole |= clean and found == len(about["has"])
        held, right = held + best, right and whole
    return held, sum(1 + len(about["has"]) for about in row["about"]), right


def foreign_lines(message, saved):
    """How many lines are in English for a Vietnamese message, or the other way round."""
    english = message.isascii() and bool(extractor._ENGLISH.search(message))
    wrong = "vi" if english else "en"
    return sum(text_language(line) == wrong for line, _ in saved)


async def measure_many(inference, rows):
    """The same from the message to the notes, for messages that tell many facts."""
    right = held = told = foreign = 0

    async def ask(messages, schema, tokens):
        raw, _ = await inference.plan(messages, schema=schema, max_output_tokens=tokens)
        return raw

    for row in rows:
        saved, groups, text = [], [], row["text"]
        try:
            ops, drops = await planned(inference, text, groups=groups)
            lines = [op["text"] for op in ops]
            for n, op in enumerate(ops):
                message, others, parts = together.note_source(
                    op["text"], lines[:n] + lines[n + 1 :], text, groups
                )
                note = await notes.write_note(
                    ask, op["kind"], op["text"], message, others=others, groups=groups
                )
                note = together.with_lost_parts(op["text"], note, parts)
                saved.append((op["text"], note))
        except Exception as error:
            drops = [getattr(error, "code", type(error).__name__)]
        some, every, good = many_result(row, saved)
        strange = foreign_lines(text, saved)
        good, foreign = good and not strange, foreign + strange
        right, held, told = right + good, held + some, told + every
        print(
            row["id"],
            "ok " if good else "BAD",
            f"{some}/{every}",
            *drops,
            "LANGUAGE" * bool(strange),
        )
        print("   groups:", groups)
        for line, note in saved:
            print("   -", repr(line), "|", repr(note), flush=True)
    passed = right >= MANY_RIGHT and held >= MANY_HELD * told
    line = f"right {right}/{len(rows)} details {held}/{told} wrong language {foreign}"
    return line, passed


def use_result(row, note):
    """Whether a note says how to use its line, for whom, and nothing of the request."""
    found = re.search(r"\*\*(?:Cách áp dụng|How to apply):\*\* (.*)", note)
    text = found[1].casefold() if found else ""
    named = "who" not in row or re.search(row["who"], text)
    return bool(text and named) and not re.search(row["bad"], text)


async def measure_uses(inference, rows):
    """The same for how a note says to use its line."""
    right = 0

    async def ask(messages, schema, tokens):
        raw, _ = await inference.plan(messages, schema=schema, max_output_tokens=tokens)
        return raw

    for row in rows:
        # The last sentence is the request; what stands before it is what the user tells.
        told = re.split(r"(?<=[.!?]) ", row["text"])[:-1]
        try:
            note = await notes.write_note(
                ask,
                extractor.kind_hint(row["line"]),
                row["line"],
                row["text"],
                old=row.get("old", ""),
                groups=[told] if told else [],
            )
        except Exception as error:
            note = type(error).__name__
        good = use_result(row, note)
        right += good
        print(row["id"], "ok " if good else "BAD", repr(note), flush=True)
    return f"right {right}/{len(rows)}", right >= USES_RIGHT


def memory_view(rows):
    """The store's view of these entries, oldest first."""
    entries = [entry(number, row["text"]) | row for number, row in enumerate(rows)]
    return SimpleNamespace(
        entries=tuple(entries), settings={"use_memory": True}, summary={}
    )


async def needed_memory(inference, rows, row):
    """(The memory a message is answered with, the places of the entries left out)."""
    from apps.harness.request_intent import notes_not_needed

    memory = render_memory(memory_view(rows), query=row["text"]).text
    gone = await notes_not_needed(
        inference, row["text"], asked_entries(memory), row.get("before", "")
    )
    return memory, gone


async def measure_needs(inference, rows):
    """The same for the question which memories a message needs."""
    saved = json.loads(MESSAGES.read_text(encoding="utf-8"))["memories"]
    missed = extra = 0
    for row in rows:
        entries = saved[row["memory"]]
        memory, gone = await needed_memory(inference, entries, row)
        shown = split_memory(memory)[1]
        # The body has an order of its own, and a preference always stays.
        place = {
            number: next(n for n, text in enumerate(shown) if entry["text"] in text)
            for number, entry in enumerate(entries)
        }
        lost = [n for n in row["need"] if place[n] in gone]
        more = [
            number
            for number, entry in enumerate(entries)
            if entry["kind"] != "preference"
            and place[number] not in gone
            and number not in row["need"] + row["may"]
        ]
        missed, extra = missed + bool(lost), extra + bool(more)
        good = not lost and not more
        print(row["id"], "ok " if good else "BAD", "missed", lost, "extra", more)
    passed = missed <= NEEDS_MISSED and extra <= NEEDS_EXTRA
    return f"missed {missed} extra {extra} of {len(rows)}", passed


async def measure_answers(inference, rows):
    """The same for what an answer brings up of the saved memories."""
    saved = json.loads(MESSAGES.read_text(encoding="utf-8"))["memories"]
    right = 0
    for row in rows:
        memory, gone = await needed_memory(inference, saved[row["memory"]], row)
        chunks = []
        try:
            async for chunk in inference.inference.stream(
                [{"role": "user", "content": row["text"]}],
                max_tokens=ANSWER_TOKENS,
                product=True,
                preset="fast",
                now=NOW,
                memory=without_entries(memory, gone),
            ):
                chunks.append(chunk)
            _, answer = parse_frames(chunks)
        except Exception as error:
            answer = ""
            print("   ", type(error).__name__)
        text = unicodedata.normalize("NFC", answer).casefold()
        extra = sorted({match[0] for match in re.finditer(row["lacks"], text)})
        missing = "has" in row and not re.search(row["has"], text)
        good = bool(text.strip()) and not extra and not missing
        right += good
        print(row["id"], "ok " if good else "BAD", extra, "MISSING" * missing)
        if not good or "-v" in sys.argv:
            print("   ", repr(answer), flush=True)
    return f"right {right}/{len(rows)}", right >= ANSWERS_RIGHT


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
    choices += ("notes", "notes_tuned", "many", "many_tuned")
    choices += ("uses", "uses_tuned", "answers", "answers_tuned", "needs")
    choices += ("needs_tuned", "lists", "lists_tuned")
    parser.add_argument("what", choices=choices)
    parser.add_argument("--only", help="the ids of some messages, with commas")
    parser.add_argument("-v", action="store_true", help="print the grouping answers")
    parser.add_argument(
        "--share", type=int, choices=(1, 2, 3), help="one third of the set"
    )
    args = parser.parse_args(argv)
    rows = json.loads(MESSAGES.read_text(encoding="utf-8"))[args.what]
    if args.only:
        rows = [row for row in rows if row["id"] in args.only.split(",")]
    if args.share:
        rows = rows[args.share - 1 :: 3]
    inference = Timed()
    measures = {"recall": measure_recall, "changes": measure_changes}
    measures["wishes"] = measure_wishes
    measures["notes"] = measures["notes_tuned"] = measure_notes
    measures["many"] = measures["many_tuned"] = measure_many
    measures["lists"] = measures["lists_tuned"] = measure_many
    measures["uses"] = measures["uses_tuned"] = measure_uses
    measures["answers"] = measures["answers_tuned"] = measure_answers
    measures["needs"] = measures["needs_tuned"] = measure_needs
    measure = measures.get(args.what, measure_facts)
    line, passed = await measure(inference, rows)
    seconds = inference.seconds or [0.0]
    print(
        f"{line} {'PASS' if passed else 'FAIL'} "
        f"median {statistics.median(seconds):.2f} s, total {sum(seconds):.0f} s"
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
