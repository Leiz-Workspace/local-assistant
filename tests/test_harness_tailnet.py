"""ADR-220: the tailnet browser boundary is off by default and admits only the local tailscale serve path."""

import argparse
import contextlib
import json
import logging

import pytest
from fastapi import FastAPI, Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from apps.harness import api_keys, tailnet
from apps.harness.main import compose
from apps.cli import keys as admin
from scripts import aevra_stack as guard
from tests.test_product_harness import FixtureInference, fixture_assets

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
HOST = "aevra.tail1234.ts.net"
ORIGIN = "https://" + HOST
LOGIN = "owner@github"
LOCAL = "http://127.0.0.1:7090"
LOCAL_UI = {"Origin": LOCAL, "X-Harness-UI": "1"}
PEER = "100.101.102.103"


def apply(headers, changes):
    """Override headers by keyword (underscores become dashes); None drops a header."""
    for key, value in changes.items():
        key = key.replace("_", "-")
        if value is None:
            headers.pop(key, None)
        else:
            headers[key] = value
    return headers


def proxy_headers(**changes):
    """The headers `tailscale serve` sends for a tailnet peer, with optional overrides."""
    headers = {
        "Host": HOST,
        "X-Forwarded-For": PEER,
        "X-Forwarded-Host": HOST,
        "X-Forwarded-Proto": "https",
        "Tailscale-User-Login": LOGIN,
        "Tailscale-User-Name": "Owner",
    }
    return apply(headers, changes)


def remote_ui(**changes):
    """A same-origin tailnet browser call with the CSRF marker."""
    headers = proxy_headers()
    headers.update(
        {"Origin": ORIGIN, "X-Harness-UI": "1", "Sec-Fetch-Site": "same-origin"}
    )
    return apply(headers, changes)


def enable(monkeypatch, **values):
    """Turn the flag on with one origin and one login unless overridden."""
    monkeypatch.setenv(tailnet.ACCESS_ENV, values.get("flag", "1"))
    monkeypatch.setenv(tailnet.ORIGINS_ENV, values.get("origins", ORIGIN))
    monkeypatch.setenv(tailnet.LOGINS_ENV, values.get("logins", LOGIN))


def single_principal(settings):
    """Keep only the first principal so the auto-session bootstrap may issue a cookie."""
    payload = json.loads(settings["path"].read_text())
    settings["path"].write_text(json.dumps({"principals": payload["principals"][:1]}))
    settings["path"].chmod(0o600)


def build(tmp_path):
    """Compose the fixture app with packaged UI assets and no model calls."""
    assets = tmp_path / "assets"
    if not assets.exists():
        fixture_assets(tmp_path)
    return compose(FastAPI(), inference=FixtureInference(), asset_root=assets)


@pytest.fixture
def client(auth_settings, tmp_path, monkeypatch):
    """Yield a factory for one loopback client; tailscaled also connects from loopback.

    The app is composed when the factory is called, after the test has set the flag.
    """
    with contextlib.ExitStack() as stack:

        def make():
            app = build(tmp_path)
            return stack.enter_context(
                TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49001))
            )

        yield make


@pytest.fixture
def key_file(tmp_path):
    """One key file path per test, mirroring the keys suite's fixture."""
    return tmp_path / "keys" / "api-keys.json"


def mint(path, **values):
    """Create one key through the CLI code path and return (key, record); mirrors the keys tests."""
    args = argparse.Namespace(
        file=None,
        name=values.get("name", "partner-app"),
        expires_days=values.get("expires_days"),
        rate=values.get("rate", api_keys.DEFAULT_RATE),
        concurrency=values.get("concurrency", api_keys.DEFAULT_CONCURRENCY),
        keys_json=False,
    )
    text = admin.create(path, args)
    key = text.split("\n", 1)[0]
    key_id = api_keys.KEY.fullmatch(key).group(1)
    record = next(row for row in admin.read_records(path) if row.key_id == key_id)
    return key, record


def session_cookie(response):
    """Return the raw cookie value and the Set-Cookie attributes, lowercased."""
    header = response.headers["set-cookie"]
    value = header.split(";", 1)[0].split("=", 1)[1]
    return value, header.lower()


