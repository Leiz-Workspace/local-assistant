"""Verify a sealed blob in an isolated, credential-free and resource-bounded Linux process."""

import json
import logging
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    DOCUMENT_REASONS,
    PLAIN_TEXT_SUFFIXES,
    StoragePolicy,
    StoragePolicyError,
    normalize_filename,
    validate_detected_media,
)
from src.infrastructure.native_input import rewind_native_input
from src.infrastructure.sandbox_process import run_sandbox

logger = logging.getLogger(__name__)
VERIFIER_WALL_SECONDS = 10
VERIFIER_MEMORY_BYTES = 512 * 1024**2
VERIFIER_CPU_SECONDS = 5
# One OOXML part streamed through the XML parser (a few-hundred-page Word body with rsid and
# paraId attributes); package metadata parts read as trees stay under the tree cap.
MAX_XML_BYTES = 32 * 1024**2
MAX_XML_TREE_BYTES = 2 * 1024**2
# Real Word bodies compress about 10-25x; the absolute caps above bound a bomb, not the ratio.
MAX_XML_RATIO = 400
MAX_IMAGE_PIXELS = 20_000_000
MAX_PDF_PAGES = 1000
# Container objects (dictionaries, arrays) the PDF walk visits; scalars are not counted.
MAX_PDF_OBJECTS = 200_000
# Image XObjects are bounded by their declared raster, never decoded during verification.
MAX_PDF_IMAGE_SIDE = 65_535
MAX_PDF_IMAGE_PIXELS = 400_000_000
MAX_PDF_IMAGE_BYTES = 2 * 1024**3
# The largest source a caller may ask a document worker to accept in place of the shared
# policy's max_file_bytes (the harness attachment route asks for 50 MiB).
MAX_WORKER_SOURCE_BYTES = 64 * 1024**2
# Finite worker refusals and their HTTP status; document_too_large also carries a reason.
VERDICT_ERRORS = {
    "invalid_file_content": 415,
    "file_type_mismatch": 415,
    "image_format_unsupported": 415,
    "office_macro": 415,
    "office_embedded_object": 415,
    "office_external_link": 415,
    "text_encoding_unsupported": 415,
    "image_too_large": 413,
    "document_too_large": 413,
    "verification_limits_exceeded": 413,
}
PAYLOAD_BOOTSTRAP = '''"""Replace consumed host stdin with the readonly namespace payload before trusted worker execution."""
import os
import sys
descriptor = os.open("/payload", os.O_RDONLY | os.O_CLOEXEC)
os.dup2(descriptor, 0)
os.set_inheritable(0, True)
if descriptor != 0:
    os.close(descriptor)
os.execv(sys.argv[1], sys.argv[1:])
'''


def sandbox_command(arguments: list[str]) -> list[str]:
    """Expose trusted runtime/code and consumed readonly payload mounts without a reopenable writable host stdin capability."""
    root = Path(__file__).resolve().parents[2]
    logger.info("document_sandbox_readonly_payload_prepared")
    return [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--ro-bind",
        str(Path(sys.prefix)),
        "/venv",
        "--dir",
        "/app",
        "--ro-bind",
        str(root / "src"),
        "/app/src",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--remount-ro",
        "/tmp",
        "--chdir",
        "/app",
        "--setenv",
        "PATH",
        "/venv/bin:/usr/bin",
        "--setenv",
        "PYTHONPATH",
        "/app",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
        "--ro-bind-data",
        "0",
        "/payload",
        "--remount-ro",
        "/",
        "--",
        "/venv/bin/python",
        "-I",
        "-S",
        "-B",
        "-c",
        PAYLOAD_BOOTSTRAP,
        *arguments,
    ]


def verdict_error(payload: dict) -> StoragePolicyError:
    """Turn one finite worker refusal into a policy error; anything else fails closed."""
    code = payload.get("error")
    reason = payload.get("reason")
    if (
        isinstance(code, str)
        and code in VERDICT_ERRORS
        and (
            set(payload) == {"error"}
            or (
                code == "document_too_large"
                and set(payload) == {"error", "reason"}
                and reason in DOCUMENT_REASONS
            )
        )
    ):
        return StoragePolicyError(code, VERDICT_ERRORS[code], reason)
    return StoragePolicyError("verification_unavailable", 503)


def verify_file(
    source: BinaryIO,
    filename: str,
    *,
    policy: StoragePolicy = DEFAULT_POLICY,
    declared_media: str | None = None,
    reading: bool = False,
) -> str:
    """Verify a sealed FD through one bounded readonly namespace copy without passing secrets or host paths.

    ``reading`` is for a file the user gave: links and chart data in an Office file are then
    accepted (ADR-202 D13), and so are the PLAIN_TEXT_SUFFIXES, as plain text (D14). A caller
    that writes a new file keeps it off; one that writes a copy also compares it with the
    source (office_source_parts).
    """
    name = normalize_filename(filename, plain_text=reading)
    suffix = name.rsplit(".", 1)[1].lower()
    rewind_native_input(source)
    command = sandbox_command(
        [
            "/venv/bin/python",
            "-m",
            "src.infrastructure.file_verifier_worker",
            suffix,
            json.dumps(asdict(policy), separators=(",", ":")),
            *(["reading"] if reading else []),
        ]
    )
    try:
        with tempfile.TemporaryFile() as verdict:
            result = run_sandbox(
                command,
                stdin=source,
                stdout=verdict,
                stderr=subprocess.DEVNULL,
                timeout=VERIFIER_WALL_SECONDS,
                env={},
                close_fds=True,
                start_new_session=True,
            )
            verdict.seek(0)
            output = verdict.read(4097)
    except subprocess.TimeoutExpired:
        raise StoragePolicyError("verification_timeout", 413) from None
    except OSError:
        raise StoragePolicyError("verification_unavailable", 503) from None
    finally:
        rewind_native_input(source)
    if result.returncode or len(output) > 4096:
        raise StoragePolicyError("verification_unavailable", 503)
    try:
        payload = json.loads(output)
    except (ValueError, UnicodeError):
        raise StoragePolicyError("verification_unavailable", 503) from None
    if not isinstance(payload, dict):
        raise StoragePolicyError("verification_unavailable", 503)
    if "error" in payload:
        raise verdict_error(payload)
    if set(payload) != {"media_type"} or not isinstance(payload["media_type"], str):
        raise StoragePolicyError("verification_unavailable", 503)
    validate_detected_media(
        "source.txt" if suffix in PLAIN_TEXT_SUFFIXES else name,
        payload["media_type"],
        declared_media=declared_media,
    )
    logger.info(
        "file_content_verified media_type=%s verification_version=1",
        payload["media_type"],
    )
    return payload["media_type"]
