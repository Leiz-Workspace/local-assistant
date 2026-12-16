"""Google OAuth 2.0 web-server flow with PKCE: client file, authorization URL, code exchange, refresh, revoke.

Only the pinned Google endpoints are ever contacted. HTTP runs without environment proxies, without
redirects and with a 64 KiB reply cap; replies are strict JSON. Every failure is a GoogleAuthError
with a finite code that never carries a token, code, verifier, state or client secret.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import stat
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx

logger = logging.getLogger(__name__)

AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
REVOKE_URI = "https://oauth2.googleapis.com/revoke"
ISSUER = "https://accounts.google.com"
CALLBACK_PATH = "/api/v1/harness/connectors/google/callback"
# Full-control scopes the owner chose (ADR-213 section 15, decision 3); tool classes and approval
# cards, not scopes, bound what the model may do.
SCOPES = (
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/presentations",
    "https://www.googleapis.com/auth/calendar",
    "https://mail.google.com/",
)
GOOGLE_ERROR_CODES = frozenset(
    {
        "google_reauth_required",
        "google_token_failed",
        "google_token_response_invalid",
        "google_consent_denied",
        "google_no_refresh_token",
        "google_state_invalid",
        "google_scope_widened",
        "google_revoke_failed",
        "google_client_file_invalid",
        "google_redirect_not_registered",
    }
)
MAX_CLIENT_FILE_BYTES = 8192
MAX_RESPONSE_BYTES = 65536
MAX_CLIENT_FIELD_CHARS = 512
MAX_ACCESS_TOKEN_CHARS = 8192
MAX_REFRESH_TOKEN_CHARS = 4096
MAX_CODE_CHARS = 2048
MAX_SCOPE_CHARS = 256
MAX_REDIRECT_URIS = 16
MAX_REDIRECT_CHARS = 512
MAX_EXPIRES_SECONDS = 86400
REQUEST_SECONDS = 15
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_PORTS = {"http": 80, "https": 443}


class GoogleAuthError(Exception):
    """Report one finite Google OAuth outcome; unknown codes collapse to google_token_failed."""

    def __init__(self, code):
        """Restrict the public code to the closed set."""
        if type(code) is not str or code not in GOOGLE_ERROR_CODES:
            code = "google_token_failed"
        super().__init__(code)
        self.code = code

    def __repr__(self):
        """Show only the finite code."""
        return f"GoogleAuthError({self.code!r})"


def printable(value, limit):
    """Accept printable ASCII without whitespace, bounded in length."""
    return (
        type(value) is str
        and 1 <= len(value) <= limit
        and all(33 <= ord(char) <= 126 for char in value)
    )


@dataclass(frozen=True, slots=True, repr=False)
class GoogleOAuthClient:
    """Carry the Web application OAuth client; repr and str never show its values."""

    client_id: str
    client_secret: str
    redirect_uris: tuple[str, ...]

    def __repr__(self):
        """Show only how many redirect URIs are usable."""
        return f"GoogleOAuthClient(<redacted>, redirect_uris={len(self.redirect_uris)})"

    __str__ = __repr__

    def __reduce__(self):
        """Refuse pickling so the client secret cannot be serialized by accident."""
        raise TypeError("GoogleOAuthClient is not serializable")


@dataclass(frozen=True, slots=True, repr=False)
class TokenGrant:
    """Carry one token endpoint reply; repr and str never show either token."""

    access_token: str
    expires_in: int
    refresh_token: str | None
    scopes: tuple[str, ...]

    def __repr__(self):
        """Show shape facts only."""
        return (
            f"TokenGrant(expires_in={self.expires_in}, scopes={len(self.scopes)}, "
            f"refresh_token={'<redacted>' if self.refresh_token else None})"
        )

    __str__ = __repr__

    def __reduce__(self):
        """Refuse pickling so tokens cannot be serialized by accident."""
        raise TypeError("TokenGrant is not serializable")


def _unique_pairs(pairs):
    """Build a JSON object and refuse duplicate keys."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_name):
    """Refuse NaN and Infinity literals."""
    raise ValueError("non-finite constant")


def strict_object(raw):
    """Decode UTF-8 JSON into a top-level object or None; no decoder exception stays attached."""
    value = None
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, RecursionError):
        pass
    return value if type(value) is dict else None