def remote_session(remote, monkeypatch, settings):
    """Bootstrap a cookie through the proxy path and return it as a Cookie header."""
    monkeypatch.setenv("ASSISTANT_WEB_AUTO_SESSION", "1")
    single_principal(settings)
    response = remote.post("/ui/session/bootstrap", headers=remote_ui(), json={})
    assert response.status_code == 200, response.text
    value, attributes = session_cookie(response)
    assert "secure" in attributes and "httponly" in attributes
    assert "samesite=strict" in attributes
    remote.cookies.clear()
    return {"Cookie": f"assistant_harness_session={value}"}


# --- configuration -----------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "0"])
def test_flag_is_off_by_default(value):
    environ = {} if value is None else {tailnet.ACCESS_ENV: value}
    environ[tailnet.ORIGINS_ENV] = "not an origin"
    assert tailnet.load(environ) is None


@pytest.mark.parametrize("value", ["true", "yes", "on", "2", "1 # on"])
def test_invalid_flag_stops_the_app(value):
    with pytest.raises(RuntimeError, match="tailnet_access_flag_invalid"):
        tailnet.load({tailnet.ACCESS_ENV: value})


@pytest.mark.parametrize(
    "origins",
    [
        "",
        "http://aevra.tail1234.ts.net",
        "https://aevra.tail1234.ts.net/",
        "https://aevra.tail1234.ts.net:443",
        "https://aevra.tail1234.ts.net:",
        "https://aevra.tail1234.ts.net:0",
        "https://aevra.tail1234.ts.net:07443",
        "https://aevra.tail1234.ts.net:65536",
        "https://aevra.tail1234.ts.net:123456",
        "https://aevra.tail1234.ts.net:7443/",
        "https://aevra.tail1234.ts.net:+7443",
        "https://user@aevra.tail1234.ts.net",
        "https://Aevra.tail1234.ts.net",
        "https://aevra.tail1234.ts.net.",
        "https://tail1234.ts.net",
        "https://aevra.example.com",
        "https://aevra.tail1234.ts.net.evil.com",
        "https://127.0.0.1",
        "https://*.tail1234.ts.net",
        f"{ORIGIN},{ORIGIN}",
        f"{ORIGIN}, https://b.tail1234.ts.net",
        ",".join(f"https://m{index}.tail1234.ts.net" for index in range(5)),
    ],
)
def test_origins_fail_closed(origins):
    environ = {
        tailnet.ACCESS_ENV: "1",
        tailnet.ORIGINS_ENV: origins,
        tailnet.LOGINS_ENV: LOGIN,
    }
    with pytest.raises(RuntimeError, match="tailnet_origins_invalid"):
        tailnet.load(environ)


@pytest.mark.parametrize(
    "logins", ["", "owner", "Owner@github", "owner@github,owner@github", "a b@x", "*"]
)
def test_logins_fail_closed(logins):
    environ = {
        tailnet.ACCESS_ENV: "1",
        tailnet.ORIGINS_ENV: ORIGIN,
        tailnet.LOGINS_ENV: logins,
    }
    with pytest.raises(RuntimeError, match="tailnet_logins_invalid"):
        tailnet.load(environ)


def test_valid_configuration_is_loaded():
    config = tailnet.load(
        {
            tailnet.ACCESS_ENV: "1",
            tailnet.ORIGINS_ENV: f"{ORIGIN},https://desk.tail1234.ts.net",
            tailnet.LOGINS_ENV: "owner@github,owner@example.com",
        }
    )
    assert config.hosts == {HOST, "desk.tail1234.ts.net"}
    assert config.logins == {"owner@github", "owner@example.com"}


def test_an_origin_may_name_a_serve_port_other_than_443():
    config = tailnet.load(
        {
            tailnet.ACCESS_ENV: "1",
            tailnet.ORIGINS_ENV: f"{ORIGIN}:7443,https://desk.tail1234.ts.net:65535",
            tailnet.LOGINS_ENV: LOGIN,
        }
    )
    assert config.hosts == {HOST + ":7443", "desk.tail1234.ts.net:65535"}


def test_invalid_configuration_stops_compose(auth_settings, tmp_path, monkeypatch):
    enable(monkeypatch, origins="http://aevra.tail1234.ts.net")
    with pytest.raises(RuntimeError, match="tailnet_origins_invalid"):
        build(tmp_path)


# --- flag off: the loopback boundary is unchanged ----------------------------------------------


