"""Serve pinned upstream UI assets through a separate loopback session and finite streaming gateway."""

import asyncio
import base64
import contextlib
import functools
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import time
from pathlib import Path

import httpx

from fastapi import HTTPException, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
)

from apps.api.core.conversation_auth import load_principals
from apps.api.core.deployment import active_model, active_profile
from apps.api.core.model_config import ModelConfigError
from apps.api.runtime.presets import CONTEXT_SIZE
from apps.api.voice_identity import Actor
from apps.api.voice_routes import local_browser
from apps.harness import api_keys, tailnet
from apps.harness.assets import ASSETS, PIN, VERSION
from apps.harness.core_pool import CoreTransport
from apps.harness.inference import IncompleteCompletion
from apps.harness.routes import ClosingStreamingResponse
from apps.harness.service import CorePausedError
from apps.branding.identity import brand_index, resource
from src.application.services import switches
from src.application.services.main_profiles import main_profile
from src.application.services.special_literals import (
    SpecialLiteralsStale,
    require_current_binding,
)

LOGGER = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
PRODUCT_TYPES = {".js": "text/javascript", ".css": "text/css"}


def product_assets(root=STATIC / "aevra"):
    """List the product shell's own modules once; nothing outside that folder is served."""
    return {
        "/aevra/" + path.relative_to(root).as_posix(): path
        for path in sorted(root.rglob("*"))
        if path.suffix in PRODUCT_TYPES and path.is_file() and not path.is_symlink()
    }


COOKIE = "assistant_harness_session"
# One is three short values; above this the oldest is dropped and its person signs in again.
MAX_SESSIONS = 2000
# Served without a session: the browser has none yet, or one of before a restart.
KEY_LOGIN_PAGES = frozenset({"/aevra-key-login/", "/aevra-key-login.js"})
# API paths that authenticate themselves with a one-time server-side state (ADR-213 section 16):
# Google's redirect back is a cross-site top-level navigation that carries no SameSite=Strict
# cookie and may come through the tailnet gate, so the session and CSRF checks below do not apply.
SELF_AUTHENTICATED_GETS = frozenset({"/api/v1/harness/connectors/google/callback"})
BODY_SECONDS = 10
MICROPHONE_DENIED = "microphone=(), camera=(), geolocation=()"
MICROPHONE_SELF = "microphone=(self), camera=(), geolocation=()"
SECURITY = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": MICROPHONE_DENIED,
}


def permissions_policy(app):
    """Allow same-origin microphone use only while voice is composed into this app (ADR-201 S4)."""
    if getattr(app.state, "voice_composed", False) is True:
        return MICROPHONE_SELF
    return MICROPHONE_DENIED


class BrowserSessions:
    """Keep short-lived one-use pairings and revocable browser cookies in this process only."""

    def __init__(self, *, clock=time.monotonic):
        """Initialize empty bounded session stores without credentials or persistent grants."""
        self.clock, self.pairings, self.sessions = clock, {}, {}

    def prune(self):
        """Expire capabilities without extending their original lifetime on use."""
        now = self.clock()
        self.pairings = {
            key: value for key, value in self.pairings.items() if value[2] > now
        }
        self.sessions = {
            key: value for key, value in self.sessions.items() if value[2] > now
        }

    def pairing(self, owner, digest):
        """Mint a single 60-second bootstrap capability from an already-authenticated host call."""
        self.prune()
        if len(self.pairings) >= 32:
            raise HTTPException(429, detail={"code": "pairing_capacity"})
        code = secrets.token_urlsafe(32)
        self.pairings[hashlib.sha256(code.encode()).hexdigest()] = (
            owner,
            digest,
            self.clock() + 60,
        )
        LOGGER.info("harness_browser_pairing_created")
        return code

    def exchange(self, code):
        """Consume one exact bootstrap capability and issue a fresh half-hour cookie."""
        self.prune()
        if not isinstance(code, str) or len(code) > 128:
            raise HTTPException(401, detail={"code": "pairing_required"})
        row = self.pairings.pop(hashlib.sha256(code.encode()).hexdigest(), None)
        if row is None:
            raise HTTPException(401, detail={"code": "pairing_required"})
        return self.create_session(*row[:2])

    def create_session(self, owner, digest):
        """Issue a short-lived HttpOnly session for an already verified local principal binding."""
        self.prune()
        # Evict the session closest to expiry so repeated bootstraps cannot lock the owner out.
        while len(self.sessions) >= MAX_SESSIONS:
            del self.sessions[min(self.sessions, key=lambda key: self.sessions[key][2])]
        token = secrets.token_urlsafe(32)
        self.sessions[hashlib.sha256(token.encode()).hexdigest()] = (
            owner,
            digest,
            self.clock() + 1800,
        )
        LOGGER.info("harness_browser_session_created")
        return token

    def revoke(self, request):
        """Forget the session behind the presented cookie, if any."""
        self.sessions.pop(
            hashlib.sha256(request.cookies.get(COOKIE, "").encode()).hexdigest(), None
        )

    def owner(self, request, key_access=None):
        """Return the principal of the presented, still valid browser session."""
        return self.actor(request, key_access).principal

    def actor(self, request, key_access=None, *, owner_login=False):
        """Revalidate expiry and the digest binding against the auth file or the key store.

        ``owner_login`` is for a request that the one allowed Tailscale login sent (ADR-255):
        a session that belongs to no key then counts as on the loopback page.
        """
        self.prune()
        value = request.cookies.get(COOKIE, "")
        row = self.sessions.get(hashlib.sha256(value.encode()).hexdigest())
        if row is not None and key_access is not None and tailnet.proxied(request):
            # ADR-229 appendix 5: a key session binds the key's digest; it stays valid only
            # while the key file still holds an active record with that digest and principal.
            # Only a proxied browser logs in with a key: the loopback UI keeps its own
            # pairing, which binds the auth file's digest and is checked below.
            try:
                keys = [
                    entry
                    for entry in key_access.store.records()
                    if entry.digest == row[1]
                ]
            except (OSError, ValueError):
                keys, owner_login = [], False
            if keys or not owner_login:
                active = any(
                    entry.principal == row[0]
                    and not entry.revoked
                    and not entry.expired()
                    for entry in keys
                )
                if not active or len(request.headers.getlist("cookie")) > 1:
                    raise HTTPException(401, detail={"code": "ui_session_required"})
                return Actor(row[0], row[1])
        try:
            principals = load_principals(Path(os.environ["ASSISTANT_AUTH_FILE"]))
            valid = row is not None and principals.get(row[1]) == row[0]
        except (OSError, ValueError, KeyError, TypeError):
            valid = False
        if not valid or len(request.headers.getlist("cookie")) > 1:
            raise HTTPException(401, detail={"code": "ui_session_required"})
        return Actor(row[0], row[1])


