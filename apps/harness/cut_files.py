"""Files of a turn the model saw only the start of: is the rest needed, and what is searched?

A 218 KB log was in the prompt by its start only, and the answer called one of its errors "the
only one in the whole log" (measured 2026-12-31). Whether an answer needs the rest is no matter
of words, so CORE answers closed questions (ADR-252 §2.6): which files the message is about and
whether the rest of a cut one matters, then the words the host looks for in it, and last which
of the two answers the user gets.
"""

import logging
import re
from dataclasses import dataclass

from apps.harness import request_intent
from src.application.services.context_files import is_cut, is_file, kept_id
from src.application.services.created_files import name_share
from src.application.services.earlier_files import (
    is_earlier_files,
    label_name,
    parse,
    shown_parts,
    start_of,
)
from src.application.services.output_naming import name_tokens, split_suffix

LOGGER = logging.getLogger(__name__)
START_BYTES = 300
# How the lines the host writes above the content of a PDF or an Office file begin.
HOST_LINES = "Nội dung trích tự động từ "
WORDS_START_BYTES = 1500
DRAFT_CHARS = 1500
# Two lists of one file share their beginning and differ in how far they go.
ANSWER_CHARS = 4000
NAME_CHARS = 120
# The loop runs at most three calls in one step.
MAX_SEARCHED = 3
MAX_WORDS = 4
WORD_CHARS = 60
KINDS = {
    "not_used": "the message is not about this file, and the draft takes nothing from it",
    "start_is_enough": "what is asked stands in the start of the file alone and nothing later "
    "can change it, such as its title, its first lines, what kind of file it is or in a few "
    "words what it is about",
    "rest_needed": "the message is about this file and its rest can change or complete the "
    "answer: every, all, any or no such thing in it, how many, a total, the last, the largest, "
    "the only one, a summary of all it says, or something its start does not hold",
}
QUESTION = (
    "An assistant holds the files below and wrote the draft. Of a file whose entry has a start "
    "it saw only that start and some more; it saw the other files whole. A short message goes "
    "on with the one before it. An empty draft means that the answer is not written yet.\n"
    "about: the files the user's message asks about, by the name, the kind or the content it "
    "speaks of. Empty when it asks about none of them.\n"
    "Then for each file with a start choose what holds for the user's message.\n"
    + "\n".join(f"{kind}: {meaning}." for kind, meaning in KINDS.items())
)
WORDS_QUESTION = (
    "A user asks an assistant about files of which it saw only the start. The host now looks "
    "for words in the whole files and shows the lines that hold one of them. For each file give "
    f"up to {MAX_WORDS} words or short phrases that stand in the lines the answer needs, as the "
    "file itself writes them: its start shows its language, its accents and its codes. Plain "
    "text only, no patterns with signs of their own. Leave out a word that stands in nearly "
    "every line, and words of the question that the file would not use. Give none when no word "
    "can lead to the answer, such as for a summary of the whole file or the number of its lines."
)
CHOICES = {
    "first": "the second answer is about something else than the message asks, does not answer "
    "it, leaves out files the message asks about, or gives nothing of use that the first lacks",
    "second": "the second answer tells what the message asks, and corrects or completes the first",
}
CHOICE_QUESTION = (
    "Two answers to one message of a user. The second was written after a search in the whole "
    "file; the first saw only its start. Choose the one the user should get. Where both answer "
    "the message and differ on a fact, the second is right. files_asked_about are the files the "
    "message is about, which an answer may also call by their kind or content.\n"
    + "\n".join(f"{kind}: {meaning}." for kind, meaning in CHOICES.items())
)
CHOICE_SCHEMA = {
    "type": "object",
    "properties": {"better": {"type": "string", "enum": list(CHOICES)}},
    "required": ["better"],
    "additionalProperties": False,
}


# The lines and sentences of an answer, and the clauses in them.
STATEMENT = re.compile(r"[\n;]|(?<=[.!?])\s")
CLAUSE = re.compile(rf"{STATEMENT.pattern}|,\s")


@dataclass(frozen=True)
class TurnFile:
    """One file: where it stands ("own" or "earlier", index), how to open it, and whether the
    step held only a part of it."""

    place: tuple
    name: str
    file_id: str | None
    start: str = ""
    cut: bool = True


def content_of(text):
    """The text without the host's lines above it, when these would hide it from a question.

    A half-read scan opens with the pages that are missing: longer than START_BYTES.
    """
    head, _, content = text.partition("\n\n")
    if (
        not text.startswith(HOST_LINES)
        or len(head.encode("utf-8")) < START_BYTES
        or not content.strip()
    ):
        return text
    return content