LOOPBACK_REQUESTS = [
    ("GET", "/", {}),
    ("GET", "/pair/", {}),
    ("GET", "/aevra/manifest.webmanifest", {}),
    ("GET", "/healthz", {}),
    ("GET", PREFIX + "/status", {"X-Harness-UI": "1"}),
    ("POST", "/ui/session/bootstrap", LOCAL_UI),
    ("POST", "/ui/session/bootstrap", {"Origin": ORIGIN, "X-Harness-UI": "1"}),
    ("GET", "/", {"X-Forwarded-For": PEER}),
    ("GET", "/", {"Host": HOST}),
    ("POST", "/ui/logout", LOCAL_UI),
]


def fingerprint(response):
    """Status, body and headers, with the random cookie value masked."""
    headers = dict(response.headers)
    if "set-cookie" in headers:
        value, _ = session_cookie(response)
        headers["set-cookie"] = headers["set-cookie"].replace(value, "<token>")
    return response.status_code, response.content, headers


def loopback_fingerprints(app, monkeypatch, settings):
    monkeypatch.setenv("ASSISTANT_WEB_AUTO_SESSION", "1")
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49001)) as client:
        results = []
        for method, path, headers in LOOPBACK_REQUESTS:
            results.append(
                fingerprint(client.request(method, path, headers=headers, json=None))
            )
            client.cookies.clear()
        return results


@pytest.mark.parametrize("flag", ["0", ""])
def test_loopback_responses_are_byte_identical_with_the_flag_off_or_on(
    auth_settings, tmp_path, monkeypatch, flag
):
    """Flag unset, 0, empty and 1 answer every plain loopback request the same way."""
    single_principal(auth_settings)
    baseline = loopback_fingerprints(build(tmp_path), monkeypatch, auth_settings)
    monkeypatch.setenv(tailnet.ACCESS_ENV, flag)
    assert (
        loopback_fingerprints(build(tmp_path), monkeypatch, auth_settings) == baseline
    )
    # Requests without proxy headers or a foreign Host keep the old path with the flag on.
    enable(monkeypatch)
    plain = [
        index
        for index, (_, _, headers) in enumerate(LOOPBACK_REQUESTS)
        if "Host" not in headers and "X-Forwarded-For" not in headers
    ]
    enabled = loopback_fingerprints(build(tmp_path), monkeypatch, auth_settings)
    assert [enabled[i] for i in plain] == [baseline[i] for i in plain]
    assert baseline[5][0] == 200 and baseline[6][0] == 403


def test_flag_off_refuses_the_proxy_path(client, monkeypatch, auth_settings):
    monkeypatch.setenv("ASSISTANT_WEB_AUTO_SESSION", "1")
    single_principal(auth_settings)
    remote = client()
    assert remote.get("/", headers=proxy_headers()).status_code == 403
    response = remote.post("/ui/session/bootstrap", headers=remote_ui(), json={})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "local_session_required"


# --- flag on: the proxy path -------------------------------------------------------------------


def key_ui_session(remote, monkeypatch, key):
    """Exchange an aevra- key, once in the body, for a UI session cookie; return the cookie header."""
    response = remote.post("/ui/session/key", headers=remote_ui(), json={"key": key})
    assert response.status_code == 200, response.text
    value, attributes = session_cookie(response)
    assert "secure" in attributes and "httponly" in attributes
    assert "samesite=strict" in attributes
    return {"Cookie": f"assistant_harness_session={value}"}


def test_a_key_browser_logs_in_and_chats(
    client, monkeypatch, auth_settings, key_file, caplog
):
    """ADR-229 appendix 5: a tailnet browser exchanges one key for a UI session and chats."""
    key, record = mint(key_file)
    enable(monkeypatch)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(key_file))
    remote = client()
    assert (
        remote.get("/", headers=proxy_headers(Sec_Fetch_Site="none")).status_code == 200
    )
    cookie = key_ui_session(remote, monkeypatch, key)
    status = remote.get(PREFIX + "/status", headers={**remote_ui(), **cookie})
    assert status.status_code == 200
    body = {"messages": [{"role": "user", "content": "Hi"}]}
    chat = remote.post(PREFIX + "/chat", headers={**remote_ui(), **cookie}, json=body)
    assert chat.status_code == 200
    assert record.name not in caplog.text and key not in caplog.text
    # Wrong key: 401, and no cookie is issued.
    failed = remote.post(
        "/ui/session/key",
        headers=remote_ui(),
        json={"key": "aevra-" + "0" * 12 + "-" + "A" * 43},
    )
    assert failed.status_code == 401
    assert failed.json()["error"]["code"] == "api_key_invalid"
    # The loopback pairing path stays closed to this route.
    assert (
        remote.post(
            "/ui/session/key", headers={"X-Harness-UI": "1"}, json={"key": key}
        ).status_code
        == 403
    )