def account_active(owner, key_access=None):
    """Whether an account may still sign in (ADR-259); None when a file cannot be read.

    An answer goes on without its page, so nobody else asks this for it. Disk work.
    """
    try:
        if owner in load_principals(Path(os.environ["ASSISTANT_AUTH_FILE"])).values():
            return True
        keys = () if key_access is None else key_access.store.records()
    except (OSError, ValueError, KeyError, TypeError):
        LOGGER.warning("harness_account_unchecked")
        return None
    return any(
        key.principal == owner and not key.revoked and not key.expired() for key in keys
    )


async def bounded_json(request, limit=262144):
    """Read one finite JSON object with duplicate-key and timeout checks before model work."""
    if (
        request.headers.get("content-type", "").split(";", 1)[0] != "application/json"
        or request.headers.get("content-encoding", "identity") != "identity"
    ):
        raise HTTPException(415, detail={"code": "json_required"})
    data = bytearray()
    try:
        async with asyncio.timeout(BODY_SECONDS):
            async for chunk in request.stream():
                data.extend(chunk)
                if len(data) > limit:
                    raise HTTPException(413, detail={"code": "request_limit"})
    except TimeoutError:
        LOGGER.warning("harness_browser_body_timeout")
        raise HTTPException(408, detail={"code": "request_timeout"}) from None

    def unique(pairs):
        """Reject ambiguous duplicate fields instead of accepting hidden alternate controls."""
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate_key")
            value[key] = item
        return value

    try:
        value = json.loads(data, object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(422, detail={"code": "invalid_json"}) from None


def content_policy(index=""):
    """Allow packaged inline scripts by hash while denying remote connections, workers and embedded frames."""
    hashes = [
        "'sha256-"
        + base64.b64encode(hashlib.sha256(source.encode()).digest()).decode()
        + "'"
        for source in re.findall(
            r"<script\b[^>]*>(.*?)</script>", index, flags=re.S | re.I
        )
        if source.strip()
    ]
    return (
        "default-src 'none'; script-src 'self' "
        + " ".join(hashes)
        + "; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; manifest-src 'self'; media-src 'self' blob:; worker-src 'none'; frame-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )


FULL_CORE = os.environ.get("Aevra_WEB_FULL_CORE", "0") == "1"
CHAT_ROUTE = "/".join(("", "v1", "chat", "completions"))
UI_STREAM_SECONDS = 120
CORE_PROXY_PATHS = (
    "/health",
    "/props",
    "/slots",
    "/models",
    "/tools",
    "/token",
    "/v1/models",
    "/v1/stream",
    "/v1/catalog.json",
    "/v1/streams/lookup",
)


def full_core():
    """Honour the full llama UI compatibility mode only while a main model is active."""
    return FULL_CORE and main_profile(active_profile())


async def proxy_core(request, path):
    if not full_core() or not any(
        path == item or path.startswith(item + "/") for item in CORE_PROXY_PATHS
    ):
        raise HTTPException(403, detail={"code": "unsupported_capability"})
    try:
        # Same loopback-validated URL as product inference: one source of truth.
        core_base = active_model()["base_url"]
    except ModelConfigError:
        raise HTTPException(503, detail={"code": "inference_unavailable"}) from None
    body = await request.body()
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in {"host", "cookie", "authorization", "content-length"}
    }
    # Its answers need room in the shared memory of CORE like all others (ADR-258).
    service = getattr(request.app.state, "product_harness", None)
    pool = getattr(getattr(service, "inference", None), "transport", None)
    async with httpx.AsyncClient(
        base_url=core_base,
        timeout=120,
        trust_env=False,
        transport=pool if isinstance(pool, CoreTransport) else None,
    ) as client:
        response = await client.request(
            request.method,
            path,
            content=body,
            headers=headers,
            params=request.query_params,
        )
        content = await response.aread()
    response_headers = {
        key: value
        for key, value in response.headers.items()
        if key.lower() not in {"content-length", "transfer-encoding", "connection"}
    }
    return Response(
        content=content,
        status_code=response.status_code,
        headers=response_headers,
        media_type=response.headers.get("content-type"),
    )


def set_session_cookie(response, token, *, secure=False):
    """Set the HttpOnly strict session cookie; Secure when the browser reached Aevra over tailnet https."""
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="strict",
        max_age=1800,
        path="/",
        secure=secure,
    )


