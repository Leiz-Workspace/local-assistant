"""Test the pinned Google API client and DNS-checked transport with mock transports and no network."""

import asyncio
import json
import logging
import ssl

import httpcore
import httpx
import pytest

from src.infrastructure.google_connectors import client as client_module
from src.infrastructure.google_connectors import policy
from src.infrastructure.google_connectors.client import GoogleApiClient
from src.infrastructure.google_connectors.policy import GoogleApiError
from src.infrastructure.google_connectors.transport import (
    PinnedBackend,
    PinnedGoogleTransport,
)

TOKEN = "ya29.PLANTED-token-value_0123456789"
FRESH = "ya29.PLANTED-fresh-token_9876543210"
FILE_ID = "1PLANTEDfileIdentifier_abc-XYZ0123456789"
DRIVE_FILE = "/drive/v3/files/{file_id}"
PUBLIC_V4 = "142.250.72.10"


class FakeTokens:
    """Return planted access tokens in order and count invalidations."""

    def __init__(self, *values, error=None):
        """Bind the token sequence and an optional failure."""
        self.values = list(values or (TOKEN,))
        self.error = error
        self.invalidated = 0
        self.fetched = 0

    async def access_token(self):
        """Return the current token or raise the planted failure."""
        self.fetched += 1
        if self.error is not None:
            raise self.error
        return self.values[min(self.invalidated, len(self.values) - 1)]

    async def invalidate(self):
        """Advance to the next token."""
        self.invalidated += 1


class FixtureStream(httpx.AsyncByteStream):
    """Yield authored chunks, optionally blocking, and record iteration and closure."""

    def __init__(self, raw=b"", *, chunk=1024, hold=None):
        """Bind the body without yielding anything."""
        self.raw, self.chunk, self.hold = raw, chunk, hold
        self.started = asyncio.Event()
        self.iterated = False
        self.closed = False

    async def __aiter__(self):
        """Yield the body in chunks, or wait until the caller gives up."""
        self.iterated = True
        self.started.set()
        if self.hold is not None:
            await self.hold.wait()
        for offset in range(0, len(self.raw), self.chunk):
            yield self.raw[offset : offset + self.chunk]

    async def aclose(self):
        """Record release of the response."""
        self.closed = True


def json_bytes(value):
    """Encode one JSON body."""
    return json.dumps(value).encode()


def recording(*responses):
    """Return a MockTransport replaying responses in order and the list of requests it saw."""
    calls, streams = [], []

    def handler(request):
        """Record the request and return the next authored response."""
        calls.append(request)
        status, headers, body = responses[min(len(calls) - 1, len(responses) - 1)]
        stream = body if isinstance(body, FixtureStream) else FixtureStream(body)
        streams.append(stream)
        return httpx.Response(status, headers=headers, stream=stream)

    transport = httpx.MockTransport(handler)
    transport.calls, transport.streams = calls, streams
    return transport


def ok_json(value=None, **extra):
    """Return one 200 JSON response triple with Content-Length."""
    raw = json_bytes(value if value is not None else {"id": "x"})
    headers = {
        "content-type": "application/json; charset=UTF-8",
        "content-length": str(len(raw)),
    }
    headers.update(extra)
    return 200, headers, raw


async def get_file(client, **kwargs):
    """Fetch the planted Drive file metadata."""
    kwargs.setdefault("max_bytes", 65536)
    return await client.request(
        "GET", "www.googleapis.com", DRIVE_FILE, {"file_id": FILE_ID}, **kwargs
    )


@pytest.mark.asyncio
async def test_request_uses_exact_method_host_path_query_and_headers():
    """Only the pinned host, the validated path and the encoded query reach the transport."""
    transport = recording(ok_json({"files": []}))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    result = await client.request(
        "GET",
        "www.googleapis.com",
        "/drive/v3/files",
        None,
        {"q": "name contains 'báo cáo' and x=1&y", "pageSize": 5, "flag": True},
        max_bytes=4096,
    )
    assert result == {"files": []}
    (request,) = transport.calls
    assert request.method == "GET"
    assert request.url.scheme == "https" and request.url.host == "www.googleapis.com"
    assert request.url.port is None
    assert request.url.raw_path == (
        b"/drive/v3/files?q=name%20contains%20%27b%C3%A1o%20c%C3%A1o%27"
        b"%20and%20x%3D1%26y&pageSize=5&flag=true"
    )
    assert request.headers["authorization"] == "Bearer " + TOKEN
    assert request.headers["accept-encoding"] == "identity"
    assert request.headers["accept"] == "application/json"
    assert "cookie" not in request.headers
    assert request.extensions["timeout"] == httpx.Timeout(10, connect=3).as_dict()
    assert transport.streams[0].closed


@pytest.mark.asyncio
async def test_path_slots_are_validated_and_percent_encoded():
    """A1 ranges and file ids fill their slots; sheet punctuation is percent-encoded."""
    transport = recording(ok_json())
    client = GoogleApiClient(FakeTokens(), transport=transport)
    await client.request(
        "GET",
        "sheets.googleapis.com",
        "/v4/spreadsheets/{file_id}/values/{a1_range}",
        {"file_id": FILE_ID, "a1_range": "Sheet1!A1:B20"},
        max_bytes=4096,
    )
    assert transport.calls[0].url.raw_path == (
        b"/v4/spreadsheets/" + FILE_ID.encode() + b"/values/Sheet1%21A1%3AB20"
    )