def _read_private_file(path, max_bytes):
    """Read an absolute, single-link, owner-only 0600 regular file without following symlinks; None if not."""
    if type(path) is not str and not isinstance(path, os.PathLike):
        return None
    path = os.fspath(path)
    if type(path) is not str or not os.path.isabs(path):
        return None
    before = descriptor = None
    try:
        before = os.lstat(path)
        if stat.S_ISREG(before.st_mode):
            descriptor = os.open(
                path,
                os.O_RDONLY
                | os.O_NOFOLLOW
                | os.O_CLOEXEC
                | os.O_NONBLOCK
                | os.O_NOCTTY,
            )
    except OSError:
        pass
    if descriptor is None:
        return None
    raw = None
    try:
        info = os.fstat(descriptor)
        if (
            stat.S_ISREG(info.st_mode)
            and (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= max_bytes
        ):
            raw = bytearray()
            while len(raw) <= max_bytes:
                chunk = os.read(descriptor, max_bytes + 1 - len(raw))
                if not chunk:
                    break
                raw.extend(chunk)
    except OSError:
        raw = None
    finally:
        os.close(descriptor)
    if raw is None or len(raw) > max_bytes:
        return None
    return bytes(raw)


def origin_key(url):
    """Return (scheme, host, port) of an http(s) URL with the default port filled in, or None."""
    if type(url) is not str or not url.isascii() or any(c.isspace() for c in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return scheme, parts.hostname.lower(), port or DEFAULT_PORTS[scheme]


def usable_redirect(value):
    """Accept a registered callback URI: our callback path, https, or http only on a loopback host."""
    if type(value) is not str or not 1 <= len(value) <= MAX_REDIRECT_CHARS:
        return False
    key = origin_key(value)
    if key is None:
        return False
    parts = urlsplit(value)
    if parts.path != CALLBACK_PATH or parts.query or parts.fragment:
        return False
    if "#" in value or "?" in value:
        return False
    scheme, host, _ = key
    return scheme == "https" or host in LOOPBACK_HOSTS


def parse_client_document(raw):
    """Validate a Google "web" client JSON document; any deviation is google_client_file_invalid."""
    document = strict_object(raw) if type(raw) is bytes else None
    if (
        document is None
        or set(document) != {"web"}
        or type(document["web"]) is not dict
    ):
        raise GoogleAuthError("google_client_file_invalid")
    web = document["web"]
    client_id = web.get("client_id")
    client_secret = web.get("client_secret")
    uris = web.get("redirect_uris")
    if (
        not printable(client_id, MAX_CLIENT_FIELD_CHARS)
        or not printable(client_secret, MAX_CLIENT_FIELD_CHARS)
        or web.get("auth_uri") != AUTH_URI
        or web.get("token_uri") != TOKEN_URI
        or type(uris) is not list
        or not 1 <= len(uris) <= MAX_REDIRECT_URIS
        or not all(type(uri) is str for uri in uris)
    ):
        raise GoogleAuthError("google_client_file_invalid")
    # Entries for other paths or plain-http public hosts are never used; at least one must remain.
    usable = tuple(dict.fromkeys(uri for uri in uris if usable_redirect(uri)))
    if not usable:
        raise GoogleAuthError("google_client_file_invalid")
    return GoogleOAuthClient(client_id, client_secret, usable)


def read_client_file(path):
    """Read the OAuth client from a private 0600 file of at most 8 KiB owned by the current user."""
    raw = _read_private_file(path, MAX_CLIENT_FILE_BYTES)
    if raw is None:
        raise GoogleAuthError("google_client_file_invalid")
    return parse_client_document(raw)


def pkce_challenge(verifier):
    """Return the S256 code challenge of a verifier (RFC 7636 section 4.2)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_pair():
    """Return (verifier, challenge): an 86-character random verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(64)
    return verifier, pkce_challenge(verifier)


def authorization_url(client, redirect_uri, scopes, state, challenge):
    """Build the consent URL: code flow, offline access, forced consent, S256 PKCE."""
    if (
        type(client) is not GoogleOAuthClient
        or redirect_uri not in client.redirect_uris
    ):
        raise GoogleAuthError("google_redirect_not_registered")
    scopes = tuple(scopes)
    if not scopes or not set(scopes) <= set(SCOPES) or len(set(scopes)) != len(scopes):
        raise GoogleAuthError("google_scope_widened")
    if not printable(state, 256) or not printable(challenge, 128):
        raise GoogleAuthError("google_state_invalid")
    query = urlencode(
        [
            ("client_id", client.client_id),
            ("redirect_uri", redirect_uri),
            ("response_type", "code"),
            ("scope", " ".join(scopes)),
            ("state", state),
            ("code_challenge", challenge),
            ("code_challenge_method", "S256"),
            ("access_type", "offline"),
            ("prompt", "consent"),
        ]
    )
    return f"{AUTH_URI}?{query}"


def _client(transport):
    """A single-use client that ignores environment proxies and never follows redirects."""
    return httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(10, connect=5),
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
        transport=transport,
    )


async def post_form(url, form, transport=None):
    """POST a form to a pinned URL; return (status, object or None), or None on any transport failure.

    The caller maps None to its own code outside any except block: an httpx exception keeps the
    request, whose body holds the code, verifier, client secret or token.
    """
    if url not in (TOKEN_URI, REVOKE_URI):
        raise GoogleAuthError("google_client_file_invalid")
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    content = urlencode(form).encode("ascii")
    failed = False
    status = media = None
    raw = bytearray()
    try:
        async with asyncio.timeout(REQUEST_SECONDS):
            async with _client(transport) as client:
                async with client.stream(
                    "POST", url, headers=headers, content=content
                ) as response:
                    status = response.status_code
                    length = response.headers.get("content-length")
                    if length is not None and (
                        not length.isascii()
                        or not length.isdecimal()
                        or int(length) > MAX_RESPONSE_BYTES
                    ):
                        failed = True
                    elif (
                        response.headers.get("content-encoding", "identity").lower()
                        != "identity"
                    ):
                        failed = True
                    else:
                        async for chunk in response.aiter_raw(chunk_size=8192):
                            if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                                failed = True
                                break
                            raw.extend(chunk)
                        media = (
                            response.headers.get("content-type", "")
                            .split(";", 1)[0]
                            .strip()
                            .lower()
                        )
    except asyncio.CancelledError:
        raise
    except Exception:
        failed = True
    if failed:
        return None
    document = strict_object(bytes(raw)) if media == "application/json" else None
    return status, document


def parse_scopes(value, allowed):
    """Return granted scopes in SCOPES order; fewer is kept, wider or none is refused."""
    if type(value) is not str or len(value) > MAX_SCOPE_CHARS * len(SCOPES) * 2:
        raise GoogleAuthError("google_token_response_invalid")
    items = [item for item in value.split(" ") if item]
    if not all(printable(item, MAX_SCOPE_CHARS) for item in items):
        raise GoogleAuthError("google_token_response_invalid")
    granted = set(items)
    if not granted:
        raise GoogleAuthError("google_consent_denied")
    if not granted <= set(allowed):
        raise GoogleAuthError("google_scope_widened")
    return tuple(scope for scope in SCOPES if scope in granted)


def parse_grant(document, allowed=SCOPES):
    """Validate a token endpoint success reply into a TokenGrant."""
    if type(document) is not dict:
        raise GoogleAuthError("google_token_response_invalid")
    access = document.get("access_token")
    kind = document.get("token_type")
    expires = document.get("expires_in")
    refresh = document.get("refresh_token")
    if (
        not printable(access, MAX_ACCESS_TOKEN_CHARS)
        or type(kind) is not str
        or kind.lower() != "bearer"
        or type(expires) is not int
        or not 1 <= expires <= MAX_EXPIRES_SECONDS
        or (refresh is not None and not printable(refresh, MAX_REFRESH_TOKEN_CHARS))
    ):
        raise GoogleAuthError("google_token_response_invalid")
    scopes = parse_scopes(document.get("scope"), allowed)
    return TokenGrant(access, expires, refresh, scopes)


def _token_reply(result, allowed):
    """Map a token endpoint reply to a grant or a finite code."""
    if result is None:
        raise GoogleAuthError("google_token_failed")
    status, document = result
    if status == 200:
        if document is None:
            raise GoogleAuthError("google_token_response_invalid")
        return parse_grant(document, allowed)
    if (
        status in (400, 401)
        and document is not None
        and document.get("error") == "invalid_grant"
    ):
        raise GoogleAuthError("google_reauth_required")
    raise GoogleAuthError("google_token_failed")


async def exchange_code(client, code, verifier, redirect_uri, *, transport=None):
    """Exchange an authorization code with its PKCE verifier at the pinned token endpoint."""
    if type(client) is not GoogleOAuthClient:
        raise GoogleAuthError("google_client_file_invalid")
    if redirect_uri not in client.redirect_uris:
        raise GoogleAuthError("google_redirect_not_registered")
    if not printable(code, MAX_CODE_CHARS) or not printable(verifier, 128):
        raise GoogleAuthError("google_token_failed")
    result = await post_form(
        TOKEN_URI,
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
        },
        transport,
    )
    return _token_reply(result, SCOPES)


async def refresh(client, refresh_token, *, transport=None, allowed=SCOPES):
    """Obtain a fresh access token; invalid_grant becomes google_reauth_required."""
    if type(client) is not GoogleOAuthClient:
        raise GoogleAuthError("google_client_file_invalid")
    if not printable(refresh_token, MAX_REFRESH_TOKEN_CHARS):
        raise GoogleAuthError("google_reauth_required")
    result = await post_form(
        TOKEN_URI,
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
        },
        transport,
    )
    return _token_reply(result, allowed)


async def revoke(token, *, transport=None):
    """Revoke a token at Google; 400 invalid_token means it is already revoked and counts as done."""
    if not printable(token, MAX_ACCESS_TOKEN_CHARS):
        raise GoogleAuthError("google_revoke_failed")
    result = await post_form(REVOKE_URI, {"token": token}, transport)
    if result is None:
        raise GoogleAuthError("google_revoke_failed")
    status, document = result
    if status == 200:
        return
    if (
        status == 400
        and document is not None
        and document.get("error") == "invalid_token"
    ):
        logger.info("connector_google_revoke outcome=already_revoked")
        return
    raise GoogleAuthError("google_revoke_failed")
