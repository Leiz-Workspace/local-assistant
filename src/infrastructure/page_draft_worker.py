"""Render PDF pages in gray and read them with Tesseract inside the sandbox, at low priority."""

import json
import logging
import os
import resource
import sys
import time

logger = logging.getLogger(__name__)
# The long side of the picture: an A4 page at 150 dpi. A larger page is not drawn larger.
LONG_SIDE = 1754
RASTER_BYTES = 6 * 1024 * 1024
# No page is begun after this: the last one, two children at their limits, still fits the wall.
WORK_SECONDS = 40
CPU_SECONDS = 8
MEMORY_BYTES = 512 * 1024**2


def draft_text(source, number, languages):
    """Return the words of one page in reading order, or "" when it cannot be drawn or read."""
    from src.application.services.file_storage_policy import StoragePolicyError
    from src.infrastructure.ocr_worker import child_output
    from src.infrastructure.page_draft import MAX_DRAFT_TEXT_BYTES

    page = str(number)
    try:
        raster = child_output(
            [
                *("/usr/bin/pdftoppm", "-f", page, "-l", page, "-singlefile"),
                *("-scale-to", str(LONG_SIDE), "-gray", "-"),
            ],
            source=source,
            limit=RASTER_BYTES,
        )
        data = child_output(
            ["/usr/bin/tesseract", "stdin", "stdout", "-l", languages, "--psm", "3"],
            data=raster,
            timeout=10,
        )
    except StoragePolicyError:
        return ""
    words = " ".join(data.decode("utf-8", "replace").split()).encode("utf-8")
    return words[:MAX_DRAFT_TEXT_BYTES].decode("utf-8", "ignore")


def worker_options(arguments):
    """Read the source size bound, the languages and the page numbers; anything else is refused."""
    from src.application.services.file_storage_policy import DEFAULT_POLICY
    from src.infrastructure.file_verifier import MAX_WORKER_SOURCE_BYTES
    from src.infrastructure.ocr_languages import is_valid
    from src.infrastructure.page_draft import DRAFT_PAGES
    from src.infrastructure.page_probe import valid_numbers

    size, languages, numbers = arguments
    size, numbers = int(size), [int(number) for number in numbers.split(",")]
    if (
        not DEFAULT_POLICY.chunk_bytes <= size <= MAX_WORKER_SOURCE_BYTES
        or not is_valid(languages)
        or not valid_numbers(numbers)
        or len(numbers) > DRAFT_PAGES
    ):
        raise ValueError("invalid_draft_options")
    return size, languages, numbers


def main() -> int:
    """Set hard limits, which each child inherits, and put the texts in place of the pictures."""
    started = time.monotonic()
    os.nice(10)
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS + 1))
    resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024**2, 8 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    pages = []
    try:
        size, languages, numbers = worker_options(sys.argv[1:])
        with os.fdopen(os.dup(0), "rb") as source:
            if os.fstat(source.fileno()).st_size > size:
                raise ValueError("source_too_large")
            for number in numbers:
                if pages and time.monotonic() - started > WORK_SECONDS:
                    break
                pages.append([number, draft_text(source, number, languages)])
    except Exception:
        # The caller refuses an answer without pages.
        pages = []
    with os.fdopen(os.dup(1), "r+b") as output:
        output.seek(0)
        output.truncate()
        output.write(json.dumps({"pages": pages}, ensure_ascii=False).encode("utf-8"))
    logger.info("page_draft_worker_finished pages=%d", len(pages))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
