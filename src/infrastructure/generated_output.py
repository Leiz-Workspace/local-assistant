"""Verify one file a code.run program wrote before it may become an artifact (ADR-209 §6).

Images and text go through the same sandboxed media sniff as an upload (``verify_file``) plus
the text checks of office creation. DOCX, XLSX, PPTX and PDF outputs get the media sniff and
then the office worker's sandboxed verify mode (no macros, OLE, embeddings, actions or external
links; workbook formulas on the allowlist; zip caps). An edited copy may keep the links and
chart data the user's own file has: the worker compares both (ADR-202 D13). SVG and JSON have
no upload media type, so they get the verify mode only. Without an office worker those six
types are refused as unsupported. The host never parses an office package to accept it; after a refusal it only
lists the ZIP member names (``refusal_reason``) to name a finite reason for the model.
"""

from __future__ import annotations

import asyncio
import io
import struct
import tempfile
import zipfile
from dataclasses import replace

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    PLAIN_TEXT_SUFFIXES,
    StoragePolicyError,
)
from src.application.services.web_fetch_tasks import finish_owned, spawn_owned
from src.infrastructure.artifact_store import MEDIA_BY_SUFFIX
from src.infrastructure.office_create import OfficeWorkerError
from src.infrastructure.office_reading import CHART_DATA
from src.infrastructure.office_output_checks import (
    FORBIDDEN_MEMBERS,
    MAX_PARTS,
    OutputRejected,
    verify_no_new_risk,
    decode_text,
    verify_csv_output,
    verify_markdown_output,
)

# As much as an upload: a copy of the largest file the app reads can be kept.
MAX_OUTPUT_FILE_BYTES = 50 * 1024 * 1024
VERIFY_SECONDS = 30
# Suffixes verified here; anything else is refused.
SNIFFED = frozenset({"png", "jpg", "jpeg", "csv", "txt", "md"})
# Verified by the office worker's verify mode, after the media sniff for the first four.
OFFICE_SNIFFED = frozenset({"docx", "xlsx", "pptx", "pdf"})
OFFICE_ONLY = frozenset({"svg", "json"})
OFFICE_VERIFIED = OFFICE_SNIFFED | OFFICE_ONLY
# Office worker codes as output codes; anything unlisted is a refusal of the file.
WORKER_CODES = {
    "output_limits_exceeded": "output_too_large",
    "plan_too_large": "output_too_large",
    "create_timeout": "output_verify_timeout",
    "convert_timeout": "output_verify_timeout",
    "create_busy": "output_verify_unavailable",
    "create_unavailable": "output_verify_unavailable",
    "create_cleanup_uncertain": "output_verify_unavailable",
}
OUTPUT_POLICY = replace(DEFAULT_POLICY, max_file_bytes=MAX_OUTPUT_FILE_BYTES)
CODES = {
    "output_type_unsupported": 415,
    "output_rejected": 422,
    "output_too_large": 413,
    "output_verify_unavailable": 503,
    "output_verify_timeout": 504,
}


# ADR-222 §10: the finite reason of an output_rejected refusal, for the code.run observation
# and the host notice. The code stays output_rejected; the reason only names why.
REASONS = frozenset(
    {
        "duplicate_part_name",
        "active_content",
        "invalid_package",
        "formula_refused",
        "file_type_mismatch",
        "invalid_name",
        "verification_failed",
        # ADR-222 §12.9: a files-layout office output that does not open, or equals an input.
        "unreadable",
        "no_change",
    }
)
ZIP_SUFFIXES = frozenset({"docx", "xlsx", "pptx"})
# The media sniff's own refusal codes: only a real type mismatch is file_type_mismatch; a
# refused content (invalid_file_content) is verification_failed. A link or chart data the
# user's own file does not have is still refused here (ADR-202 D13).
SNIFF_REASONS = {
    "file_type_mismatch": "file_type_mismatch",
    "image_format_unsupported": "file_type_mismatch",
    "office_macro": "active_content",
    "office_embedded_object": "active_content",
    "office_external_link": "active_content",
}
SNIFF_TOO_LARGE = frozenset(
    {"image_too_large", "document_too_large", "verification_limits_exceeded"}
)


class GeneratedOutputError(Exception):
    """Carry one finite refusal code of a generated file and, for a refusal, its reason."""

    def __init__(self, code, reason=None):
        self.code = code if code in CODES else "output_rejected"
        self.status = CODES[self.code]
        self.reason = (
            reason if self.code == "output_rejected" and reason in REASONS else None
        )
        if self.code == "output_rejected" and self.reason is None:
            self.reason = "verification_failed"
        super().__init__(self.code)


# The end-of-archive record and the largest central directory package_reason reads: about
# MAX_PARTS entries with names of a few hundred bytes. A bigger, ZIP64 or inconsistent
# directory gets no reason (verification_failed), so the host never allocates its entries.
EOCD = b"PK\x05\x06"
EOCD_SIZE = 22
EOCD_SCAN = EOCD_SIZE + 65535
MAX_DIRECTORY_BYTES = MAX_PARTS * 512