@pytest.mark.asyncio
async def test_json_body_is_sent_with_its_media_type():
    """A JSON body is serialized once and declared as UTF-8 JSON."""
    transport = recording(ok_json({"documentId": "d"}))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    await client.request(
        "POST",
        "docs.googleapis.com",
        "/v1/documents",
        json_body={"title": "Báo cáo"},
        max_bytes=4096,
    )
    request = transport.calls[0]
    assert request.url.raw_path == b"/v1/documents"
    assert request.headers["content-type"] == "application/json; charset=utf-8"
    assert json.loads(request.content) == {"title": "Báo cáo"}


@pytest.mark.asyncio
async def test_https_proxy_and_ca_environment_are_ignored(monkeypatch):
    """Proxy and CA variables never redirect the request away from the pinned host."""
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/planted.pem")
    transport = recording(ok_json())
    client = GoogleApiClient(FakeTokens(), transport=transport)
    await get_file(client)
    assert [request.url.host for request in transport.calls] == ["www.googleapis.com"]
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    resolver = FakeResolver(PUBLIC_V4)
    pinned = PinnedGoogleTransport(resolver=resolver, backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=pinned) as live:
        await get_file(live)
    assert backend.connects == [(PUBLIC_V4, 443)]
    assert resolver.hosts == ["www.googleapis.com"]


ERROR_CASES = [
    (400, {}, b"", "google_request_invalid"),
    (403, {}, b"", "google_forbidden"),
    (404, {}, b"", "google_not_found"),
    (409, {}, b"", "google_request_invalid"),
    (429, {}, b"", "google_rate_limited"),
    (500, {}, b"", "google_unavailable"),
    (503, {}, b"", "google_unavailable"),
    (418, {}, b"", "google_transport_failed"),
    (202, {}, b"", "google_response_invalid"),
    (
        403,
        {"content-type": "application/json"},
        json_bytes({"error": {"errors": [{"reason": "rateLimitExceeded"}]}}),
        "google_rate_limited",
    ),
    (
        403,
        {"content-type": "application/json"},
        json_bytes({"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}),
        "google_rate_limited",
    ),
    (
        403,
        {"content-type": "application/json; charset=UTF-8"},
        json_bytes({"error": {"errors": [{"reason": "insufficientPermissions"}]}}),
        "google_scope_denied",
    ),
    (
        403,
        {"content-type": "application/json"},
        json_bytes(
            {
                "error": {
                    "status": "PERMISSION_DENIED",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                            "reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
                        }
                    ],
                }
            }
        ),
        "google_scope_denied",
    ),
    (
        403,
        {"content-type": "application/json"},
        json_bytes({"error": {"errors": [{"reason": "domainPolicy"}]}}),
        "google_forbidden",
    ),
    (
        403,
        {"content-type": "text/html"},
        b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}}',
        "google_forbidden",
    ),
    (403, {"content-type": "application/json"}, b"{not json", "google_forbidden"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,headers,body,code", ERROR_CASES)
async def test_status_and_reason_map_to_finite_codes(status, headers, body, code):
    """Error statuses and Google reasons become one finite code with its HTTP status."""
    transport = recording((status, headers, body))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == code
    assert caught.value.status == policy.CODE_STATUS[code]
    assert len(transport.calls) == 1 and transport.streams[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirects_are_refused_without_reading_or_following(status):
    """A 3xx is never followed and its body is never read."""
    body = FixtureStream(b"redirect body")
    transport = recording(
        (
            status,
            {
                "location": "https://evil.example/steal",
                "content-type": "application/json",
            },
            body,
        )
    )
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_redirect_refused"
    assert caught.value.status == 502
    assert len(transport.calls) == 1
    assert body.closed and not body.iterated


@pytest.mark.asyncio
async def test_large_error_body_is_not_read():
    """An error body declared over 16 KiB is skipped and the status alone decides."""
    raw = json_bytes({"error": {"errors": [{"reason": "insufficientPermissions"}]}})
    body = FixtureStream(raw)
    transport = recording(
        (
            403,
            {"content-type": "application/json", "content-length": str(16385)},
            body,
        )
    )
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_forbidden"
    assert not body.iterated and body.closed


def error_body(size):
    """Return a JSON error body carrying rateLimitExceeded padded to exactly size bytes."""
    head = b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}, "pad": "'
    return head + b"x" * (size - len(head) - 2) + b'"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [True, False])
async def test_error_body_of_exactly_16_kib_is_read(declared):
    """An error body of exactly MAX_ERROR_BYTES is still read for its reason."""
    raw = error_body(policy.MAX_ERROR_BYTES)
    assert len(raw) == policy.MAX_ERROR_BYTES
    headers = {"content-type": "application/json"}
    if declared:
        headers["content-length"] = str(len(raw))
    transport = recording((403, headers, FixtureStream(raw, chunk=4096)))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_rate_limited"


@pytest.mark.asyncio
async def test_streamed_error_body_stops_at_16_kib():
    """An undeclared error body past 16 KiB stops reading and falls back to the status."""
    raw = b'{"error": {"errors": [{"reason": "rateLimitExceeded"}]}, "pad": "'
    raw += b"x" * 20000 + b'"}'
    body = FixtureStream(raw, chunk=4096)
    transport = recording((403, {"content-type": "application/json"}, body))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_forbidden"


def padded(size):
    """Return a JSON object body of exactly size bytes."""
    head, tail = b'{"a":"', b'"}'
    return head + b"x" * (size - len(head) - len(tail)) + tail


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("extra,ok", [(0, True), (1, False)])
async def test_byte_cap_at_cap_and_cap_plus_one(declared, extra, ok):
    """Content-Length and the running cap both accept exactly max_bytes and refuse one more."""
    cap = 3000
    raw = padded(cap + extra)
    headers = {"content-type": "application/json"}
    if declared:
        headers["content-length"] = str(len(raw))
    body = FixtureStream(raw, chunk=700)
    transport = recording((200, headers, body))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    if ok:
        assert await get_file(client, max_bytes=cap) == {"a": "x" * (cap - 8)}
    else:
        with pytest.raises(GoogleApiError) as caught:
            await get_file(client, max_bytes=cap)
        assert caught.value.code == "google_body_limit"
        assert body.iterated is not declared
    assert body.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,code",
    [
        ({"content-type": "text/html"}, "google_media_unsupported"),
        (
            {"content-type": "application/json; charset=latin-1"},
            "google_media_unsupported",
        ),
        (
            {"content-type": "application/json", "content-encoding": "gzip"},
            "google_response_invalid",
        ),
        (
            {"content-type": "application/json", "content-length": "1e3"},
            "google_response_invalid",
        ),
    ],
)
async def test_unexpected_representation_is_refused(headers, code):
    """Only identity-encoded UTF-8 JSON is parsed for a JSON request."""
    transport = recording((200, headers, b"{}"))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", [b"[1, 2]", b'{"a": 1, "a": 2}', b'{"a": NaN}', b"\xff"]
)
async def test_malformed_json_is_refused(raw):
    """Non-object, duplicate-key, NaN and non-UTF-8 bodies are invalid responses."""
    transport = recording((200, {"content-type": "application/json"}, raw))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_response_invalid"


