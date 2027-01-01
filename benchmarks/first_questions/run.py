"""Measure the two closed questions before a plain message is answered, apart and as one.

A plain message costs two questions: does it need an earlier conversation (ADR-255 §2.4), and does
it ask about the law or about studies (ADR-246 §9). Each row here is asked both ways: ``apart`` is
what the app does, ``joined`` is one question with one answer object. The joined one is worth
having only when it answers both as well as they are answered now. ``known`` are the messages both
questions were worded on; ``unseen`` were written before the joined wording was tried once.

Result of 2026-12-31: the joined question failed both sets, so the app keeps two. CORE alone took
1.05 s for the two and 0.68 s for the joined one; asked at the same time they end with the slower
one, 0.55 s. The seconds printed here hold the wait for CORE too when others use it.

This is a model measurement, not a software test; it sends about five short requests a message,
one at a time. Look first that nobody else is measuring:

    uv run --no-sync python -m benchmarks.first_questions.run known
"""

import argparse
import asyncio
import functools
import json
import statistics
import sys
import time
from pathlib import Path

from apps.harness import request_intent
from apps.harness.inference import ProductInference
from benchmarks.memory_facts.run import MESSAGES as RECALL_MESSAGES
from benchmarks.memory_facts.run import RECALL_FOUND, RECALL_WRONG

MESSAGES = Path(__file__).with_name("messages.json")
# The two of its 60 messages that ask what the law says.
RECALL_LAW = {"o18", "o23"}
# What the place in CORE holds before the questions of a turn: something else.
BETWEEN = "Trả lời bằng đúng một chữ: xong. " * 40

# The best of four wordings tried on the known messages (2026-12-31).
JOINED_EARLIER = (
    "\nThe assistant also keeps the user's earlier conversations.\n"
    "needs: true only when the message cannot be understood or answered without something this "
    "user said, asked for, decided or got in another, earlier conversation, or asks for a detail "
    "of the user's own life, work, plans or files that only the user could have told: “hôm trước "
    "mình chốt giá bao nhiêu nhỉ”, “làm tiếp cái báo cáo tuần trước”, “họp phụ huynh của con tôi "
    "mấy giờ”, “tuần này mình đã làm những gì với bạn”. False when kind is law or studies, when "
    "anyone could answer, for a new task, and when earlier_message is what the message goes on "
    "with.\n"
    "chat_words: empty when needs is false. Otherwise 2 to 8 words to search those "
    "conversations for, in the language of the message with its accents: names, things, "
    "numbers; add one other word for the main thing. Empty when the user asks for their recent "
    "conversations in general.\n"
    "time_named: the time the message itself names (hôm qua is yesterday, tuần trước is "
    "last_week); no_time for hôm trước, lần trước, hôm nọ and when it names none."
)


def joined_schema(schema):
    """The look-up answer with the fields about an earlier conversation behind it."""
    fields = dict(request_intent.EARLIER_CHAT_SCHEMA["properties"])
    fields = {
        "needs": fields["needs"],
        "chat_words": fields["about"],
        "time_named": fields["time_named"],
    }
    return {
        **schema,
        "properties": {**schema["properties"], **fields},
        "required": [*schema["required"], *fields],
    }


async def joined(inference, text, earlier=""):
    """(needs an earlier conversation, its words, look-up kind, its words) from one question."""
    data = {"user_message": text}
    if earlier:
        data["earlier_message"] = earlier
    question, schema = request_intent.LOOKUP_QUESTION, request_intent.LOOKUP_SCHEMA
    if text.isascii():
        question = request_intent.ACCENTS_FIRST + question
        schema = request_intent.ACCENTS_SCHEMA
    answer = await request_intent.ask(
        inference, "first", question + JOINED_EARLIER, joined_schema(schema), data
    )
    if answer is None:
        return False, "", "no", ""
    looks = answer["kind"] in request_intent.LOOKED_UP and bool(answer["about"].strip())
    # What is looked up is no matter of an earlier conversation.
    needs = answer["needs"] and not looks
    return (
        needs,
        f"{answer['chat_words']} ({answer['time_named']})" if needs else "",
        answer["kind"] if looks else "no",
        f"{answer['wants']} {answer['about']}".strip() if looks else "",
    )