def test_revoking_the_key_ends_its_ui_session(client, monkeypatch, key_file):
    """A key session revalidates against the key store: revoke the key, the UI session dies."""
    key, record = mint(key_file)
    enable(monkeypatch)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(key_file))
    remote = client()
    cookie = key_ui_session(remote, monkeypatch, key)
    assert (
        remote.get(PREFIX + "/status", headers={**remote_ui(), **cookie}).status_code
        == 200
    )
    admin.rotate(key_file, argparse.Namespace(id=record.key_id))
    response = remote.get(PREFIX + "/status", headers={**remote_ui(), **cookie})
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "ui_session_required"


@pytest.mark.parametrize(
    "logins,status", [(LOGIN, 200), (LOGIN + ",b@example.com", 401)]
)
def test_the_one_allowed_login_is_the_owner_while_keys_are_on(
    client, monkeypatch, auth_settings, key_file, logins, status
):
    """ADR-255: the owner's phone opens the owner's account; two logins cannot tell who asks."""
    key, record = mint(key_file)
    enable(monkeypatch, logins=logins)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(key_file))
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    remote = client()
    owner = remote_session(remote, monkeypatch, auth_settings)
    path = PREFIX + "/status"
    answer = remote.get(path, headers={**remote_ui(), **owner})
    assert answer.status_code == status, answer.text
    # The owner's session is worth nothing in the public tunnel.
    host = "abc.trycloudflare.com"
    headers = {"Host": host, "X-Forwarded-For": "203.0.113.9", **owner}
    assert remote.get(path, headers=headers).status_code == 401
    # A session of a key stays bound to that key, also after its owner's login.
    session = key_ui_session(remote, monkeypatch, key)
    assert remote.get(path, headers={**remote_ui(), **session}).status_code == 200
    admin.revoke(key_file, argparse.Namespace(id=record.key_id))
    assert remote.get(path, headers={**remote_ui(), **session}).status_code == 401


def test_the_login_page_serves_through_the_tunnel_and_loopback(
    client, monkeypatch, key_file, tmp_path
):
    """The fixed key login page and script are served on the tunnel and loopback paths (appendix 5)."""
    key, _ = mint(key_file)
    enable(monkeypatch)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(key_file))
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    remote = client()
    for path in ("/aevra-key-login/", "/aevra-key-login.js"):
        page = remote.get(path, headers=proxy_headers())
        assert page.status_code == 200, path
    # A tunnel browser logs in from the page flow: POST then a UI page fetch with the cookie.
    headers = remote_ui()
    r = remote.post("/ui/session/key", headers=headers, json={"key": key})
    assert r.status_code == 200
    cookie = {
        "Cookie": "assistant_harness_session=" + r.cookies["assistant_harness_session"]
    }
    assert (
        remote.get("/aevra-app/", headers={**proxy_headers(), **cookie}).status_code
        == 200
    )


def test_a_public_tunnel_logs_in_only_with_the_docs_flag(
    client, monkeypatch, key_file, auth_settings, tmp_path
):
    """The Quick Tunnel (trycloudflare Host) accepts the key login only while the docs flag is on."""
    key, _ = mint(key_file)
    enable(monkeypatch)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(key_file))
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    assets = fixture_assets(tmp_path)
    from apps.harness.main import compose as compose_app

    app = compose_app(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49003)) as tunnel:
        host = "random-words-here.trycloudflare.com"
        headers = {
            "Host": host,
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Host": host,
            "X-Forwarded-Proto": "https",
            "Origin": "https://" + host,
            "X-Harness-UI": "1",
            "Sec-Fetch-Site": "same-origin",
        }
        r = tunnel.post("/ui/session/key", headers=headers, json={"key": key})
        assert r.status_code == 200, r.text
        cookie = {
            "Cookie": "assistant_harness_session="
            + r.cookies["assistant_harness_session"]
        }
        st = tunnel.get(
            "/api/v1/harness/status",
            headers={**headers, **cookie},
        )
        assert st.status_code == 200
    monkeypatch.setenv(api_keys.DOCS_ENV, "0")
    app = compose_app(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49003)) as tunnel:
        headers = {
            "Host": "random-words-here.trycloudflare.com",
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Host": "random-words-here.trycloudflare.com",
            "X-Forwarded-Proto": "https",
            "Origin": "https://random-words-here.trycloudflare.com",
            "X-Harness-UI": "1",
        }
        r = tunnel.post("/ui/session/key", headers=headers, json={"key": key})
        assert r.status_code == 403