@pytest.mark.asyncio
async def test_created_status_returns_the_json_object():
    """A 201 Created response is parsed like a 200."""
    status, headers, raw = ok_json({"id": "created"})
    transport = recording((201, headers, raw))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    assert await get_file(client) == {"id": "created"}
    assert transport.streams[0].closed


@pytest.mark.asyncio
@pytest.mark.parametrize("media,expected", [(None, {}), (("text/plain",), b"")])
async def test_no_content_returns_an_empty_result_without_reading(media, expected):
    """A 204 returns an empty object for JSON callers and empty bytes for raw-media callers."""
    body = FixtureStream(b"")
    transport = recording((204, {}, body))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    result = await get_file(client, media=media)
    assert result == expected and type(result) is type(expected)
    assert not body.iterated and body.closed


@pytest.mark.asyncio
async def test_failure_after_a_401_retry_does_not_log_the_stale_status(caplog):
    """A transport failure on the retry is logged without the first attempt's 401."""
    caplog.set_level(logging.INFO)
    calls = []

    def handler(request):
        """Reject the first token, then fail the retry before any response."""
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(401, stream=FixtureStream(b""))
        raise GoogleApiError("google_address_denied")

    tokens = FakeTokens(TOKEN, FRESH)
    client = GoogleApiClient(tokens, transport=httpx.MockTransport(handler))
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_address_denied" and len(calls) == 2
    assert "status=- code=google_address_denied" in caplog.text
    assert "status=401 code=" not in caplog.text


@pytest.mark.asyncio
async def test_raw_media_returns_bytes_only_for_accepted_types():
    """An export request returns bytes for an accepted media type and refuses others."""
    transport = recording(
        (200, {"content-type": "text/plain; charset=utf-8"}, b"hello")
    )
    client = GoogleApiClient(FakeTokens(), transport=transport)
    result = await client.request(
        "GET",
        "www.googleapis.com",
        "/drive/v3/files/{file_id}/export",
        {"file_id": FILE_ID},
        {"mimeType": "text/plain"},
        max_bytes=100,
        media=("text/plain",),
    )
    assert result == b"hello"
    assert transport.calls[0].headers["accept"] == "text/plain"
    transport = recording((200, {"content-type": "application/pdf"}, b"%PDF"))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client, media=("text/plain",))
    assert caught.value.code == "google_media_unsupported"


@pytest.mark.asyncio
async def test_overall_deadline_times_out_and_closes_the_stream(monkeypatch):
    """A body that never arrives ends at the overall deadline with the stream closed."""
    monkeypatch.setattr(client_module, "OVERALL_SECONDS", 0.05)
    body = FixtureStream(b"{}", hold=asyncio.Event())
    transport = recording((200, {"content-type": "application/json"}, body))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_timeout" and caught.value.status == 504
    assert body.started.is_set() and body.closed


@pytest.mark.asyncio
async def test_cancellation_propagates_and_closes_the_stream():
    """Cancelling the caller closes the response stream and re-raises cancellation."""
    body = FixtureStream(b"{}", hold=asyncio.Event())
    transport = recording((200, {"content-type": "application/json"}, body))
    client = GoogleApiClient(FakeTokens(), transport=transport)
    task = asyncio.create_task(get_file(client))
    await body.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert body.closed


@pytest.mark.asyncio
async def test_401_refreshes_once_and_retries_once():
    """A rejected token is invalidated once and the retry carries the refreshed token."""
    transport = recording((401, {}, b""), ok_json({"id": "ok"}))
    tokens = FakeTokens(TOKEN, FRESH)
    client = GoogleApiClient(tokens, transport=transport)
    assert await get_file(client) == {"id": "ok"}
    assert len(transport.calls) == 2 and tokens.invalidated == 1
    assert transport.calls[0].headers["authorization"] == "Bearer " + TOKEN
    assert transport.calls[1].headers["authorization"] == "Bearer " + FRESH
    assert all(stream.closed for stream in transport.streams)


