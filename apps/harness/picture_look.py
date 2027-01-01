"""Look at an attached picture again when its text cannot answer the question (ADR-201 §2.3).

The chat model reads a transcription and a short description made when the picture was attached,
so a question about a detail neither of them holds could not be answered. Before such a turn CORE
answers one closed question: which pictures have to be seen again, and what to ask about them. The
kept original is then read with that one question, and the reply joins the picture's text for this
turn only. Any failure leaves the turn exactly as it was.
"""

import asyncio
import base64
import json
import logging
import re
import time
import unicodedata

from apps.api.core.model_config import get_model_profile
from apps.api.services.files import file_io
from apps.harness import core_pool
from src.application.ports.vision_chat import NormalizedImage
from src.application.services.ocr_contract import OCR_VERSION
from src.application.services.plan_script import LOOK_LABEL
from src.application.services.vision_chat_policy import (
    bounded_text,
    digest,
    strict_json,
)
from src.infrastructure.inference.core_vision_chat import CoreVisionChatAdapter
from src.infrastructure.page_ocr import MAX_WORKER_SOURCE_BYTES, prepare_page

LOGGER = logging.getLogger(__name__)
PICTURE_SUFFIXES = frozenset({"png", "jpg", "jpeg", "webp"})
MAX_PICTURES = 4
MAX_LOOKS = 2
DECISION_SECONDS = 15
# One question and one quote; the shared memory of CORE is booked for all of it.
DECISION_TOKENS = 1024
# For all pictures of one turn; one look takes 1 to 3 s on CORE.
LOOK_SECONDS = 30
SHOWN_CHARS = 6000
REPLY_CHARS = 1500
REQUEST_CHARS = 2000
QUESTION_CHARS = 300
STATED_CHARS = 200
ABOUT = "picture_question"
# The added text also takes context tokens; near the limit it could push the picture out.
ANSWER_CHARS = 800
QUESTION = (
    "The evidence holds what is known about the pictures the user attached: a short description "
    "and the text written in them. Fill in the fields about the user's latest request.\n"
    "kind: picture_question when the user asks about something seen in an attached picture (its "
    "objects, their number, color, material, position, whether something is there, the "
    "background, a check of what was said before). written_text when the answer is read or "
    "worked out from the words, numbers or tables written in the picture: who, when, how much, "
    "a sum, the largest or the most expensive one. make_or_change when the user wants a file, "
    "an export, a new picture or a change to a picture. other for everything else: general "
    "knowledge about a kind of thing, arithmetic, small talk.\n"
    "pictures: the numbers of the pictures the request is about; Picture 1 was attached first.\n"
    "question: what is asked, as one complete Vietnamese question with full diacritics that "
    "names the thing meant and is understandable without this conversation. When the user says or "
    "doubts that something is there, ask only whether it is there; never ask about the user or "
    "about what was said.\n"
    "stated: the words of the evidence that directly answer that question, copied exactly, with "
    "the very thing asked about among them (asked for the color of the wheels, the color of the "
    "car is no answer). Leave it empty when no words there answer it. Never copy words that are "
    "only related: a thing the evidence does not mention is unknown, not absent, and when a "
    "number of things is asked the words must hold that number."
)
# Fixed policy text for the answer of a turn that looked again. The evidence alone was not
# enough: told "I see a dog", the model agreed although the look had said there is none.
RULE = (
    "\n\nThe user's picture was looked at again just now for the latest message. In the evidence, "
    'the line "Thấy:" is what that look found: answer the question about the picture with it. It '
    "is right even when the longer description does not mention the thing, and even when the user "
    "says otherwise; then say politely what the picture shows, without agreeing, apologising or "
    "thanking. Never describe a thing that neither the line nor the description mentions. Say it "
    "plainly, without remarks about the reading model. This rule is only about what is in the "
    "picture: still call the tools and do every other part the request needs, in the length the "
    "user asked for; a plain question needs one to three sentences."
)
LOOK = (
    "Look closely and answer in Vietnamese with full diacritics, in 1 to 4 short sentences, only "
    "from what is visible. When asked for a number, name each thing you count and where it is, then "
    "give the number. If the thing asked about is not in the picture, say that it is not there; if it is "
    "too small, dark or blurred to tell, say that. Describe people only by clothing, pose and action; "
    "never say who a person is. Question: "
)


def pictures_of(items):
    """Return (index, item) of the kept pictures among one turn's attachments."""
    found = []
    for index, item in enumerate(items):
        suffix = item.name.rsplit(".", 1)[-1].lower() if "." in item.name else ""
        if item.file_id is not None and suffix in PICTURE_SUFFIXES:
            found.append((index, item))
    return found[:MAX_PICTURES]


def decision_schema(count):
    """Return the closed answer; what it quotes is checked against the text it had."""
    return {
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": [ABOUT, "written_text", "make_or_change", "other"],
            },
            "pictures": {
                "type": "array",
                "items": {"type": "integer", "enum": list(range(1, count + 1))},
                "maxItems": min(count, MAX_LOOKS),
            },
            "question": {"type": "string", "maxLength": QUESTION_CHARS},
            "stated": {"type": "string", "maxLength": STATED_CHARS},
        },
        "required": ["kind", "pictures", "question", "stated"],
        "additionalProperties": False,
    }


def plain(text):
    """Return the text as lower-case words, so a quote survives punctuation and line breaks."""
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFC", text).lower()))


def is_stated(quote, item):
    """Whether the model's quote really is in this picture's text."""
    words = plain(quote)
    return bool(words) and f" {words} " in f" {plain(item.content)} "


