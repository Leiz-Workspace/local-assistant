"""Extract bounded native PDF pages through the isolated D17 parser boundary."""

import json
import logging
import subprocess
import tempfile
from importlib.metadata import version
from typing import BinaryIO

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES, sandbox_command
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
MAX_PAGE_TEXT_BYTES = 128 * 1024
MAX_DOCUMENT_TEXT_BYTES = 1024 * 1024
MAX_EXTRACTION_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_EXTRACTION_PAGES = 1000
EXTRACTION_WALL_SECONDS = 10
EXTRACTOR_VERSION = "native-pdf-v1:pypdf-" + version("pypdf")
# A prefix stops one page past its text budget, so budget plus one page must fit the document cap.
MAX_PREFIX_TEXT_BYTES = MAX_DOCUMENT_TEXT_BYTES - MAX_PAGE_TEXT_BYTES


def validate_pages(payload: object) -> list[dict]:
    """Validate the worker protocol and reject partial, oversized or ambiguous page results."""
    if not isinstance(payload, dict) or set(payload) != {"extractor", "pages"}:
        raise StoragePolicyError("extraction_unavailable", 503)
    pages = payload["pages"]
    if (
        payload["extractor"] != EXTRACTOR_VERSION
        or not isinstance(pages, list)
        or not 1 <= len(pages) <= MAX_EXTRACTION_PAGES
    ):
        raise StoragePolicyError("extraction_unavailable", 503)
    total = 0
    for number, page in enumerate(pages, 1):
        if (
            not isinstance(page, dict)
            or set(page) != {"page_number", "text"}
            or type(page["page_number"]) is not int
            or page["page_number"] != number
            or not isinstance(page["text"], str)
        ):
            raise StoragePolicyError("extraction_unavailable", 503)
        try:
            size = len(page["text"].encode("utf-8"))
        except UnicodeError:
            raise StoragePolicyError("extraction_unavailable", 503) from None
        total += size
        if size > MAX_PAGE_TEXT_BYTES or total > MAX_DOCUMENT_TEXT_BYTES:
            raise StoragePolicyError("extraction_limits_exceeded", 413)
    return pages


def validate_prefix(payload: object, text_budget: int) -> tuple[list[dict], int]:
    """Validate a page prefix: it may stop early only one page after its text passed the budget."""
    if not isinstance(payload, dict) or set(payload) != {
        "extractor",
        "pages",
        "page_count",
    }:
        raise StoragePolicyError("extraction_unavailable", 503)
    count = payload["page_count"]
    pages = validate_pages(
        {"extractor": payload["extractor"], "pages": payload["pages"]}
    )
    if type(count) is not int or not len(pages) <= count <= MAX_EXTRACTION_PAGES:
        raise StoragePolicyError("extraction_unavailable", 503)
    sizes = [len(page["text"].encode("utf-8")) for page in pages]
    if sum(sizes[:-1]) > text_budget or (
        len(pages) < count and sum(sizes) <= text_budget
    ):
        raise StoragePolicyError("extraction_unavailable", 503)
    return pages, count


def validate_range(
    payload: object, first: int, text_budget: int
) -> tuple[list[dict], int]:
    """Validate a page range reply: pages first.. in order, stopping only once the budget passed."""
    if not isinstance(payload, dict) or set(payload) != {
        "extractor",
        "pages",
        "page_count",
    }:
        raise StoragePolicyError("extraction_unavailable", 503)
    pages, count = payload["pages"], payload["page_count"]
    if (
        payload["extractor"] != EXTRACTOR_VERSION
        or type(count) is not int
        or not 1 <= count <= MAX_EXTRACTION_PAGES
        or not isinstance(pages, list)
        or len(pages) > max(0, count - first + 1)
        or (first <= count) != bool(pages)
    ):
        raise StoragePolicyError("extraction_unavailable", 503)
    sizes = []
    for offset, page in enumerate(pages):
        if (
            not isinstance(page, dict)
            or set(page) != {"page_number", "text"}
            or type(page["page_number"]) is not int
            or page["page_number"] != first + offset
            or not isinstance(page["text"], str)
        ):
            raise StoragePolicyError("extraction_unavailable", 503)
        try:
            sizes.append(len(page["text"].encode("utf-8")))
        except UnicodeError:
            raise StoragePolicyError("extraction_unavailable", 503) from None
        if sizes[-1] > MAX_PAGE_TEXT_BYTES or sum(sizes) > MAX_DOCUMENT_TEXT_BYTES:
            raise StoragePolicyError("extraction_limits_exceeded", 413)
    stopped = pages and pages[-1]["page_number"] < count
    if sum(sizes[:-1]) > text_budget or (stopped and sum(sizes) <= text_budget):
        raise StoragePolicyError("extraction_unavailable", 503)
    return pages, count


