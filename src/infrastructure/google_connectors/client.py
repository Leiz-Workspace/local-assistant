"""Sign and send one bounded Google API request built only from the pinned endpoint table.

The client sends requests straight to its transport rather than through ``httpx.AsyncClient``:
the client logs every request URL at INFO, and Google URLs carry file, message and event
identifiers. Sending directly also means no environment proxy, no cookie jar and no redirect
following can apply. Logs carry only method, service, status and finite code.
"""

import asyncio
import logging

import httpx

from src.infrastructure.google_connectors.policy import (
    MAX_ERROR_BYTES,
    MAX_RESPONSE_BYTES,
    GoogleApiError,
    accepted_media,
    build_target,
    check_write_body,
    error_reasons,
    invalid,
    parse_json_object,
    request_body,
    status_code,
)
from src.infrastructure.google_connectors.transport import PinnedGoogleTransport

logger = logging.getLogger(__name__)
TIMEOUT = httpx.Timeout(10, connect=3)
OVERALL_SECONDS = 15
USER_AGENT = "Aevra/0.1"


def media_type(headers):
    """Return the lower-case media type and charset parameter of a response."""
    fields = headers.get("content-type", "").split(";")
    charset = None
    for field in fields[1:]:
        name, _, value = field.strip().partition("=")
        if name.strip().lower() == "charset":
            charset = value.strip().strip('"').lower()
    return fields[0].strip().lower(), charset


def declared_length(headers):
    """Return a well-formed Content-Length, None when absent, or fail on a malformed value."""
    value = headers.get("content-length")
    if value is None:
        return None
    if not value.isascii() or not value.isdigit() or len(value) > 12:
        raise GoogleApiError("google_response_invalid")
    return int(value)


async def read_capped(response, limit, code):
    """Read raw bytes, failing with code as soon as the running total passes limit."""
    raw = bytearray()
    async for chunk in response.aiter_raw():
        if len(raw) + len(chunk) > limit:
            raise GoogleApiError(code)
        raw.extend(chunk)
    return bytes(raw)


async def error_code(response):
    """Map an error status, reading at most 16 KiB of a JSON error body only to find Google's reason."""
    reasons = ()
    media, _ = media_type(response.headers)
    try:
        length = declared_length(response.headers)
    except GoogleApiError:
        length = MAX_ERROR_BYTES + 1
    if media == "application/json" and (length is None or length <= MAX_ERROR_BYTES):
        try:
            reasons = error_reasons(
                await read_capped(response, MAX_ERROR_BYTES, "google_body_limit")
            )
        except GoogleApiError:
            reasons = ()
    return status_code(response.status_code, reasons)