@pytest.fixture(params=["tailnet", "tunnel only"])
def key_tunnel(request, monkeypatch, key_file, auth_settings, tmp_path):
    """(client, headers, cookie) of a browser logged in with a key through the public tunnel."""
    key, _ = mint(key_file)
    enable(monkeypatch)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(key_file))
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    if request.param == "tunnel only":
        monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    app = compose(
        FastAPI(), inference=FixtureInference(), asset_root=fixture_assets(tmp_path)
    )
    host = "random-words-here.trycloudflare.com"
    headers = {
        "Host": host,
        "X-Forwarded-For": "203.0.113.9",
        "X-Forwarded-Host": host,
        "X-Forwarded-Proto": "https",
        "Origin": "https://" + host,
        "X-Harness-UI": "1",
        "Sec-Fetch-Site": "same-origin",
    }
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49003)) as tunnel:
        login = tunnel.post("/ui/session/key", headers=headers, json={"key": key})
        assert login.status_code == 200, login.text
        value = login.cookies["assistant_harness_session"]
        tunnel.cookies.clear()
        yield tunnel, headers, {"Cookie": f"assistant_harness_session={value}"}


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/api/v1/harness/stack/switch"),
        ("POST", "/api/v1/harness/stack/switch"),
        ("GET", "/api/v1/harness/gpu/jobs"),
        ("POST", "/api/v1/harness/gpu/jobs"),
        (
            "POST",
            "/api/v1/harness/gpu/jobs/00000000-0000-4000-8000-000000000001/cancel",
        ),
        ("POST", "/api/v1/harness/ui-pairings"),
        ("GET", "/api/v1/harness/voice/status"),
        ("GET", "/api/v1/harness/%73tack/switch"),
        ("GET", "/props"),
        ("GET", "/tools"),
        ("POST", "/v1/chat/completions"),
    ],
)
def test_a_key_browser_in_the_tunnel_has_the_tailnet_paths_only(
    key_tunnel, method, path
):
    """Host control, voice and the full model proxy stay closed, as they are on the tailnet."""
    tunnel, headers, cookie = key_tunnel
    response = tunnel.request(method, path, headers={**headers, **cookie}, json={})
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "tailnet_path_loopback_only"


def test_a_key_browser_in_the_tunnel_still_uses_aevra(key_tunnel):
    tunnel, headers, cookie = key_tunnel
    signed = {**headers, **cookie}
    for path in ("/", "/aevra-app/", "/healthz", PREFIX + "/status"):
        assert tunnel.get(path, headers=signed).status_code == 200, path
    body = {"messages": [{"role": "user", "content": "Hi"}]}
    assert tunnel.post(PREFIX + "/chat", headers=signed, json=body).status_code == 200
    assert tunnel.post("/ui/logout", headers=signed, json={}).status_code == 200


def test_the_login_page_opens_with_a_cookie_of_before_a_restart(key_tunnel):
    tunnel, headers, _ = key_tunnel
    dead = {**headers, "Cookie": "assistant_harness_session=" + "A" * 43}
    for path in ("/aevra-key-login/", "/aevra-key-login.js"):
        for sent in (headers, dead):
            page = tunnel.get(path, headers=sent)
            assert page.status_code == 200, path
            assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    refused = tunnel.get(PREFIX + "/status", headers=dead)
    assert refused.status_code == 401


def test_a_loopback_caller_cannot_mint_a_key_session(
    client, monkeypatch, key_file, auth_settings, tmp_path
):
    """A loopback caller cannot mint a key session; only a proxied browser can."""
    key, _ = mint(key_file)
    enable(monkeypatch)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(key_file))
    assets = tmp_path / "assets"
    if not assets.exists():
        fixture_assets(tmp_path)
    app = compose(FastAPI(), inference=FixtureInference(), asset_root=assets)
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49002)) as loopback:
        response = loopback.post("/ui/session/key", json={"key": key})
        # The loopback page boundary demands the UI CSRF headers first; either refusal keeps
        # a loopback caller from minting a key session.
        assert response.status_code == 403
        assert response.json()["detail"]["code"] in {
            "local_session_required",
            "ui_csrf_required",
        }
        headed = loopback.post(
            "/ui/session/key",
            headers={
                "Origin": "http://127.0.0.1:7090",
                "X-Harness-UI": "1",
            },
            json={"key": key},
        )
        assert headed.status_code == 403
        assert "local_session_required" in headed.text