def register_browser(app, *, asset_root=ASSETS):
    """Register explicit browser endpoints and assets without proxying native tools or model administration."""
    sessions = BrowserSessions()
    shell = product_assets()
    # ADR-220: None unless ASSISTANT_TAILNET_ACCESS=1; an invalid value stops the app here.
    remote_access = tailnet.load()
    # ADR-229: None unless ASSISTANT_API_KEYS=1; an invalid value or key file stops the app here.
    key_access = api_keys.load()
    # ADR-229 appendix 3: the flag is checked always, so an invalid value stops the app here too.
    key_docs = api_keys.docs_requested() and key_access is not None
    key_docs_cache = {}
    # The bearer-authenticated pairing route lives in the harness API router.
    app.state.browser_sessions = sessions
    app.state.account_active = functools.partial(account_active, key_access=key_access)

    async def tailnet_boundary(request, call_next):
        """Admit a proxied tailnet browser to the product UI only; every other path stays loopback-only.

        ADR-229 appendix 5: through a public tunnel (no Tailscale headers, a trycloudflare
        Host), the key login POST and a valid key-bound session are admitted like the
        tailnet UI; everything else keeps the tunnel closed.
        """
        kind = None
        tunnel_host = key_docs and (
            request.headers.get("host", "").endswith(".trycloudflare.com")
        )
        if tunnel_host:
            known = (
                remote_access is not None
                and request.headers.get("host", "") in remote_access.hosts
            )
            cookie_ok = (
                COOKIE in request.cookies and "authorization" not in request.headers
            )
            login_page = (
                request.method in {"GET", "HEAD"}
                and request.url.path in KEY_LOGIN_PAGES
            )
            if (
                not known
                and not (
                    request.method == "POST"
                    and request.url.path == "/ui/session/key"
                    and "cookie" not in request.headers
                )
                and not cookie_ok
                and not login_page
            ):
                LOGGER.warning("harness_proxy_denied")
                return JSONResponse(
                    {"detail": {"code": "proxy_key_required"}}, status_code=403
                )
            # A cookie of before a restart must not close the login itself.
            if (
                cookie_ok
                and not login_page
                and not (
                    request.method == "POST" and request.url.path == "/ui/session/key"
                )
            ):
                try:
                    actor = sessions.actor(request, key_access)
                    tailnet.remote_path(request, shell)
                except HTTPException as error:
                    LOGGER.warning("harness_tunnel_session_denied")
                    return JSONResponse(
                        {"detail": error.detail}, status_code=error.status_code
                    )
                request.state.ui_actor = actor
                request.state.ui_owner = actor.principal
            request.state.tailnet_origin = "https://" + request.headers.get("host", "")
            if (
                request.method not in {"GET", "HEAD"}
                and request.url.path != "/ui/session/key"
            ):
                if (
                    request.headers.get("origin") != request.state.tailnet_origin
                    or request.headers.get("x-harness-ui") != "1"
                ):
                    return JSONResponse(
                        {"detail": {"code": "ui_csrf_required"}}, status_code=403
                    )
            try:
                response = await call_next(request)
            except HTTPException as error:
                response = JSONResponse(
                    {"detail": error.detail}, status_code=error.status_code
                )
            response.headers.update(SECURITY)
            if "content-security-policy" not in response.headers:
                response.headers["Content-Security-Policy"] = content_policy()
            LOGGER.info(
                "harness_tunnel_request status=%d principal_id=%s",
                response.status_code,
                getattr(request.state, "ui_owner", None),
            )
            return response
        try:
            kind = tailnet.admit(request, remote_access, shell)
            origin = "https://" + request.headers["host"]
            if kind != "callback" and request.method not in {"GET", "HEAD"}:
                if (
                    request.headers.get("origin") != origin
                    or request.headers.get("x-harness-ui") != "1"
                ):
                    raise HTTPException(403, detail={"code": "ui_csrf_required"})
            if kind == "api":
                # Browser calls only: a bearer never crosses the tailnet proxy.
                if (
                    "authorization" in request.headers
                    or request.headers.get("x-harness-ui") != "1"
                ):
                    raise HTTPException(403, detail={"code": "ui_csrf_required"})
                actor = sessions.actor(
                    request, key_access, owner_login=len(remote_access.logins) == 1
                )
                request.state.ui_actor = actor
                request.state.ui_owner = actor.principal
            request.state.tailnet_origin = origin
            response = await call_next(request)
        except HTTPException as error:
            response = JSONResponse(
                {"detail": error.detail}, status_code=error.status_code
            )
        if kind not in {"api", "callback"}:
            response.headers.update(SECURITY)
            if "content-security-policy" not in response.headers:
                response.headers["Content-Security-Policy"] = content_policy()
        LOGGER.info(
            "harness_tailnet_request kind=%s status=%d principal_id=%s",
            kind or "denied",
            response.status_code,
            getattr(request.state, "ui_owner", None),
        )
        return response

    def key_docs_response(request):
        """Serve the Swagger page or schema of the key surface only (ADR-229 appendices 3 and 4)."""
        from apps.harness.api_docs import key_docs_page

        if "schema" not in key_docs_cache:
            key_docs_cache["schema"] = api_keys.key_schema(request.app.openapi())
        LOGGER.info("harness_key_docs_served path=%s", request.url.path)
        if request.url.path == "/openapi.json":
            return JSONResponse(key_docs_cache["schema"], headers=SECURITY)
        return key_docs_page(key_docs_cache["schema"], SECURITY)

    async def key_boundary(request, call_next):
        """Admit an outside app's `aevra-` key to the allowlisted API as the key's own principal."""
        record, slot = None, False
        try:
            record = key_access.admit(
                request, docs_origin=key_docs, session_cookie=COOKIE
            )
            if request.url.path == api_keys.LLM_PATH and full_core():
                # The full llama proxy forwards tools and every field; keys never reach it.
                api_keys.deny(403, "api_key_path_denied")
            if request.method == "POST" and request.url.path in api_keys.MODEL_PATHS:
                key_access.limits.enter(record)
                slot = True
            request.state.ui_owner = record.principal
            request.state.api_key_id = record.key_id
            response = await call_next(request)
        except HTTPException as error:
            if slot:
                key_access.limits.leave(record)
            response = JSONResponse(
                {"detail": error.detail},
                status_code=error.status_code,
                headers=error.headers,
            )
        except BaseException:
            if slot:
                key_access.limits.leave(record)
            raise
        else:
            if slot:
                # The slot is held until a streamed answer ends, not when its headers are sent.
                response.body_iterator = api_keys.released(
                    response.body_iterator, key_access, record
                )
        LOGGER.info(
            "harness_api_key_request key_id=%s method=%s status=%d",
            getattr(request.state, "api_key_id", None) or "none",
            request.method,
            response.status_code,
        )
        return response

    @app.middleware("http")
    async def browser_boundary(request, call_next):
        """Keep browser policy separate from existing bearer routes and add restrictive response headers."""
        if key_access is not None and api_keys.presented(request):
            return await key_boundary(request, call_next)
        if (
            key_docs
            and request.method == "GET"
            and request.url.path in api_keys.DOCS_PATHS
            and tailnet.proxied(request)
        ):
            return key_docs_response(request)
        if remote_access is not None and tailnet.proxied(request):
            return await tailnet_boundary(request, call_next)
        if (
            key_access is not None
            and key_docs
            and request.method == "POST"
            and request.url.path == "/ui/session/key"
            and tailnet.proxied(request)
        ):
            # ADR-229 appendix 5: the key login itself may cross a public tunnel; the route
            # re-checks Host and cookie. Everything else without a key stays closed.
            request.state.tailnet_origin = "https://" + request.headers.get("host", "")
            return await call_next(request)
        if (
            key_access is not None
            and key_docs
            and tailnet.proxied(request)
            and request.method in {"GET", "HEAD"}
            and request.url.path in KEY_LOGIN_PAGES
            and request.headers.get("host", "").endswith(".trycloudflare.com")
            and "authorization" not in request.headers
        ):
            # The login page itself, whatever cookie the browser still holds.
            response = await call_next(request)
            response.headers.update(SECURITY)
            if "content-security-policy" not in response.headers:
                response.headers["Content-Security-Policy"] = content_policy()
            return response
        if key_access is not None and key_docs and tailnet.proxied(request):
            from urllib.parse import urlsplit as split_host

            host = (
                split_host("http://" + request.headers.get("host", "")).hostname or ""
            )
            if (
                host.endswith(".trycloudflare.com")
                and "authorization" not in request.headers
                and "cookie" in request.headers
                and COOKIE in request.cookies
                and request.method in {"GET", "POST", "PATCH", "DELETE", "HEAD"}
            ):
                # ADR-229 appendix 5: a browser logged in with a key through the tunnel; a
                # valid session cookie acts like the tailnet UI's, else the request is denied.
                try:
                    actor = sessions.actor(request, key_access)
                    tailnet.remote_path(request, shell)
                except HTTPException as error:
                    if (
                        request.url.path.startswith("/api/v1/harness")
                        and request.method
                        in {
                            "GET",
                            "HEAD",
                        }
                        and not request.cookies.get(COOKIE)
                    ):
                        raise
                    LOGGER.warning("harness_tunnel_session_denied")
                    return JSONResponse(
                        {"detail": error.detail}, status_code=error.status_code
                    )
                request.state.ui_actor = actor
                request.state.ui_owner = actor.principal
                request.state.tailnet_origin = "https://" + request.headers.get(
                    "host", ""
                )
                if request.method not in {"GET", "HEAD"} and (
                    request.headers.get("origin") != request.state.tailnet_origin
                    or request.headers.get("x-harness-ui") != "1"
                ):
                    # Judged before the route runs, so a refused write never happens.
                    response = JSONResponse(
                        {"detail": {"code": "ui_csrf_required"}}, status_code=403
                    )
                else:
                    response = await call_next(request)
                if not request.url.path.startswith("/api/"):
                    response.headers.update(SECURITY)
                    if "content-security-policy" not in response.headers:
                        response.headers["Content-Security-Policy"] = content_policy()
                LOGGER.info(
                    "harness_tunnel_request status=%d principal_id=%s",
                    response.status_code,
                    getattr(request.state, "ui_owner", None),
                )
                return response
            LOGGER.warning("harness_proxy_denied")
            return JSONResponse(
                {"detail": {"code": "proxy_key_required"}}, status_code=403
            )
        if key_access is not None and tailnet.proxied(request):
            # ADR-229: with keys on, a public tunnel may front this app; anything it forwards
            # without a key (pages, /docs, /openapi.json, bearer routes) is closed here.
            LOGGER.warning("harness_proxy_denied")
            return JSONResponse(
                {"detail": {"code": "proxy_key_required"}}, status_code=403
            )
        api_request = request.url.path.startswith("/api/v1/harness")
        if (
            request.url.path.startswith("/api/") and not api_request
        ) or request.url.path.startswith(("/docs", "/openapi")):
            return await call_next(request)
        try:
            if api_request:
                browser_call = (
                    request.headers.get("x-harness-ui") == "1"
                    and "authorization" not in request.headers
                )
                self_authenticated = (
                    request.method == "GET"
                    and request.url.path in SELF_AUTHENTICATED_GETS
                )
                # Browser calls without a cookie get 401 so the UI can re-establish its session.
                if not self_authenticated and (
                    request.cookies.get(COOKIE) or browser_call
                ):
                    local_browser(Request({**request.scope, "query_string": b""}))
                    if request.method not in {"GET", "HEAD"} and (
                        request.headers.get("origin")
                        != str(request.base_url).rstrip("/")
                        or request.headers.get("x-harness-ui") != "1"
                    ):
                        raise HTTPException(403, detail={"code": "ui_csrf_required"})
                    actor = sessions.actor(request, key_access)
                    request.state.ui_actor = actor
                    request.state.ui_owner = actor.principal
            else:
                boundary_request = request
                if request.url.query and request.url.path != "/props":
                    raise HTTPException(403, detail={"code": "unsupported_query"})
                if request.url.path == "/props" and request.url.query:
                    if any(
                        key not in {"autoload", "model"} for key in request.query_params
                    ):
                        raise HTTPException(403, detail={"code": "unsupported_query"})
                    boundary_request = Request({**request.scope, "query_string": b""})
                local_browser(boundary_request)
                if request.url.path == "/v1/chat/completions":
                    request.state.ui_chat = True
                if request.method not in {"GET", "HEAD"}:
                    if (
                        request.headers.get("origin")
                        != str(request.base_url).rstrip("/")
                        or request.headers.get("x-harness-ui") != "1"
                    ):
                        raise HTTPException(403, detail={"code": "ui_csrf_required"})
                public = {
                    "/",
                    "/pair/",
                    "/harness-pair.js",
                    "/aevra-key-login/",
                    "/aevra-key-login.js",
                    "/aevra-app/",
                    "/harness-bridge.js",
                    "/ui/pairings",
                    "/ui/session/bootstrap",
                    "/ui/session/key",
                    "/healthz",
                    # Name and icon only; browsers fetch the manifest without cookies.
                    "/aevra/manifest.webmanifest",
                }
                if (
                    request.url.path not in public
                    and request.url.path not in shell
                    and not request.url.path.startswith("/aevra/brand/")
                ):
                    request.state.ui_owner = sessions.owner(request, key_access)
            response = await call_next(request)
        except HTTPException as error:
            response = JSONResponse(
                {"detail": error.detail}, status_code=error.status_code
            )
        if api_request:
            if (
                response.status_code >= 400
                and getattr(request.state, "ui_owner", None) is None
            ):
                LOGGER.warning(
                    "harness_browser_api_denied method=%s status=%d",
                    request.method,
                    response.status_code,
                )
            return response
        response.headers.update(SECURITY)
        response.headers["Permissions-Policy"] = permissions_policy(request.app)
        if "content-security-policy" not in response.headers:
            response.headers["Content-Security-Policy"] = content_policy()
        operation = {
            CHAT_ROUTE: "chat_stream",
            "/props": "properties",
            "/v1/models": "model_list",
            "/tools": "tool_list",
            "/ui/pairings": "pairing_exchange",
            "/ui/logout": "session_logout",
            "/ui/session/bootstrap": "session_bootstrap",
            "/v1/streams/lookup": "stream_lookup",
        }.get(request.url.path, "asset_or_denied")
        LOGGER.info(
            "harness_browser_request operation=%s status=%d principal_id=%s",
            operation,
            response.status_code,
            getattr(request.state, "ui_owner", None),
        )
        return response

    @app.get("/healthz")
    async def web_health():
        """Report that the Aevra web process is ready without probing or restarting CORE."""
        return {"status": "ok", "service": "aevra-web"}

    @app.get("/")
    async def aevra_root():
        """Serve the owned Aevra product UI, independent of the pinned compatibility bundle."""
        return FileResponse(STATIC / "aevra/index.html", media_type="text/html")

    @app.get("/aevra-app/")
    async def aevra_app():
        """Serve the same static Aevra shell; every data request still needs a session."""
        return FileResponse(STATIC / "aevra/index.html", media_type="text/html")

    @app.get("/pair/")
    async def pair_page():
        """Serve a fixed bootstrap page with no credential or model content."""
        return FileResponse(STATIC / "pair.html", media_type="text/html")

    @app.get("/harness-pair.js")
    async def pairing_script():
        """Serve the owned one-use pairing script."""
        return FileResponse(STATIC / "pair.js", media_type="text/javascript")

    @app.get("/aevra-key-login/", include_in_schema=False)
    async def key_login_page():
        """Serve the fixed key login page (ADR-229 appendix 5); it sends one POST and leaves."""
        return FileResponse(STATIC / "key-login.html", media_type="text/html")

    @app.get("/aevra-key-login.js", include_in_schema=False)
    async def key_login_script():
        """Serve the fixed login script; the key is typed once and never stored."""
        return FileResponse(STATIC / "key-login.js", media_type="text/javascript")

    @app.get("/harness-bridge.js")
    async def bridge_script():
        """Serve the same-origin request adapter before upstream application code."""
        return FileResponse(STATIC / "bridge.js", media_type="text/javascript")

    @app.get("/aevra/brand/{name}")
    async def brand_resource(name: str):
        """Serve only verified fixed owner-supplied Aevra logo resources, including during pairing."""
        try:
            data = resource(name)
        except (ValueError, OSError, KeyError, TypeError):
            raise HTTPException(
                404, detail={"code": "brand_resource_unavailable"}
            ) from None
        return Response(
            data, media_type=mimetypes.guess_type(name)[0] or "application/octet-stream"
        )

    @app.get("/aevra/brand.js")
    async def brand_script():
        """Apply product chrome without editing upstream assets or user conversation content."""
        return FileResponse(STATIC / "brand.js", media_type="text/javascript")

    @app.get("/aevra/brand.css")
    async def brand_style():
        """Expose the small owned branding stylesheet independently of the pinned chat design."""
        return FileResponse(STATIC / "brand.css", media_type="text/css")

    @app.get("/aevra/manifest.webmanifest")
    async def app_manifest():
        """Publish Aevra's name and icon (no user data) so browsers can label and install the app; no service worker."""
        return Response(
            json.dumps(
                dict(
                    name="Aevra",
                    short_name="Aevra",
                    id="/",
                    start_url="/",
                    display="standalone",
                    background_color="#171923",
                    theme_color="#171923",
                    icons=[
                        dict(
                            src="/aevra/brand/icon-192.png",
                            sizes="192x192",
                            type="image/png",
                        ),
                        dict(
                            src="/aevra/brand/icon.png",
                            sizes="512x512",
                            type="image/png",
                        ),
                    ],
                )
            ),
            media_type="application/manifest+json",
        )

    @app.get("/aevra/{asset:path}")
    async def product_asset(asset: str):
        """Serve one listed product-shell module; registered after the fixed /aevra routes."""
        path = shell.get("/aevra/" + asset)
        if path is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return FileResponse(path, media_type=PRODUCT_TYPES[path.suffix])

    @app.post("/ui/session/bootstrap")
    async def bootstrap_session(request: Request):
        """Create a browser session for the local web container without exposing a bearer token."""
        if not switches.enabled(switches.WEB_AUTO_SESSION):
            raise HTTPException(403, detail={"code": "auto_session_disabled"})
        remote = getattr(request.state, "tailnet_origin", None) is not None
        if not remote:
            local_browser(request)
        try:
            principals = load_principals(Path(os.environ["ASSISTANT_AUTH_FILE"]))
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(503, detail={"code": "auth_unavailable"}) from None
        if len(principals) != 1:
            raise HTTPException(403, detail={"code": "single_local_principal_required"})
        digest, owner = next(iter(principals.items()))
        sessions.revoke(request)
        token = sessions.create_session(owner, digest)
        response = JSONResponse({"authenticated": True})
        set_session_cookie(response, token, secure=remote)
        return response

    @app.post("/ui/session/key")
    async def key_session(request: Request):
        """Exchange an `aevra-` key, sent once in the body, for a UI session cookie (ADR-229 appendix 5).

        Reachable only through a proxy: the tailnet (its Host is allowlisted) or, with the key
        Swagger on, the public Quick Tunnel (its Host is a trycloudflare name). The loopback UI
        pairs from the desktop instead. The key is verified against the digest store and never
        stored, logged or kept in the browser.
        """
        from urllib.parse import urlsplit as split_host

        host = split_host("http://" + request.headers.get("host", "")).hostname or ""
        public_tunnel = (
            key_docs
            and host.endswith(".trycloudflare.com")
            and tailnet.proxied(request)
            # A retry from the login page may carry the expired session; the route
            # revokes it below and re-issues.
            and len(request.headers.getlist("cookie")) <= 1
        )
        if remote_access is not None:
            tailnet_host = request.headers.get("host", "") in remote_access.hosts
            if tailnet_host and tailnet.proxied(request):
                public_tunnel = True
        if not public_tunnel:
            raise HTTPException(403, detail={"code": "local_session_required"})
        if key_access is None:
            raise HTTPException(403, detail={"code": "api_keys_disabled"})
        body = await bounded_json(request, 1024)
        if set(body) != {"key"} or not isinstance(body["key"], str):
            raise HTTPException(422, detail={"code": "invalid_key_session"})
        try:
            record = key_access.store.find(body["key"])
        except (OSError, ValueError):
            LOGGER.error("harness_api_keys_unavailable")
            raise HTTPException(503, detail={"code": "api_keys_unavailable"}) from None
        if record is None or record.revoked or record.expired():
            LOGGER.warning(
                "harness_key_session_denied key_id=%s",
                getattr(record, "key_id", None) or "unknown",
            )
            raise HTTPException(401, detail={"code": "api_key_invalid"})
        sessions.revoke(request)
        # The digest binds this session to that key: actor() revalidates it against the
        # key store, so revoking the key revokes the UI session within 30 minutes.
        token = sessions.create_session(record.principal, record.digest)
        response = JSONResponse({"authenticated": True, "key_id": record.key_id})
        set_session_cookie(
            response,
            token,
            secure=getattr(request.state, "tailnet_origin", None) is not None,
        )
        LOGGER.info("harness_key_session_created key_id=%s", record.key_id)
        return response

    @app.post("/ui/pairings")
    async def exchange_pairing(request: Request):
        """Exchange one bootstrap nonce for a non-script-readable session cookie."""
        body = await bounded_json(request, 1024)
        if set(body) != {"code"}:
            raise HTTPException(422, detail={"code": "invalid_pairing"})
        token = sessions.exchange(body["code"])
        response = JSONResponse({"paired": True})
        set_session_cookie(
            response,
            token,
            secure=getattr(request.state, "tailnet_origin", None) is not None,
        )
        return response

    @app.post("/ui/logout")
    async def logout(request: Request):
        """Revoke the current UI session without altering shared API credentials."""
        sessions.revoke(request)
        response = JSONResponse({"revoked": True})
        if getattr(request.state, "tailnet_origin", None) is None:
            response.delete_cookie(COOKIE)
        else:
            response.delete_cookie(
                COOKIE, secure=True, httponly=True, samesite="strict"
            )
        return response

    @app.api_route(
        "/models/{path:path}", methods=["GET", "POST", "DELETE", "PUT", "PATCH"]
    )
    async def core_models(request: Request, path: str):
        return await proxy_core(request, "/models" + ("/" + path if path else ""))

    @app.api_route("/slots", methods=["GET"])
    async def core_slots(request: Request):
        return await proxy_core(request, "/slots")

    @app.api_route("/token", methods=["POST"])
    async def core_token(request: Request):
        return await proxy_core(request, "/token")

    @app.api_route("/health", methods=["GET"])
    async def core_health(request: Request):
        return await proxy_core(request, "/health")

    @app.api_route("/v1/catalog.json", methods=["GET"])
    async def core_catalog(request: Request):
        return await proxy_core(request, "/v1/catalog.json")

    @app.api_route("/v1/stream", methods=["GET", "POST"])
    async def core_stream(request: Request):
        return await proxy_core(request, "/v1/stream")

    @app.get("/v1/models")
    async def models():
        """Expose only the configured CORE model without triggering load or download."""
        return {
            "object": "list",
            "data": [
                {
                    "id": active_model()["model_id"],
                    "object": "model",
                    "owned_by": "local",
                }
            ],
        }

    @app.get("/props")
    async def props():
        """Advertise the finite text-only surface rather than native router/tool capabilities."""
        return dict(
            default_generation_settings=dict(
                n_ctx=CONTEXT_SIZE,
                params=dict(
                    n_predict=4096, max_tokens=4096, temperature=0.7, stream=True
                ),
            ),
            total_slots=1,
            model_path=active_model()["model_id"],
            role="model",
            modalities=dict(vision=False, audio=False, video=False),
            chat_template="",
            bos_token="",
            eos_token="",
            build_info="Aevra pinned llama-ui gateway",
            cors_proxy_enabled=False,
            ui_settings={
                "enableMcp": False,
                "enableModelManagement": False,
                "enableSlotMetrics": True,
            },
            endpoint_models="/v1/models",
            endpoint_slots="/slots",
            endpoint_stream="/v1/stream",
            endpoint_stream_lookup="/v1/streams/lookup",
        )

    @app.get("/slots")
    async def slots():
        """Expose read-only slot state for the pinned UI without model administration."""
        return {
            "slots": [
                {"id": 0, "state": "idle", "prompt_tokens": 0, "tokens_predicted": 0}
            ]
        }

    @app.get("/v1/catalog.json")
    async def catalog():
        """Return a local-only catalog containing the configured model, never remote catalog data."""
        profile = active_model()
        return {
            "models": [
                {
                    "id": profile["model_id"],
                    "name": profile["model_id"],
                    "source": "local",
                }
            ]
        }

    @app.get("/tools")
    async def tools(request: Request):
        """Expose CORE tools only in explicit full-core compatibility mode."""
        if full_core():
            return await proxy_core(request, "/tools")
        return []

    @app.get("/v1/stream")
    async def stream_metadata():
        """Report that resumable stream history is not enabled by this product gateway."""
        return {"enabled": False, "resumable": False}

    @app.post("/v1/streams/lookup")
    async def stream_lookup(request: Request):
        """Report no resumable sessions because this gateway cancels work on disconnect."""
        body = await bounded_json(request, 16384)
        identifiers = body.get("conversation_ids")
        if (
            set(body) != {"conversation_ids"}
            or not isinstance(identifiers, list)
            or len(identifiers) > 64
            or any(
                not isinstance(value, str) or len(value) > 256 for value in identifiers
            )
        ):
            raise HTTPException(422, detail={"code": "invalid_stream_lookup"})
        return []

    async def whole_completion(request, normalized, max_tokens, preset="fast"):
        """Answer one non-stream chat.completion under the same admission and 120 s deadline."""
        service = request.app.state.product_harness
        # The signed-in person, or the principal of the API key.
        owner = getattr(request.state, "ui_owner", None)
        deadline = asyncio.get_running_loop().time() + UI_STREAM_SECONDS
        acquired = False
        parts, finish, timings, head = [], None, None, {}
        try:
            async with asyncio.timeout_at(deadline):
                await service.admission.acquire(owner)
            acquired = True
            async with contextlib.aclosing(
                service.inference.stream(
                    normalized, max_tokens=max_tokens, preset=preset, deadline=deadline
                )
            ) as chunks:
                async for chunk in chunks:
                    for line in chunk.decode().splitlines():
                        if not line.startswith("data: ") or line == "data: [DONE]":
                            continue
                        event = json.loads(line[6:])
                        for key in ("id", "created", "system_fingerprint"):
                            head.setdefault(key, event.get(key))
                        if isinstance(event.get("timings"), dict):
                            timings = event["timings"]
                        for choice in event.get("choices") or []:
                            delta = choice.get("delta") or {}
                            if isinstance(delta.get("content"), str):
                                parts.append(delta["content"])
                            if choice.get("finish_reason") is not None:
                                finish = choice["finish_reason"]
        except IncompleteCompletion:
            LOGGER.warning("harness_ui_whole_incomplete")
            raise HTTPException(502, detail={"code": "incomplete_completion"}) from None
        except TimeoutError:
            LOGGER.warning("harness_ui_whole_failed code=inference_timeout")
            raise HTTPException(504, detail={"code": "inference_timeout"}) from None
        except SpecialLiteralsStale as error:
            LOGGER.warning("harness_ui_whole_failed code=%s", error.code)
            raise HTTPException(503, detail={"code": error.code}) from None
        except (asyncio.CancelledError, HTTPException):
            raise
        except Exception:
            LOGGER.warning("harness_ui_whole_failed code=inference_unavailable")
            raise HTTPException(503, detail={"code": "inference_unavailable"}) from None
        finally:
            if acquired:
                service.admission.release(owner)
        timings = timings or {}
        prompt = int(timings.get("prompt_n") or 0) + int(timings.get("cache_n") or 0)
        completion = int(timings.get("predicted_n") or 0)
        return JSONResponse(
            {
                "id": head.get("id") or f"chatcmpl-{secrets.token_urlsafe(24)}",
                "object": "chat.completion",
                "created": head.get("created") or int(time.time()),
                "model": active_model()["model_id"],
                "system_fingerprint": head.get("system_fingerprint"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "".join(parts)},
                        "finish_reason": finish or "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "total_tokens": prompt + completion,
                },
            },
            headers=SECURITY,
        )

    @app.post("/" + "v1/chat/completions")
    async def chat(request: Request):
        """Translate product chat, or proxy full llama UI chat when explicitly enabled."""
        if full_core():
            return await proxy_core(request, CHAT_ROUTE)
        body = await bounded_json(request)
        if body.get("model") not in (None, active_model()["model_id"]):
            raise HTTPException(422, detail={"code": "unapproved_model"})
        if any(body.get(key) for key in ("tools", "functions", "function_call")):
            raise HTTPException(422, detail={"code": "browser_tools_not_supported"})
        if body.get("tool_choice", "none") not in ("auto", "none", None):
            raise HTTPException(422, detail={"code": "unsupported_tool_choice"})
        messages = body.get("messages")
        if not isinstance(messages, list) or not 1 <= len(messages) <= 256:
            raise HTTPException(422, detail={"code": "invalid_messages"})
        normalized = []
        for message in messages:
            if not isinstance(message, dict) or message.get("role") not in {
                "system",
                "user",
                "assistant",
            }:
                raise HTTPException(422, detail={"code": "text_only"})
            content = message.get("content")
            if isinstance(content, list) and all(
                isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                for part in content
            ):
                content = "\n".join(part["text"] for part in content)
            if not isinstance(content, str) or not content.strip():
                raise HTTPException(422, detail={"code": "text_only"})
            normalized.append({"role": message["role"], "content": content})
        max_tokens = body.get("max_tokens", 16384)
        if max_tokens is None or max_tokens in (-1, 0):
            max_tokens = 16384
        if type(max_tokens) is not int or not 512 <= max_tokens <= 16384:
            raise HTTPException(422, detail={"code": "invalid_output_budget"})
        # The caller may pick the reasoning depth; the pinned UI keeps its fast default.
        preset = body.get("preset", "fast")
        if preset not in ("fast", "balanced", "deep"):
            raise HTTPException(422, detail={"code": "invalid_preset"})
        # OpenAI semantics: no "stream" (or null/false) asks for one whole JSON answer.
        stream = body.get("stream")
        if stream is not None and not isinstance(stream, bool):
            raise HTTPException(422, detail={"code": "invalid_stream"})
        # Whole or streamed, max_tokens must hold the preset's thinking budget plus the
        # answer reserve (ANSWER_RESERVE); calculate_budget refuses less after admission.
        if preset in ("balanced", "deep"):
            from apps.api.runtime.presets import ANSWER_RESERVE, get_preset

            minimum = get_preset(preset).reasoning_budget + ANSWER_RESERVE
            if max_tokens < minimum:
                raise HTTPException(422, detail={"code": "invalid_output_budget"})
        try:
            require_current_binding()
        except SpecialLiteralsStale as error:
            raise HTTPException(503, detail={"code": error.code}) from None
        if not stream:
            return await whole_completion(request, normalized, max_tokens, preset)

        async def events():
            """Stream real deltas under shared admission and turn failures into safe SSE errors."""
            # The pinned UI ignores SSE error events and saves whatever it has as a
            # complete answer on [DONE]. A failed stream therefore ends right after
            # its error event: the UI then asks to resume, gets 403 and shows an error.
            service = request.app.state.product_harness
            owner = getattr(request.state, "ui_owner", None)
            # One 120 s deadline for admission, preparation and every upstream read; it
            # never spans a yield, so expiry always ends in an error frame.
            deadline = asyncio.get_running_loop().time() + UI_STREAM_SECONDS
            acquired = False
            try:
                async with asyncio.timeout_at(deadline):
                    await service.admission.acquire(owner)
                acquired = True
                async with contextlib.aclosing(
                    service.inference.stream(
                        normalized,
                        max_tokens=max_tokens,
                        preset=preset,
                        deadline=deadline,
                    )
                ) as chunks:
                    async for chunk in chunks:
                        yield chunk
            except IncompleteCompletion:
                LOGGER.warning("harness_ui_stream_incomplete")
                yield b'data: {"error":{"code":"incomplete_completion","message":"The answer stopped before it was complete."}}\n\n'
            except (asyncio.CancelledError, GeneratorExit):
                LOGGER.info("harness_ui_stream_cancelled")
                raise
            except SpecialLiteralsStale as error:
                LOGGER.warning("harness_ui_stream_failed code=%s", error.code)
                yield (
                    b'data: {"error":{"code":"special_literals_stale",'
                    b'"message":"Local inference is refused for this model."}}\n\n'
                )
            except CorePausedError:
                LOGGER.warning("harness_ui_stream_failed code=core_paused")
                yield (
                    b'data: {"error":{"code":"core_paused",'
                    b'"message":"The local model is paused for a GPU job; try again later."}}\n\n'
                )
            except Exception:
                LOGGER.warning("harness_ui_stream_failed")
                yield b'data: {"error":{"code":"inference_unavailable","message":"Local inference could not complete."}}\n\n'
            finally:
                if acquired:
                    service.admission.release(owner)

        return ClosingStreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", **SECURITY},
        )

    @app.api_route(
        "/{asset:path}", methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"]
    )
    async def asset(asset: str, request: Request):
        """Serve only verified packaged assets and reject every non-allowlisted native API surface."""
        name = asset or "index.html"
        aliases = {
            "favicon.ico": "favicon.ico",
            "favicon-dark.ico": "favicon.ico",
            "favicon.svg": "icon-192.png",
            "favicon-dark.svg": "icon-192.png",
            "apple-touch-icon-180x180.png": "icon-180.png",
            "pwa-192x192.png": "icon-192.png",
            "pwa-512x512.png": "icon.png",
        }
        if request.method in {"GET", "HEAD"} and name in aliases:
            LOGGER.info("aevra_upstream_icon_replaced")
            # The type follows the served brand file, so upstream .svg names get PNG bytes labelled image/png.
            return Response(
                resource(aliases[name]),
                media_type=mimetypes.guess_type(aliases[name])[0],
            )
        blocked = {"models", "slots", "tools", "cors-proxy", "v1", "ui", "api"}
        if (
            request.method not in {"GET", "HEAD"}
            or name.split("/")[0] in blocked
            or name in {"receipt.json", "sw.js", "service-worker.js"}
        ):
            raise HTTPException(403, detail={"code": "unsupported_capability"})
        root = Path(asset_root)
        try:
            receipt = json.loads((root / "receipt.json").read_text())
            if receipt.get("source_pin") != PIN or receipt.get("version") != VERSION:
                raise ValueError("ui_pin_mismatch")
            expected = receipt["files"].get(name)
            target = root / name
            data = (
                target.read_bytes()
                if expected is not None
                and target.resolve().is_relative_to(root.resolve())
                and not target.is_symlink()
                else None
            )
            if (
                expected is None
                or data is None
                or hashlib.sha256(data).hexdigest() != expected
            ):
                raise ValueError()
        except (OSError, ValueError, KeyError, TypeError):
            raise HTTPException(
                404 if root.exists() else 503,
                detail={"code": "verified_ui_assets_required"},
            ) from None
        LOGGER.info("harness_ui_asset_served")
        if name == "index.html":
            text = brand_index(data.decode())
            return HTMLResponse(
                text, headers={"Content-Security-Policy": content_policy(text)}
            )
        media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return Response(data, media_type=media_type)
