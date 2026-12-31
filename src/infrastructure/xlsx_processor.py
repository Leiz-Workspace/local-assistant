"""Process XLSX files through a credential-free sandbox with bounded edit-plan and output FDs."""

import json
import logging
import subprocess
import tempfile

from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.xlsx_contract import (
    MAX_OUTPUT_BYTES,
    MAX_PLAN_BYTES,
    MAX_DISPLAY_BYTES,
    MAX_READ_BYTES,
    validate_plan,
    validate_view,
)
from src.infrastructure.file_verifier import sandbox_command
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.office_reading import read_arguments
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
XLSX_WALL_SECONDS = 10
ERRORS = {
    "invalid_xlsx_content": 415,
    "xlsx_limits_exceeded": 413,
    "unsupported_xlsx_edit": 422,
    "xlsx_edit_not_found": 422,
    "invalid_xlsx_edits": 422,
    "xlsx_source_changed": 409,
}


def process_xlsx(
    source,
    operation="read",
    plan=None,
    mark_hidden=False,
    max_file_bytes=None,
    reading=False,
):
    """Use only retained source and anonymous metadata FDs, never raw text in argv or environment.

    ``mark_hidden`` (reads only, ADR-222 §12.6) asks the worker to mark hidden cells and
    sheets; the default request payload stays ``{}``.
    ``max_file_bytes`` and ``reading`` (reads only, ADR-202 D13) raise the 25 MiB size bound and
    accept web links and chart data.
    """
    if operation not in ("read", "display", "rewrite"):
        raise StoragePolicyError("invalid_xlsx_operation", 422)
    options = read_arguments(max_file_bytes, reading)
    if options and operation == "rewrite":
        raise StoragePolicyError("invalid_xlsx_operation", 422)
    payload = validate_plan(plan).model_dump() if operation == "rewrite" else {}
    if operation != "rewrite" and mark_hidden is True:
        payload = {"mark_hidden": True}
    metadata = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(metadata) > MAX_PLAN_BYTES:
        raise StoragePolicyError("xlsx_edits_too_large", 413)
    rewind_native_input(source)
    try:
        with tempfile.TemporaryFile() as request, tempfile.TemporaryFile() as output:
            request.write(metadata)
            request.seek(0)
            command = sandbox_command(
                [
                    "/venv/bin/python",
                    "-m",
                    "src.infrastructure.xlsx_worker",
                    operation,
                    *options,
                ]
            )
            payload_index = command.index("--ro-bind-data")
            command[payload_index:payload_index] = [
                "--ro-bind-data",
                str(request.fileno()),
                "/request.json",
            ]
            result = run_sandbox(
                command,
                stdin=source,
                stdout=output,
                stderr=subprocess.DEVNULL,
                timeout=XLSX_WALL_SECONDS,
                env={},
                close_fds=True,
                pass_fds=(request.fileno(),),
                start_new_session=True,
            )
            output.seek(0)
            data = output.read(MAX_OUTPUT_BYTES + 1)
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("xlsx_processing_timeout", 413) from None
    except OSError:
        raise StoragePolicyError("xlsx_processing_unavailable", 503) from None
    finally:
        rewind_native_input(source)
    if result.returncode or len(data) > MAX_OUTPUT_BYTES:
        raise StoragePolicyError("xlsx_processing_unavailable", 503)
    if operation == "rewrite" and data.startswith(b"PK\x03\x04"):
        logger.info("xlsx_rewrite_completed output_bytes=%d", len(data))
        return data
    if len(data) > (MAX_DISPLAY_BYTES if operation == "display" else MAX_READ_BYTES):
        raise StoragePolicyError("xlsx_processing_unavailable", 503)
    try:
        payload = json.loads(data)
    except (ValueError, UnicodeError, RecursionError):
        raise StoragePolicyError("xlsx_processing_unavailable", 503) from None
    if (
        isinstance(payload, dict)
        and set(payload) == {"error"}
        and isinstance(payload["error"], str)
        and payload["error"] in ERRORS
    ):
        raise StoragePolicyError(payload["error"], ERRORS[payload["error"]])
    if operation not in ("read", "display"):
        raise StoragePolicyError("xlsx_processing_unavailable", 503)
    view = validate_view(payload)
    logger.info(
        "xlsx_read_completed sheets=%d cells=%d",
        len(view["sheets"]),
        sum(len(sheet["cells"]) for sheet in view["sheets"]),
    )
    return view
