"""Read PPTX slide text through a credential-free sandbox with a bounded output FD."""

import json
import logging
import subprocess
import tempfile

from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.pptx_contract import MAX_READ_BYTES, validate_view
from src.infrastructure.file_verifier import sandbox_command
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
PPTX_WALL_SECONDS = 10
ERRORS = {"invalid_pptx_content": 415, "pptx_limits_exceeded": 413}


def process_pptx(source):
    """Pass only the retained source FD to the worker, never text in argv or environment."""
    rewind_native_input(source)
    try:
        with tempfile.TemporaryFile() as output:
            result = run_sandbox(
                sandbox_command(
                    ["/venv/bin/python", "-m", "src.infrastructure.pptx_worker"]
                ),
                stdin=source,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=PPTX_WALL_SECONDS,
                env={},
                close_fds=True,
                start_new_session=True,
            )
            output.seek(0)
            data = output.read(MAX_READ_BYTES + 1)
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("pptx_processing_timeout", 413) from None
    except OSError:
        raise StoragePolicyError("pptx_processing_unavailable", 503) from None
    finally:
        rewind_native_input(source)
    if result.returncode or len(data) > MAX_READ_BYTES:
        raise StoragePolicyError("pptx_processing_unavailable", 503)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise StoragePolicyError("pptx_processing_unavailable", 503) from None
    if (
        isinstance(payload, dict)
        and set(payload) == {"error"}
        and isinstance(payload["error"], str)
        and payload["error"] in ERRORS
    ):
        raise StoragePolicyError(payload["error"], ERRORS[payload["error"]])
    view = validate_view(payload)
    logger.info("pptx_read_completed slides=%d", len(view["slides"]))
    return view