def run_extractor(source: BinaryIO, arguments: list[str]) -> object:
    """Run one bounded worker on a borrowed read-only source descriptor and parse its reply."""
    command = sandbox_command(
        [
            "/venv/bin/python",
            "-m",
            "src.infrastructure.pdf_extractor_worker",
            *arguments,
        ]
    )
    rewind_native_input(source)
    try:
        with tempfile.TemporaryFile() as output:
            result = run_sandbox(
                command,
                stdin=source,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=EXTRACTION_WALL_SECONDS,
                env={},
                close_fds=True,
                start_new_session=True,
            )
            output.seek(0)
            data = output.read(MAX_EXTRACTION_OUTPUT_BYTES + 1)
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("extraction_timeout", 413) from None
    except OSError:
        raise StoragePolicyError("extraction_unavailable", 503) from None
    finally:
        rewind_native_input(source)
    if result.returncode or len(data) > MAX_EXTRACTION_OUTPUT_BYTES:
        raise StoragePolicyError("extraction_unavailable", 503)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise StoragePolicyError("extraction_unavailable", 503) from None
    if (
        isinstance(payload, dict)
        and set(payload) == {"error"}
        and payload["error"] in ("invalid_pdf_content", "extraction_limits_exceeded")
    ):
        code = payload["error"]
        raise StoragePolicyError(code, 413 if code.endswith("exceeded") else 415)
    return payload


def extract_pdf(source: BinaryIO) -> list[dict]:
    """Run a credential-free bounded worker using only a borrowed read-only source descriptor."""
    pages = validate_pages(run_extractor(source, []))
    logger.info(
        "pdf_extraction_completed pages=%d extractor=%s", len(pages), EXTRACTOR_VERSION
    )
    return pages


def extract_pdf_prefix(
    source: BinaryIO, *, max_file_bytes: int, text_budget: int
) -> tuple[list[dict], int]:
    """Extract pages in order until their text passes the budget; return them and the page count.

    A long document is no longer refused for its total text: the worker stops one page after the
    budget and the caller cuts at a page boundary. A source up to max_file_bytes is accepted.
    """
    if (
        type(max_file_bytes) is not int
        or not DEFAULT_POLICY.chunk_bytes <= max_file_bytes <= MAX_WORKER_SOURCE_BYTES
        or type(text_budget) is not int
        or not 1 <= text_budget <= MAX_PREFIX_TEXT_BYTES
    ):
        raise StoragePolicyError("extraction_unavailable", 503)
    payload = run_extractor(source, [str(max_file_bytes), str(text_budget)])
    pages, count = validate_prefix(payload, text_budget)
    logger.info(
        "pdf_extraction_completed pages=%d of=%d extractor=%s",
        len(pages),
        count,
        EXTRACTOR_VERSION,
    )
    return pages, count


def extract_pdf_range(
    source: BinaryIO, *, max_file_bytes: int, first: int, text_budget: int
) -> tuple[list[dict], int]:
    """Extract pages from ``first`` on until their text passes the budget; return them and the count.

    Pages before ``first`` are not parsed for text, so a range deep in a long document is read
    without its earlier text counting against the document cap. A first page past the end
    returns no pages and the real page count.
    """
    if (
        type(max_file_bytes) is not int
        or not DEFAULT_POLICY.chunk_bytes <= max_file_bytes <= MAX_WORKER_SOURCE_BYTES
        or type(first) is not int
        or not 1 <= first <= MAX_EXTRACTION_PAGES
        or type(text_budget) is not int
        or not 1 <= text_budget <= MAX_PREFIX_TEXT_BYTES
    ):
        raise StoragePolicyError("extraction_unavailable", 503)
    payload = run_extractor(source, [str(max_file_bytes), str(text_budget), str(first)])
    pages, count = validate_range(payload, first, text_budget)
    logger.info(
        "pdf_range_extraction_completed first=%d pages=%d of=%d extractor=%s",
        first,
        len(pages),
        count,
        EXTRACTOR_VERSION,
    )
    return pages, count