def turn_files(evidence, report=None):
    """The files of ``evidence`` (with their ids), in order.

    ``report`` is what the step tells of the request it sent; without one the evidence counts.
    """
    report = report if isinstance(report, dict) else {}
    unread = set(report.get("unread_evidence") or ())
    found = []
    for index, raw in enumerate(evidence or ()):
        if is_earlier_files(raw):
            parts, shown = parse(raw), report.get("earlier_shown") or shown_parts(raw)
            found += [
                TurnFile(
                    ("earlier", place),
                    label_name(item.label),
                    kept_id(item.label),
                    content_of(item.text),
                    part != "all",
                )
                for place, (item, part) in enumerate(zip(parts, shown))
            ]
        elif is_file(raw):
            head, _, text = raw.decode("utf-8", "replace").partition("\n\n")
            name = head.partition(": ")[2]
            identifier = kept_id(head)
            if identifier:
                name = name.removesuffix(f" (file_id={identifier})")
            cut = index in unread or is_cut(raw)
            found.append(
                TurnFile(("own", index), name, identifier, content_of(text), cut)
            )
    return found


def cut_files(evidence, report=None):
    """The files of ``evidence`` that a step did not hold whole."""
    return [item for item in turn_files(evidence, report) if item.cut]


def keys_of(items, first=1):
    """How a question names these files."""
    return [f"file_{number}" for number in range(first, first + len(items))]