async def apart(inference, text, earlier="", longer=None):
    """The same from the two questions the app asks now, one after the other.

    ``longer`` gets the seconds of the slower one: with free places both could run at once.
    """
    started = time.monotonic()
    chat = await request_intent.earlier_chat(inference, text, earlier)
    between = time.monotonic()
    found = await request_intent.look_up(inference, text, earlier)
    if longer is not None:
        longer.append(max(between - started, time.monotonic() - between))
    return (
        chat is not None,
        f"{chat.about} ({chat.days_back})" if chat else "",
        found.kind if found else "no",
        found.query if found else "",
    )


def known_rows():
    """The messages of both existing sets, each with both right answers."""
    recall = json.loads(RECALL_MESSAGES.read_text(encoding="utf-8"))["recall"]
    looked = json.loads(MESSAGES.read_text(encoding="utf-8"))["lookup"]
    return [
        *(
            {**row, "looks_up": "law" if row["id"] in RECALL_LAW else "no"}
            for row in recall
        ),
        *looked,
    ]


def score(rows, answers):
    """How many earlier conversations were found and wrongly wanted, and right look-ups.

    A message that needs an earlier conversation is never looked up, so its kind counts nothing.
    """
    pairs = list(zip(rows, answers))
    return {
        "found": sum(row["needs"] and got[0] for row, got in pairs),
        "wrong": sum(got[0] and not row["needs"] for row, got in pairs),
        "kinds": sum(
            got[2] == row["looks_up"] for row, got in pairs if not row["needs"]
        ),
    }


def as_good(rows, now, one):
    """Whether the joined question holds the bars of the recall set and loses nothing."""
    recall = [index for index, row in enumerate(rows) if row["id"][0] in "ro"]
    if recall:
        part = score([rows[i] for i in recall], [one[i] for i in recall])
        if part["found"] < RECALL_FOUND or part["wrong"] > RECALL_WRONG:
            return False
    before, after = score(rows, now), score(rows, one)
    return (
        after["found"] >= before["found"]
        and after["wrong"] <= before["wrong"]
        and after["kinds"] >= before["kinds"]
    )


async def measure(inference, rows):
    """Ask every message both ways; print each answer, then the counts and the seconds."""
    answers = {"apart": [], "joined": []}
    seconds = {"apart": [], "joined": [], "both at once at best": []}
    ways = {
        "apart": functools.partial(apart, longer=seconds["both at once at best"]),
        "joined": joined,
    }
    for row in rows:
        for name, way in ways.items():
            await inference.plan(
                [{"role": "user", "content": BETWEEN}],
                schema={"type": "string", "enum": ["xong"]},
                max_output_tokens=16,
            )
            started = time.monotonic()
            got = await way(inference, row["text"], row.get("earlier", ""))
            seconds[name].append(time.monotonic() - started)
            answers[name].append(got)
            good = got[0] is row["needs"]
            good = good and (row["needs"] or got[2] == row["looks_up"])
            print(row["id"], name, "ok " if good else "BAD", got, flush=True)
    for name, given in answers.items():
        print(name, score(rows, given))
    for name, times in seconds.items():
        middle = statistics.median(times)
        print(f"{name}: median {middle:.2f} s, longest {max(times):.2f} s")
    return as_good(rows, answers["apart"], answers["joined"])


async def main(argv=None):
    """Run one of the sets; exit code 1 when the joined question is worse than the two."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("what", choices=("known", "unseen"))
    args = parser.parse_args(argv)
    if args.what == "known":
        rows = known_rows()
    else:
        rows = json.loads(MESSAGES.read_text(encoding="utf-8"))["unseen"]
    passed = await measure(ProductInference(), rows)
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
