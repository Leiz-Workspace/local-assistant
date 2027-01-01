"""Ask CORE whether a file request needs a picture or a file sent earlier (ADR-201 §2.3).

An earlier picture may be exactly what the file is about ("Chuyển ảnh thành Excel", a yes to
"tạo file từ ảnh này?") or have nothing to do with it. Word lists failed in both directions in
review, so the model that will write the file answers one closed question first. The files of
earlier messages (ADR-252) are asked about in that same question.
"""

import asyncio
import json
import logging

from apps.harness.core_pool import working
from src.application.services.created_files import named_files
from src.application.services.earlier_files import (
    label_names,
    parse,
    previews,
    split_earlier_files,
)
from src.application.services.plan_script import EARLIER_PICTURE, split_earlier_pictures

LOGGER = logging.getLogger(__name__)
NEED_SECONDS = 20
# Enough to know what a picture shows; the plan itself gets the whole text.
SHOWN_CHARS = 1200
SHOWN_FILE_BYTES = 500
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


def closed_answers(names):
    """The response schema of the question: one yes or no for each name."""
    return {
        "type": "object",
        "properties": {name: {"type": "boolean"} for name in names},
        "required": list(names),
        "additionalProperties": False,
    }


FILES_QUESTION = (
    "The user attached files in earlier messages of this conversation; the evidence names them "
    "and shows how each one starts. Now they ask for a new file. Decide whether the content of "
    "that new file has to come from those earlier files.\n"
    "needs_files is true when the request names one of them or the thing it holds as a source "
    "(summarise it, convert it, compare with it, take its figures, names or text), or when the "
    "request gives no subject of its own, so it can only mean what was just discussed.\n"
    "needs_files is false when the request states its own subject or supplies its own text or "
    "its own new attachment and does not refer to an earlier file, even if the subjects look "
    "alike or it uses words such as file, report or table in general.\n"
    "When the request says yes, alone or with more wishes for the file, the subject is the "
    "one of the offer in assistant_said_before: true if that offer is about what an earlier "
    "file holds, false if it is about anything else."
)
BOTH = (
    "\n\nThe user also sent a picture earlier; what it shows is in the evidence too. Answer "
    "needs_picture for that picture by the same rules."
)


def need_messages(call, request, question=QUESTION):
    """Return the one user turn of the question: the last reply, then the user's request."""
    replies = [m["content"] for m in call.messages if m["role"] == "assistant"]
    said = replies[-1][-REPLY_CHARS:] if replies else "(none)"
    data = json.dumps(
        {"assistant_said_before": said, "user_request": request[:REQUEST_CHARS]},
        ensure_ascii=False,
    )
    return [{"role": "user", "content": f"{question}\n\nConversation data:\n{data}"}]


def shown(picture):
    """Return the start of one encoded picture, cut on a character boundary."""
    text = picture.decode("utf-8", "replace")
    return text[: len(EARLIER_PICTURE) + SHOWN_CHARS].encode("utf-8")


async def keep_needed_pictures(inference, call, request):
    """Take the earlier pictures and files out of ``call.evidence`` unless this file needs them.

    Nothing is asked without either, and one question covers both. A failed question counts as
    no: a file that lacks them is corrected by one more message, a leaked one is not noticed.
    Files the request names stay all the same: without them the new file would be made up.
    """
    rest, files = split_earlier_files(call.evidence or ())
    own, pictures = split_earlier_pictures(rest)
    if not pictures and not files:
        return
    question, schema = QUESTION, SCHEMA
    shows = [shown(item) for item in pictures]
    if files:
        question = FILES_QUESTION + (BOTH if pictures else "")
        names = ("needs_picture", "needs_files") if pictures else ("needs_files",)
        schema = closed_answers(names)
        shows += [previews(item, SHOWN_FILE_BYTES) for item in files]
    answer, failed = {}, True
    try:
        async with working(NEED_SECONDS):
            raw, _ = await inference.plan(
                need_messages(call, request, question),
                schema=schema,
                evidence=tuple(shows),
            )
        answer = json.loads(raw)
        failed = False
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning(
            "earlier_picture_question_failed tool_call_id=%s type=%s",
            call.identifier,
            type(error).__name__,
        )

    def used(name):
        """Whether CORE said yes to one name."""
        return isinstance(answer, dict) and answer.get(name) is True

    kept_pictures = pictures if used("needs_picture") else []
    kept_files = files if used("needs_files") else []
    if failed and any(
        named_files(request, label_names(part.label))
        for item in files
        for part in parse(item)
    ):
        kept_files = files
    if len(kept_pictures) < len(pictures) or len(kept_files) < len(files):
        call.evidence = (*own, *kept_pictures, *kept_files)
    for what, items, kept in (
        ("picture", pictures, kept_pictures),
        ("files", files, kept_files),
    ):
        if items:
            LOGGER.info(
                "earlier_%s_question tool_call_id=%s count=%d outcome=%s",
                what,
                call.identifier,
                len(items),
                "used" if kept else "failed" if failed else "left_out",
            )
