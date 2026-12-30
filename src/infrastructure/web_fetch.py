"""Own one explicit bounded public fetch through validated redirects and static untrusted evidence extraction."""

import asyncio
import hashlib
import json
import logging
from dataclasses import asdict, replace
from urllib.parse import urljoin

from src.application.ports.web_fetch import FetchedPage, PublicResponse
from src.application.services.web_fetch_policy import (
    FETCH_BODY_BYTES,
    PDF_MEDIA,
    WebFetchError,
    header_map,
    public_address,
    public_url,
    representation,
)
from src.application.services.web_fetch_tasks import finish_owned
from src.infrastructure.public_https import REDIRECT_STATUSES, PublicHTTPSClient
from src.infrastructure.static_page_worker import read_page
from src.infrastructure.web_pdf import read_pdf
from src.infrastructure.static_web_text import MAX_TEXT_BYTES, TRUNCATED_MARKER

logger = logging.getLogger(__name__)
TOTAL_SECONDS = 15
RESULT_BYTES = 262144


def encoded_page(page):
    """The page's complete JSON evidence, as the result budget counts it."""
    return json.dumps(asdict(page), ensure_ascii=False, allow_nan=False).encode()


def fit_page(page, limit=RESULT_BYTES):
    """Return the page and its encoded evidence within ``limit`` bytes, clipping text if needed.

    The text is already at most MAX_TEXT_BYTES, but JSON escaping (quotes, backslashes,
    control characters) can double it. Such a page used to fail the whole fetch (live
    2026-12-05: a shop page found by web.search failed with web_fetch_text_limit and the file
    was created without prices); the text is now clipped to the longest prefix that fits,
    marked like any clipped page, and its hash covers the kept text. A caller that wraps the
    page in a larger record (web evidence) passes a smaller ``limit``.
    """
    if type(limit) is not int or not 4096 <= limit <= RESULT_BYTES:
        raise ValueError("invalid_result_limit")
    encoded = encoded_page(page)
    if len(encoded) <= limit:
        return page, encoded
    text = page.text.removesuffix(TRUNCATED_MARKER)
    own = len(json.dumps(page.text, ensure_ascii=False).encode())
    budget = limit - (len(encoded) - own)

    def fits(count):
        # The kept text also stays within MAX_TEXT_BYTES once the marker is added: an
        # unclipped 131072-byte page could otherwise grow by the marker (review of 3b105a3).
        kept = text[:count].rstrip() + TRUNCATED_MARKER
        return (
            len(kept.encode()) <= MAX_TEXT_BYTES
            and len(json.dumps(kept, ensure_ascii=False).encode()) <= budget
        )

    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    kept = text[:low].rstrip()
    if not kept:
        raise WebFetchError("web_fetch_text_limit")
    kept += TRUNCATED_MARKER
    page = replace(
        page, text=kept, text_sha256=hashlib.sha256(kept.encode()).hexdigest()
    )
    encoded = encoded_page(page)
    if len(encoded) > limit:
        raise WebFetchError("web_fetch_text_limit")
    logger.info("web_fetch_text_escaped_clip kept_chars=%d", len(kept))
    return page, encoded


create_task = asyncio.create_task


class BoundedWebFetcher:
    """Retain one nonqueued fetch until owned DNS/TLS/request cleanup finishes, without API or model startup."""

    def __init__(self, *, client=None, result_bytes=RESULT_BYTES, pdf=False):
        """Bind an inert trusted network port and finite in-memory ownership state without opening a socket.

        ``pdf`` also reads PDF files; the evidence paths, which pin HTML and plain text, leave it off.
        """
        if type(result_bytes) is not int or not 4096 <= result_bytes <= RESULT_BYTES:
            raise ValueError("invalid_result_limit")
        self.client = client if client is not None else PublicHTTPSClient(pdf=pdf)
        self.pdf = pdf
        self.result_bytes = result_bytes
        self.admission = asyncio.Lock()
        self.operations = set()
        self.closing = False
        logger.info("web_fetch_service_initialized")

    async def run(self, requested):
        """Fetch at most four fully validated hops and bind complete static text to the actual final body/URL."""
        target = public_url(requested)
        redirects, seen = [], set()
        async with asyncio.timeout(TOTAL_SECONDS):
            while True:
                if target.url in seen:
                    raise WebFetchError("web_fetch_redirect_invalid")
                seen.add(target.url)
                response = await self.client.get(target.url)
                if (
                    type(response) is not PublicResponse
                    or type(response.status) is not int
                    or type(response.body) is not bytes
                ):
                    raise WebFetchError("web_fetch_response_invalid")
                public_address(response.pinned_address)
                headers = header_map(response.headers)
                if response.status in REDIRECT_STATUSES:
                    if len(redirects) >= 3:
                        raise WebFetchError("web_fetch_redirect_limit")
                    location = headers.get("location")
                    if (
                        not location
                        or len(location) > 2048
                        or location != location.strip()
                    ):
                        raise WebFetchError("web_fetch_redirect_invalid")
                    # A fragment is client-only and never sent; drop it before the strict URL policy.
                    try:
                        following = public_url(
                            urljoin(target.url, location.split("#", 1)[0])
                        )
                    except (WebFetchError, ValueError):
                        raise WebFetchError("web_fetch_redirect_invalid") from None
                    redirects.append((target.url, following.url))
                    target = following
                    logger.info("web_fetch_redirect_validated count=%d", len(redirects))
                    continue
                if response.status != 200:
                    raise WebFetchError("web_fetch_http_status", response.status)
                media, encoding = representation(
                    response.headers, FETCH_BODY_BYTES, pdf=self.pdf
                )
                if media == PDF_MEDIA:
                    title, canonical = None, None
                    text = await read_pdf(response.body)
                else:
                    title, text, canonical = await read_page(
                        response.body, media, encoding, target.url
                    )
                result = FetchedPage(
                    requested,
                    target.url,
                    tuple(redirects),
                    media,
                    title,
                    text,
                    hashlib.sha256(response.body).hexdigest(),
                    hashlib.sha256(text.encode()).hexdigest(),
                    canonical,
                )
                result, encoded = fit_page(result, self.result_bytes)
                logger.info("web_fetch_evidence_complete bytes=%d", len(encoded))
                return result

    async def fetch(self, url):
        """Own one child operation, joining repeated cancellation and rejecting new work before any network activity."""
        public_url(url)
        if self.closing:
            raise WebFetchError("web_fetch_closed")
        if self.admission.locked():
            raise WebFetchError("web_fetch_busy")
        await self.admission.acquire()
        caller, task = asyncio.current_task(), None
        pending = None
        try:
            self.operations.add(caller)
            pending = self.run(url)
            try:
                task = create_task(pending)
            except BaseException:
                pending.close()
                raise
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                task.cancel()
                try:
                    await finish_owned(task)
                except BaseException:
                    logger.info("web_fetch_cancelled_operation_joined")
                raise
        except asyncio.CancelledError:
            raise
        except WebFetchError:
            logger.info("web_fetch_operation_rejected")
            raise
        except TimeoutError:
            raise WebFetchError("web_fetch_timeout") from None
        except Exception:
            raise WebFetchError("web_fetch_internal") from None
        finally:
            self.operations.discard(caller)
            self.admission.release()
            logger.info("web_fetch_operation_closed")

    async def shutdown(self):
        """Close admission and cancel/join only owning callers without touching search, models or unrelated resources."""
        self.closing = True
        tasks = [task for task in self.operations if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await finish_owned(task)
            except BaseException:
                logger.info("web_fetch_shutdown_request_joined")
        logger.info("web_fetch_shutdown_complete")
