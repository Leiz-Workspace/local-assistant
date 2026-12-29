"""Google OAuth web connect flow, token provider and connector routes (ADR-213 section 16, P8 8.3b).

Every Google and Vault exchange runs against an in-process httpx.MockTransport or an in-memory
store; no real client file of the owner, Vault or network is touched. Secret-looking values are
planted fakes prefixed with SECRET-.
"""

import asyncio
import base64
import gzip
import hashlib
import json
import logging
import os
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, parse_qsl, urlsplit
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.harness import connector_routes
from apps.harness.connector_routes import (
    CALLBACK_MESSAGES,
    DEFAULT_VAULT_CA,
    build_google_connector,
    connector_google_requested,
)
from apps.harness.main import compose
from src.application.ports.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentials,
    ConnectorStatus,
)
from src.infrastructure.google_connectors import oauth
from src.infrastructure.google_connectors.connector import GoogleConnector
from src.infrastructure.google_connectors.oauth import (
    AUTH_URI,
    CALLBACK_PATH,
    ISSUER,
    REVOKE_URI,
    SCOPES,
    TOKEN_URI,
    GoogleAuthError,
    authorization_url,
    exchange_code,
    parse_client_document,
    pkce_challenge,
    pkce_pair,
    read_client_file,
    revoke,
)
from src.infrastructure.google_connectors.pending import PendingLogins
from src.infrastructure.google_connectors.tokens import GoogleTokenProvider
from tests.test_product_harness import FixtureInference, fixture_assets, pair

CLIENT_ID = "SECRET-CLIENT-ID-1001.apps.googleusercontent.com"
CLIENT_SECRET = "SECRET-CLIENT-SECRET-1002"
ACCESS = "SECRET-ACCESS-1003"
REFRESH = "SECRET-REFRESH-1004"
OLD_REFRESH = "SECRET-OLD-REFRESH-1005"
CODE = "SECRET-CODE-1006"
BASE = "http://127.0.0.1:7090"
PREFIX = "/api/v1/harness"
LOOPBACK = BASE + CALLBACK_PATH
LOCALHOST = "http://localhost:7090" + CALLBACK_PATH
TAILNET = "https://aevra-host.tail0000.ts.net" + CALLBACK_PATH
UI = {"Origin": BASE, "X-Harness-UI": "1"}
START = PREFIX + "/connectors/google/start"
STATUS = PREFIX + "/connectors/google/status"
DISCONNECT = PREFIX + "/connectors/google/disconnect"
CONNECTOR_ROUTES = {
    ("POST", START),
    ("GET", STATUS),
    ("POST", DISCONNECT),
    ("GET", CALLBACK_PATH),
    ("POST", PREFIX + "/connectors/actions/{action_id}/approve"),
    ("POST", PREFIX + "/connectors/actions/{action_id}/reject"),
}
OWNER = UUID("3f2b8c4e-1d5a-4c7b-9e0f-a1b2c3d4e5f6")
PLANTED = (CLIENT_SECRET, ACCESS, REFRESH, OLD_REFRESH, CODE)


# --- fixtures ----------------------------------------------------------------------------------


def client_document(**web):
    """A Google "web" client JSON document like the one the Cloud console downloads."""
    value = {
        "client_id": CLIENT_ID,
        "project_id": "aevra-test",
        "auth_uri": AUTH_URI,
        "token_uri": TOKEN_URI,
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_secret": CLIENT_SECRET,
        "redirect_uris": [LOOPBACK, LOCALHOST, TAILNET],
    }
    value.update(web)
    return {"web": value}


def write_client(
    directory, document=None, *, mode=0o600, name="google-oauth-client.json"
):
    """Plant a client file; the owner's real file is never opened."""
    path = directory / name
    data = document if isinstance(document, bytes) else None
    if data is None:
        data = json.dumps(client_document() if document is None else document).encode()
    path.write_bytes(data)
    path.chmod(mode)
    return path


def token_reply(status=200, **changes):
    """A token endpoint reply like Google's."""
    document = {
        "access_token": ACCESS,
        "expires_in": 3599,
        "refresh_token": REFRESH,
        "scope": " ".join(SCOPES),
        "token_type": "Bearer",
    }
    document.update(changes)
    document = {key: value for key, value in document.items() if value is not None}
    return httpx.Response(status, json=document)


def credentials(refresh_token=OLD_REFRESH, scopes=SCOPES, client_id=CLIENT_ID):
    return ConnectorCredentials(
        refresh_token=refresh_token,
        client_id=client_id,
        client_secret=CLIENT_SECRET,
        granted_scopes=tuple(scopes),
        obtained_at="2026-12-01T00:00:00+00:00",
    )


def wire(response):
    """Serve a Response built from bytes as an unread wire stream, like a real server reply."""
    if hasattr(response, "_content"):
        raw = response.content
        if response.headers.get("content-encoding") == "gzip":
            raw = gzip.compress(raw)
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=httpx.ByteStream(raw),
        )
    return response


class FakeGoogle:
    """Answer the pinned token and revoke endpoints and record what was asked, in order."""

    def __init__(self, events):
        self.events = events
        self.token_replies = []
        self.revoke_replies = []
        self.requests = []
        self.gate = None

    async def handler(self, request):
        form = dict(parse_qsl(request.content.decode()))
        self.requests.append((str(request.url), form, dict(request.headers)))
        if self.gate is not None:
            await self.gate.wait()
        if str(request.url) == TOKEN_URI:
            self.events.append(("google", form["grant_type"]))
            reply = self.token_replies.pop(0) if self.token_replies else token_reply()
            return wire(reply() if callable(reply) else reply)
        if str(request.url) == REVOKE_URI:
            self.events.append(("revoke", form["token"]))
            return wire(
                self.revoke_replies.pop(0)
                if self.revoke_replies
                else httpx.Response(200)
            )
        raise AssertionError("unexpected URL")

    def transport(self):
        return httpx.MockTransport(self.handler)


class FakeStore:
    """An in-memory ConnectorCredentialStore with KV v2 check-and-set semantics."""

    def __init__(self, events, record=None, version=0):
        self.events = events
        self.record = record
        self.version = version
        self.fail = {}
        self.loads = 0

    def _maybe_fail(self, operation):
        code = self.fail.get(operation)
        if code is not None:
            raise ConnectorCredentialError(code)

    async def status(self, owner):
        self.events.append(("store", "status"))
        self._maybe_fail("status")
        return ConnectorStatus(self.record is not None, self.version, None)

    async def load(self, owner):
        self.loads += 1
        self.events.append(("store", "load"))
        self._maybe_fail("load")
        if self.record is None:
            raise ConnectorCredentialError("connector_not_connected")
        return self.record

    async def save(self, owner, value, *, expected_version):
        self.events.append(("store", "save", expected_version))
        self._maybe_fail("save")
        if expected_version != self.version:
            raise ConnectorCredentialError("vault_cas_conflict")
        self.record = value
        self.version += 1
        return self.version

    async def delete(self, owner):
        self.events.append(("store", "delete"))
        self._maybe_fail("delete")
        self.record = None
        self.version = 0


@pytest.fixture
def harness(auth_settings, tmp_path):
    """A composed app with an injected connector over a fake Google and an in-memory store."""
    events = []
    google = FakeGoogle(events)
    store = FakeStore(events)
    now = [1000.0]
    connector = GoogleConnector(
        read_client_file(write_client(tmp_path)),
        store,
        transport=google.transport(),
        clock=lambda: now[0],
    )
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        google_connector=connector,
    )
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        yield SimpleNamespace(
            app=app,
            client=client,
            google=google,
            store=store,
            events=events,
            connector=connector,
            now=now,
            settings=auth_settings,
            owner=auth_settings["principals"][0],
            # The callback is a cross-site navigation from Google: no session cookie at all.
            anonymous=TestClient(app, base_url=BASE, client=("127.0.0.1", 49002)),
        )


