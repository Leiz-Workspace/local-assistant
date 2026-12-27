"""Look at an attached picture again when its text cannot answer the question (ADR-201 §2.4).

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
import time

from apps.api.core.model_config import get_model_profile
from apps.api.services.files import file_io
from src.application.ports.vision_chat import NormalizedImage
from src.application.services.ocr_contract import OCR_VERSION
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
# For all pictures of one turn; one look takes 1 to 3 s on CORE.
LOOK_SECONDS = 30
SHOWN_CHARS = 6000
REPLY_CHARS = 1500
REQUEST_CHARS = 2000
QUESTION_CHARS = 300
ANSWER_CHARS = 2000
LOOK_LABEL = (
    "Xem lại chính bức ảnh này cho câu hỏi hiện tại (mô hình thị giác local; nếu khác phần mô tả "
    "thì tin phần này):"
)
QUESTION = (
    "The evidence holds what is known about the pictures the user attached: a short description "
    "and the text written in them. You can also look at the pictures themselves. Decide whether "
    "answering the user's request needs that.\n"
    "Put a picture's number in look_at when the request asks about something visible in it that "
    "the evidence does not state plainly: a color, a number of things, a small object, a "
    "position, a material, whether something is there, what is in the background, or a check of "
    "something said before. What the evidence does not mention is unknown, not absent.\n"
    "Leave look_at empty when the evidence already states the answer, when the request is about "
    "something else than a picture, or when it asks for a new picture or a change to one.\n"
    "question is what to ask about the picture: one complete Vietnamese question with full "
    "diacritics that names the thing meant, understandable without this conversation. It is "
    "empty when look_at is empty."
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
    """Return the closed answer: at most two picture numbers and one question."""
    return {
        "type": "object",
        "properties": {
            "look_at": {
                "type": "array",
                "items": {"type": "integer", "enum": list(range(1, count + 1))},
                "maxItems": min(count, MAX_LOOKS),
            },
            "question": {"type": "string", "maxLength": QUESTION_CHARS},
        },
        "required": ["look_at", "question"],
        "additionalProperties": False,
    }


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


async def pictures_to_look_at(inference, items, messages, request):
    """Ask CORE which pictures to see again; returns (indexes into ``items``, question)."""
    pictures = pictures_of(items)
    if not pictures or not request.strip():
        return (), ""
    try:
        async with asyncio.timeout(DECISION_SECONDS):
            raw, _ = await inference.plan(
                decision_messages(messages, request),
                schema=decision_schema(len(pictures)),
                evidence=tuple(
                    shown(number, item) for number, (_, item) in enumerate(pictures, 1)
                ),
            )
        answer = json.loads(raw)
        question = " ".join(bounded_text(answer["question"], 2048, empty=True).split())
        numbers = dict.fromkeys(answer["look_at"])
        if any(type(n) is not int or not 1 <= n <= len(pictures) for n in numbers):
            raise ValueError("look_at")
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning("picture_look_decision_failed type=%s", type(error).__name__)
        return (), ""
    chosen = tuple(pictures[number - 1][0] for number in numbers)[:MAX_LOOKS]
    if not question:
        chosen = ()
    LOGGER.info(
        "picture_look_decided pictures=%d chosen=%d", len(pictures), len(chosen)
    )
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
    started = time.monotonic()
    for index in chosen:
        item, outcome = items[index], "failed"
        try:
            async with asyncio.timeout(LOOK_SECONDS - (time.monotonic() - started)):
                seen = await look(
                    store, owner, item, question, profile_name, transport=transport
                )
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