@pytest.mark.asyncio
async def test_second_401_requires_reauthentication():
    """A refreshed token that is also rejected ends with google_reauth_required after two calls."""
    transport = recording((401, {}, b""), (401, {}, b""))
    tokens = FakeTokens(TOKEN, FRESH)
    client = GoogleApiClient(tokens, transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_reauth_required" and caught.value.status == 401
    assert len(transport.calls) == 2 and tokens.invalidated == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tokens", [FakeTokens(error=RuntimeError(TOKEN)), FakeTokens(""), FakeTokens("a b")]
)
async def test_token_failures_need_reauthentication_without_a_request(tokens):
    """A missing, malformed or failing token source never reaches the transport."""
    transport = recording(ok_json())
    client = GoogleApiClient(tokens, transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_reauth_required"
    assert transport.calls == []


BAD_SLOTS = [
    "..",
    "../../oauth2/v4/token",
    "abc/defghijklmn",
    "abcdefghijk?alt=media",
    "abcdefghijk#frag",
    "abcdefghij%2Fklmn",
    "abcdefghijk\r\nX-Evil: 1",
    "abcdefghijk\n",
    "ａｂｃｄｅｆｇｈｉｊｋ",
    "аbcdefghijk",
    "abc def ghijk",
    "short",
    "x" * 129,
    "",
    None,
    123,
]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", BAD_SLOTS)
async def test_bad_slots_are_refused_before_any_request(value):
    """Traversal, separators, encoded slashes, CRLF, fullwidth and lookalike ids never reach the transport."""
    tokens = FakeTokens()
    transport = recording(ok_json())
    client = GoogleApiClient(tokens, transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await client.request(
            "GET", "www.googleapis.com", DRIVE_FILE, {"file_id": value}, max_bytes=10
        )
    assert caught.value.code == "google_arguments_invalid"
    assert caught.value.status == 422
    assert transport.calls == [] and tokens.fetched == 0


BAD_REQUESTS = [
    dict(host="www.googleapis.com."),
    dict(host="www.gооgleapis.com"),
    dict(host="evil.example"),
    dict(host="oauth2.googleapis.com", template="/token"),
    dict(host="docs.googleapis.com", template="/v1/documentsX"),
    dict(host="gmail.googleapis.com", template="/gmail/v1/users/other/messages"),
    dict(
        host="gmail.googleapis.com",
        template="/gmail/v1/users/{label_id}/messages",
        slots={"label_id": "INBOX"},
    ),
    dict(template="/drive/v3/"),
    dict(template="/drive/v3/files/../../token"),
    dict(template="/drive/v3//files"),
    dict(template="/drive/v3/files/%2e%2e"),
    dict(template="/drive/v3/files?alt=media"),
    dict(template="/drive/v3/files/{unknown}", slots={"unknown": "abcdefghijk"}),
    dict(template="/drive/v3/files/{file_id}/{file_id}", slots={"file_id": FILE_ID}),
    dict(slots={}),
    dict(slots={"file_id": FILE_ID, "event_id": "abcdef"}),
    dict(method="DELETE"),
    dict(method="get"),
    dict(method="PATCH"),
    dict(method="PUT"),
    dict(
        method="PATCH", host="docs.googleapis.com", template="/v1/documents/{file_id}"
    ),
    dict(
        method="PUT",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/drafts/{draft_id}",
        slots={"draft_id": "r-123"},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/messages/send",
        slots={},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/drafts/send",
        slots={},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/messages/batchDelete",
        slots={},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/messages/{message_id}/trash",
        slots={"message_id": "17c8d7e1a2b3c4d5"},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/threads/{thread_id}/modify",
        slots={"thread_id": "17c8d7e1a2b3c4d5"},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/messages/batchModify",
        slots={},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/settings/forwardingAddresses",
        slots={},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/settings/filters",
        slots={},
    ),
    dict(
        method="POST",
        host="gmail.googleapis.com",
        template="/gmail/v1/users/me/watch",
        slots={},
    ),
    dict(method="POST", template="/drive/v3/files/{file_id}/permissions"),
    dict(method="POST", template="/drive/v3/files/{file_id}/watch"),
    dict(method="POST", template="/drive/v3/files/emptyTrash", slots={}),
    dict(
        method="POST",
        template="/calendar/v3/calendars/{calendar_id}/clear",
        slots={"calendar_id": "primary"},
    ),
    dict(method="POST", template="/calendar/v3/calendars/primary/acl", slots={}),
    dict(
        method="POST",
        template="/calendar/v3/calendars/primary/events/{event_id}/move",
        slots={"event_id": "abcdefghij"},
    ),
    dict(
        method="PATCH",
        template="/calendar/v3/calendars/primary/events/{event_id}",
        slots={"event_id": "abcdefghij"},
    ),
    dict(
        method="POST",
        template="/calendar/v3/calendars/primary/{event_id}",
        slots={"event_id": "clear"},
    ),
    dict(
        method="POST",
        host="sheets.googleapis.com",
        template="/v4/spreadsheets/{file_id}/values/{a1_range}:clear",
        slots={"file_id": FILE_ID, "a1_range": "A1:B2"},
    ),
    dict(
        method="POST",
        host="sheets.googleapis.com",
        template="/v4/spreadsheets/{file_id}/values:batchClear",
    ),
    dict(query={"access_token": "x"}),
    dict(query={"oauth_token": "x"}),
    dict(query={"callback": "x"}),
    dict(query={"$.xgafv": "2"}),
    dict(query={"key": "x"}),
    dict(query={"alt": "proto"}),
    dict(query={"bad key": "x"}),
    dict(query={"q": "a\r\nb"}),
    dict(query={"q": "x" * 4097}),
    dict(query={"q": 1.5}),
    dict(query={"q": []}),
    dict(json_body={"a": 1}, content=b"x", content_type="text/plain"),
    dict(content=b"x"),
    dict(content=b"x", content_type="text/plain\r\nX: y"),
    dict(json_body={"a": float("nan")}),
    dict(max_bytes=0),
    dict(max_bytes=policy.MAX_RESPONSE_BYTES + 1),
    dict(media=("text/html",)),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", BAD_REQUESTS)
async def test_requests_outside_the_pinned_table_are_refused(case):
    """Unknown hosts, prefixes, methods, query keys and bodies fail before a token or request."""
    tokens = FakeTokens()
    transport = recording(ok_json())
    client = GoogleApiClient(tokens, transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await client.request(
            case.get("method", "GET"),
            case.get("host", "www.googleapis.com"),
            case.get("template", DRIVE_FILE),
            case.get("slots", {"file_id": FILE_ID}),
            case.get("query"),
            case.get("json_body"),
            case.get("content"),
            case.get("content_type"),
            max_bytes=case.get("max_bytes", 10),
            media=case.get("media"),
        )
    assert caught.value.code == "google_arguments_invalid"
    assert transport.calls == [] and tokens.fetched == 0


PLANNED_TARGETS = [
    ("GET", "www.googleapis.com", "/drive/v3/files", {}),
    ("GET", "www.googleapis.com", "/drive/v3/files/{file_id}/export", None),
    ("POST", "www.googleapis.com", "/drive/v3/files", {}),
    ("POST", "www.googleapis.com", "/upload/drive/v3/files", {}),
    ("GET", "www.googleapis.com", "/calendar/v3/calendars/{calendar_id}/events", None),
    ("POST", "www.googleapis.com", "/calendar/v3/calendars/{calendar_id}/events", None),
    ("POST", "www.googleapis.com", "/calendar/v3/freeBusy", {}),
    ("GET", "gmail.googleapis.com", "/gmail/v1/users/me/messages", {}),
    ("GET", "gmail.googleapis.com", "/gmail/v1/users/me/messages/{message_id}", None),
    ("GET", "gmail.googleapis.com", "/gmail/v1/users/me/labels/{label_id}", None),
    ("POST", "gmail.googleapis.com", "/gmail/v1/users/me/drafts", {}),
    ("POST", "docs.googleapis.com", "/v1/documents", {}),
    ("GET", "docs.googleapis.com", "/v1/documents/{file_id}", None),
    ("POST", "docs.googleapis.com", "/v1/documents/{file_id}:batchUpdate", None),
    ("POST", "sheets.googleapis.com", "/v4/spreadsheets", {}),
    (
        "GET",
        "sheets.googleapis.com",
        "/v4/spreadsheets/{file_id}/values/{a1_range}",
        None,
    ),
    (
        "PUT",
        "sheets.googleapis.com",
        "/v4/spreadsheets/{file_id}/values/{a1_range}",
        None,
    ),
    ("GET", "slides.googleapis.com", "/v1/presentations/{file_id}", None),
]
PLANNED_SLOTS = {
    "file_id": FILE_ID,
    "calendar_id": "primary",
    "message_id": "17c8d7e1a2b3c4d5",
    "label_id": "TRASH",
    "a1_range": "Sheet1!A1:B2",
}


@pytest.mark.parametrize("method,host,template,slots", PLANNED_TARGETS)
def test_planned_tool_targets_are_accepted(method, host, template, slots):
    """The read, create and range-update targets of the planned tools pass the policy."""
    if slots is None:
        names = policy.PLACEHOLDER.findall(template)
        slots = {name: PLANNED_SLOTS[name] for name in names}
    target = policy.build_target(method, host, template, slots, None)
    assert target.method == method and target.host == host


def test_url_length_cap_accepts_the_limit_and_refuses_one_more():
    """A URL of exactly MAX_URL_CHARS is built and one character more is refused."""
    base = len("https://www.googleapis.com/drive/v3/files?q=&r=&s=") + 8000
    query = {"q": "a" * 4000, "r": "a" * 4000, "s": "a" * (policy.MAX_URL_CHARS - base)}
    target = policy.build_target(
        "GET", "www.googleapis.com", "/drive/v3/files", {}, query
    )
    assert len(target.url) == policy.MAX_URL_CHARS
    query["s"] += "a"
    with pytest.raises(GoogleApiError) as caught:
        policy.build_target("GET", "www.googleapis.com", "/drive/v3/files", {}, query)
    assert caught.value.code == "google_arguments_invalid"


@pytest.mark.parametrize(
    "name,value",
    [
        ("message_id", "17c8d7e1a2b3c4d5"),
        ("thread_id", "17c8d7e1a2b3c4d5"),
        ("draft_id", "r-1234567890123456789"),
        ("label_id", "INBOX"),
        ("label_id", "Label_42"),
        ("event_id", "abcdefghij0123456789_20261217T100000Z"),
        ("event_id", "a" * 1024),
        ("calendar_id", "primary"),
        ("file_id", FILE_ID),
    ],
)
def test_pinned_id_shapes_accept_real_looking_ids(name, value):
    """Each slot accepts the identifier shape its Google API returns."""
    assert policy.slot_value(name, value) == value


@pytest.mark.parametrize(
    "name,value",
    [
        ("message_id", "17C8D7E1A2B3C4D5Z"),
        ("calendar_id", "someone@example.com"),
        ("calendar_id", "primary "),
        ("label_id", "inbox"),
        ("event_id", "ab.c-d"),
        ("event_id", "a" * 1025),
    ],
)
def test_pinned_id_shapes_refuse_other_values(name, value):
    """Calendar ids other than primary and malformed Gmail or event ids are refused."""
    with pytest.raises(GoogleApiError):
        policy.slot_value(name, value)


def test_endpoint_table_and_status_map_are_pinned():
    """The endpoint table and the code-to-status map are exactly the reviewed values."""
    assert policy.ENDPOINTS == (
        ("drive", "www.googleapis.com", "/drive/v3/"),
        ("drive_upload", "www.googleapis.com", "/upload/drive/v3/"),
        ("calendar", "www.googleapis.com", "/calendar/v3/"),
        ("docs", "docs.googleapis.com", "/v1/documents"),
        ("sheets", "sheets.googleapis.com", "/v4/spreadsheets"),
        ("slides", "slides.googleapis.com", "/v1/presentations"),
        ("gmail", "gmail.googleapis.com", "/gmail/v1/users/me/"),
    )
    assert policy.CODE_STATUS == {
        "google_disabled": 503,
        "google_arguments_invalid": 422,
        "google_reauth_required": 401,
        "google_scope_denied": 403,
        "google_forbidden": 403,
        "google_not_found": 404,
        "google_rate_limited": 429,
        "google_request_invalid": 422,
        "google_unavailable": 503,
        "google_redirect_refused": 502,
        "google_media_unsupported": 502,
        "google_body_limit": 502,
        "google_response_invalid": 502,
        "google_timeout": 504,
        "google_tls_failed": 502,
        "google_address_denied": 502,
        "google_transport_failed": 502,
    }
    assert policy.SERVICE_METHODS == {
        "drive": {"GET", "POST"},
        "drive_upload": {"POST"},
        "calendar": {"GET", "POST"},
        "docs": {"GET", "POST"},
        "sheets": {"GET", "POST", "PUT"},
        "slides": {"GET", "POST"},
        "gmail": {"GET", "POST"},
    }
    assert "DELETE" not in policy.METHODS and "PATCH" not in policy.METHODS
    assert policy.REFUSED_OPERATIONS == {
        "send",
        "trash",
        "emptyTrash",
        "batchDelete",
        "clear",
        "batchClear",
        "batchClearByDataFilter",
        "modify",
        "batchModify",
        "move",
        "permissions",
        "acl",
        "settings",
        "watch",
    }
    assert GoogleApiError("something_else").code == "google_transport_failed"


@pytest.mark.asyncio
async def test_token_and_ids_never_reach_logs_or_errors(caplog):
    """Planted tokens, ids and query text appear in neither logs nor error strings."""
    caplog.set_level(logging.DEBUG)
    errors = []
    transport = recording((401, {}, b""), ok_json())
    client = GoogleApiClient(FakeTokens(TOKEN, FRESH), transport=transport)
    await client.request(
        "GET",
        "www.googleapis.com",
        DRIVE_FILE,
        {"file_id": FILE_ID},
        {"q": "PLANTEDQUERY"},
        max_bytes=4096,
    )
    for status in (403, 404, 500):
        body = json_bytes({"error": {"message": "PLANTEDMESSAGE " + FILE_ID}})
        failing = GoogleApiClient(
            FakeTokens(),
            transport=recording((status, {"content-type": "application/json"}, body)),
        )
        with pytest.raises(GoogleApiError) as caught:
            await get_file(failing)
        errors.append(caught.value)
    with pytest.raises(GoogleApiError) as caught:
        await GoogleApiClient(FakeTokens(error=RuntimeError(TOKEN))).request(
            "GET", "www.googleapis.com", DRIVE_FILE, {"file_id": FILE_ID}, max_bytes=10
        )
    errors.append(caught.value)
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    pinned = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=pinned) as live:
        await get_file(live, query={"q": "PLANTEDQUERY"})
    text = caplog.text + "".join(
        str(error) + repr(error) + repr(error.__cause__) for error in errors
    )
    assert "google_api_completed method=GET service=drive status=200" in caplog.text
    for secret in (TOKEN, FRESH, FILE_ID, "PLANTEDQUERY", "PLANTEDMESSAGE", "Bearer"):
        assert secret not in text
    assert all(error.__cause__ is None for error in errors)


class FakeResolver:
    """Return authored DNS answers and record the queried host names."""

    def __init__(self, *answers):
        """Bind the answers without resolving anything."""
        self.answers = answers
        self.hosts = []

    async def __call__(self, host):
        """Record the host and return the authored answers."""
        self.hosts.append(host)
        return self.answers


class FakeStream:
    """An in-memory httpcore network stream that records TLS, timeouts and request bytes."""

    def __init__(self, peer, responder, *, hold=None, started=None):
        """Bind the reported peer, a callback that answers each request and an optional stall."""
        self.peer = peer
        self.responder = responder
        self.sent = bytearray()
        self.pending = b""
        self.server_hostname = None
        self.closed = False
        self.tls_error = None
        self.hold = hold
        self.started = started
        self.timeouts = []

    def reply(self, raw):
        """Queue raw response bytes for the next reads."""
        self.pending += raw

    async def read(self, max_bytes, timeout=None):
        """Return queued response bytes, answering the request on first read, or stall when held."""
        self.timeouts.append(("read", timeout))
        if not self.pending and self.sent:
            self.responder(self)
            self.sent.clear()
        if not self.pending and self.hold is not None:
            self.started.set()
            await self.hold.wait()
        value, self.pending = self.pending[:max_bytes], self.pending[max_bytes:]
        return value

    async def write(self, buffer, timeout=None):
        """Record request bytes."""
        self.timeouts.append(("write", timeout))
        self.sent.extend(buffer)
        self.wire = getattr(self, "wire", b"") + bytes(buffer)

    async def aclose(self):
        """Record closure."""
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        """Record the SNI host name and optionally fail the handshake."""
        self.timeouts.append(("start_tls", timeout))
        self.server_hostname = server_hostname
        if self.tls_error is not None:
            raise self.tls_error
        return self

    def get_extra_info(self, info):
        """Report the authored peer and no TLS object."""
        if info == "server_addr":
            return self.peer
        if info == "is_readable":
            return False
        return None


class FakeBackend:
    """Record connect attempts and hand out in-memory streams."""

    def __init__(self, responder, *, peer=None, tls_error=None, hold=None):
        """Bind the response callback and optional peer override, TLS failure or body stall."""
        self.responder = responder
        self.peer = peer
        self.tls_error = tls_error
        self.hold = hold
        self.started = asyncio.Event()
        self.connects = []
        self.connect_timeouts = []
        self.streams = []

    async def connect_tcp(
        self, host, port, timeout=None, local_address=None, socket_options=None
    ):
        """Record the numeric destination and return a fake stream."""
        self.connects.append((host, port))
        self.connect_timeouts.append(timeout)
        stream = FakeStream(
            self.peer or (host, port),
            self.responder,
            hold=self.hold,
            started=self.started,
        )
        stream.tls_error = self.tls_error
        self.streams.append(stream)
        return stream

    async def sleep(self, seconds):
        """Sleep without delay."""
        await asyncio.sleep(0)


def ok_wire(value=None):
    """Return one raw HTTP/1.1 200 JSON response."""
    body = json_bytes(value if value is not None else {"id": "wire"})
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json; charset=UTF-8\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )


@pytest.mark.asyncio
async def test_pinned_transport_connects_to_checked_address_with_original_sni():
    """The socket goes to the checked numeric address on 443 while TLS verifies the Google host name."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire({"id": "wire"})))
    resolver = FakeResolver(PUBLIC_V4, "2607:f8b0:4004:c1b::5f")
    transport = PinnedGoogleTransport(resolver=resolver, backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=transport) as client:
        assert await get_file(client) == {"id": "wire"}
    assert backend.connects == [(PUBLIC_V4, 443)]
    stream = backend.streams[0]
    assert stream.server_hostname == "www.googleapis.com"
    assert stream.wire.startswith(
        b"GET /drive/v3/files/" + FILE_ID.encode() + b" HTTP/1.1\r\n"
    )
    assert b"\r\nHost: www.googleapis.com\r\n" in stream.wire
    assert b"\r\nAccept-Encoding: identity\r\n" in stream.wire
    assert stream.closed


@pytest.mark.asyncio
async def test_pinned_transport_ignores_caller_sni_override():
    """A request extension cannot change the TLS server name."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    transport = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    request = httpx.Request(
        "GET",
        "https://www.googleapis.com/drive/v3/files",
        extensions={"sni_hostname": "evil.example"},
    )
    response = await transport.handle_async_request(request)
    await response.aread()
    await response.aclose()
    await transport.aclose()
    assert backend.streams[0].server_hostname == "www.googleapis.com"


DENIED_ANSWERS = [
    ("10.0.0.5",),
    ("127.0.0.1",),
    ("169.254.169.254",),
    ("100.64.0.1",),
    ("192.168.1.1",),
    ("0.0.0.0",),
    ("224.0.0.1",),
    ("::1",),
    ("::",),
    ("fe80::1",),
    ("fc00::1",),
    ("::ffff:127.0.0.1",),
    ("2002:c0a8:0101::1",),
    ("2001:0:4136:e378:8000:63bf:3fff:fdd2",),
    ("ff02::1",),
    (PUBLIC_V4, "10.0.0.5"),
    ("not-an-address",),
    (),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", DENIED_ANSWERS)
async def test_non_public_answers_are_denied_before_any_connect(answers):
    """Private, loopback, link-local, CGNAT, 6to4, Teredo, multicast and unspecified answers never connect."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    resolver = FakeResolver(*answers)
    transport = PinnedGoogleTransport(resolver=resolver, backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=transport) as client:
        with pytest.raises(GoogleApiError) as caught:
            await get_file(client)
    assert caught.value.code == "google_address_denied"
    assert backend.connects == []
    assert resolver.hosts == ["www.googleapis.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("peer", [("10.0.0.5", 443), (PUBLIC_V4, 8443), "planted"])
async def test_peer_mismatch_closes_the_socket_before_sending(peer):
    """A socket whose peer is not the checked address and port is closed with nothing written."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()), peer=peer)
    transport = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=transport) as client:
        with pytest.raises(GoogleApiError) as caught:
            await get_file(client)
    assert caught.value.code == "google_address_denied"
    stream = backend.streams[0]
    assert stream.closed and not getattr(stream, "wire", b"")


def wrapped_tls_error():
    """Return the ConnectError the real AnyIO backend raises for a failed certificate check."""
    try:
        raise ssl.SSLCertVerificationError(1, "planted")
    except ssl.SSLError as cause:
        try:
            raise httpcore.ConnectError("planted") from cause
        except httpcore.ConnectError as error:
            return error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tls_error", [ssl.SSLError("planted"), wrapped_tls_error()], ids=["bare", "wrapped"]
)
async def test_tls_failure_maps_to_finite_code(tls_error):
    """A failed handshake, bare or wrapped as httpcore raises it, is google_tls_failed."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()), tls_error=tls_error)
    transport = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=transport) as client:
        with pytest.raises(GoogleApiError) as caught:
            await get_file(client)
    assert caught.value.code == "google_tls_failed"
    assert not getattr(backend.streams[0], "wire", b"")


@pytest.mark.asyncio
async def test_connect_error_without_tls_cause_is_a_transport_failure():
    """A ConnectError that is not caused by TLS stays google_transport_failed."""
    backend = FakeBackend(
        lambda stream: stream.reply(ok_wire()),
        tls_error=httpcore.ConnectError("planted"),
    )
    transport = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=transport) as client:
        with pytest.raises(GoogleApiError) as caught:
            await get_file(client)
    assert caught.value.code == "google_transport_failed"


@pytest.mark.asyncio
async def test_per_phase_timeouts_reach_the_socket_backend():
    """Connect and TLS get 3 seconds, reads and writes 10 seconds, through the real pool."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    transport = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    async with GoogleApiClient(FakeTokens(), transport=transport) as client:
        await get_file(client)
    assert backend.connect_timeouts == [3]
    timeouts = backend.streams[0].timeouts
    assert ("start_tls", 3) in timeouts
    assert {phase for phase, _ in timeouts} == {"start_tls", "write", "read"}
    assert all(value == 10 for phase, value in timeouts if phase != "start_tls")


