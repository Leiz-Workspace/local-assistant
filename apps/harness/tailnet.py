"""Admit the Aevra web UI through the local `tailscale serve` proxy for allowlisted tailnet logins (ADR-220).

Off unless ASSISTANT_TAILNET_ACCESS is exactly 1. When off, nothing here runs and the browser
boundary stays the loopback-only `local_browser` check. When on, a request that names a
non-loopback Host or carries any proxy or Tailscale header is judged only by ``admit``: it must
come from the local proxy (loopback peer) for one allowlisted https origin, carry the headers
`tailscale serve` sets for a tailnet peer, and name an allowlisted Tailscale login. Anything else,
Funnel traffic included, is refused before a route runs.
"""

import ipaddress
import logging
import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import HTTPException

from src.application.services import switches

LOGGER = logging.getLogger(__name__)

ACCESS_ENV = "ASSISTANT_TAILNET_ACCESS"
ORIGINS_ENV = "ASSISTANT_PUBLIC_ORIGINS"
LOGINS_ENV = "ASSISTANT_TAILNET_LOGINS"
MAX_ORIGINS = 4
MAX_LOGINS = 8
# https://<machine>.<tailnet>.ts.net[:port], lowercase, no path, user info or trailing dot. The port
# is for a `tailscale serve --https=<port>` other than 443 (ADR-220 section 7); an explicit :443
# never matches, because browsers leave the default port out of Origin and Host.
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
ORIGIN = re.compile(rf"https://((?:{LABEL}\.){{2,}}ts\.net)(?::([1-9][0-9]{{0,4}}))?")
LOGIN = re.compile(r"[a-z0-9._+-]{1,64}@[a-z0-9.-]{1,253}")
# Addresses tailscaled gives tailnet peers; `tailscale serve` writes the peer's into X-Forwarded-For.
TAILNET_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)
PROXY_HEADERS = frozenset(
    {
        "forwarded",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
    }
)
SINGLE_HEADERS = (
    "host",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "tailscale-user-login",
)
API_PREFIX = "/api/v1/harness/"
# Reserved for the P8 "Kết nối Google" OAuth redirect (ADR-213); its handler validates `state`.
GOOGLE_CALLBACK = "/api/v1/harness/connectors/google/callback"
# Harness API routes a tailnet browser may never reach: host-level stack control, bearer-only
# pairing mint and voice (microphone and GPU work stay on the server's own screen).
LOOPBACK_ONLY_API = (
    "/api/v1/harness/stack/switch",
    # ADR-228 §5: a GPU job pauses CORE on the host, like a stack switch stops it.
    "/api/v1/harness/gpu/jobs",
    "/api/v1/harness/ui-pairings",
    "/api/v1/harness/voice/",
)
REMOTE_PAGES = frozenset(
    {
        "/",
        "/aevra-app/",
        "/pair/",
        "/harness-pair.js",
        "/aevra-key-login/",
        "/aevra-key-login.js",
        "/healthz",
        "/aevra/brand.js",
        "/aevra/brand.css",
        "/aevra/manifest.webmanifest",
    }
)
# /ui/session/key (ADR-229 appendix 5) exchanges an aevra- key, sent once in the body, for a
# session cookie; the key never stays in the browser.
REMOTE_POSTS = frozenset(
    {"/ui/pairings", "/ui/session/bootstrap", "/ui/session/key", "/ui/logout"}
)


@dataclass(frozen=True)
class TailnetConfig:
    """The allowlisted https origins and Tailscale logins; immutable for the process lifetime."""

    origins: frozenset
    logins: frozenset

    @property
    def hosts(self):
        """The exact Host header values the allowlisted origins imply (with the port, if any)."""
        return frozenset(origin.removeprefix("https://") for origin in self.origins)


def parse_origins(value):
    """Split a comma-separated origin list; any malformed, duplicate or excess entry fails closed."""
    items = value.split(",") if value else []
    if not 1 <= len(items) <= MAX_ORIGINS or len(set(items)) != len(items):
        raise RuntimeError("tailnet_origins_invalid")
    for item in items:
        if not origin_valid(item):
            raise RuntimeError("tailnet_origins_invalid")
    return frozenset(items)


def origin_valid(item):
    """Accept one allowlist origin: a ts.net name of at most 253 chars and a port other than 443."""
    match = ORIGIN.fullmatch(item)
    if match is None or len(match.group(1)) > 253:
        return False
    port = match.group(2)
    return port is None or (int(port) <= 65535 and port != "443")


