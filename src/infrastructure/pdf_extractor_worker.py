"""Constrain native PDF parsing and return all page text or a sanitized failure."""

import json
import logging
import os
import resource
import sys

logger = logging.getLogger(__name__)


def worker_options(arguments, default):
    """Read the optional source size bound, prefix text budget and first page; none keeps the defaults."""
    from dataclasses import replace

    from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES
    from src.infrastructure.pdf_extractor import (
        MAX_EXTRACTION_PAGES,
        MAX_PREFIX_TEXT_BYTES,
    )

    if not arguments:
        return default, None, 1
    if len(arguments) not in (2, 3) or not all(
        value.isascii() and value.isdigit() and len(value) <= 9 for value in arguments
    ):
        raise ValueError("invalid_extractor_options")
    size, budget, *rest = (int(value) for value in arguments)
    first = rest[0] if rest else 1
    if (
        not default.chunk_bytes <= size <= MAX_WORKER_SOURCE_BYTES
        or not 1 <= budget <= MAX_PREFIX_TEXT_BYTES
        or not 1 <= first <= MAX_EXTRACTION_PAGES
    ):
        raise ValueError("invalid_extractor_options")
    return replace(default, max_file_bytes=size), budget, first


def main() -> int:
    """Set hard limits before parser imports and never serialize parser exception details."""
    from src.infrastructure.file_verifier import (
        VERIFIER_CPU_SECONDS,
        VERIFIER_MEMORY_BYTES,
    )

    resource.setrlimit(
        resource.RLIMIT_AS, (VERIFIER_MEMORY_BYTES, VERIFIER_MEMORY_BYTES)
    )
    resource.setrlimit(
        resource.RLIMIT_CPU, (VERIFIER_CPU_SECONDS, VERIFIER_CPU_SECONDS + 1)
    )
    resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024 * 1024, 8 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    os.umask(0o077)
    from src.application.services.file_storage_policy import (
        DEFAULT_POLICY,
        StoragePolicyError,
    )
    from src.infrastructure.pdf_extractor import (
        EXTRACTOR_VERSION,
        MAX_DOCUMENT_TEXT_BYTES,
        MAX_PAGE_TEXT_BYTES,
    )

    try:
        from pypdf import PdfReader

        from src.infrastructure.file_content_verifier import verify_pdf

        policy, budget, first = worker_options(sys.argv[1:], DEFAULT_POLICY)
        with os.fdopen(os.dup(0), "rb") as source:
            if os.fstat(source.fileno()).st_size > policy.max_file_bytes:
                raise StoragePolicyError("extraction_limits_exceeded", 413)
            verify_pdf(source, policy)
            source.seek(0)
            reader = PdfReader(source, strict=True)
            pages = []
            total = 0
            for number, page in enumerate(reader.pages, 1):
                if number < first:
                    # Pages before a requested range are counted but never parsed for text.
                    continue
                text = page.extract_text(extraction_mode="plain") or ""
                size = len(text.encode("utf-8"))
                total += size
                if size > MAX_PAGE_TEXT_BYTES or total > MAX_DOCUMENT_TEXT_BYTES:
                    raise StoragePolicyError("extraction_limits_exceeded", 413)
                pages.append({"page_number": number, "text": text})
                if budget is not None and total > budget:
                    break
        result = {"extractor": EXTRACTOR_VERSION, "pages": pages}
        if budget is not None:
            result["page_count"] = len(reader.pages)
    except MemoryError:
        result = {"error": "extraction_limits_exceeded"}
    except StoragePolicyError as error:
        result = {
            "error": "extraction_limits_exceeded"
            if error.code.endswith(("exceeded", "too_large"))
            else "invalid_pdf_content"
        }
    except Exception:
        result = {"error": "invalid_pdf_content"}
    logger.info("pdf_extraction_worker_finished accepted=%s", "pages" in result)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