def start(h):
    """Pair the browser, start a login and return the consent URL's query."""
    pair(h.client, h.settings)
    response = h.client.post(START, headers=UI, json={})
    assert response.status_code == 200, response.text
    url = response.json()["authorization_url"]
    assert url.startswith(AUTH_URI + "?")
    return parse_qs(urlsplit(url).query)


def callback(h, client=None, **params):
    return (client or h.anonymous).get(
        CALLBACK_PATH,
        params=params,
        headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"},
        follow_redirects=False,
    )


def code(response):
    return response.json()["detail"]["code"]


def assert_page(response, status, error):
    """A fixed callback error page: finite code, Vietnamese text, strict headers, no echo."""
    assert response.status_code == status
    assert response.headers["content-type"].startswith("text/html")
    assert f"Mã: {error}" in response.text
    assert_callback_headers(response)


def assert_callback_headers(response):
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


def assert_done_page(response):
    """Success is a same-origin refresh page to the Connectors panel, never a redirect."""
    assert "location" not in response.headers
    assert response.headers["content-type"].startswith("text/html")
    assert (
        '<meta http-equiv="refresh" content="0;url=/#/panel/connectors">'
        in response.text
    )
    assert '<a href="/#/panel/connectors">' in response.text
    assert "Đã kết nối Google" in response.text


def google_calls(h):
    return [event for event in h.events if event[0] in {"google", "revoke"}]


# --- PKCE and authorization URL -----------------------------------------------------------------


def test_pkce_matches_the_rfc_7636_vector():
    assert (
        pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )


def test_pkce_pair_is_random_unreserved_and_s256():
    first, second = pkce_pair(), pkce_pair()
    assert first[0] != second[0]
    for verifier, challenge in (first, second):
        assert 43 <= len(verifier) <= 128
        assert re.fullmatch(r"[A-Za-z0-9\-._~]+", verifier)
        digest = hashlib.sha256(verifier.encode()).digest()
        assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def test_authorization_url_has_exactly_the_pinned_parameters():
    client = parse_client_document(json.dumps(client_document()).encode())
    url = authorization_url(client, LOOPBACK, SCOPES, "STATE-1", "CHALLENGE-1")
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == AUTH_URI
    assert parse_qsl(parts.query) == [
        ("client_id", CLIENT_ID),
        ("redirect_uri", LOOPBACK),
        ("response_type", "code"),
        ("scope", " ".join(SCOPES)),
        ("state", "STATE-1"),
        ("code_challenge", "CHALLENGE-1"),
        ("code_challenge_method", "S256"),
        ("access_type", "offline"),
        ("prompt", "consent"),
    ]
    assert "include_granted_scopes" not in url
    assert CLIENT_SECRET not in url
    with pytest.raises(GoogleAuthError) as caught:
        authorization_url(
            client, "http://evil.example" + CALLBACK_PATH, SCOPES, "s", "c"
        )
    assert caught.value.code == "google_redirect_not_registered"
    with pytest.raises(GoogleAuthError) as caught:
        authorization_url(client, LOOPBACK, SCOPES + ("openid",), "s", "c")
    assert caught.value.code == "google_scope_widened"
    with pytest.raises(GoogleAuthError) as caught:
        authorization_url(client, LOOPBACK, SCOPES + SCOPES[:1], "s", "c")
    assert caught.value.code == "google_scope_widened"


def test_scopes_are_the_owner_decision():
    assert SCOPES == (
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/documents",
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/presentations",
        "https://www.googleapis.com/auth/calendar",
        "https://mail.google.com/",
    )


# --- client file ---------------------------------------------------------------------------------


def test_client_file_reads_the_web_client_and_redacts_it(tmp_path):
    client = read_client_file(write_client(tmp_path))
    assert client.client_id == CLIENT_ID
    assert client.redirect_uris == (LOOPBACK, LOCALHOST, TAILNET)
    for text in (repr(client), str(client)):
        assert CLIENT_SECRET not in text and CLIENT_ID not in text
    with pytest.raises(TypeError):
        import pickle

        pickle.dumps(client)


@pytest.mark.parametrize(
    "document",
    [
        {"installed": client_document()["web"]},
        {**client_document(), "extra": {}},
        client_document(auth_uri="https://evil.example/o/oauth2/auth"),
        client_document(token_uri="https://evil.example/token"),
        client_document(token_uri=None),
        client_document(client_secret=""),
        client_document(client_secret="has space"),
        client_document(client_id=None),
        client_document(redirect_uris=[]),
        client_document(redirect_uris=LOOPBACK),
        client_document(redirect_uris=[LOOPBACK, 7]),
        # Only plain-http public hosts or other paths: nothing usable remains.
        client_document(redirect_uris=["http://aevra.example.com" + CALLBACK_PATH]),
        client_document(redirect_uris=[BASE + "/other/callback"]),
        client_document(redirect_uris=[LOOPBACK + "?x=1"]),
        client_document(redirect_uris=["http://user@127.0.0.1:7090" + CALLBACK_PATH]),
        [client_document()],
    ],
)
def test_client_document_shape_is_refused(tmp_path, document):
    with pytest.raises(GoogleAuthError) as caught:
        read_client_file(write_client(tmp_path, document))
    assert caught.value.code == "google_client_file_invalid"


def test_client_document_drops_unusable_redirects_and_keeps_the_rest():
    client = parse_client_document(
        json.dumps(
            client_document(
                redirect_uris=[
                    "http://aevra.example.com" + CALLBACK_PATH,
                    LOOPBACK,
                    BASE + "/elsewhere",
                    LOOPBACK,
                ]
            )
        ).encode()
    )
    assert client.redirect_uris == (LOOPBACK,)


def test_client_document_refuses_duplicate_keys_and_non_finite_numbers():
    raw = json.dumps(client_document())
    for bad in (
        raw.replace('"project_id"', '"client_secret": "x", "project_id"', 1),
        raw[:-1] + ', "n": NaN}',
        "\xff",
    ):
        with pytest.raises(GoogleAuthError) as caught:
            parse_client_document(bad.encode("utf-8", "surrogateescape"))
        assert caught.value.code == "google_client_file_invalid"


@pytest.mark.parametrize("mode", [0o640, 0o400, 0o644, 0o700])
def test_client_file_mode_must_be_exactly_0600(tmp_path, mode):
    with pytest.raises(GoogleAuthError) as caught:
        read_client_file(write_client(tmp_path, mode=mode))
    assert caught.value.code == "google_client_file_invalid"