def stalled_wire():
    """Return a 200 head promising ten body bytes and only two of them."""
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        b'Content-Length: 10\r\n\r\n{"'
    )


@pytest.mark.asyncio
async def test_overall_deadline_through_the_pinned_transport(monkeypatch):
    """A body stalled on the real pool ends at the deadline with the socket closed and the pool empty."""
    monkeypatch.setattr(client_module, "OVERALL_SECONDS", 0.1)
    backend = FakeBackend(
        lambda stream: stream.reply(stalled_wire()), hold=asyncio.Event()
    )
    transport = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    client = GoogleApiClient(FakeTokens(), transport=transport)
    with pytest.raises(GoogleApiError) as caught:
        await get_file(client)
    assert caught.value.code == "google_timeout"
    assert backend.started.is_set() and backend.streams[0].closed
    assert transport._pool.connections == []
    await client.aclose()


@pytest.mark.asyncio
async def test_cancellation_through_the_pinned_transport():
    """Cancelling during a stalled body read re-raises cancellation and closes the pooled socket."""
    backend = FakeBackend(
        lambda stream: stream.reply(stalled_wire()), hold=asyncio.Event()
    )
    transport = PinnedGoogleTransport(resolver=FakeResolver(PUBLIC_V4), backend=backend)
    client = GoogleApiClient(FakeTokens(), transport=transport)
    task = asyncio.create_task(get_file(client))
    await backend.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.streams[0].closed
    assert transport._pool.connections == []
    await client.aclose()