def test_allowlisted_tailnet_browser_bootstraps_and_chats(
    client, monkeypatch, auth_settings, caplog
):
    enable(monkeypatch)
    remote = client()
    page = remote.get("/", headers=proxy_headers(Sec_Fetch_Site="none"))
    assert page.status_code == 200
    assert (
        page.headers["permissions-policy"] == "microphone=(), camera=(), geolocation=()"
    )
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert remote.get("/pair/", headers=proxy_headers()).status_code == 200
    cookie = remote_session(remote, monkeypatch, auth_settings)
    status = remote.get(PREFIX + "/status", headers={**remote_ui(), **cookie})
    assert status.status_code == 200
    body = {"messages": [{"role": "user", "content": "Hi"}]}
    chat = remote.post(PREFIX + "/chat", headers={**remote_ui(), **cookie}, json=body)
    assert chat.status_code == 200
    logout = remote.post("/ui/logout", headers={**remote_ui(), **cookie}, json={})
    assert logout.status_code == 200
    assert "secure" in logout.headers["set-cookie"].lower()
    again = remote.get(PREFIX + "/status", headers={**remote_ui(), **cookie})
    assert again.status_code == 401
    assert LOGIN not in caplog.text and PEER not in caplog.text


def test_a_ported_origin_admits_only_its_exact_host_and_origin(
    client, monkeypatch, auth_settings
):
    """`tailscale serve --https=7443` keeps the port in Host, X-Forwarded-Host and Origin."""
    ported = HOST + ":7443"
    enable(monkeypatch, origins="https://" + ported)
    monkeypatch.setenv("ASSISTANT_WEB_AUTO_SESSION", "1")
    single_principal(auth_settings)
    remote = client()
    page = proxy_headers(Host=ported, X_Forwarded_Host=ported)
    assert remote.get("/", headers=page).status_code == 200
    ui = remote_ui(Host=ported, X_Forwarded_Host=ported, Origin="https://" + ported)
    response = remote.post("/ui/session/bootstrap", headers=ui, json={})
    assert response.status_code == 200, response.text
    assert "secure" in session_cookie(response)[1]
    remote.cookies.clear()
    refused = [
        proxy_headers(),
        proxy_headers(Host=HOST + ":8443", X_Forwarded_Host=HOST + ":8443"),
        proxy_headers(Host=ported, X_Forwarded_Host=HOST),
        proxy_headers(Host=HOST, X_Forwarded_Host=ported),
    ]
    for headers in refused:
        assert remote.get("/", headers=headers).status_code == 403, headers
    for origin in (ORIGIN, "https://" + HOST + ":8443", "http://" + ported):
        headers = {**ui, "Origin": origin}
        response = remote.post("/ui/session/bootstrap", headers=headers, json={})
        assert response.status_code == 403, origin


def test_tailnet_cookie_requires_same_origin_csrf(client, monkeypatch, auth_settings):
    enable(monkeypatch)
    remote = client()
    cookie = remote_session(remote, monkeypatch, auth_settings)
    body = {"messages": [{"role": "user", "content": "Hi"}]}
    for origin in ("http://" + HOST, LOCAL, "https://evil.tail1234.ts.net", None):
        headers = {**remote_ui(), **cookie}
        if origin is None:
            headers.pop("Origin")
        else:
            headers["Origin"] = origin
        response = remote.post(PREFIX + "/chat", headers=headers, json=body)
        assert response.status_code == 403, origin
    headers = {**remote_ui(), **cookie}
    headers.pop("X-Harness-UI")
    assert remote.post(PREFIX + "/chat", headers=headers, json=body).status_code == 403
    cross = {**remote_ui(Sec_Fetch_Site="cross-site"), **cookie}
    assert remote.get(PREFIX + "/status", headers=cross).status_code == 403


def test_remote_pairing_exchange_sets_a_secure_cookie(
    client, monkeypatch, auth_settings
):
    enable(monkeypatch)
    remote = local = client()
    minted = local.post(
        PREFIX + "/ui-pairings",
        headers={**auth_settings["headers"][0], "Content-Type": "application/json"},
        json={},
    )
    assert minted.status_code == 200
    response = remote.post(
        "/ui/pairings", headers=remote_ui(), json={"code": minted.json()["code"]}
    )
    assert response.status_code == 200
    _, attributes = session_cookie(response)
    assert "secure" in attributes and "httponly" in attributes


