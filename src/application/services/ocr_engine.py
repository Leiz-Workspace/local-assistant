"""OCR-2 engine selection skeleton (ADR-225 §10): which model reads document page rasters.

ASSISTANT_OCR_ENGINE=core_vlm (default) keeps today's CORE vision path unchanged.
ovisocr3 names the on-demand OvisOCR3 llama-server; it is evaluated in ADR-225 and
is not enabled. Any other value falls back to core_vlm. Pure functions only.
"""

from __future__ import annotations

import logging
import os
import re
from urllib.parse import urlsplit

from src.application.services.ocr_markup import (
    MAX_ROWS,
    count_images,
    expand_grid,
    markdown_to_text,
    parse_html_tables,
)

logger = logging.getLogger(__name__)

ENGINE_ENV = "ASSISTANT_OCR_ENGINE"
OVISOCR3_URL_ENV = "ASSISTANT_OCR_OVISOCR3_URL"
CORE_VLM = "core_vlm"
OVISOCR3 = "ovisocr3"
ENGINES = (CORE_VLM, OVISOCR3)
DEFAULT_ENGINE = CORE_VLM
DEFAULT_OVISOCR3_URL = "http://127.0.0.1:18091"
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
FIGURE_NOTE = "figure_not_transcribed"
_TABLE_BLOCK = re.compile(r"<table\b.*?</table\s*>", re.IGNORECASE | re.DOTALL)


def selected_engine(environ=None) -> str:
    """Return the configured engine; unset is core_vlm and an unknown value fails safe to core_vlm."""
    value = (
        (os.environ if environ is None else environ).get(ENGINE_ENV, "").strip().lower()
    )
    if not value:
        return DEFAULT_ENGINE
    if value not in ENGINES:
        logger.warning("ocr_engine_unknown fallback=%s", DEFAULT_ENGINE)
        return DEFAULT_ENGINE
    return value


def ovisocr3_url(environ=None) -> str:
    """Return the OvisOCR3 base URL; only plain http on a loopback host and explicit port is accepted."""
    value = (os.environ if environ is None else environ).get(
        OVISOCR3_URL_ENV, ""
    ).strip() or DEFAULT_OVISOCR3_URL
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError("ocr_engine_url_invalid") from None
    if (
        parts.scheme != "http"
        or parts.hostname not in LOOPBACK_HOSTS
        or port is None
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError("ocr_engine_url_invalid")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"http://{host}:{port}"


def markup_to_vision(markup: str) -> dict:
    """Map OvisOCR3 Markdown/HTML into the VisionResult shape {text, tables, uncertain_regions}.

    Table text goes only into tables (spanned positions hold ""), so a page body joined by
    the attachment code never repeats a table. Figures are not transcribed and are noted.
    The caller still validates the result with ocr_contract.validate_vision.
    """
    tables = []
    for table in parse_html_tables(markup):
        rows = [row for row in expand_grid(table) if any(cell.strip() for cell in row)]
        if rows:
            tables.append({"rows": rows[:MAX_ROWS]})
    text = markdown_to_text(_TABLE_BLOCK.sub("\n", markup))
    figures = count_images(markup)
    uncertain = [FIGURE_NOTE] * min(figures, 10)
    return {"text": text, "tables": tables, "uncertain_regions": uncertain}
