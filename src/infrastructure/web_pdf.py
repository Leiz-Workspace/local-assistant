"""Read the text of one PDF from the web in a sandbox without network, files or Python.

Only text leaves the sandbox, so a PDF with scripts, forms or attachments is read like any
other; the stored-file verifier, which refuses those, guards files that are kept (ADR-067).
"""

import asyncio
import contextlib
import logging
import os
import signal

from src.application.services.web_fetch_policy import WebFetchError
from src.application.services.web_fetch_tasks import finish_owned, spawn_owned
from src.infrastructure.static_web_text import MAX_TEXT_BYTES, TRUNCATED_MARKER

logger = logging.getLogger(__name__)
PDF_SECONDS = 5
MEMORY_BYTES = 1 << 30
# Layout spaces are dropped later, so the raw text may be much longer than what is kept.
MAX_RAW_BYTES = 4 * MAX_TEXT_BYTES
COMMAND = (
    "/usr/bin/bwrap",
    "--unshare-all",
    "--die-with-parent",
    "--cap-drop",
    "ALL",
    "--clearenv",
    "--ro-bind",
    "/usr",
    "/usr",
    "--symlink",
    "usr/lib",
    "/lib",
    "--symlink",
    "usr/lib64",
    "/lib64",
    "--tmpfs",
    "/tmp",
    "--chdir",
    "/tmp",
    "--",
    "/usr/bin/prlimit",
    f"--as={MEMORY_BYTES}",
    f"--cpu={PDF_SECONDS}",
    "--core=0",
    "--fsize=33554432",
    "/usr/bin/pdftotext",
    "-q",
    "-enc",
    "UTF-8",
    "-",
    "-",
)


def page_text(raw):
    """Label each page and tidy its lines, clipped to MAX_TEXT_BYTES; None when no page has text."""
    pages = raw.decode("utf-8", "ignore").split("\f")
    blocks = []
    for number, page in enumerate(pages, 1):
        lines = [" ".join(line.split()) for line in page.splitlines()]
        body = "\n".join(line for line in lines if line)
        if body:
            blocks.append(f"[Trang {number}]\n{body}")
    return "\n\n".join(blocks) or None


async def exchange(process, body):
    """Feed the file and read at most MAX_RAW_BYTES + 1 of text, leaving a longer document early."""

    async def feed():
        try:
            process.stdin.write(body)
            await process.stdin.drain()
            process.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

    feeder = asyncio.create_task(feed())
    out = bytearray()
    try:
        while len(out) <= MAX_RAW_BYTES:
            chunk = await process.stdout.read(65536)
            if not chunk:
                await process.wait()
                break
            out += chunk
    finally:
        feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)
    return bytes(out)


async def read_pdf(body):
    """Return the labelled page text of a PDF, or raise a finite fetch error."""
    if b"%PDF-" not in body[:1024]:
        raise WebFetchError("web_fetch_media_unsupported")
    process = await asyncio.create_subprocess_exec(
        *COMMAND,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={},
        cwd="/",
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(PDF_SECONDS + 1):
            raw = await exchange(process, body)
    except TimeoutError:
        logger.info("web_pdf_worker_stopped reason=time")
        raise WebFetchError("web_fetch_timeout") from None
    finally:
        if process.returncode is None:
            # The whole group: killed this early, the outer bwrap alone would leave its child,
            # which holds the pipes and so this wait.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await finish_owned(spawn_owned(process.wait()))
    cut = len(raw) > MAX_RAW_BYTES
    # bwrap reports a command killed by a signal as 128 + the signal.
    if not cut and process.returncode in {128 + signal.SIGXCPU, 128 + signal.SIGKILL}:
        logger.info("web_pdf_worker_stopped reason=cpu")
        raise WebFetchError("web_fetch_timeout")
    text = page_text(raw[:MAX_RAW_BYTES])
    if text is None:
        logger.info("web_pdf_worker_failed code=%d", process.returncode)
        raise WebFetchError(
            "web_fetch_pdf_invalid" if process.returncode else "web_fetch_pdf_no_text"
        )
    if cut or len(text.encode()) > MAX_TEXT_BYTES:
        room = MAX_TEXT_BYTES - len(TRUNCATED_MARKER.encode())
        text = text.encode()[:room].decode("utf-8", "ignore").rstrip()
        text += TRUNCATED_MARKER
    logger.info("web_pdf_worker_complete bytes=%d cut=%s", len(body), cut)
    return text
