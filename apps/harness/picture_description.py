"""Describe one sanitized attachment raster that holds little or no text (ADR-201 S2 addendum).

The chat model never sees an attached picture, only the text extracted from it. A transcription
alone leaves a photograph empty, so such a picture also gets one bounded description from the same
local CORE vision model. The transcription request itself is unchanged.
"""

import asyncio
import base64
import binascii
import logging
import time

from apps.api.core.model_config import ModelConfigError, get_model_profile
from src.application.ports.vision_chat import NormalizedImage
from src.application.services.ocr_contract import OCR_VERSION
from src.application.services.vision_chat_policy import (
    ImageChatError,
    bounded_text,
    digest,
    strict_json,
)
from src.infrastructure.inference.core_request_seal import CoreRequestRejected
from src.infrastructure.inference.core_vision_chat import CoreVisionChatAdapter

LOGGER = logging.getLogger(__name__)
# A page with more visible text than this is a document: its transcription answers for it.
PICTURE_TEXT_CHARS = 400
MAX_DESCRIPTION_BYTES = 8192
MAX_DOUBTS = 16
# For all pictures of one upload; one description takes 2 to 4 s on CORE.
DESCRIPTION_SECONDS = 45
QUESTION = (
    "Describe this picture in Vietnamese with full diacritics, in 4 to 8 plain sentences, for a "
    "reader who cannot see it. Cover the main subjects with their number, colors and positions, "
    "what is happening, the setting, the light, and the kind of picture (photo, drawing, "
    "screenshot, chart). For a chart, map or diagram, say what it shows. The visible text is "
    "transcribed separately, so do not copy it out, but whenever text is visible one sentence must "
    "say what carries it (a sign, a label, a screen, a page) with its color and where it is in the "
    "picture. If the picture is only a page of text, answer with one sentence that says so. Say how many "
    "people are visible, or that there are none. Describe people only by clothing, pose and "
    "action; never say who a person is. Never state a place, brand, date or purpose that is not "
    "written in the picture. If the picture is blank, say only that. Leave uncertainties "
    "empty unless a visible object is too blurred, dark or cut off to recognize; never list there "
    "what is absent or unknown."
)


class DescriptionTime:
    """Count down the seconds that the descriptions of one upload may take together."""

    def __init__(self, seconds=None):
        """Start with the shared budget."""
        self.left = DESCRIPTION_SECONDS if seconds is None else seconds


def is_picture(vision):
    """Return whether a transcription is too short to stand for the page it came from."""
    count = len(vision["text"].strip())
    for table in vision["tables"]:
        count += sum(len(cell.strip()) for row in table["rows"] for cell in row)
    return count <= PICTURE_TEXT_CHARS


def described_text(content):
    """Return the validated answer and its doubts on one line, within the byte bound."""
    value = strict_json(content.encode("utf-8"), 2 * MAX_DESCRIPTION_BYTES)
    text = " ".join(bounded_text(value["answer"], MAX_DESCRIPTION_BYTES).split())
    doubts = []
    for item in value["uncertainties"][:MAX_DOUBTS]:
        try:
            doubts.append(" ".join(bounded_text(item, 512).split()))
        except ValueError:
            # A malformed doubt must not cost the description it belongs to.
            continue
    noted = f"{text} Chưa chắc: {'; '.join(doubts)}." if doubts else text
    return noted if len(noted.encode("utf-8")) <= MAX_DESCRIPTION_BYTES else text


async def describe_picture(page, profile_name, time_left, *, transport=None):
    """Return a one-line Vietnamese description of one prepared raster, or None when it fails.

    ``page`` is the mapping prepare_page returned; ``time_left`` is the DescriptionTime of the
    upload. A failure is logged and never refuses the attachment, whose transcription already
    succeeded.
    """
    if time_left.left <= 0:
        LOGGER.warning("product_attachment_description_failed code=time_used")
        return None
    started = time.monotonic()
    try:
        profile = get_model_profile(profile_name)
        png = base64.b64decode(page["image_base64"], validate=True)
        checksum = digest(png)
        image = NormalizedImage(
            checksum, png, checksum, page["width"], page["height"], OCR_VERSION
        )
        adapter = CoreVisionChatAdapter(
            expected_model=profile["model_id"],
            transport=transport,
            profile=profile_name,
            endpoint=profile["base_url"],
        )
        async with asyncio.timeout(time_left.left):
            completion = await adapter.complete_image(image=image, question=QUESTION)
        text = described_text(completion.content)
    except ImageChatError as error:
        LOGGER.warning("product_attachment_description_failed code=%s", error.code)
        return None
    except TimeoutError:
        LOGGER.warning("product_attachment_description_failed code=time_used")
        return None
    except (
        CoreRequestRejected,
        ModelConfigError,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        binascii.Error,
    ):
        LOGGER.warning("product_attachment_description_failed code=invalid_result")
        return None
    finally:
        time_left.left -= time.monotonic() - started
    LOGGER.info(
        "product_attachment_picture_described text_bytes=%d", len(text.encode("utf-8"))
    )
    return text