def test_client_file_symlink_hard_link_size_and_relative_path_are_refused(tmp_path):
    target = write_client(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(target)
    hard = tmp_path / "hard.json"
    for path in (link, os.path.relpath(target), tmp_path / "missing.json", tmp_path):
        with pytest.raises(GoogleAuthError):
            read_client_file(path)
    os.link(target, hard)
    for path in (target, hard):
        with pytest.raises(GoogleAuthError):
            read_client_file(path)
    big = client_document(project_id="x" * 8192)
    with pytest.raises(GoogleAuthError):
        read_client_file(write_client(tmp_path, big, name="big.json"))
    # Boundary: exactly 8 KiB is read.
    document = client_document(project_id="")
    padding = 8192 - len(json.dumps(document).encode())
    exact = write_client(
        tmp_path, client_document(project_id="p" * padding), name="exact.json"
    )
    assert exact.stat().st_size == 8192
    assert read_client_file(exact).client_id == CLIENT_ID


# --- token endpoint ------------------------------------------------------------------------------


def client_object():
    return parse_client_document(json.dumps(client_document()).encode())


async def exchange(replies, **kwargs):
    events = []
    google = FakeGoogle(events)
    google.token_replies = list(replies)
    grant = await exchange_code(
        client_object(),
        CODE,
        "v" * 64,
        LOOPBACK,
        transport=google.transport(),
        **kwargs,
    )
    return grant, google


@pytest.mark.asyncio
async def test_exchange_sends_the_pinned_request_and_parses_the_grant():
    grant, google = await exchange([token_reply()])
    ((url, form, headers),) = google.requests
    assert url == TOKEN_URI
    assert form == {
        "grant_type": "authorization_code",
        "code": CODE,
        "code_verifier": "v" * 64,
        "redirect_uri": LOOPBACK,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    }
    assert headers["content-type"] == "application/x-www-form-urlencoded"
    assert (grant.access_token, grant.refresh_token, grant.expires_in) == (
        ACCESS,
        REFRESH,
        3599,
    )
    assert grant.scopes == SCOPES
    assert ACCESS not in repr(grant) and REFRESH not in str(grant)


@pytest.mark.asyncio
async def test_exchange_keeps_fewer_granted_scopes_in_canonical_order():
    granted = "https://mail.google.com/ https://www.googleapis.com/auth/drive"
    grant, _ = await exchange([token_reply(scope=granted)])
    assert grant.scopes == (
        "https://www.googleapis.com/auth/drive",
        "https://mail.google.com/",
    )


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (token_reply(scope=" ".join(SCOPES) + " openid"), "google_scope_widened"),
        (token_reply(scope=""), "google_consent_denied"),
        (token_reply(scope=None), "google_token_response_invalid"),
        (token_reply(token_type="mac"), "google_token_response_invalid"),
        (token_reply(expires_in="3599"), "google_token_response_invalid"),
        (token_reply(expires_in=True), "google_token_response_invalid"),
        (token_reply(expires_in=0), "google_token_response_invalid"),
        (token_reply(expires_in=86401), "google_token_response_invalid"),
        (token_reply(access_token=""), "google_token_response_invalid"),
        (token_reply(refresh_token="has space"), "google_token_response_invalid"),
        (httpx.Response(200, text="not json"), "google_token_response_invalid"),
        (
            httpx.Response(
                200,
                content=b'{"access_token":"a","access_token":"b"}',
                headers={"content-type": "application/json"},
            ),
            "google_token_response_invalid",
        ),
        (
            httpx.Response(400, json={"error": "invalid_grant"}),
            "google_reauth_required",
        ),
        (
            httpx.Response(401, json={"error": "invalid_grant"}),
            "google_reauth_required",
        ),
        (httpx.Response(403, json={"error": "invalid_grant"}), "google_token_failed"),
        (httpx.Response(400, json={"error": "invalid_request"}), "google_token_failed"),
        (httpx.Response(500, json={"error": "internal"}), "google_token_failed"),
        (httpx.Response(503), "google_token_failed"),
        # A redirect is never followed.
        (
            httpx.Response(302, headers={"location": "https://evil.example/token"}),
            "google_token_failed",
        ),
        (
            httpx.Response(
                200,
                content=b"{" + b" " * 70000 + b"}",
                headers={"content-type": "application/json"},
            ),
            "google_token_failed",
        ),
        # A compressed reply is refused rather than inflated.
        (
            httpx.Response(
                200,
                content=gzip.compress(b"{}"),
                headers={
                    "content-type": "application/json",
                    "content-encoding": "gzip",
                },
            ),
            "google_token_failed",
        ),
    ],
)
@pytest.mark.asyncio
async def test_exchange_maps_every_reply_to_a_finite_code(reply, expected):
    with pytest.raises(GoogleAuthError) as caught:
        await exchange([reply])
    assert caught.value.code == expected
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@pytest.mark.asyncio
async def test_expires_in_of_one_day_is_the_upper_bound():
    grant, _ = await exchange([token_reply(expires_in=86400)])
    assert grant.expires_in == 86400


@pytest.mark.parametrize("length", ["65537", "70000", "1e5", "-1", "12a"])
@pytest.mark.asyncio
async def test_declared_oversized_or_malformed_length_is_refused_before_reading(
    length,
):
    """The Content-Length pre-check refuses without reading, even if the body is small."""
    read = []
    body = token_reply().content

    async def chunks():
        read.append(True)
        yield body

    reply = httpx.Response(
        200,
        content=chunks(),
        headers={"content-type": "application/json", "content-length": length},
    )
    with pytest.raises(GoogleAuthError) as caught:
        await exchange([reply])
    assert caught.value.code == "google_token_failed"
    assert read == []


@pytest.mark.asyncio
async def test_oversized_reply_without_content_length_is_cut_at_64_kib():
    async def chunks():
        for _ in range(20):
            yield b" " * 4096

    reply = httpx.Response(
        200, content=chunks(), headers={"content-type": "application/json"}
    )
    with pytest.raises(GoogleAuthError) as caught:
        await exchange([reply])
    assert caught.value.code == "google_token_failed"


@pytest.mark.asyncio
async def test_transport_failure_carries_no_request_and_no_context():
    def broken(request):
        raise httpx.ConnectError("boom " + CODE, request=request)

    with pytest.raises(GoogleAuthError) as caught:
        await exchange_code(
            client_object(),
            CODE,
            "v" * 64,
            LOOPBACK,
            transport=httpx.MockTransport(broken),
        )
    assert caught.value.code == "google_token_failed"
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert CODE not in repr(caught.value)


@pytest.mark.asyncio
async def test_client_ignores_proxies_and_never_follows_redirects(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent")
    captured = []
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: wire(token_reply()))

    def factory(**kwargs):
        captured.append(dict(kwargs))
        kwargs["transport"] = transport
        return real(**kwargs)

    monkeypatch.setattr(oauth.httpx, "AsyncClient", factory)
    await exchange_code(client_object(), CODE, "v" * 64, LOOPBACK)
    (kwargs,) = captured
    assert kwargs["trust_env"] is False
    assert kwargs["follow_redirects"] is False
    assert kwargs["transport"] is None


@pytest.mark.asyncio
async def test_only_pinned_urls_are_ever_posted():
    with pytest.raises(GoogleAuthError) as caught:
        await oauth.post_form("https://evil.example/token", {"a": "b"})
    assert caught.value.code == "google_client_file_invalid"


@pytest.mark.asyncio
async def test_exchange_refuses_an_unregistered_redirect_before_any_request():
    google = FakeGoogle([])
    with pytest.raises(GoogleAuthError) as caught:
        await exchange_code(
            client_object(),
            CODE,
            "v" * 64,
            "http://127.0.0.1:9999" + CALLBACK_PATH,
            transport=google.transport(),
        )
    assert caught.value.code == "google_redirect_not_registered"
    assert google.requests == []


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        (httpx.Response(200), None),
        (httpx.Response(400, json={"error": "invalid_token"}), None),
        (
            httpx.Response(400, json={"error": "invalid_request"}),
            "google_revoke_failed",
        ),
        (httpx.Response(500), "google_revoke_failed"),
        (httpx.Response(503, json={"error": "invalid_token"}), "google_revoke_failed"),
    ],
)
@pytest.mark.asyncio
async def test_revoke_outcomes(reply, outcome):
    google = FakeGoogle([])
    google.revoke_replies = [reply]
    if outcome is None:
        assert await revoke(REFRESH, transport=google.transport()) is None
    else:
        with pytest.raises(GoogleAuthError) as caught:
            await revoke(REFRESH, transport=google.transport())
        assert caught.value.code == outcome
    ((url, form, _),) = google.requests
    assert (url, form) == (REVOKE_URI, {"token": REFRESH})


