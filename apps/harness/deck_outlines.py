"""Pick the outline of a new slide deck with one closed question to CORE (ADR-242)."""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field

from apps.harness.core_pool import working
from src.application.services import deck_outlines, plan_review, template_catalog
from src.application.services.file_claim_guard import fold

LOGGER = logging.getLogger(__name__)
SECONDS = 30
NONE = "khong"
TASK = (
    "Host task: choose how a slide deck is built up. Reply with one JSON object.\n"
    "about: what the deck is about, who will watch it and what they should do or know "
    "afterwards, in at most 20 words.\n"
    "outline: the kind of deck of the list whose purpose is the user's purpose, or "
    f'"{NONE}" when none of them is. Go by what the deck is about and for, not by single words.\n'
    "user_parts: the parts or slides of the deck when the user lists them (“slide 1 …, slide 2 "
    "…”, “gồm các phần: …”) or gives a finished text to put on slides as it is, each copied "
    "exactly from the user's words; an empty list when the user only names a topic, a number "
    "of slides, facts or figures.\n"
    "sample_figures: true only when the user's words allow figures that are not real, such as "
    "“số liệu giả định” or “số minh họa”; false when they say nothing of it.\n"
)


GIVEN_TASK = (
    "Host task: a slide deck is planned. Each part below needs facts only the user can know. "
    "Reply with one JSON object: for each part copy the words of the user that give its facts, "
    "exactly as they are written, at most 25 words. Give an empty string when the user's words "
    "hold no fact of that part: the topic of the deck, its name or its length is no fact, and "
    "facts of another part do not count.\n"
)
WHOSE_TASK = (
    "Host task: a slide deck will be made for the request below. Reply with one JSON object.\n"
    "whose: “public” when the deck is about something known to everybody that exists apart "
    "from the user (a place, a famous person, history, nature, a custom, a subject of study); "
    "“own_self” when it is about the person who asks; “own_group” when it is about the user's "
    "own shop, company, school, class, club, project, product, tour, service, event or plan, "
    "also when the request gives a price, a date or a result of it.\n"
)
WHOSE = ("public", "own_self", "own_group")
SOURCE_CHARS = 9000


@dataclass(frozen=True)
class Choice:
    """How a deck is built up: the outline, if any, and what the user gave for it."""

    outline: dict | None = None
    # Whether figures may be made up.
    sample: bool = False
    # The numbers of the slides the user gave nothing for.
    empty: frozenset = field(default_factory=frozenset)
    note: str = ""
    # The deck is about something everybody knows, not about the user.
    public: bool = False


def words(text):
    """The words of a text without accents, for comparing."""
    return re.findall(r"[a-z0-9]+", fold(text))


def quoted(quote, source):
    """Whether these words stand in the source: most of them, for a slip in copying."""
    asked = words(quote)
    held = set(words(source))
    return bool(asked) and sum(word in held for word in asked) >= 0.8 * len(asked)


async def empty_parts(inference, outline, source, now):
    """The numbers of the slides that need facts the user did not give."""
    own = deck_outlines.own_slides(outline)
    if not own:
        return frozenset()
    listed = "\n".join(
        f"p{number}: {slide['title']}, {slide['say']}" for number, slide in own.items()
    )
    text = {"type": "string", "maxLength": 160}
    shape = {
        "type": "object",
        "additionalProperties": False,
        "required": [f"p{number}" for number in own],
        "properties": {f"p{number}": text for number in own},
    }
    task = (
        f"{GIVEN_TASK}\nParts:\n{listed}\n\nThe user's words: “{source[:SOURCE_CHARS]}”"
    )
    try:
        async with working(SECONDS):
            raw, _ = await inference.plan(
                [dict(role="user", content=task)], schema=shape, now=now
            )
        answer = {**dict.fromkeys(shape["required"], ""), **json.loads(raw)}
    except asyncio.CancelledError:
        raise
    except Exception as error:
        # The planner is still told what only the user knows, as before this question.
        LOGGER.warning("deck_parts_failed error=%s", type(error).__name__)
        return frozenset()
    return frozenset(
        number for number in own if not quoted(answer[f"p{number}"], source)
    )