def closed(properties):
    """A schema that asks for every one of ``properties`` and nothing else."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


class CutFileCheck:
    """What the turn's message and draft need of the cut files; each file is asked about once."""

    def __init__(self, inference, evidence, message, before=""):
        self.inference, self.evidence = inference, tuple(evidence or ())
        self.message, self.before = message, before
        self.needs = {}
        self.report = None
        # The places of the files the message is about, as CORE said, and of those searched.
        self.about, self.sought = set(), set()

    async def judge(self, draft, report=None):
        """Ask about the files no answer was given on yet; a failed question gives None.

        The question names every file of the turn: asked about a log alone, CORE took a
        question on a contract for one on the log (measured 2026-12-31).
        """
        self.report = report if report is not None else self.report
        files = turn_files(self.evidence, self.report)
        cut = [item for item in files if item.cut]
        asked = [item for item in cut if item.place not in self.needs]
        if asked:
            others = [item for item in files if item not in asked]
            keys, more = keys_of(asked), keys_of(others, len(asked) + 1)
            data = {
                **self.told(),
                "draft": draft.strip()[:DRAFT_CHARS],
                "files": {
                    **{
                        key: {
                            "name": item.name[:NAME_CHARS],
                            "start": start_of(item.start, START_BYTES),
                        }
                        for key, item in zip(keys, asked)
                    },
                    **{
                        key: {"name": item.name[:NAME_CHARS]}
                        for key, item in zip(more, others)
                    },
                },
            }
            names = {"type": "string", "enum": [*keys, *more]}
            kind = {"type": "string", "enum": list(KINDS)}
            schema = closed(
                {
                    "about": {
                        "type": "array",
                        "items": names,
                        "maxItems": len(names["enum"]),
                    },
                    **{key: kind for key in keys},
                }
            )
            answer = await request_intent.ask(
                self.inference, "cut_files", QUESTION, schema, data
            )
            enough = [
                key for key in keys if (answer or {}).get(key) == "start_is_enough"
            ]
            if enough and data["draft"]:
                # A draft that calls what it found "the only one" talks CORE into this kind:
                # 4 of 57 questions, and none when it is asked again without the draft. It
                # searches 8 more in vain (measured 2026-12-31).
                again = await request_intent.ask(
                    self.inference, "cut_files", QUESTION, schema, {**data, "draft": ""}
                )
                for key in enough:
                    if (again or {}).get(key) == "rest_needed" and key in (
                        again.get("about") or ()
                    ):
                        answer[key] = "rest_needed"
                        answer["about"] = [*(answer.get("about") or ()), key]
            about = (answer or {}).get("about") or ()
            named = dict(zip([*keys, *more], [*asked, *others]))
            self.about |= {named[key].place for key in about if key in named}
            for key, item in zip(keys, asked):
                kind = (answer or {}).get(key)
                if kind == "rest_needed" and about and key not in about:
                    kind = "not_used"
                self.needs[item.place] = kind if kind in KINDS else None
            LOGGER.info(
                "cut_files_judged files=%d rest_needed=%d not_used=%d failed=%s",
                len(asked),
                sum(self.needs[item.place] == "rest_needed" for item in asked),
                sum(self.needs[item.place] == "not_used" for item in asked),
                answer is None,
            )
        return cut

    def told(self):
        """The user's words, as every question here gives them."""
        return {
            "message_before": request_intent.both_ends(self.before),
            "user_message": request_intent.both_ends(self.message),
        }

    async def to_search(self, draft, report, searched=()):
        """The (name, file id, pattern) to look for in the kept files the answer needs more of.

        A file in ``searched`` needs none. Empty when CORE knows no word that could lead to the
        answer.
        """
        wanted = [
            item
            for item in await self.judge(draft, report)
            if item.file_id
            and item.file_id not in searched
            and self.needs.get(item.place) == "rest_needed"
        ][:MAX_SEARCHED]
        if not wanted:
            return []
        keys = keys_of(wanted)
        words = {
            "type": "array",
            "items": {"type": "string", "maxLength": WORD_CHARS},
            "maxItems": MAX_WORDS,
        }
        data = {
            **self.told(),
            "answer_so_far": draft.strip()[:DRAFT_CHARS],
            "files": {
                key: {
                    "name": item.name[:NAME_CHARS],
                    "start": start_of(item.start, WORDS_START_BYTES),
                }
                for key, item in zip(keys, wanted)
            },
        }
        answer = await request_intent.ask(
            self.inference,
            "file_words",
            WORDS_QUESTION,
            closed({key: words for key in keys}),
            data,
        )
        found = []
        for key, item in zip(keys, wanted):
            given = [
                word.strip()
                for text in (answer or {}).get(key) or ()
                for word in text.split("|")
            ]
            if words := [word for word in dict.fromkeys(given) if word]:
                found.append((item.name, item.file_id, "|".join(words)))
                self.sought.add(item.place)
        LOGGER.info(
            "cut_files_words files=%d to_search=%d failed=%s",
            len(wanted),
            len(found),
            answer is None,
        )
        return found

    def beside(self, draft):
        """The files besides those searched that the message or the draft speaks of."""
        return [
            item
            for item in turn_files(self.evidence, self.report)
            if item.place not in self.sought
            and (item.place in self.about or name_share(draft, item.name) == 1)
        ]

    def asked_about(self):
        """The names of the files the message is about."""
        files = turn_files(self.evidence, self.report)
        return [item.name for item in files if item.place in self.about]

    def leaves_out(self, draft, answer):
        """Whether ``answer`` surely lacks files the message is about and the draft names.

        It does not name them all, and it has fewer statements than half the files, or it names
        one and has fewer clauses than files: any other may stand there in words of its own
        ("hợp đồng" for contract.docx). Words of a name that other files share say nothing.
        """
        names = [name for name in self.asked_about() if name_share(draft, name) == 1]
        words = [set(name_tokens(split_suffix(name)[0])) for name in names]
        said = set(name_tokens(answer))
        named = [
            bool((own - set().union(*words[:at], *words[at + 1 :]) or own) & said)
            for at, own in enumerate(words)
        ]
        statements, clauses = (
            sum(bool(re.search(r"\w", part)) for part in parts.split(answer))
            for parts in (STATEMENT, CLAUSE)
        )
        return not all(named) and (
            2 * statements < len(names) or (any(named) and clauses < len(names))
        )

    async def keeps_draft(self, draft, answer):
        """Whether the draft answers the message better than the text written after the search.

        Without an answer the later text stands: it had the lines of the whole file. One that
        leaves out files of the message, which the draft named, never does.
        """
        if self.leaves_out(draft, answer):
            LOGGER.info("cut_files_answer better=first reason=files_left_out")
            return True
        first, second = (
            request_intent.both_ends(text.strip(), ANSWER_CHARS)
            for text in (draft, answer)
        )
        if first == second:
            return False
        data = {
            **self.told(),
            "files_asked_about": [name[:NAME_CHARS] for name in self.asked_about()],
            "first_answer": first,
            "second_answer": second,
        }
        said = await request_intent.ask(
            self.inference, "file_answer", CHOICE_QUESTION, CHOICE_SCHEMA, data
        )
        LOGGER.info("cut_files_answer better=%s", (said or {}).get("better", "-"))
        return (said or {}).get("better") == "first"

    def unused(self):
        """The places in the evidence of the turn's own files the message is not about."""
        return frozenset(
            index
            for (kind, index), need in self.needs.items()
            if kind == "own" and need == "not_used"
        )

    def told_for(self, searched):
        """The places of the cut files the answer rests on without a search of the whole file.

        A failed question counts as used: an answer from a part never goes out unmarked.
        """
        return frozenset(
            item.place
            for item in cut_files(self.evidence, self.report)
            if item.file_id not in searched and self.needs.get(item.place) != "not_used"
        )