def directory_bounded(content):
    """True when the ZIP's end record declares a small, consistent, non-ZIP64 directory.

    The same shape check as file_content_verifier.archive_preflight, before ZipFile reads
    any entry: one disk, at most MAX_PARTS entries, no ZIP64 marker or locator, and the
    directory ends right where the end record starts.
    """
    tail = content[-EOCD_SCAN:]
    marker = tail.rfind(EOCD)
    if marker < 0 or len(tail) - marker < EOCD_SIZE:
        return False
    (
        _,
        disk,
        directory_disk,
        on_disk,
        total,
        directory_size,
        directory_offset,
        comment,
    ) = struct.unpack_from("<4s4H2LH", tail, marker)
    start = len(content) - len(tail) + marker
    return not (
        disk
        or directory_disk
        or on_disk != total
        or total == 0xFFFF
        or total > MAX_PARTS
        or directory_size == 0xFFFFFFFF
        or directory_offset == 0xFFFFFFFF
        or directory_size > MAX_DIRECTORY_BYTES
        or marker + EOCD_SIZE + comment != len(tail)
        or directory_offset + directory_size != start
        or b"PK\x06\x07" in content[max(0, start - 20) : start]
    )


def package_reason(content):
    """Name why an already refused OOXML package fails, from its member names only, or None.

    Reads the ZIP central directory (no member is decompressed or parsed), and only after
    ``directory_bounded`` accepted its end record. Duplicate member names (a slide part
    copied by hand, zipfile's "Duplicate name") come first, then macro/OLE/external
    members; a byte string that is no ZIP is an invalid package.
    """
    if not content.startswith(b"PK") or content.rfind(EOCD) < 0:
        return "invalid_package"
    if not directory_bounded(content):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as package:
            entries = package.infolist()
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, EOFError):
        return "invalid_package"
    if len(entries) > MAX_PARTS:
        return None
    names = [item.filename.casefold() for item in entries if not item.is_dir()]
    if len(set(names)) != len(names):
        return "duplicate_part_name"
    names = [name for name in names if not CHART_DATA.fullmatch(name)]
    if any(word in name for name in names for word in FORBIDDEN_MEMBERS):
        return "active_content"
    return None


def refusal_reason(content, suffix, fallback="verification_failed"):
    """The finite reason of a refused output: the package's own, else ``fallback``."""
    if suffix in ZIP_SUFFIXES and type(content) is bytes:
        try:
            reason = package_reason(content)
        except Exception:
            reason = None
        if reason is not None:
            return reason
    return fallback


def sniff(content, suffix, reading=False):
    """Run the shared sandboxed verifier over the bytes, as an upload of that type would be.

    ``reading``: links and chart data pass here; the worker compares them with the source.
    """
    from src.infrastructure.file_verifier import verify_file

    with tempfile.TemporaryFile() as stream:
        stream.write(content)
        stream.flush()
        stream.seek(0)
        return verify_file(
            stream, f"output.{suffix}", policy=OUTPUT_POLICY, reading=reading
        )


def text_checks(content, suffix):
    """Apply the office-creation text checks; returns the checks record."""
    if suffix == "csv":
        return verify_csv_output(content)
    if suffix == "md":
        return verify_markdown_output(content) or {}
    if suffix == "txt":
        return {"characters": len(decode_text(content))}
    return {}


async def owned(function, *arguments):
    """Run blocking verification in a thread and join it before cancellation propagates."""
    task = spawn_owned(asyncio.to_thread(function, *arguments))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await finish_owned(task)
        except Exception:
            pass
        raise


async def office_checks(content, suffix, office):
    """Sniff office and PDF bytes like an upload, then run the worker's verify mode.

    The sniff has its own bound; the worker keeps its own (it waits for the shared slot at
    most ``SLOT_WAIT_SECONDS``, then runs at most ``office_create.VERIFY_SECONDS``).
    """
    if suffix in OFFICE_SNIFFED:
        async with asyncio.timeout(VERIFY_SECONDS):
            sources = bool(getattr(office, "inputs", ()))
            await owned(sniff, content, suffix, sources and suffix != "pdf")
    try:
        return await office.verify(content, suffix)
    except OfficeWorkerError as error:
        code = WORKER_CODES.get(error.code, "output_rejected")
        # An open-mode refusal (office_create.OfficeOutputRefused) names its own reason.
        reason = getattr(error, "reason", None) if code == "output_rejected" else None
        if code == "output_rejected" and reason is None:
            reason = await owned(
                refusal_reason,
                content,
                suffix,
                "formula_refused"
                if error.code in {"output_formula_refused", "formula_refused"}
                else "verification_failed",
            )
        raise GeneratedOutputError(code, reason) from None