class GoogleApiClient:
    """Own one pinned transport for a turn and send requests signed with a RAM-held access token."""

    def __init__(self, tokens, *, transport=None):
        """Bind a token source (async access_token() and invalidate()) without fetching a token."""
        self._tokens = tokens
        self._transport = (
            transport if transport is not None else PinnedGoogleTransport()
        )

    async def __aenter__(self):
        """Return the client for an async with block."""
        return self

    async def __aexit__(self, *_):
        """Close the transport when the block ends."""
        await self.aclose()

    async def aclose(self):
        """Close the transport and its pooled connection."""
        await self._transport.aclose()

    async def token(self):
        """Fetch the current access token; any failure or malformed value needs a new login."""
        try:
            value = await self._tokens.access_token()
        except GoogleApiError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            raise GoogleApiError("google_reauth_required") from None
        if (
            type(value) is not str
            or not 1 <= len(value) <= 4096
            or any(ord(char) < 33 or ord(char) > 126 for char in value)
        ):
            raise GoogleApiError("google_reauth_required")
        return value

    async def invalidate(self):
        """Drop the rejected access token so the next fetch refreshes it."""
        try:
            await self._tokens.invalidate()
        except asyncio.CancelledError:
            raise
        except GoogleApiError:
            raise
        except Exception:
            raise GoogleApiError("google_reauth_required") from None

    def build_request(self, target, token, body, kind, media):
        """Build one signed request and re-check that its final URL is still the pinned target."""
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json" if media is None else ", ".join(sorted(media)),
            "Accept-Encoding": "identity",
            "User-Agent": USER_AGENT,
        }
        if kind is not None:
            headers["Content-Type"] = kind
        request = httpx.Request(
            target.method,
            target.url,
            headers=headers,
            content=body,
            extensions={"timeout": TIMEOUT.as_dict()},
        )
        url = request.url
        if (
            url.scheme != "https"
            or url.host != target.host
            or url.port is not None
            or url.userinfo
            or url.fragment
            or url.raw_path != target.raw_target
        ):
            raise invalid()
        return request

    async def read_success(self, response, media, max_bytes):
        """Check representation and length, then read at most max_bytes of the body."""
        if response.status_code == 204:
            return {} if media is None else b""
        kind, charset = media_type(response.headers)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise GoogleApiError("google_response_invalid")
        if media is None:
            if kind != "application/json" or charset not in (None, "utf-8"):
                raise GoogleApiError("google_media_unsupported")
        elif kind not in media:
            raise GoogleApiError("google_media_unsupported")
        length = declared_length(response.headers)
        if length is not None and length > max_bytes:
            raise GoogleApiError("google_body_limit")
        raw = await read_capped(response, max_bytes, "google_body_limit")
        return parse_json_object(raw) if media is None else raw

    async def request(
        self,
        method,
        host,
        path_template,
        path_slots=None,
        query=None,
        json_body=None,
        content=None,
        content_type=None,
        *,
        max_bytes,
        media=None,
        operation=None,
    ):
        """Send one request, retrying once after a 401 with a refreshed token, within 15 seconds overall.

        ``operation`` names the W/X tool whose write rule admits this call (policy.WRITE_RULES):
        the target and the body shape must match that rule, or nothing is sent.
        """
        target = build_target(method, host, path_template, path_slots, query, operation)
        check_write_body(target.rule, json_body, content)
        body, kind = request_body(json_body, content, content_type)
        accepted = accepted_media(media)
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_RESPONSE_BYTES:
            raise invalid()
        status = None
        logger.info("google_api_started method=%s service=%s", method, target.service)
        try:
            async with asyncio.timeout(OVERALL_SECONDS):
                for attempt in range(2):
                    status = None
                    request = self.build_request(
                        target, await self.token(), body, kind, accepted
                    )
                    response = await self._transport.handle_async_request(request)
                    try:
                        status = response.status_code
                        if status == 401 and attempt == 0:
                            logger.info(
                                "google_api_token_rejected method=%s service=%s",
                                method,
                                target.service,
                            )
                        elif status in (200, 201, 204):
                            result = await self.read_success(
                                response, accepted, max_bytes
                            )
                            logger.info(
                                "google_api_completed method=%s service=%s status=%d",
                                method,
                                target.service,
                                status,
                            )
                            return result
                        elif 200 <= status < 300:
                            raise GoogleApiError("google_response_invalid")
                        elif 300 <= status < 400 or status == 401:
                            raise GoogleApiError(status_code(status))
                        else:
                            raise GoogleApiError(await error_code(response))
                    finally:
                        await response.aclose()
                    await self.invalidate()
        except asyncio.CancelledError:
            logger.info(
                "google_api_cancelled method=%s service=%s", method, target.service
            )
            raise
        except GoogleApiError as error:
            self.log_failure(method, target.service, status, error.code)
            raise
        except (TimeoutError, httpx.TimeoutException):
            self.log_failure(method, target.service, status, "google_timeout")
            raise GoogleApiError("google_timeout") from None
        except Exception:
            self.log_failure(method, target.service, status, "google_transport_failed")
            raise GoogleApiError("google_transport_failed") from None
        raise GoogleApiError("google_reauth_required")

    @staticmethod
    def log_failure(method, service, status, code):
        """Record a failed request with only method, service, status and finite code."""
        logger.info(
            "google_api_failed method=%s service=%s status=%s code=%s",
            method,
            service,
            status if status is not None else "-",
            code,
        )