def parse_logins(value):
    """Split a comma-separated Tailscale login list; logins are compared lowercase."""
    items = value.split(",") if value else []
    if not 1 <= len(items) <= MAX_LOGINS or len(set(items)) != len(items):
        raise RuntimeError("tailnet_logins_invalid")
    if any(LOGIN.fullmatch(item) is None for item in items):
        raise RuntimeError("tailnet_logins_invalid")
    return frozenset(items)


def load(environ=None):
    """Return the config when the flag is exactly 1, None when off; raise on any invalid value."""
    source = os.environ if environ is None else environ
    if not switches.enabled(ACCESS_ENV, source):
        return None
    config = TailnetConfig(
        parse_origins(source.get(ORIGINS_ENV, "")),
        parse_logins(source.get(LOGINS_ENV, "")),
    )
    LOGGER.info(
        "harness_tailnet_access_enabled origins=%d logins=%d",
        len(config.origins),
        len(config.logins),
    )
    return config


def proxied(request):
    """Report whether a request did not come straight from a loopback browser.

    True for any non-loopback or unparsable Host and for any proxy or Tailscale header, so a
    loopback request decorated with forwarding headers is judged by ``admit`` and refused there.
    """
    names = set(request.headers.keys())
    if names & PROXY_HEADERS or any(name.startswith("tailscale-") for name in names):
        return True
    try:
        hostname = urlsplit("http://" + request.headers.get("host", "")).hostname
        return not (
            hostname == "localhost" or ipaddress.ip_address(hostname).is_loopback
        )
    except (ValueError, TypeError):
        return True


def deny(code):
    """Refuse with one finite code; the log names the code, never a header value."""
    LOGGER.warning("harness_tailnet_denied code=%s", code)
    raise HTTPException(403, detail={"code": code})


def tailnet_peer(value):
    """Accept exactly one IP address inside the Tailscale address ranges."""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return any(address in network for network in TAILNET_NETWORKS)


def admit(request, config, shell=frozenset()):
    """Judge one proxied request; return its kind (page, post, api or callback) or raise 403.

    The transport checks come first and hold for every path: loopback peer (the local
    tailscaled), one allowlisted Host, the X-Forwarded-* values `tailscale serve` sets for a
    tailnet peer over https, no Funnel marker and an allowlisted Tailscale-User-Login.
    """
    headers = request.headers
    if any(len(headers.getlist(name)) != 1 for name in SINGLE_HEADERS):
        deny("tailnet_proxy_required")
    if len(headers.getlist("origin")) > 1:
        deny("tailnet_origin_denied")
    host = headers["host"]
    if host not in config.hosts:
        deny("tailnet_origin_denied")
    origin = "https://" + host
    try:
        peer = request.client is not None and (
            ipaddress.ip_address(request.client.host).is_loopback
        )
    except ValueError:
        peer = False
    if (
        not peer
        or "forwarded" in headers
        or "x-real-ip" in headers
        or headers["x-forwarded-proto"] != "https"
        or headers["x-forwarded-host"] != host
        or not tailnet_peer(headers["x-forwarded-for"])
    ):
        deny("tailnet_proxy_required")
    if "tailscale-funnel-request" in headers:
        deny("tailnet_funnel_denied")
    if headers["tailscale-user-login"].lower() not in config.logins:
        deny("tailnet_identity_denied")
    if headers.get("origin", origin) != origin:
        deny("tailnet_origin_denied")
    if request.scope["path"] != GOOGLE_CALLBACK and headers.get(
        "sec-fetch-site", "none"
    ) not in {"none", "same-origin"}:
        deny("tailnet_origin_denied")
    return remote_path(request, shell)


def remote_path(request, shell):
    """Classify a path a remote browser may use, tailnet or public tunnel; deny every other one.

    The path comes from the scope, as the router reads it: ``request.url`` also holds the
    client's Host header.
    """
    path, method = request.scope["path"], request.method
    if path == GOOGLE_CALLBACK:
        # A top-level redirect back from Google: cross-site, carries ?code=&state=, no cookie.
        if method not in {"GET", "HEAD"}:
            deny("tailnet_path_loopback_only")
        return "callback"
    if path.startswith(API_PREFIX):
        if path.startswith(LOOPBACK_ONLY_API) or path + "/" in LOOPBACK_ONLY_API:
            deny("tailnet_path_loopback_only")
        return "api"
    if request.url.query:
        deny("unsupported_query")
    if path in REMOTE_POSTS:
        if method != "POST":
            deny("tailnet_path_loopback_only")
        return "post"
    if method not in {"GET", "HEAD"}:
        deny("tailnet_path_loopback_only")
    if path in REMOTE_PAGES or path in shell or path.startswith("/aevra/brand/"):
        return "page"
    deny("tailnet_path_loopback_only")