@pytest.mark.asyncio
async def test_httpcore_debug_traces_never_log_response_headers(caplog):
    """With DEBUG on, file names and redirect targets in response headers stay out of the logs."""
    quiet = logging.getLogger("httpcore")
    previous = quiet.level
    quiet.setLevel(logging.NOTSET)
    try:
        caplog.set_level(logging.DEBUG)
        replies = iter(
            [
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                b'Content-Disposition: attachment; filename="PLANTEDNAME.pdf"\r\n'
                b"Content-Length: 2\r\n\r\nhi",
                b"HTTP/1.1 302 Found\r\nLocation: https://example.test/PLANTEDLOCATION"
                b"\r\nContent-Length: 0\r\n\r\n",
            ]
        )
        backend = FakeBackend(lambda stream: stream.reply(next(replies)))
        transport = PinnedGoogleTransport(
            resolver=FakeResolver(PUBLIC_V4), backend=backend
        )
        async with GoogleApiClient(FakeTokens(), transport=transport) as client:
            assert await get_file(client, media=("text/plain",)) == b"hi"
            with pytest.raises(GoogleApiError) as caught:
                await get_file(client)
        assert caught.value.code == "google_redirect_refused"
        assert "google_transport_connected" in caplog.text
        assert "PLANTEDNAME" not in caplog.text
        assert "PLANTEDLOCATION" not in caplog.text
        assert quiet.level == logging.WARNING
    finally:
        quiet.setLevel(previous)


