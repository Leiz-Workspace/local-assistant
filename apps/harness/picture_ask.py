"""Whether a word such as "tranh" or "hình ảnh" in a request asks for a picture in the file.

Seen on the web page 2026-12-29: a story about three boys who "tranh nhau một suất học bổng" was
taken for a document with pictures, so it missed the writer of stories and got a table. The words
stay a cheap first look; where they can mean something else, CORE says what the user meant.
"""

import asyncio
import json
import logging
import re
import unicodedata

from apps.harness.core_pool import working
from apps.harness.document_tools import wants_image
from apps.harness.tool_time import seconds_left

LOGGER = logging.getLogger(__name__)
SECONDS = 8
LEAST_SECONDS = 3
# Someone who puts a picture somewhere, or a word with no other meaning, needs no question.
CLEAR = re.compile(
    r"\b(?:kèm|chèn|kem|chen)\b(?: \w+){0,3} (?:ảnh|hình|tranh|logo|anh|hinh)\b"
    r"|\bminh (?:họa|hoa)\b",
    re.I,
)
MEANINGS = ("picture_in_the_file", "what_the_text_is_about", "another_word")
TASK = (
    "Host task: a user asked for a file, and the request has a word that often means a picture "
    "(“tranh”, “ảnh”, “hình”, “picture”). Say what it means here. Reply with one JSON object.\n"
    "- word: the word with the words next to it, copied from the request.\n"
    "- meaning: “picture_in_the_file” when the user wants the file to have a picture in it; "
    "“what_the_text_is_about” when pictures, photos or an image of somebody are only a subject "
    "of the text; “another_word” when it is no picture at all, such as a contest for something "
    "or a shape.\n"
)
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["word", "meaning"],
    "properties": {
        "word": {"type": "string", "maxLength": 80},
        "meaning": {"enum": list(MEANINGS)},
    },
}


async def settle(tools, call):
    """Record on the call that its picture word asks for no picture, when CORE says so."""
    text = unicodedata.normalize("NFC", call.owner_text or call.argument or "")
    seconds = seconds_left(call, SECONDS)
    if not wants_image(call) or CLEAR.search(text) or seconds < LEAST_SECONDS:
        return
    service = getattr(tools.app.state, "product_harness", None)
    inference = getattr(service, "inference", None)
    try:
        async with working(seconds):
            raw, _ = await inference.plan(
                [dict(role="user", content=f"{TASK}\nRequest: {text[:2000]}")],
                schema=SCHEMA,
                now=tools.clock(),
            )
        meaning = json.loads(raw)["meaning"]
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning(
            "picture_word_failed tool_call_id=%s error=%s",
            call.identifier,
            type(error).__name__,
        )
        return
    call.no_picture = meaning in MEANINGS[1:]
    LOGGER.info("picture_word tool_call_id=%s meaning=%s", call.identifier, meaning)