def listed_parts(parts, request):
    """How many parts of the deck the user really wrote down.

    The model also lists slides it thought of itself, and cuts a line of figures into parts
    (measured 2026-12-29: 7 and 2 of 34 requests). Neither is an outline of the user.
    """
    written = fold(request)
    return sum(
        fold(part) in written and len(re.findall(r"\d[\d.,]*", part)) < 2
        for part in set(parts)
        if fold(part)
    )


def question(outlines, request):
    """The message CORE reads: the kinds of decks and the user's words."""
    listed = "\n".join(
        f"- {key}: {item['name']}; {item['use']}" for key, item in outlines.items()
    )
    return f"{TASK}\nKinds of decks:\n{listed}\n\nThe user's words: “{request[:2500]}”"


def schema(outlines):
    """Only outlines of the library can be answered."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["about", "outline", "user_parts", "sample_figures"],
        "properties": {
            "about": {"type": "string", "maxLength": 200},
            "outline": {"enum": [NONE, *outlines]},
            "user_parts": {
                "type": "array",
                "items": {"type": "string", "maxLength": 80},
                "maxItems": 6,
            },
            "sample_figures": {"type": "boolean"},
        },
    }


def lives_on_user(outline):
    """Whether more than one slide in five needs facts only the user knows."""
    return 5 * len(deck_outlines.own_slides(outline)) > len(outline["slides"])


async def for_public_subject(inference, outlines, key, request, now):
    """The outline to use when the picked one asks for the user's own facts, and whether the
    subject is one everybody knows.

    A deck on the old town of Hội An was built as "Giới thiệu bản thân", with "Quê quán: ……"
    (2026-12-30), and the dishes of Bến Thành market were emptied as facts of the user in
    "Giới thiệu sản phẩm". A subject everybody knows is picked again among the outlines that do not
    live on facts of the user; the first pick stays when CORE does not answer.
    """
    if key not in outlines or not lives_on_user(outlines[key]):
        return key, False
    shape = {
        "type": "object",
        "additionalProperties": False,
        "required": ["whose"],
        "properties": {"whose": {"enum": list(WHOSE)}},
    }
    task = f"{WHOSE_TASK}\nThe user's words: “{request[:2500]}”"
    known = {name: one for name, one in outlines.items() if not lives_on_user(one)}
    try:
        async with working(SECONDS):
            raw, _ = await inference.plan(
                [dict(role="user", content=task)], schema=shape, now=now
            )
            if not known or json.loads(raw)["whose"] != "public":
                return key, False
            raw, _ = await inference.plan(
                [dict(role="user", content=question(known, request))],
                schema=schema(known),
                now=now,
            )
        return json.loads(raw)["outline"], True
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning("deck_subject_failed error=%s", type(error).__name__)
        return key, False


async def chosen_outline(tools, call, request, source=""):
    """The ``Choice`` for a deck; ``source`` is every text its facts may come from.

    A deck never fails over its outline: when CORE does not answer, it is planned without one.
    """
    service = getattr(tools.app.state, "product_harness", None)
    inference = getattr(service, "inference", None)
    try:
        outlines = template_catalog.usable("outline")
        if not outlines:
            return Choice()
        message = dict(role="user", content=question(outlines, request))
        async with working(SECONDS):
            raw, _ = await inference.plan(
                [message], schema=schema(outlines), now=tools.clock()
            )
        answer = json.loads(raw)
        own, public = listed_parts(answer["user_parts"], request) > 1, False
        if not own and answer["sample_figures"] is not True:
            answer["outline"], public = await for_public_subject(
                inference, outlines, answer["outline"], request, tools.clock()
            )
        outline = None if own else outlines.get(answer["outline"])
        sample, empty = answer["sample_figures"] is True, frozenset()
        if outline and not sample:
            empty = await empty_parts(
                inference, outline, source or request, tools.clock()
            )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning(
            "deck_outline_failed tool_call_id=%s error=%s",
            call.identifier,
            type(error).__name__,
        )
        return Choice()
    LOGGER.info(
        "deck_outline tool_call_id=%s outline=%s own_parts=%s sample=%s empty=%s",
        call.identifier,
        answer["outline"],
        own,
        sample,
        sorted(empty),
    )
    if outline is None:
        return Choice(sample=sample, public=public)
    note = deck_outlines.note(outline, plan_review.slide_count(request), empty)
    return Choice(outline, sample, empty, note, public)