def test_error_codes_are_finite():
    assert GoogleAuthError("google_state_invalid").code == "google_state_invalid"
    assert GoogleAuthError("something " + CODE).code == "google_token_failed"
    assert repr(GoogleAuthError(None)) == "GoogleAuthError('google_token_failed')"


# --- pending logins ------------------------------------------------------------------------------


def test_pending_state_is_one_time_and_never_shown():
    pending = PendingLogins(clock=lambda: 0.0)
    entry = pending.start(OWNER, LOOPBACK)
    assert len(entry.state) >= 43
    assert entry.state not in repr(entry) and entry.verifier not in str(entry)
    assert pending.consume("wrong-" + entry.state) is None
    assert len(pending) == 1
    found = pending.consume(entry.state)
    assert found is entry and found.owner == OWNER and found.redirect_uri == LOOPBACK
    assert pending.consume(entry.state) is None
    assert len(pending) == 0


def test_pending_state_expires_after_ten_minutes():
    now = [0.0]
    pending = PendingLogins(clock=lambda: now[0])
    first, second = pending.start(OWNER, LOOPBACK), pending.start(OWNER, LOOPBACK)
    now[0] = 599.999
    assert pending.consume(first.state) is first
    now[0] = 600.0
    assert pending.consume(second.state) is None


def test_pending_capacity_is_eight_and_the_oldest_is_evicted():
    now = [0.0]
    pending = PendingLogins(clock=lambda: now[0])
    entries = []
    for _ in range(9):
        entries.append(pending.start(OWNER, LOOPBACK))
        now[0] += 1
    assert len(pending) == 8
    assert pending.consume(entries[0].state) is None
    assert all(pending.consume(entry.state) is entry for entry in entries[1:])


@pytest.mark.parametrize("value", [None, "", 7, "é" * 10, "a" * 129, b"bytes"])
def test_pending_consume_refuses_malformed_states(value):
    pending = PendingLogins(clock=lambda: 0.0)
    pending.start(OWNER, LOOPBACK)
    assert pending.consume(value) is None
    assert len(pending) == 1


def test_pending_lookup_uses_constant_time_comparison(monkeypatch):
    import hmac

    from src.infrastructure.google_connectors import pending as pending_module

    seen = []
    real = hmac.compare_digest

    def spy(left, right):
        seen.append(1)
        return real(left, right)

    monkeypatch.setattr(pending_module.hmac, "compare_digest", spy)
    pending = PendingLogins(clock=lambda: 0.0)
    entries = [pending.start(OWNER, LOOPBACK) for _ in range(3)]
    assert pending.consume(entries[0].state) is entries[0]
    # Every entry is compared, not only up to the first match.
    assert len(seen) == 3


# --- token provider ------------------------------------------------------------------------------


def provider_for(record=None, *, clock=None, client=None):
    events = []
    google = FakeGoogle(events)
    store = FakeStore(events, record=record if record is not None else credentials())
    now = clock or [0.0]
    provider = GoogleTokenProvider(
        store,
        OWNER,
        client or client_object(),
        transport=google.transport(),
        clock=lambda: now[0],
    )
    return provider, google, store, now


@pytest.mark.asyncio
async def test_token_provider_is_single_flight():
    provider, google, store, _ = provider_for()
    google.gate = asyncio.Event()
    google.token_replies = [token_reply(refresh_token=None, expires_in=3600)]
    tasks = [asyncio.create_task(provider.access_token()) for _ in range(5)]
    await asyncio.sleep(0.05)
    google.gate.set()
    assert await asyncio.gather(*tasks) == [ACCESS] * 5
    assert len(google.requests) == 1
    assert store.loads == 1
    assert provider.state() == "ready"
    (_, form, _) = google.requests[0]
    assert form["grant_type"] == "refresh_token"
    assert form["refresh_token"] == OLD_REFRESH
    assert ACCESS not in repr(provider)


@pytest.mark.asyncio
async def test_token_provider_refreshes_sixty_seconds_before_expiry():
    provider, google, _, now = provider_for()
    google.token_replies = [
        token_reply(refresh_token=None, expires_in=3600),
        token_reply(
            refresh_token=None, expires_in=3600, access_token="SECRET-ACCESS-2"
        ),
    ]
    assert await provider.access_token() == ACCESS
    now[0] = 3539.999
    assert await provider.access_token() == ACCESS
    assert len(google.requests) == 1
    now[0] = 3540.0
    assert await provider.access_token() == "SECRET-ACCESS-2"
    assert len(google.requests) == 2


@pytest.mark.asyncio
async def test_invalid_grant_flips_to_reauth_without_retry_until_invalidated():
    provider, google, store, _ = provider_for()
    google.token_replies = [httpx.Response(400, json={"error": "invalid_grant"})]
    assert provider.state() == "unknown"
    with pytest.raises(GoogleAuthError) as caught:
        await provider.access_token()
    assert caught.value.code == "google_reauth_required"
    assert provider.state() == "reauth_required"
    with pytest.raises(GoogleAuthError):
        await provider.access_token()
    assert len(google.requests) == 1 and store.loads == 1
    provider.invalidate()
    assert provider.state() == "unknown"
    assert await provider.access_token() == ACCESS
    assert len(google.requests) == 2


@pytest.mark.asyncio
async def test_token_provider_reports_vault_and_record_states():
    provider, google, store, _ = provider_for()
    store.fail["load"] = "vault_unavailable"
    with pytest.raises(ConnectorCredentialError):
        await provider.access_token()
    assert provider.state() == "vault_unavailable"
    store.fail["load"] = "connector_record_invalid"
    with pytest.raises(ConnectorCredentialError):
        await provider.access_token()
    assert provider.state() == "reauth_required"
    assert google.requests == []


@pytest.mark.asyncio
async def test_token_provider_refuses_a_grant_of_another_client_and_wider_scopes():
    provider, google, _, _ = provider_for(credentials(client_id="SECRET-OTHER-CLIENT"))
    with pytest.raises(GoogleAuthError) as caught:
        await provider.access_token()
    assert caught.value.code == "google_reauth_required"
    assert google.requests == []
    narrow = credentials(scopes=SCOPES[:1])
    provider, google, _, _ = provider_for(narrow)
    google.token_replies = [token_reply(refresh_token=None)]
    with pytest.raises(GoogleAuthError) as caught:
        await provider.access_token()
    assert caught.value.code == "google_scope_widened"


@pytest.mark.asyncio
async def test_transient_refresh_failure_is_retried_on_the_next_call():
    provider, google, _, _ = provider_for()
    google.token_replies = [httpx.Response(503), token_reply(refresh_token=None)]
    with pytest.raises(GoogleAuthError) as caught:
        await provider.access_token()
    assert caught.value.code == "google_token_failed"
    assert provider.state() == "refresh_failed"
    assert await provider.access_token() == ACCESS
    assert provider.state() == "ready"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500),
        httpx.Response(200, json={"access_token": ACCESS}),
        lambda: token_reply(refresh_token=None, scope=" ".join(SCOPES) + " openid"),
    ],
)
async def test_failed_refresh_after_a_ready_one_no_longer_reports_ready(reply):
    provider, google, _, now = provider_for()
    google.token_replies = [token_reply(refresh_token=None, expires_in=3600), reply]
    assert await provider.access_token() == ACCESS
    assert provider.state() == "ready"
    now[0] = 3540.0
    with pytest.raises(GoogleAuthError):
        await provider.access_token()
    assert provider.state() == "refresh_failed"
    # The expired token is not kept in memory after a failed refresh.
    assert provider._token is None


