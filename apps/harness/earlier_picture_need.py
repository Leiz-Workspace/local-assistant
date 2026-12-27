"""Ask CORE whether a file request needs a picture sent earlier (ADR-201 §2.3).

An earlier picture may be exactly what the file is about ("Chuyển ảnh thành Excel", a yes to
"tạo file từ ảnh này?") or have nothing to do with it. Word lists failed in both directions in
review, so the model that will write the file answers one closed question first.
"""

import asyncio
import json
import logging

from src.application.services.plan_script import EARLIER_PICTURE, split_earlier_pictures

LOGGER = logging.getLogger(__name__)
NEED_SECONDS = 20
# Enough to know what a picture shows; the plan itself gets the whole text.
SHOWN_CHARS = 1200
REPLY_CHARS = 1500
REQUEST_CHARS = 4000
SCHEMA = {
    "type": "object",
    "properties": {"needs_picture": {"type": "boolean"}},
    "required": ["needs_picture"],
    "additionalProperties": False,
}
QUESTION = (
    "The user sent a picture earlier in this conversation; what it shows is in the evidence. "
    "Now they ask for a file. Decide whether the content of that file has to come from the "
    "picture.\n"
    "needs_picture is true when the request names that picture or the thing it shows as the "
    "source (convert it, export it, describe it, copy its text or table), or when the request "
    "gives no subject of its own, so it can only mean what was just discussed.\n"
    "needs_picture is false when the request states its own subject or supplies its own text, "
    "even if it asks for illustrations, says where pictures go on the page, or uses words such "
    "as photo, invoice or notice in general.\n"
    "When the request says yes, alone or with more wishes for the file, the subject is the "
    "one of the offer in assistant_said_before: true if that offer is about the picture's "
    "content, false if it is about anything else, whatever the picture shows.\n"
    "In Vietnamese without accents, 'anh' may mean a man, not a picture."
)


def need_messages(call, request):
    """Return the one user turn of the question: the last reply, then the user's request."""
    replies = [m["content"] for m in call.messages if m["role"] == "assistant"]
    said = replies[-1][-REPLY_CHARS:] if replies else "(none)"
    data = json.dumps(
        {"assistant_said_before": said, "user_request": request[:REQUEST_CHARS]},
        ensure_ascii=False,
    )
    return [{"role": "user", "content": f"{QUESTION}\n\nConversation data:\n{data}"}]


def shown(picture):
    """Return the start of one encoded picture, cut on a character boundary."""
    text = picture.decode("utf-8", "replace")
    return text[: len(EARLIER_PICTURE) + SHOWN_CHARS].encode("utf-8")


async def keep_needed_pictures(inference, call, request):
    """Take the earlier pictures out of ``call.evidence`` unless this file needs them.

    Nothing is asked without an earlier picture. A failed question counts as no: a file that
    lacks the picture is corrected by one more message, a leaked one is not noticed.
    """
    own, pictures = split_earlier_pictures(call.evidence or ())
    if not pictures:
        return
    outcome = "failed"
    try:
        async with asyncio.timeout(NEED_SECONDS):
            raw, _ = await inference.plan(
                need_messages(call, request),
                schema=SCHEMA,
                evidence=tuple(shown(item) for item in pictures),
            )
        answer = json.loads(raw)
        if isinstance(answer, dict) and answer.get("needs_picture") is True:
            outcome = "used"
        else:
            outcome = "left_out"
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning(
            "earlier_picture_question_failed tool_call_id=%s type=%s",
            call.identifier,
            type(error).__name__,
        )
    if outcome != "used":
        call.evidence = tuple(own)
    LOGGER.info(
        "earlier_picture_question tool_call_id=%s count=%d outcome=%s",
        call.identifier,
        len(pictures),
        outcome,
    )