def decision_messages(messages, request):
    """Return the one user turn of the decision: the last reply, then the user's request."""
    replies = [m["content"] for m in messages if m["role"] == "assistant"]
    data = json.dumps(
        {
            "assistant_said_before": replies[-1][-REPLY_CHARS:]
            if replies
            else "(none)",
            "user_request": request[:REQUEST_CHARS],
        },
        ensure_ascii=False,
    )
    return [{"role": "user", "content": f"{QUESTION}\n\nConversation data:\n{data}"}]


def shown(number, item):
    """Return one numbered picture's text for the decision, cut with a visible mark."""
    text = item.content
    if len(text) > SHOWN_CHARS:
        text = text[:SHOWN_CHARS] + "\n[...]"
    return f"Picture {number}: {item.name}\n\n{text}".encode("utf-8")


async def pictures_to_look_at(
    inference, items, messages, request, *, newest_first=False
):
    """Ask CORE which pictures to see again; returns (indexes into ``items``, question).

    The pictures are numbered in the order the user attached them, so "the first picture"
    means the same one on every turn; ``newest_first`` says ``items`` run the other way.
    """
    pictures = pictures_of(items)
    if newest_first:
        pictures.reverse()
    if not pictures or not request.strip():
        return (), ""
    try:
        async with core_pool.working(DECISION_SECONDS):
            raw, _ = await inference.plan(
                decision_messages(messages, request),
                schema=decision_schema(len(pictures)),
                evidence=tuple(
                    shown(number, item) for number, (_, item) in enumerate(pictures, 1)
                ),
                max_output_tokens=DECISION_TOKENS,
            )
        answer = json.loads(raw)
        question = " ".join(bounded_text(answer["question"], 2048, empty=True).split())
        numbers = list(dict.fromkeys(answer["pictures"]))
        if any(type(n) is not int or not 1 <= n <= len(pictures) for n in numbers):
            raise ValueError("pictures")
        # A question about "the pictures" that names none is about the first ones.
        numbers = (numbers or list(range(1, len(pictures) + 1)))[:MAX_LOOKS]
        # The quote answers only for a picture whose own text holds it.
        unknown = [
            n for n in numbers if not is_stated(answer["stated"], pictures[n - 1][1])
        ]
        # Words in a picture that came without a description can only be read by a look.
        untold = any(not pictures[n - 1][1].content.strip() for n in numbers)
        wanted = bool(question) and (
            answer["kind"] == ABOUT or (answer["kind"] == "written_text" and untold)
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning("picture_look_decision_failed type=%s", type(error).__name__)
        return (), ""
    if not wanted:
        unknown = []
    LOGGER.info(
        "picture_look_decided pictures=%d chosen=%d kind=%s",
        len(pictures),
        len(unknown),
        answer["kind"],
    )
    chosen = tuple(pictures[number - 1][0] for number in unknown)
    return chosen, question[:QUESTION_CHARS]


def read_page(store, owner, item):
    """Open the owner's kept original and prepare it in the sandbox."""
    _, source = store.open(owner, item.file_id, "files")
    with source:
        suffix = item.name.rsplit(".", 1)[-1].lower()
        return prepare_page(source, suffix, 1, "vlm", MAX_WORKER_SOURCE_BYTES)


async def look(store, owner, item, question, profile_name, *, transport=None):
    """Return CORE's one-line answer to ``question`` about one kept picture."""
    page = await file_io(read_page, store, owner, item)
    png = base64.b64decode(page["image_base64"], validate=True)
    checksum = digest(png)
    image = NormalizedImage(
        checksum, png, checksum, page["width"], page["height"], OCR_VERSION
    )
    profile = get_model_profile(profile_name)
    adapter = CoreVisionChatAdapter(
        expected_model=profile["model_id"],
        transport=transport,
        profile=profile_name,
        endpoint=profile["base_url"],
    )
    if not await core_pool.room(adapter, core_pool.PICTURE_TOKENS):
        raise TimeoutError("core_room")
    completion = await adapter.complete_image(image=image, question=LOOK + question)
    value = strict_json(completion.content.encode("utf-8"), 65536)
    text = " ".join(bounded_text(value["answer"], 16384).split())
    return text[:ANSWER_CHARS]


async def looked_at(
    store, owner, items, chosen, question, profile_name, limit, *, transport=None
):
    """Return ``items`` with the reply of a second look added to each chosen picture's text.

    ``limit`` is the byte bound of one attachment's text. The caller holds the model admission.
    """
    result = list(items)
    started, left = time.monotonic(), LOOK_SECONDS
    for index in chosen:
        item, outcome = items[index], "failed"
        try:
            async with core_pool.working(left) as clock:
                try:
                    seen = await look(
                        store, owner, item, question, profile_name, transport=transport
                    )
                finally:
                    left = clock.when() - asyncio.get_running_loop().time()
            # After the older text: put before it, 5 of 14 answers missed the look, not 1.
            content = f"{item.content}\n\n{LOOK_LABEL}\nHỏi: {question}\nThấy: {seen}"
            if len(content.encode("utf-8")) <= limit:
                result[index] = item.model_copy(update={"content": content})
                outcome = "used"
            else:
                outcome = "no_room"
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.warning(
                "picture_look_failed code=%s",
                getattr(error, "code", None) or type(error).__name__,
            )
        LOGGER.info(
            "picture_looked_at owner_id=%s file_id=%s outcome=%s ms=%d",
            owner,
            item.file_id,
            outcome,
            (time.monotonic() - started) * 1000,
        )
    return result


def with_rule(turn):
    """Return the turn's composer options with ``RULE`` after the owner's instructions."""
    return {**turn, "instructions": (turn.get("instructions") or "") + RULE}