@pytest.mark.asyncio
async def test_callers_waiting_on_a_failed_refresh_share_its_failure():
    provider, google, store, _ = provider_for()
    google.gate = asyncio.Event()
    google.token_replies = [httpx.Response(503), token_reply(refresh_token=None)]
    tasks = [asyncio.create_task(provider.access_token()) for _ in range(5)]
    await asyncio.sleep(0.05)
    google.gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert [type(result) for result in results] == [GoogleAuthError] * 5
    assert {result.code for result in results} == {"google_token_failed"}
    assert len(google.requests) == 1 and store.loads == 1
    # A call made after the failure tries again.
    assert await provider.access_token() == ACCESS
    assert len(google.requests) == 2


@pytest.mark.asyncio
async def test_callers_waiting_on_a_vault_failure_share_it():
    provider, google, store, _ = provider_for()
    gate = asyncio.Event()
    original = store.load

    async def slow_load(owner):
        await gate.wait()
        return await original(owner)

    store.load = slow_load
    store.fail["load"] = "vault_unavailable"
    tasks = [asyncio.create_task(provider.access_token()) for _ in range(3)]
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert [type(result) for result in results] == [ConnectorCredentialError] * 3
    assert {result.code for result in results} == {"vault_unavailable"}
    assert store.loads == 1 and google.requests == []


@pytest.mark.asyncio
async def test_a_missing_record_is_not_reported_as_a_vault_outage():
    provider, google, store, _ = provider_for()
    store.record = None
    with pytest.raises(ConnectorCredentialError) as caught:
        await provider.access_token()
    assert caught.value.code == "connector_not_connected"
    assert provider.state() == "unknown"


# --- routes: start ------------------------------------------------------------------------------


def test_start_returns_the_consent_url_for_the_browser_origin(harness):
    query = start(harness)
    assert query["redirect_uri"] == [LOOPBACK]
    assert query["client_id"] == [CLIENT_ID]
    assert query["code_challenge_method"] == ["S256"]
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert "include_granted_scopes" not in query
    assert len(harness.connector.pending) == 1
    assert harness.events == []


def test_start_needs_the_ui_session_and_the_csrf_marker(harness):
    bearer = {**harness.settings["headers"][0], "Content-Type": "application/json"}
    response = harness.client.post(START, headers=bearer, json={})
    assert response.status_code == 401 and code(response) == "ui_session_required"
    # A browser call without a cookie asks the UI to re-establish its session.
    response = harness.client.post(START, headers=UI, json={})
    assert response.status_code == 401
    pair(harness.client, harness.settings)
    response = harness.client.post(START, headers={"Origin": BASE}, json={})
    assert response.status_code == 403 and code(response) == "ui_csrf_required"
    response = harness.client.post(
        START, headers={"Origin": "http://evil.example", "X-Harness-UI": "1"}, json={}
    )
    assert response.status_code == 403
    assert len(harness.connector.pending) == 0


def test_status_and_disconnect_refuse_bearer_callers_and_missing_csrf(harness):
    bearer = {**harness.settings["headers"][0], "Content-Type": "application/json"}
    assert harness.client.get(STATUS, headers=bearer).status_code == 401
    assert harness.client.post(DISCONNECT, headers=bearer, json={}).status_code == 401
    pair(harness.client, harness.settings)
    response = harness.client.post(DISCONNECT, headers={"Origin": BASE}, json={})
    assert response.status_code == 403 and code(response) == "ui_csrf_required"
    assert harness.events == []


@pytest.mark.parametrize(
    "uris",
    [
        [LOCALHOST, TAILNET],
        # Two spellings of the same origin are ambiguous.
        [LOOPBACK, "HTTP://127.0.0.1:7090" + CALLBACK_PATH],
    ],
)
def test_start_refuses_an_origin_without_exactly_one_registered_redirect(
    auth_settings, tmp_path, uris
):
    connector = GoogleConnector(
        read_client_file(write_client(tmp_path, client_document(redirect_uris=uris))),
        FakeStore([]),
    )
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        google_connector=connector,
    )
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        pair(client, auth_settings)
        response = client.post(START, headers=UI, json={})
    assert response.status_code == 409
    assert code(response) == "google_redirect_not_registered"
    assert len(connector.pending) == 0


def test_start_matches_the_localhost_origin_too(auth_settings, tmp_path):
    connector = GoogleConnector(read_client_file(write_client(tmp_path)), FakeStore([]))
    app = compose(
        FastAPI(),
        inference=FixtureInference(),
        asset_root=fixture_assets(tmp_path),
        google_connector=connector,
    )
    origin = "http://localhost:7090"
    with TestClient(app, base_url=origin, client=("127.0.0.1", 49001)) as client:
        response = client.post(
            PREFIX + "/ui-pairings",
            headers={**auth_settings["headers"][0], "Content-Type": "application/json"},
            json={},
        )
        client.post(
            "/ui/pairings",
            headers={"Origin": origin, "X-Harness-UI": "1"},
            json={"code": response.json()["code"]},
        )
        response = client.post(
            START, headers={"Origin": origin, "X-Harness-UI": "1"}, json={}
        )
    assert response.status_code == 200
    query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    assert query["redirect_uri"] == [LOCALHOST]


# --- routes: callback ---------------------------------------------------------------------------


def test_callback_lands_through_a_same_origin_refresh_not_a_cross_site_redirect(
    harness,
):
    """Regression (live 2026-12-17): a 303 to "/" ended in 403 local_session_required.

    After Google's redirect chain the browser sends `Sec-Fetch-Site: cross-site` with the request
    for "/", which the browser boundary refuses; the refresh page starts a new same-origin
    navigation instead, which it serves.
    """
    query = start(harness)
    response = callback(harness, state=query["state"][0], code=CODE, iss=ISSUER)
    assert response.status_code == 200
    assert_done_page(response)
    after_redirect = harness.client.get(
        "/", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    )
    assert after_redirect.status_code == 403
    assert code(after_redirect) == "local_session_required"
    after_refresh = harness.client.get(
        "/", headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate"}
    )
    assert after_refresh.status_code == 200


def test_callback_without_cookie_stores_the_grant_with_the_stored_verifier(harness):
    query = start(harness)
    response = callback(
        harness, state=query["state"][0], code=CODE, iss=ISSUER, scope=" ".join(SCOPES)
    )
    assert response.status_code == 200
    assert_done_page(response)
    assert_callback_headers(response)
    assert "set-cookie" not in response.headers
    ((url, form, _),) = harness.google.requests
    assert url == TOKEN_URI
    assert form["grant_type"] == "authorization_code" and form["code"] == CODE
    assert form["redirect_uri"] == LOOPBACK
    assert pkce_challenge(form["code_verifier"]) == query["code_challenge"][0]
    assert harness.events == [
        ("google", "authorization_code"),
        ("store", "status"),
        ("store", "save", 0),
    ]
    stored = harness.store.record
    assert stored.refresh_token == REFRESH
    assert (stored.client_id, stored.client_secret) == (CLIENT_ID, CLIENT_SECRET)
    assert stored.granted_scopes == SCOPES
    assert len(harness.connector.pending) == 0


def test_callback_is_one_time(harness):
    query = start(harness)
    state = query["state"][0]
    assert callback(harness, state=state, code=CODE).status_code == 200
    replay = callback(harness, state=state, code=CODE)
    assert_page(replay, 400, "google_state_invalid")
    assert len(harness.google.requests) == 1


def test_callback_with_unknown_missing_or_repeated_state_does_no_io_and_echoes_nothing(
    harness,
):
    query = start(harness)
    for params in (
        {"state": "zzUNKNOWNzzSTATEzz", "code": "zzPRESENTEDzzCODEzz"},
        {"code": "zzPRESENTEDzzCODEzz"},
        {},
        {"state": [query["state"][0], query["state"][0]], "code": CODE},
    ):
        response = callback(harness, **params)
        assert_page(response, 400, "google_state_invalid")
        assert "zzUNKNOWN" not in response.text and "zzPRESENTED" not in response.text
        assert query["state"][0] not in response.text and CODE not in response.text
    assert harness.events == []
    # The repeated-state callback did not consume the real login.
    assert len(harness.connector.pending) == 1