def test_remote_bootstrap_still_needs_auto_session(client, monkeypatch, auth_settings):
    enable(monkeypatch)
    single_principal(auth_settings)
    monkeypatch.delenv("ASSISTANT_WEB_AUTO_SESSION", raising=False)
    remote = client()
    response = remote.post("/ui/session/bootstrap", headers=remote_ui(), json={})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "auto_session_disabled"


@pytest.mark.parametrize(
    "changes,code",
    [
        (dict(X_Forwarded_For=None), "tailnet_proxy_required"),
        (dict(X_Forwarded_For="203.0.113.5"), "tailnet_proxy_required"),
        (dict(X_Forwarded_For="127.0.0.1"), "tailnet_proxy_required"),
        (dict(X_Forwarded_For=f"{PEER}, 100.64.0.9"), "tailnet_proxy_required"),
        (dict(X_Forwarded_Proto="http"), "tailnet_proxy_required"),
        (dict(X_Forwarded_Proto=None), "tailnet_proxy_required"),
        (dict(X_Forwarded_Host="evil.example"), "tailnet_proxy_required"),
        (dict(X_Forwarded_Host=None), "tailnet_proxy_required"),
        (dict(Forwarded="for=100.101.102.103"), "tailnet_proxy_required"),
        (dict(X_Real_IP=PEER), "tailnet_proxy_required"),
        (dict(Tailscale_User_Login=None), "tailnet_proxy_required"),
        (dict(Tailscale_User_Login="stranger@github"), "tailnet_identity_denied"),
        (dict(Tailscale_User_Login=""), "tailnet_identity_denied"),
        (dict(Tailscale_Funnel_Request="?1"), "tailnet_funnel_denied"),
        (dict(Origin="https://evil.tail1234.ts.net"), "tailnet_origin_denied"),
        (dict(Origin="http://" + HOST), "tailnet_origin_denied"),
    ],
)
def test_forged_proxy_headers_are_refused(
    client, monkeypatch, auth_settings, changes, code
):
    enable(monkeypatch)
    monkeypatch.setenv("ASSISTANT_WEB_AUTO_SESSION", "1")
    single_principal(auth_settings)
    remote = client()
    headers = remote_ui(**changes)
    for path, method in (("/", "GET"), ("/ui/session/bootstrap", "POST")):
        response = remote.request(method, path, headers=headers, json={})
        assert response.status_code == 403, (path, changes)
        assert response.json()["detail"]["code"] == code
        assert "set-cookie" not in response.headers


@pytest.mark.parametrize(
    "host", ["evil.tail1234.ts.net", HOST + ":443", "AEVRA.tail1234.ts.net", "10.0.0.5"]
)
def test_foreign_host_is_refused(client, monkeypatch, host):
    enable(monkeypatch)
    remote = client()
    headers = proxy_headers(Host=host, X_Forwarded_Host=host)
    response = remote.get("/", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "tailnet_origin_denied"


def test_non_loopback_peer_is_refused(auth_settings, tmp_path, monkeypatch):
    """Only the local tailscaled may connect; a peer reaching the port directly is refused."""
    enable(monkeypatch)
    remote = TestClient(build(tmp_path), base_url=LOCAL, client=(PEER, 49002))
    response = remote.get("/", headers=proxy_headers())
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "tailnet_proxy_required"


def test_loopback_request_with_proxy_headers_is_judged_as_remote(client, monkeypatch):
    enable(monkeypatch)
    local = client()
    response = local.get("/", headers={"X-Forwarded-For": PEER})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "tailnet_proxy_required"
    tagged = local.get("/", headers={"Tailscale-User-Login": LOGIN})
    assert tagged.status_code == 403


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/api/v1/conversations"),
        ("POST", "/api/v1/voice/pairing"),
        ("GET", "/voice"),
        ("POST", "/ui/voice/prepare"),
        ("GET", PREFIX + "/stack/switch"),
        ("POST", PREFIX + "/stack/switch"),
        ("POST", PREFIX + "/ui-pairings"),
        ("GET", PREFIX + "/voice/status"),
        ("GET", PREFIX + "/voice"),
        ("GET", "/v1/models"),
        ("GET", "/props"),
        ("GET", "/models/x"),
        ("GET", "/slots"),
        ("POST", "/v1/chat/completions"),
        ("GET", "/aevra/not-listed.js"),
        ("GET", "/harness-bridge.js"),
        ("PUT", "/"),
        ("GET", "/ui/session/bootstrap"),
    ],
)
def test_loopback_only_paths_stay_closed_to_the_tailnet(
    client, monkeypatch, auth_settings, method, path
):
    enable(monkeypatch)
    remote = client()
    cookie = remote_session(remote, monkeypatch, auth_settings)
    response = remote.request(method, path, headers={**remote_ui(), **cookie})
    assert response.status_code == 403, path
    assert response.json()["detail"]["code"] == "tailnet_path_loopback_only"


