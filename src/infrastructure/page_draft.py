"""Read scanned PDF pages roughly with Tesseract in a sandbox, only to find the page something is on.

The text has too many wrong letters to be shown, quoted or searched by a person: it chooses which
pages the model reads first and goes nowhere else.
"""

import json
import logging
import subprocess
import tempfile
from typing import BinaryIO

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES, sandbox_command
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.ocr_languages import resolve_languages
from src.infrastructure.page_probe import valid_numbers
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
# Pages of one run.
DRAFT_PAGES = 10
DRAFT_WALL_SECONDS = 60
MAX_DRAFT_TEXT_BYTES = 16 * 1024
# Every byte of every page as a character that JSON escapes, and the page numbers.
MAX_DRAFT_OUTPUT_BYTES = 2 * DRAFT_PAGES * MAX_DRAFT_TEXT_BYTES + 1024


def validate_draft(payload: object, numbers: list[int]) -> dict[int, str]:
    """Accept bounded texts of the first pages asked for, in order; a slow run may do only some."""
    pages = payload.get("pages") if isinstance(payload, dict) else None
    if (
        not isinstance(pages, list)
        or not 1 <= len(pages) <= len(numbers)
        or not all(
            isinstance(page, list)
            and len(page) == 2
            and type(page[0]) is int
            and page[0] == number
            and isinstance(page[1], str)
            and len(page[1].encode("utf-8", "replace")) <= MAX_DRAFT_TEXT_BYTES
            for number, page in zip(numbers, pages)
        )
    ):
        raise StoragePolicyError("page_draft_unavailable", 503)
    return dict(pages)


def draft_pages(
    source: BinaryIO, numbers: list[int], *, max_file_bytes: int
) -> dict[int, str]:
    """Return {page number: rough text}; "" for a page that could not be read.

    At most DRAFT_PAGES pages of a PDF that passed the file verifier. Pages the run had no time
    for are absent, the first one never.
    """
    if (
        type(max_file_bytes) is not int
        or not DEFAULT_POLICY.chunk_bytes <= max_file_bytes <= MAX_WORKER_SOURCE_BYTES
        or not valid_numbers(numbers)
        or len(numbers) > DRAFT_PAGES
    ):
        raise StoragePolicyError("page_draft_unavailable", 503)
    command = sandbox_command(
        [
            "/venv/bin/python",
            "-m",
            "src.infrastructure.page_draft_worker",
            str(max_file_bytes),
            resolve_languages(),
            ",".join(map(str, numbers)),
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
                timeout=DRAFT_WALL_SECONDS,
                env={},
                close_fds=True,
                start_new_session=True,
            )
            output.seek(0)
            data = output.read(MAX_DRAFT_OUTPUT_BYTES + 1)
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("page_draft_timeout", 413) from None
    except OSError:
        raise StoragePolicyError("page_draft_unavailable", 503) from None
    finally:
        rewind_native_input(source)
    if result.returncode or len(data) > MAX_DRAFT_OUTPUT_BYTES:
        raise StoragePolicyError("page_draft_unavailable", 503)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise StoragePolicyError("page_draft_unavailable", 503) from None
    pages = validate_draft(payload, numbers)
    logger.info("page_draft_completed pages=%d asked=%d", len(pages), len(numbers))
    return pages
