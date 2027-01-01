"""Ask an isolated worker how much of each PDF page is covered by pictures and whether it is empty."""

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
from src.infrastructure.pdf_extractor import MAX_EXTRACTION_PAGES
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
PROBE_WALL_SECONDS = 10
MAX_PROBE_OUTPUT_BYTES = 128 * 1024
# What a page paints: nothing, only text operators, anything else, or it could not be followed.
MARKS = ("none", "text", "some", "unknown")
ERRORS = {"invalid_pdf_content": 415, "extraction_limits_exceeded": 413}


def valid_numbers(numbers: object) -> bool:
    """Accept a non-empty rising list of page numbers inside the extractor's page range."""
    return (
        isinstance(numbers, list)
        and bool(numbers)
        and all(type(number) is int for number in numbers)
        and 1 <= numbers[0]
        and numbers[-1] <= MAX_EXTRACTION_PAGES
        and all(first < second for first, second in zip(numbers, numbers[1:]))
    )


def validate_probe(payload: object, numbers: list[int]) -> dict[int, dict]:
    """Accept exactly one finite, in-range answer for each requested page, in the order asked."""
    if not isinstance(payload, dict) or set(payload) != {"pages"}:
        raise StoragePolicyError("page_probe_unavailable", 503)
    pages = payload["pages"]
    if not isinstance(pages, list) or len(pages) != len(numbers):
        raise StoragePolicyError("page_probe_unavailable", 503)
    for number, page in zip(numbers, pages):
        if (
            not isinstance(page, dict)
            or set(page) != {"page_number", "images", "marks"}
            or type(page["page_number"]) is not int
            or page["page_number"] != number
            or type(page["images"]) not in (int, float)
            # NaN fails this comparison too.
            or not 0 <= page["images"] <= 1
            or page["marks"] not in MARKS
            # A picture is a mark: a covered page must never pass for an empty one.
            or (page["images"] and page["marks"] in ("none", "text"))
        ):
            raise StoragePolicyError("page_probe_unavailable", 503)
    return {
        page["page_number"]: {"images": page["images"], "marks": page["marks"]}
        for page in pages
    }


def probe_pages(
    source: BinaryIO, numbers: list[int], *, max_file_bytes: int
) -> dict[int, dict]:
    """Return ``images`` (share of the page under pictures, 0-1) and ``marks`` for each page asked."""
    if (
        type(max_file_bytes) is not int
        or not DEFAULT_POLICY.chunk_bytes <= max_file_bytes <= MAX_WORKER_SOURCE_BYTES
        or not valid_numbers(numbers)
    ):
        raise StoragePolicyError("page_probe_unavailable", 503)
    command = sandbox_command(
        [
            "/venv/bin/python",
            "-m",
            "src.infrastructure.page_probe_worker",
            str(max_file_bytes),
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
                timeout=PROBE_WALL_SECONDS,
                env={},
                close_fds=True,
                start_new_session=True,
            )
            output.seek(0)
            data = output.read(MAX_PROBE_OUTPUT_BYTES + 1)
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("page_probe_timeout", 413) from None
    except OSError:
        raise StoragePolicyError("page_probe_unavailable", 503) from None
    finally:
        rewind_native_input(source)
    if result.returncode or len(data) > MAX_PROBE_OUTPUT_BYTES:
        raise StoragePolicyError("page_probe_unavailable", 503)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise StoragePolicyError("page_probe_unavailable", 503) from None
    if (
        isinstance(payload, dict)
        and set(payload) == {"error"}
        and isinstance(payload["error"], str)
        and payload["error"] in ERRORS
    ):
        raise StoragePolicyError(payload["error"], ERRORS[payload["error"]])
    pages = validate_probe(payload, numbers)
    logger.info("page_probe_completed pages=%d", len(pages))
    return pages