def test_callback_query_over_8_kib_is_refused_without_consuming_the_state(harness):
    query = start(harness)
    state = query["state"][0]
    response = callback(harness, state=state, code=CODE, padding="x" * 8192)
    assert_page(response, 400, "google_state_invalid")
    assert google_calls(harness) == [] and harness.store.record is None
    assert state not in response.text
    # The refusal happened before the state lookup, so the real callback still completes.
    assert callback(harness, state=state, code=CODE).status_code == 200


def test_callback_after_ten_minutes_is_refused(harness):
    query = start(harness)
    harness.now[0] += 600
    assert_page(
        callback(harness, state=query["state"][0], code=CODE),
        400,
        "google_state_invalid",
    )
    assert harness.events == []


@pytest.mark.parametrize(
    ("params", "status", "expected"),
    [
        ({"error": "access_denied"}, 400, "google_consent_denied"),
        ({"error": "server_error"}, 502, "google_token_failed"),
        ({"code": CODE, "iss": "https://evil.example"}, 400, "google_state_invalid"),
        ({}, 502, "google_token_failed"),
    ],
)
def test_callback_refusals_before_the_exchange_consume_the_state(
    harness, params, status, expected
):
    query = start(harness)
    state = query["state"][0]
    assert_page(callback(harness, state=state, **params), status, expected)
    assert harness.events == []
    # The state was consumed: a second try with a code is refused too.
    assert_page(callback(harness, state=state, code=CODE), 400, "google_state_invalid")
    assert harness.store.record is None


@pytest.mark.parametrize(
    ("reply", "status", "expected"),
    [
        (token_reply(refresh_token=None), 502, "google_no_refresh_token"),
        (token_reply(scope=" ".join(SCOPES) + " openid"), 502, "google_scope_widened"),
        (
            httpx.Response(400, json={"error": "invalid_grant"}),
            400,
            "google_reauth_required",
        ),
        (httpx.Response(500), 502, "google_token_failed"),
    ],
)
def test_callback_exchange_failures_store_nothing(harness, reply, status, expected):
    harness.google.token_replies = [reply]
    query = start(harness)
    assert_page(callback(harness, state=query["state"][0], code=CODE), status, expected)
    assert harness.store.record is None
    assert [event for event in harness.events if event[0] == "store"] == []


def test_callback_keeps_fewer_granted_scopes(harness):
    granted = " ".join(SCOPES[:2])
    harness.google.token_replies = [token_reply(scope=granted)]
    query = start(harness)
    assert callback(harness, state=query["state"][0], code=CODE).status_code == 200
    assert harness.store.record.granted_scopes == SCOPES[:2]
    status = harness.client.get(STATUS, headers=UI).json()
    assert status == {
        "enabled": True,
        "connected": True,
        "scopes": list(SCOPES[:2]),
        "reason": None,
    }


def test_callback_ignores_a_stale_session_cookie(harness):
    query = start(harness)
    stale = TestClient(harness.app, base_url=BASE, client=("127.0.0.1", 49003))
    stale.cookies.set("assistant_harness_session", "stale-or-forged")
    response = callback(harness, stale, state=query["state"][0], code=CODE)
    assert response.status_code == 200


OTHER_CLIENT = "SECRET-OTHER-CLIENT-1007.apps.googleusercontent.com"


def test_callback_replacing_a_grant_of_another_client_revokes_it_only_after_saving(
    harness,
):
    harness.store.record = credentials(client_id=OTHER_CLIENT)
    harness.store.version = 2
    query = start(harness)
    assert callback(harness, state=query["state"][0], code=CODE).status_code == 200
    assert harness.events == [
        ("google", "authorization_code"),
        ("store", "status"),
        ("store", "load"),
        ("store", "save", 2),
        ("revoke", OLD_REFRESH),
    ]
    assert harness.store.record.refresh_token == REFRESH
    assert harness.store.record.client_id == CLIENT_ID
    assert harness.store.version == 3


def test_callback_replacing_a_grant_of_the_same_client_never_revokes_it(
    harness, caplog
):
    """Google revokes the whole client+account grant, so revoking the old token of the same
    client could kill the refresh token just stored while status still reads connected."""
    harness.store.record = credentials()
    harness.store.version = 2
    query = start(harness)
    with caplog.at_level(logging.INFO):
        assert callback(harness, state=query["state"][0], code=CODE).status_code == 200
    assert harness.events == [
        ("google", "authorization_code"),
        ("store", "status"),
        ("store", "load"),
        ("store", "save", 2),
    ]
    assert harness.store.record.refresh_token == REFRESH
    assert "connector_google_replace_revoke outcome=skipped_same_client" in caplog.text
    # A later disconnect still revokes the stored grant before deleting every version.
    harness.events.clear()
    assert harness.client.post(DISCONNECT, headers=UI, json={}).status_code == 200
    assert harness.events == [
        ("store", "load"),
        ("revoke", REFRESH),
        ("store", "delete"),
    ]