@pytest.mark.asyncio
async def test_resolver_timeout_maps_to_google_timeout(monkeypatch):
    """A resolver that never answers ends at the connect budget without connecting."""

    async def stalled(host):
        """Never answer."""
        await asyncio.sleep(60)

    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    pinned = PinnedBackend(resolver=stalled, backend=backend)
    with pytest.raises(GoogleApiError) as caught:
        await pinned.connect_tcp("www.googleapis.com", 443, timeout=0.05)
    assert caught.value.code == "google_timeout" and backend.connects == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/drive/v3/files",
        "https://www.googleapis.com:8443/drive/v3/files",
        "http://www.googleapis.com/drive/v3/files",
        "https://user@www.googleapis.com/drive/v3/files",
        "https://127.0.0.1/drive/v3/files",
    ],
)
async def test_transport_refuses_unknown_destinations(url):
    """The transport itself refuses hosts, ports and schemes outside the pinned table."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    resolver = FakeResolver(PUBLIC_V4)
    transport = PinnedGoogleTransport(resolver=resolver, backend=backend)
    with pytest.raises(GoogleApiError) as caught:
        await transport.handle_async_request(httpx.Request("GET", url))
    assert caught.value.code == "google_address_denied"
    assert resolver.hosts == [] and backend.connects == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host,port,local",
    [
        ("evil.example", 443, None),
        ("www.googleapis.com", 80, None),
        ("www.googleapis.com", 443, "0.0.0.0"),
    ],
)
async def test_backend_refuses_unpinned_host_port_or_local_address(host, port, local):
    """The network backend accepts only a pinned host on 443 without a local bind."""
    backend = FakeBackend(lambda stream: stream.reply(ok_wire()))
    resolver = FakeResolver(PUBLIC_V4)
    pinned = PinnedBackend(resolver=resolver, backend=backend)
    with pytest.raises(GoogleApiError) as caught:
        await pinned.connect_tcp(host, port, local_address=local)
    assert caught.value.code == "google_address_denied"
    assert resolver.hosts == [] and backend.connects == []
    with pytest.raises(GoogleApiError):
        await pinned.connect_unix_socket("/run/planted.sock")
