"""Read one web page in a short-lived process, so a hostile page can only cost that process.

libxml2 parses in one uninterruptible call: a page with one very long tag held the event loop
for 19 seconds, and no timeout could stop it (review of 2026-12-27, ADR-067).
"""

import asyncio
import json
import logging
import resource
import signal
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from src.application.services.web_fetch_policy import WebFetchError  # noqa: E402
from src.application.services.web_fetch_tasks import finish_owned, spawn_owned  # noqa: E402
from src.infrastructure.static_web_text import extract_static  # noqa: E402

logger = logging.getLogger(__name__)
# The slowest of 84 real pages took 0.2 s; the limits only meet hostile ones.
PAGE_SECONDS = 5
MEMORY_BYTES = 1 << 30


async def read_page(raw, media, encoding, final_url):
    """Return title, text and canonical claim of a page, or raise the extractor's finite error."""
    header = json.dumps([media, encoding, final_url]).encode()
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        __file__,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={},
        cwd="/",
    )
    try:
        async with asyncio.timeout(PAGE_SECONDS):
            out, _ = await process.communicate(header + b"\n" + raw)
    except TimeoutError:
        logger.info("web_page_worker_stopped reason=time")
        raise WebFetchError("web_fetch_timeout") from None
    finally:
        if process.returncode is None:
            process.kill()
            await finish_owned(spawn_owned(process.wait()))
    if process.returncode == -signal.SIGXCPU:
        logger.info("web_page_worker_stopped reason=cpu")
        raise WebFetchError("web_fetch_timeout")
    if process.returncode:
        logger.info("web_page_worker_failed code=%d", process.returncode)
        raise WebFetchError("web_fetch_html_invalid")
    result = json.loads(out)
    if "code" in result:
        raise WebFetchError(result["code"])
    logger.info("web_page_worker_complete bytes=%d", len(raw))
    return result["title"], result["text"], result["canonical"]


def main():
    """Read the header line and the page from stdin and write one JSON result."""
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (PAGE_SECONDS, PAGE_SECONDS + 1))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    media, encoding, final_url = json.loads(sys.stdin.buffer.readline())
    try:
        title, text, canonical = extract_static(
            sys.stdin.buffer.read(), media, encoding, final_url
        )
        result = {"title": title, "text": text, "canonical": canonical}
    except WebFetchError as error:
        result = {"code": error.code}
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