def test_reconnect_clears_a_reauth_verdict(harness):
    """After invalid_grant the owner reconnects: status must stop asking for a new login."""
    harness.store.record = credentials(client_id=OTHER_CLIENT)
    harness.store.version = 1
    pair(harness.client, harness.settings)
    assert harness.client.get(STATUS, headers=UI).json()["reason"] == "reauth_required"
    provider = harness.connector.provider(harness.owner)
    provider._state = "reauth_required"
    url = harness.client.post(START, headers=UI, json={}).json()["authorization_url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    assert callback(harness, state=state, code=CODE).status_code == 200
    assert provider.state() == "unknown"
    assert harness.client.get(STATUS, headers=UI).json() == {
        "enabled": True,
        "connected": True,
        "scopes": list(SCOPES),
        "reason": None,
    }


def test_callback_replace_with_a_failed_old_revoke_keeps_the_new_grant(harness, caplog):
    harness.store.record = credentials(client_id=OTHER_CLIENT)
    harness.store.version = 1
    harness.google.revoke_replies = [httpx.Response(503)]
    query = start(harness)
    with caplog.at_level(logging.INFO):
        assert callback(harness, state=query["state"][0], code=CODE).status_code == 200
    assert harness.store.record.refresh_token == REFRESH
    assert "connector_google_replace_revoke outcome=google_revoke_failed" in caplog.text


@pytest.mark.parametrize(
    ("failure", "status"),
    [("vault_cas_conflict", 409), ("vault_unavailable", 503)],
)
def test_callback_save_failure_revokes_nothing(harness, failure, status):
    harness.store.record = credentials()
    harness.store.version = 1
    harness.store.fail["save"] = failure
    query = start(harness)
    assert_page(callback(harness, state=query["state"][0], code=CODE), status, failure)
    assert [event for event in harness.events if event[0] == "revoke"] == []
    assert harness.store.record.refresh_token == OLD_REFRESH


def test_callback_cas_conflict_from_a_concurrent_save(harness):
    query = start(harness)
    original = harness.store.status

    async def racing_status(owner):
        result = await original(owner)
        harness.store.version = 1
        return result

    harness.store.status = racing_status
    assert_page(
        callback(harness, state=query["state"][0], code=CODE), 409, "vault_cas_conflict"
    )


def test_callback_page_messages_match_the_ui_texts():
    codes = (
        connector_routes.PROJECT / "apps/harness/static/aevra/codes.js"
    ).read_text()
    block = codes.split("export const CONNECTOR_ERRORS", 1)[1].split("});", 1)[0]
    for name, message in CALLBACK_MESSAGES.items():
        assert f'  {name}: "{message}",' in block, name


# --- routes: status and disconnect ---------------------------------------------------------------


def test_status_reports_metadata_and_never_tokens(harness):
    pair(harness.client, harness.settings)
    assert harness.client.get(STATUS, headers=UI).json() == {
        "enabled": True,
        "connected": False,
        "scopes": [],
        "reason": None,
    }
    harness.store.record = credentials()
    response = harness.client.get(STATUS, headers=UI)
    assert response.json() == {
        "enabled": True,
        "connected": True,
        "scopes": list(SCOPES),
        "reason": None,
    }
    assert "no-store" in response.headers["cache-control"]
    for secret in PLANTED + (CLIENT_ID,):
        assert secret not in response.text
    harness.connector.provider(harness.owner)._state = "reauth_required"
    assert harness.client.get(STATUS, headers=UI).json()["reason"] == "reauth_required"
    harness.store.fail["load"] = "vault_unavailable"
    assert harness.client.get(STATUS, headers=UI).json() == {
        "enabled": True,
        "connected": False,
        "scopes": [],
        "reason": "vault_unavailable",
    }
    assert google_calls(harness) == []


def test_status_of_an_unreadable_record_keeps_the_disconnect_way_out(harness):
    """connected=true with reauth_required keeps the UI's Ngắt kết nối button for the bad record."""
    pair(harness.client, harness.settings)
    harness.store.record = credentials()
    harness.store.fail["load"] = "connector_record_invalid"
    assert harness.client.get(STATUS, headers=UI).json() == {
        "enabled": True,
        "connected": True,
        "scopes": [],
        "reason": "reauth_required",
    }


def test_status_asks_for_a_new_login_when_the_grant_is_of_another_client(harness):
    pair(harness.client, harness.settings)
    harness.store.record = credentials(client_id=OTHER_CLIENT)
    assert harness.client.get(STATUS, headers=UI).json() == {
        "enabled": True,
        "connected": True,
        "scopes": list(SCOPES),
        "reason": "reauth_required",
    }
    assert harness.connector.provider(harness.owner).state() == "unknown"
    assert google_calls(harness) == []


def test_disconnect_revokes_at_google_before_deleting(harness):
    harness.store.record = credentials()
    harness.store.version = 4
    pair(harness.client, harness.settings)
    response = harness.client.post(DISCONNECT, headers=UI, json={})
    assert response.status_code == 200
    assert response.json() == {"connected": False, "removed": True}
    assert harness.events == [
        ("store", "load"),
        ("revoke", OLD_REFRESH),
        ("store", "delete"),
    ]
    assert harness.store.record is None


def test_disconnect_counts_invalid_token_as_revoked(harness):
    harness.store.record = credentials()
    harness.google.revoke_replies = [
        httpx.Response(400, json={"error": "invalid_token"})
    ]
    pair(harness.client, harness.settings)
    assert harness.client.post(DISCONNECT, headers=UI, json={}).status_code == 200
    assert harness.store.record is None


@pytest.mark.parametrize("reply", [httpx.Response(500), httpx.Response(503)])
def test_disconnect_keeps_the_record_when_google_fails(harness, reply):
    harness.store.record = credentials()
    harness.google.revoke_replies = [reply]
    pair(harness.client, harness.settings)
    response = harness.client.post(DISCONNECT, headers=UI, json={})
    assert response.status_code == 502 and code(response) == "google_revoke_failed"
    assert harness.store.record is not None
    assert ("store", "delete") not in harness.events


def test_disconnect_forgets_the_provider_verdict(harness):
    provider = harness.connector.provider(harness.owner)
    pair(harness.client, harness.settings)
    harness.store.record = credentials()
    provider._state = "reauth_required"
    assert harness.client.post(DISCONNECT, headers=UI, json={}).status_code == 200
    assert provider.state() == "unknown"
    # Without a record the verdict is forgotten too, so a later connect starts clean.
    provider._state = "reauth_required"
    response = harness.client.post(DISCONNECT, headers=UI, json={})
    assert response.json() == {"connected": False, "removed": False}
    assert provider.state() == "unknown"


def test_disconnect_marks_the_grant_missing_so_the_chat_tools_hide(harness):
    provider = harness.connector.provider(harness.owner)
    pair(harness.client, harness.settings)
    harness.store.record = credentials()
    assert provider.missing() is False
    assert harness.client.post(DISCONNECT, headers=UI, json={}).status_code == 200
    assert provider.missing() is True and provider.state() == "unknown"
    # A disconnect without a record says the same; a plain invalidate (connect) clears it.
    response = harness.client.post(DISCONNECT, headers=UI, json={})
    assert response.json() == {"connected": False, "removed": False}
    assert provider.missing() is True
    provider.invalidate()
    assert provider.missing() is False


def test_disconnect_without_a_record_and_with_an_unreadable_record(harness):
    pair(harness.client, harness.settings)
    response = harness.client.post(DISCONNECT, headers=UI, json={})
    assert response.json() == {"connected": False, "removed": False}
    assert google_calls(harness) == []
    harness.store.record = credentials()
    harness.store.fail["load"] = "connector_record_invalid"
    response = harness.client.post(DISCONNECT, headers=UI, json={})
    assert response.json() == {"connected": False, "removed": True}
    assert google_calls(harness) == []
    harness.store.fail = {"load": "vault_unavailable"}
    harness.store.record = credentials()
    response = harness.client.post(DISCONNECT, headers=UI, json={})
    assert response.status_code == 503 and code(response) == "vault_unavailable"


def test_no_token_code_state_verifier_or_secret_reaches_logs_or_responses(
    harness, caplog
):
    harness.store.record = credentials()
    harness.store.version = 1
    texts = []
    with caplog.at_level(logging.DEBUG):
        query = start(harness)
        state = query["state"][0]
        response = callback(harness, state=state, code=CODE, iss=ISSUER)
        texts.append(response.text + json.dumps(dict(response.headers)))
        for path in (STATUS,):
            texts.append(harness.client.get(path, headers=UI).text)
        texts.append(harness.client.post(DISCONNECT, headers=UI, json={}).text)
        texts.append(callback(harness, state=state, code=CODE).text)
    verifier = harness.google.requests[0][1]["code_verifier"]
    # httpx's own client-side "HTTP Request: GET ...?code=..." lines come from the test client.
    logged = "\n".join(
        record.getMessage()
        for record in caplog.records
        if not record.name.startswith(("httpx", "httpcore"))
    )
    assert "connector_google_callback outcome=ok" in logged
    for secret in PLANTED + (state, verifier):
        assert secret not in logged, secret
        for text in texts:
            assert secret not in text, secret


# --- composition ---------------------------------------------------------------------------------


def route_set(app):
    return {
        (method.upper(), path)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }


@pytest.mark.parametrize("value", [None, "0", "1"])
def test_flag_reader_accepts_only_unset_0_or_1(value):
    environ = {} if value is None else {"ASSISTANT_CONNECTOR_GOOGLE_ENABLED": value}
    assert connector_google_requested(environ) is (value == "1")


@pytest.mark.parametrize("value", ["", "true", "yes", " 1", "1 # on", "2", "on"])
def test_flag_reader_stops_on_any_other_value(value):
    with pytest.raises(RuntimeError, match="connector_google_flag_invalid"):
        connector_google_requested({"ASSISTANT_CONNECTOR_GOOGLE_ENABLED": value})


def test_invalid_flag_stops_composition(monkeypatch):
    monkeypatch.setenv("ASSISTANT_CONNECTOR_GOOGLE_ENABLED", "true")
    with pytest.raises(RuntimeError, match="connector_google_flag_invalid"):
        compose(FastAPI())


@pytest.mark.filterwarnings("ignore:Duplicate Operation ID:UserWarning")
def test_flag_off_keeps_routes_and_touches_neither_vault_nor_google(
    auth_settings, tmp_path, monkeypatch
):
    monkeypatch.delenv("ASSISTANT_CONNECTOR_GOOGLE_ENABLED", raising=False)
    baseline = route_set(compose(FastAPI()))
    monkeypatch.setenv("ASSISTANT_CONNECTOR_GOOGLE_ENABLED", "0")

    def forbidden(*args, **kwargs):
        raise AssertionError("no Vault or Google I/O while the flag is off")

    monkeypatch.setattr("apps.harness.main.build_google_connector", forbidden)
    monkeypatch.setattr(oauth, "post_form", forbidden)
    monkeypatch.setattr("src.infrastructure.vault_kv.VaultKv._request", forbidden)
    monkeypatch.setattr("src.infrastructure.vault_kv.read_approle_file", forbidden)
    monkeypatch.setattr(oauth, "read_client_file", forbidden)
    app = compose(
        FastAPI(), inference=FixtureInference(), asset_root=fixture_assets(tmp_path)
    )
    assert route_set(app) == baseline
    assert not any("/connectors/" in path for _, path in route_set(app))
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        assert app.state.google_connector is None
        pair(client, auth_settings)
        for response in (
            client.get(STATUS, headers=UI),
            client.post(START, headers=UI, json={}),
            client.post(DISCONNECT, headers=UI, json={}),
        ):
            assert response.status_code == 404
            assert code(response) == "connector_not_enabled"
        anonymous = TestClient(app, base_url=BASE, client=("127.0.0.1", 49002))
        assert anonymous.get(CALLBACK_PATH, params={"state": "x"}).status_code == 404
        assert client.get(PREFIX + "/status", headers=UI).status_code == 200


@pytest.mark.filterwarnings("ignore:Duplicate Operation ID:UserWarning")
def test_flag_on_adds_exactly_the_six_connector_routes(monkeypatch):
    monkeypatch.delenv("ASSISTANT_CONNECTOR_GOOGLE_ENABLED", raising=False)
    baseline = route_set(compose(FastAPI()))
    monkeypatch.setenv("ASSISTANT_CONNECTOR_GOOGLE_ENABLED", "1")
    assert route_set(compose(FastAPI())) - baseline == CONNECTOR_ROUTES
    assert baseline <= route_set(compose(FastAPI()))


def test_flag_on_with_a_refused_configuration_answers_503_and_keeps_the_app_up(
    auth_settings, tmp_path, monkeypatch, caplog
):
    for key in (
        "ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE",
        "ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ASSISTANT_CONNECTOR_GOOGLE_ENABLED", "1")
    app = compose(
        FastAPI(), inference=FixtureInference(), asset_root=fixture_assets(tmp_path)
    )
    with caplog.at_level(logging.INFO):
        with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
            assert app.state.google_connector is None
            pair(client, auth_settings)
            for method, path in (
                (client.get, STATUS),
                (client.post, START),
                (client.post, DISCONNECT),
            ):
                kwargs = {} if method == client.get else {"json": {}}
                response = method(path, headers=UI, **kwargs)
                assert (
                    response.status_code == 503
                    and code(response) == "connector_disabled"
                )
            anonymous = TestClient(app, base_url=BASE, client=("127.0.0.1", 49002))
            assert_page(
                anonymous.get(CALLBACK_PATH, params={"state": "x", "code": "y"}),
                503,
                "connector_disabled",
            )
            assert client.get(PREFIX + "/status", headers=UI).status_code == 200
    assert "product_connector_disabled code=connector_config_missing" in caplog.text


def write_approle(directory, mode=0o600):
    path = directory / "vault-approle.json"
    path.write_text(
        json.dumps({"role_id": "SECRET-ROLE-1", "secret_id": "SECRET-SID-2"})
    )
    path.chmod(mode)
    return path


def connector_environ(tmp_path, **changes):
    import certifi

    environ = {
        "ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE": str(write_client(tmp_path)),
        "ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE": str(write_approle(tmp_path)),
        "ASSISTANT_CONNECTOR_VAULT_CA_FILE": certifi.where(),
    }
    environ.update(changes)
    return {key: value for key, value in environ.items() if value is not None}


def test_build_from_environment_reads_local_files_only(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("no network at startup")

    monkeypatch.setattr(httpx, "AsyncClient", no_network)
    connector, failure = build_google_connector(connector_environ(tmp_path))
    assert failure is None
    assert connector.client.client_id == CLIENT_ID
    assert connector.store._kv._origin == "https://127.0.0.1:8200"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE": None}, "connector_config_missing"),
        ({"ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE": ""}, "connector_config_missing"),
        (
            {"ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE": "relative.json"},
            "google_client_file_invalid",
        ),
        (
            {"ASSISTANT_CONNECTOR_VAULT_CA_FILE": "relative/ca.crt"},
            "vault_config_invalid",
        ),
        (
            {"ASSISTANT_CONNECTOR_VAULT_CA_FILE": "/nonexistent/ca.crt"},
            "vault_config_invalid",
        ),
        (
            {"ASSISTANT_CONNECTOR_VAULT_ADDR": "http://127.0.0.1:8200"},
            "vault_config_invalid",
        ),
    ],
)
def test_build_from_environment_refusals(tmp_path, changes, expected):
    connector, failure = build_google_connector(connector_environ(tmp_path, **changes))
    assert connector is None and failure == expected


