"""Run native/OCR/page rendering through the existing credential-free namespace boundary."""

import json
import logging
import subprocess
import tempfile

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.application.services.ocr_contract import MAX_WORKER_BYTES, validate_page
from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES, sandbox_command
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.ocr_languages import FALLBACK, resolve_languages
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
OCR_WALL_SECONDS = 25
ERRORS = {
    "ocr_page_not_found": 422,
    "ocr_processing_timeout": 413,
    "ocr_processing_unavailable": 503,
    "ocr_limits_exceeded": 413,
    "invalid_ocr_request": 422,
    "invalid_ocr_content": 415,
}


def prepare_page(source, suffix, number=1, mode="auto", max_file_bytes=None):
    """Pass trusted format/page/mode parameters only and retain the source FD until workers exit.

    max_file_bytes raises the shared policy's source size bound for one caller (the harness
    attachment route); None keeps the shared policy.
    """
    if (
        suffix not in ("pdf", "png", "jpg", "jpeg", "webp")
        or type(number) is not int
        or not 1 <= number <= 1000
        or mode not in ("auto", "ocr", "vlm")
        or (
            max_file_bytes is not None
            and (
                type(max_file_bytes) is not int
                or not DEFAULT_POLICY.chunk_bytes
                <= max_file_bytes
                <= MAX_WORKER_SOURCE_BYTES
            )
        )
    ):
        raise StoragePolicyError("invalid_ocr_request", 422)
    # The VLM path never runs tesseract, so a bad language override cannot block it.
    languages = FALLBACK if mode == "vlm" else resolve_languages()
    options = [] if max_file_bytes is None else [str(max_file_bytes)]
    rewind_native_input(source)
    try:
        with tempfile.TemporaryFile() as output:
            result = run_sandbox(
                sandbox_command(
                    [
                        "/venv/bin/python",
                        "-m",
                        "src.infrastructure.ocr_worker",
                        suffix,
                        str(number),
                        mode,
                        languages,
                        *options,
                    ]
                ),
                stdin=source,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=OCR_WALL_SECONDS,
                env={},
                close_fds=True,
                start_new_session=True,
            )
            output.seek(0)
            data = output.read(MAX_WORKER_BYTES + 1)
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("ocr_processing_timeout", 413) from None
    except OSError:
        raise StoragePolicyError("ocr_processing_unavailable", 503) from None
    finally:
        rewind_native_input(source)
    if result.returncode or len(data) > MAX_WORKER_BYTES:
        raise StoragePolicyError("ocr_processing_unavailable", 503)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise StoragePolicyError("ocr_processing_unavailable", 503) from None
    if (
        isinstance(payload, dict)
        and set(payload) == {"error"}
        and isinstance(payload["error"], str)
        and payload["error"] in ERRORS
    ):
        raise StoragePolicyError(payload["error"], ERRORS[payload["error"]])
    page = validate_page(payload)
    if page["page_number"] != number:
        raise StoragePolicyError("ocr_processing_unavailable", 503)
    logger.info("ocr_page_prepared method=%s page=%d", page["method"], number)
    return page
