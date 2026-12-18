"""OCR-2 engine dispatch skeleton (ADR-225 §10); not wired into any product route yet.

transcribe_page(...) with ASSISTANT_OCR_ENGINE unset or core_vlm awaits
vision_ocr.transcribe_image with the caller's arguments unchanged, so the CORE request
bytes are identical. With ovisocr3 it needs a short GPU lease (INFRA-2, injected as
`lease`); no lease, a refused lease or an unavailable server falls back to CORE vision.
OvisOCR3 replies are bounded, mapped into the VisionResult contract and validated, and
stay untrusted and review-required like every model-read page. Audit logs carry the
engine, outcome and latency only, never page text.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time

import httpx

from apps.api.services.vision_ocr import bounded_json, transcribe_image
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.ocr_contract import validate_vision
from src.application.services.ocr_engine import (
    CORE_VLM,
    markup_to_vision,
    ovisocr3_url,
    selected_engine,
)

logger = logging.getLogger(__name__)
OVISOCR3_ALIAS = "ovisocr3"
OVISOCR3_TIMEOUT_SECONDS = 45
OVISOCR3_MAX_TOKENS = 4096
# Official ATH-MaaS/OvisOCR3 prompts/document_markdown.txt at revision 5836ee097212.
OVISOCR3_PROMPT = (
    "Extract all readable content from the image in natural human reading order and output the result as a "
    "single Markdown document. For charts or images, represent them using an HTML image tag: "
    '<img src="images/bbox_{left}_{top}_{right}_{bottom}.jpg" />, where left, top, right, bottom are bounding '
    "box coordinates scaled to [0, 1000). Format formulas as LaTeX. Format tables as HTML: <table>...</table>. "
    "Transcribe all other text as standard Markdown. Preserve the original text without translation or paraphrasing."
)
OVISOCR3_PROMPT_SHA256 = (
    "dbf31d5899a86047ce0cd4d0d12cdc5616df1bea5d9a600b823098442c32997c"
)
FALLBACK_CODES = frozenset(
    {"vision_unavailable", "vision_model_mismatch", "ocr_engine_lease_refused"}
)


def lease_refused():
    return StoragePolicyError("ocr_engine_lease_refused", 503)


async def transcribe_page(
    image_base64,
    *,
    transport=None,
    profile=None,
    max_tokens=1024,
    environ=None,
    lease=None,
    ocr_transport=None,
):
    """Read one sanitized page raster with the configured engine; CORE vision is the default and fallback."""
    engine = selected_engine(environ)
    if engine == CORE_VLM:
        return await transcribe_image(
            image_base64, transport=transport, profile=profile, max_tokens=max_tokens
        )
    try:
        return await transcribe_ovisocr3(
            image_base64, environ=environ, lease=lease, transport=ocr_transport
        )
    except StoragePolicyError as error:
        if error.code not in FALLBACK_CODES:
            raise
        logger.warning("ocr_engine_fallback engine=%s code=%s", engine, error.code)
    return await transcribe_image(
        image_base64, transport=transport, profile=profile, max_tokens=max_tokens
    )


async def transcribe_ovisocr3(
    image_base64, *, environ=None, lease=None, transport=None
):
    """Request one bounded OvisOCR3 transcription under a GPU lease and map it into VisionResult."""
    if lease is None:
        raise lease_refused()
    try:
        base_url = ovisocr3_url(environ)
    except ValueError:
        raise StoragePolicyError("vision_unavailable", 503) from None
    started = time.perf_counter()
    try:
        async with lease() as granted:
            if not granted:
                raise lease_refused()
            async with asyncio.timeout(OVISOCR3_TIMEOUT_SECONDS):
                async with httpx.AsyncClient(
                    base_url=base_url,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=httpx.Timeout(OVISOCR3_TIMEOUT_SECONDS, connect=2, pool=2),
                    transport=transport,
                ) as client:
                    models = await bounded_json(
                        client, "GET", "/v1/models", limit=16384
                    )
                    if not isinstance(models, dict) or not isinstance(
                        models.get("data"), list
                    ):
                        raise StoragePolicyError("vision_model_mismatch", 503)
                    if OVISOCR3_ALIAS not in [
                        item.get("id")
                        for item in models["data"]
                        if isinstance(item, dict)
                    ]:
                        raise StoragePolicyError("vision_model_mismatch", 503)
                    reply = await bounded_json(
                        client,
                        "POST",
                        "/v1/chat/completions",
                        payload=ovisocr3_payload(image_base64),
                    )
    except (httpx.HTTPError, TimeoutError):
        raise StoragePolicyError("vision_unavailable", 503) from None
    result = validate_vision(markup_to_vision(reply_content(reply)))
    result["engine"] = OVISOCR3_ALIAS
    logger.info(
        "ocr_engine_page engine=%s tables=%d latency_ms=%d review_required=True",
        OVISOCR3_ALIAS,
        len(result["tables"]),
        int((time.perf_counter() - started) * 1000),
    )
    return result


def ovisocr3_payload(image_base64) -> dict:
    """The registered OvisOCR3 request (ADR-225 §5 A4): image then the official prompt, greedy, no thinking."""
    return {
        "model": OVISOCR3_ALIAS,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + image_base64},
                    },
                    {"type": "text", "text": OVISOCR3_PROMPT},
                ],
            }
        ],
        "max_tokens": OVISOCR3_MAX_TOKENS,
        "temperature": 0,
        "top_k": 1,
        "seed": 7,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }


def reply_content(reply) -> str:
    """Accept exactly one complete choice with string content; anything else is an invalid result."""
    if (
        not isinstance(reply, dict)
        or not isinstance(reply.get("choices"), list)
        or len(reply["choices"]) != 1
    ):
        raise StoragePolicyError("vision_invalid_result", 502)
    choice = reply["choices"][0]
    if (
        not isinstance(choice, dict)
        or choice.get("finish_reason") != "stop"
        or not isinstance(choice.get("message"), dict)
        or not isinstance(choice["message"].get("content"), str)
    ):
        raise StoragePolicyError("vision_incomplete_result", 502)
    return choice["message"]["content"]


def prompt_digest() -> str:
    return hashlib.sha256(OVISOCR3_PROMPT.encode("utf-8")).hexdigest()