def test_build_refuses_a_relative_ca_even_when_it_exists(tmp_path, monkeypatch):
    import certifi

    (tmp_path / "ca.crt").write_bytes(Path(certifi.where()).read_bytes())
    monkeypatch.chdir(tmp_path)
    environ = connector_environ(tmp_path, ASSISTANT_CONNECTOR_VAULT_CA_FILE="ca.crt")
    assert build_google_connector(environ) == (None, "vault_config_invalid")
    environ["ASSISTANT_CONNECTOR_VAULT_CA_FILE"] = str(tmp_path / "ca.crt")
    assert build_google_connector(environ)[1] is None


def test_build_refuses_an_unsafe_approle_or_client_file(tmp_path):
    environ = connector_environ(tmp_path)
    os.chmod(environ["ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE"], 0o640)
    assert build_google_connector(environ) == (None, "vault_config_invalid")
    environ = connector_environ(tmp_path)
    os.chmod(environ["ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE"], 0o644)
    assert build_google_connector(environ) == (None, "google_client_file_invalid")


def test_default_vault_ca_is_the_vault_server_ca_beside_the_checkout():
    project = connector_routes.PROJECT
    assert (
        DEFAULT_VAULT_CA
        == (project.parent / "infras/vault-server/tls/ca.crt").resolve()
    )
    assert connector_routes.DEFAULT_VAULT_ADDR == "https://127.0.0.1:8200"


@pytest.mark.asyncio
async def test_composed_store_talks_to_vault_through_approle_per_operation(tmp_path):
    """With the real Vault store, a status call is login, one KV read and revoke-self."""
    seen = []

    def vault(request):
        return wire(vault_reply(request))

    def vault_reply(request):
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/approle/login"):
            return httpx.Response(
                200,
                json={
                    "auth": {
                        "client_token": "SECRET-VT-1",
                        "policies": ["aevra-connector-google"],
                    }
                },
            )
        if request.url.path.endswith("/revoke-self"):
            return httpx.Response(204)
        return httpx.Response(404)

    connector, failure = build_google_connector(
        connector_environ(tmp_path), vault_transport=httpx.MockTransport(vault)
    )
    assert failure is None
    assert await connector.status(OWNER) == {
        "enabled": True,
        "connected": False,
        "scopes": [],
        "reason": None,
    }
    assert seen == [
        ("POST", "/v1/auth/approle/login"),
        ("GET", f"/v1/secret/data/aevra/connector/google/{OWNER}"),
        ("POST", "/v1/auth/token/revoke-self"),
    ]