class OpenCheckedOffice:
    """An office worker whose verify compares the file with ``inputs``, the user's own files.

    ADR-222 §12.9 (files layout): ``verify(content, suffix)`` keeps the call shape every
    caller and stub uses, and runs the worker's open mode (H7 unreadable, S5b no_change).
    Without ``opens`` the inputs only say which links and chart data the file may keep.
    """

    def __init__(self, office, inputs=(), opens=True):
        self.office = office
        self.inputs = tuple(inputs)
        self.opens = opens

    async def verify(self, content, suffix):
        return await self.office.verify(
            content, suffix, open_check=self.opens, inputs=self.inputs
        )


def open_checked(office, inputs=(), opens=True):
    """``office`` wrapped for the comparison; None or an office without verify stays as it is."""
    if office is None or not callable(getattr(office, "verify", None)):
        return office
    return OpenCheckedOffice(office, inputs, opens)


async def verify_generated_output(
    content, suffix, *, office=None, open_check=False, inputs=()
):
    """Return (media_type, checks) for verified bytes, or raise GeneratedOutputError.

    ``open_check`` (ADR-222 §12.9, files layout): office outputs must also open and differ
    from every one of ``inputs`` (bytes of the user's files); without it nothing changes.
    """
    if open_check:
        office = open_checked(office, inputs)
    if type(content) is not bytes or not content:
        raise GeneratedOutputError("output_rejected")
    if len(content) > MAX_OUTPUT_FILE_BYTES:
        raise GeneratedOutputError("output_too_large")
    suffix = suffix.lower() if isinstance(suffix, str) else ""
    if suffix in OFFICE_VERIFIED:
        if office is None or not callable(getattr(office, "verify", None)):
            raise GeneratedOutputError("output_type_unsupported")
    elif suffix not in SNIFFED:
        raise GeneratedOutputError("output_type_unsupported")
    try:
        if suffix in OFFICE_VERIFIED:
            checks = await office_checks(content, suffix, office)
        else:
            async with asyncio.timeout(VERIFY_SECONDS):
                await owned(sniff, content, suffix)
                checks = await owned(text_checks, content, suffix)
    except TimeoutError:
        raise GeneratedOutputError("output_verify_timeout") from None
    except StoragePolicyError as error:
        if error.code == "verification_timeout":
            raise GeneratedOutputError("output_verify_timeout") from None
        if error.code.endswith("_unavailable"):
            raise GeneratedOutputError("output_verify_unavailable") from None
        if error.code in SNIFF_TOO_LARGE:
            raise GeneratedOutputError("output_too_large") from None
        fallback = SNIFF_REASONS.get(error.code, "verification_failed")
        reason = await owned(refusal_reason, content, suffix, fallback)
        raise GeneratedOutputError("output_rejected", reason) from None
    except OutputRejected as error:
        if getattr(error, "code", "") == "output_limits_exceeded":
            raise GeneratedOutputError("output_too_large") from None
        raise GeneratedOutputError("output_rejected", "verification_failed") from None
    return MEDIA_BY_SUFFIX[suffix], dict(checks) if isinstance(checks, dict) else {}


async def verify_text_copy(content, suffix, source, *, office=None):
    """Return (media_type, checks) of an edited copy of the user's own text or code file.

    The copy must be sound plain text, which is all it is ever served as, and may add nothing
    that could run beyond what the file already had (``verify_no_new_risk``). A JSON file
    that was sound stays sound.
    """
    suffix = suffix.lower() if isinstance(suffix, str) else ""
    if suffix not in PLAIN_TEXT_SUFFIXES | {"csv", "md", "txt"}:
        raise GeneratedOutputError("output_type_unsupported")
    if suffix in OFFICE_ONLY and office is not None:
        try:
            return await verify_generated_output(content, suffix, office=office)
        except GeneratedOutputError as error:
            if error.code != "output_rejected":
                raise
            try:
                await verify_generated_output(source, suffix, office=office)
            except GeneratedOutputError:
                pass
            else:
                raise error from None
    if type(content) is not bytes or not content:
        raise GeneratedOutputError("output_rejected")
    if len(content) > MAX_OUTPUT_FILE_BYTES:
        raise GeneratedOutputError("output_too_large")
    try:
        async with asyncio.timeout(VERIFY_SECONDS):
            await owned(sniff, content, suffix, True)
            characters = await owned(verify_no_new_risk, content, source, suffix)
    except TimeoutError:
        raise GeneratedOutputError("output_verify_timeout") from None
    except StoragePolicyError as error:
        if error.code.endswith("_unavailable"):
            raise GeneratedOutputError("output_verify_unavailable") from None
        raise GeneratedOutputError("output_rejected", "verification_failed") from None
    except OutputRejected:
        raise GeneratedOutputError("output_rejected", "verification_failed") from None
    return MEDIA_BY_SUFFIX[suffix], {"characters": characters}