def test_bearer_calls_never_cross_the_proxy(client, monkeypatch, auth_settings):
    enable(monkeypatch)
    remote = client()
    headers = {**proxy_headers(), **auth_settings["headers"][0]}
    response = remote.get(PREFIX + "/status", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ui_csrf_required"


def test_query_strings_on_pages_are_refused(client, monkeypatch):
    enable(monkeypatch)
    remote = client()
    assert remote.get("/?x=1", headers=proxy_headers()).status_code == 403


def test_google_callback_path_reaches_its_handler_without_a_session(
    auth_settings, tmp_path, monkeypatch
):
    """The P8 redirect target passes the transport gate as a cross-site GET; its handler owns `state`."""
    enable(monkeypatch)
    app = build(tmp_path)

    async def callback(request: Request):
        return {"remote": request.state.tailnet_origin}

    # A stand-in for the ADR-213 handler, ahead of the asset catch-all.
    app.router.routes.insert(0, APIRoute(tailnet.GOOGLE_CALLBACK, callback))
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49001)) as remote:
        headers = proxy_headers(Sec_Fetch_Site="cross-site", Sec_Fetch_Mode="navigate")
        response = remote.get(
            tailnet.GOOGLE_CALLBACK + "?code=c&state=s", headers=headers
        )
        assert response.status_code == 200
        assert response.json() == {"remote": ORIGIN}
        refused = remote.get(
            tailnet.GOOGLE_CALLBACK,
            headers=proxy_headers(Tailscale_User_Login="stranger@github"),
        )
        assert refused.status_code == 403
        posted = remote.post(tailnet.GOOGLE_CALLBACK, headers=remote_ui(), json={})
        assert posted.status_code == 403


@pytest.mark.parametrize(
    "origins",
    [
        ORIGIN,
        f"{ORIGIN},https://desk.tail1234.ts.net",
        "",
        "http://aevra.tail1234.ts.net",
        "https://aevra.tail1234.ts.net:443",
        "https://aevra.tail1234.ts.net:7443",
        f"{ORIGIN}:7443,{ORIGIN}",
        "https://aevra.tail1234.ts.net:0",
        "https://aevra.tail1234.ts.net:65535",
        "https://aevra.tail1234.ts.net:65536",
        "https://aevra.tail1234.ts.net:07443",
        "https://Aevra.tail1234.ts.net",
        "https://tail1234.ts.net",
        "https://-bad.tail1234.ts.net",
        "https://" + "a" * 64 + ".tail1234.ts.net",
        f"{ORIGIN},{ORIGIN}",
        ",".join(f"https://m{index}.tail1234.ts.net" for index in range(5)),
    ],
)
@pytest.mark.parametrize(
    "logins", [LOGIN, "owner@github,o@example.com", "", "Owner@github", "owner", "a,b"]
)
def test_preflight_mirrors_the_app_rules(origins, logins):
    """scripts/aevra_stack.py cannot import the app, so its copy of the rules must agree."""
    common = {
        tailnet.ACCESS_ENV: "1",
        tailnet.ORIGINS_ENV: origins,
        tailnet.LOGINS_ENV: logins,
    }
    try:
        tailnet.load(common)
        app_codes = set()
    except RuntimeError as error:
        app_codes = {str(error)}
    guard_codes = {refusal.code for refusal in guard.tailnet_refusals(common)}
    # The app stops at the first invalid list; the guard reports every one.
    assert app_codes <= guard_codes
    assert bool(app_codes) == bool(guard_codes)
    assert guard.TAILNET_ACCESS_KEY == tailnet.ACCESS_ENV
    assert guard.TAILNET_ORIGINS_KEY == tailnet.ORIGINS_ENV
    assert guard.TAILNET_LOGINS_KEY == tailnet.LOGINS_ENV
