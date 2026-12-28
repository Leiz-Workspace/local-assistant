"""ADR-229: `aevra-` keys admit an outside app to an allowlisted, per-key part of the harness API."""

import argparse
import asyncio
import json
import logging
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.cli import keys as admin
from apps.harness import api_docs, api_keys, tailnet
from apps.harness import browser as browser_module
from apps.harness.main import compose
from scripts import aevra_stack as guard
from src.application.ports.search import SearchBatch
from tests.test_harness_tailnet import (
    LOOPBACK_REQUESTS,
    loopback_fingerprints,
    single_principal,
)
from tests.test_agent_create_tools import agent_client, answer
from tests.test_chat_tools import search_service
from tests.test_product_harness import FixtureInference, fixture_assets
from tests.test_search_pipeline import hit

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
LOCAL = "http://127.0.0.1:7090"


def create_args(name="partner-app", **values):
    """The argparse namespace `aevra keys create` builds."""
    return argparse.Namespace(
        file=None,
        name=name,
        expires_days=values.get("expires_days"),
        rate=values.get("rate", api_keys.DEFAULT_RATE),
        concurrency=values.get("concurrency", api_keys.DEFAULT_CONCURRENCY),
        keys_json=False,
    )


def mint(path, **values):
    """Create one key through the CLI code path and return (key, record)."""
    text = admin.create(path, create_args(**values))
    key = text.split("\n", 1)[0]
    key_id = api_keys.KEY.fullmatch(key).group(1)
    record = next(row for row in admin.read_records(path) if row.key_id == key_id)
    return key, record


@pytest.fixture
def key_file(tmp_path):
    return tmp_path / "keys" / "api-keys.json"


def enable(monkeypatch, path, flag="1"):
    monkeypatch.setenv(api_keys.ACCESS_ENV, flag)
    monkeypatch.setenv(api_keys.FILE_ENV, str(path))


def build(tmp_path, *, state=False):
    """Compose the fixture app with packaged UI assets and no model calls."""
    assets = tmp_path / "assets"
    if not assets.exists():
        fixture_assets(tmp_path)
    root = None
    if state:
        root = tmp_path / "state"
        root.mkdir(mode=0o700, exist_ok=True)
    return compose(
        FastAPI(), inference=FixtureInference(), asset_root=assets, history_dir=root
    )


def client_for(app):
    """A loopback client: a local tunnel connector also connects from loopback."""
    return TestClient(app, base_url=LOCAL, client=("127.0.0.1", 49001))


def bearer(key):
    return {"Authorization": "Bearer " + key}


CHAT = {"messages": [{"role": "user", "content": "Xin chào"}]}


def detail_code(response):
    return response.json()["detail"]["code"]


# --- configuration -----------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "0"])
def test_flag_is_off_by_default(value):
    environ = {} if value is None else {api_keys.ACCESS_ENV: value}
    environ[api_keys.FILE_ENV] = "relative/never-read.json"
    assert api_keys.load(environ) is None


@pytest.mark.parametrize("value", ["true", "yes", "2", "1 # on"])
def test_invalid_flag_stops_the_app(value):
    with pytest.raises(RuntimeError, match="api_keys_flag_invalid"):
        api_keys.load({api_keys.ACCESS_ENV: value})


def test_unusable_key_file_stops_the_app(key_file, tmp_path):
    environ = {api_keys.ACCESS_ENV: "1"}
    for path in ("", "relative.json", str(tmp_path / "missing.json")):
        environ[api_keys.FILE_ENV] = path
        with pytest.raises(RuntimeError, match="api_keys_file_invalid"):
            api_keys.load(environ)
    mint(key_file)
    environ[api_keys.FILE_ENV] = str(key_file)
    key_file.chmod(0o644)
    with pytest.raises(RuntimeError, match="api_keys_file_invalid"):
        api_keys.load(environ)
    key_file.chmod(0o600)
    assert api_keys.load(environ) is not None
    key_file.write_text('{"version": 1, "keys": [{"id": "x"}]}')
    key_file.chmod(0o600)
    with pytest.raises(RuntimeError, match="api_keys_file_invalid"):
        api_keys.load(environ)


def test_invalid_configuration_stops_compose(tmp_path, monkeypatch, auth_settings):
    enable(monkeypatch, tmp_path / "missing.json")
    with pytest.raises(RuntimeError, match="api_keys_file_invalid"):
        build(tmp_path)


def test_secret_part_with_dashes_is_still_kept_out_of_the_file(key_file, monkeypatch):
    # 0xFBEFBE encodes to "----" in base64url, so the whole secret is dashes.
    monkeypatch.setattr(
        api_keys.secrets, "token_bytes", lambda n: (b"\xfb\xef\xbe" * 11)[:n]
    )
    key, _ = mint(key_file)
    secret = api_keys.KEY.fullmatch(key).group(2)
    assert secret.startswith("-") and secret not in key_file.read_text()


def test_key_format_and_digest_only_storage(key_file):
    key, record = mint(key_file)
    assert api_keys.KEY.fullmatch(key)
    assert key.startswith("aevra-")
    text = key_file.read_text()
    # The secret is base64url and may itself contain "-", so take it from the pattern.
    secret = api_keys.KEY.fullmatch(key).group(2)
    assert key not in text and secret not in text
    assert record.digest == api_keys.digest_of(key)
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert key_file.parent.stat().st_mode & 0o777 == 0o700


# --- flag off or no key: nothing changes ----------------------------------------------------------


@pytest.mark.parametrize("flag", ["0", "", "1"])
def test_requests_without_a_key_are_byte_identical(
    auth_settings, tmp_path, monkeypatch, key_file, flag
):
    """Plain loopback requests answer the same; with keys on, proxied ones are closed."""
    single_principal(auth_settings)
    baseline = loopback_fingerprints(build(tmp_path), monkeypatch, auth_settings)
    mint(key_file)
    enable(monkeypatch, key_file, flag)
    current = loopback_fingerprints(build(tmp_path), monkeypatch, auth_settings)
    assert len(baseline) == len(LOOPBACK_REQUESTS)
    proxied = [
        index
        for index, (_, _, headers) in enumerate(LOOPBACK_REQUESTS)
        if "Host" in headers or "X-Forwarded-For" in headers
    ]
    assert proxied
    for index, row in enumerate(current):
        if flag == "1" and index in proxied:
            assert row[0] == 403 and b"proxy_key_required" in row[1]
        else:
            assert row == baseline[index]


def test_flag_off_a_key_is_just_an_unknown_bearer(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, _ = mint(key_file)
    with client_for(build(tmp_path)) as client:
        response = client.get(PREFIX + "/status", headers=bearer(key))
        assert response.status_code == 401
        assert detail_code(response) == "authentication_required"


# --- the key path ------------------------------------------------------------------------------


@pytest.mark.parametrize("header", ["authorization", "x-api-key"])
def test_a_key_chats_as_its_own_principal(
    auth_settings, tmp_path, monkeypatch, key_file, caplog, header
):
    caplog.set_level(logging.INFO)
    key, record = mint(key_file)
    enable(monkeypatch, key_file)
    headers = bearer(key) if header == "authorization" else {"X-API-Key": key}
    with client_for(build(tmp_path)) as client:
        assert client.get(PREFIX + "/status", headers=headers).status_code == 200
        chat = client.post(PREFIX + "/chat", headers=headers, json=CHAT)
        assert chat.status_code == 200, chat.text
        stream = client.post(PREFIX + "/chat/stream", headers=headers, json=CHAT)
        assert stream.status_code == 200
        assert b"data: [DONE]" in stream.content
    assert f"key_id={record.key_id}" in caplog.text
    assert key not in caplog.text and record.digest not in caplog.text
    assert "Xin chào" not in caplog.text


def test_keys_and_the_owner_never_see_each_others_records(
    auth_settings, tmp_path, monkeypatch, key_file
):
    first, first_record = mint(key_file, name="first-app")
    second, _ = mint(key_file, name="second-app")
    assert first_record.principal not in auth_settings["principals"]
    enable(monkeypatch, key_file)
    owner = auth_settings["headers"][0]
    with client_for(build(tmp_path, state=True)) as client:
        added = client.post(
            PREFIX + "/memory/entries",
            headers=bearer(first),
            json={"text": "Khách hàng thích trà", "kind": "about_user"},
        )
        assert added.status_code in {200, 201}, added.text

        def texts(headers):
            body = client.get(PREFIX + "/memory", headers=headers).json()
            return json.dumps(body, ensure_ascii=False)

        assert "Khách hàng thích trà" in texts(bearer(first))
        assert "Khách hàng thích trà" not in texts(bearer(second))
        assert "Khách hàng thích trà" not in texts(owner)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/stack/switch"),
        ("POST", "/ui-pairings"),
        ("GET", "/voice/status"),
        ("GET", "/mcp/servers"),
        ("GET", "/connectors/google/status"),
        ("POST", "/connectors/google/start"),
        ("GET", "/skills"),
        ("POST", "/plans"),
        ("POST", "/index"),
        ("POST", "/generations"),
        ("GET", "/context/archives"),
        ("POST", "/instructions/migrate"),
        ("POST", "/prepare"),
        ("GET", "/runs/not-a-uuid-at-all-but-36-chars-long"),
        ("POST", "/cancel"),
        ("GET", "/runs"),
        ("POST", "/runs"),
        ("GET", "/runs/00000000-0000-4000-8000-000000000000"),
        ("DELETE", "/runs/00000000-0000-4000-8000-000000000000"),
        ("GET", "/instructions"),
        ("POST", "/memory/remember"),
        ("PUT", "/chat"),
        ("GET", "/chat"),
    ],
)
def test_paths_off_the_allowlist_are_refused(
    auth_settings, tmp_path, monkeypatch, key_file, method, path
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        response = client.request(method, PREFIX + path, headers=bearer(key))
    assert response.status_code == 403
    assert detail_code(response) == "api_key_path_denied"


@pytest.mark.parametrize(
    "path", ["/", "/docs", "/openapi.json", "/ui/session/bootstrap", "/api/v1/chat"]
)
def test_a_key_never_reaches_pages_or_other_apis(
    auth_settings, tmp_path, monkeypatch, key_file, path
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        response = client.get(path, headers=bearer(key))
    assert response.status_code == 403
    assert detail_code(response) == "api_key_path_denied"


def test_browser_context_is_refused(auth_settings, tmp_path, monkeypatch, key_file):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        for extra in ({"Origin": "https://evil.example"}, {"Origin": LOCAL}):
            response = client.get(PREFIX + "/status", headers={**bearer(key), **extra})
            assert detail_code(response) == "api_key_browser_denied"
        client.cookies.set("assistant_harness_session", "x")
        response = client.get(PREFIX + "/status", headers=bearer(key))
        assert detail_code(response) == "api_key_browser_denied"


def test_bad_keys_are_refused_with_one_code(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, record = mint(key_file)
    other_id = "0" * 12 if record.key_id != "0" * 12 else "1" * 12
    forged = [
        {"X-API-Key": "not-a-key"},
        {"X-API-Key": key[:-1] + ("A" if key[-1] != "A" else "B")},
        {"X-API-Key": f"aevra-{other_id}-{key.rsplit('-', 1)[1]}"},
        {"X-API-Key": key + "x"},
        {"Authorization": "Bearer " + key, "X-API-Key": key},
        {"Authorization": "Basic " + key, "X-API-Key": key},
    ]
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        for headers in forged:
            response = client.get(PREFIX + "/status", headers=headers)
            assert response.status_code == 401, headers
            assert detail_code(response) == "api_key_invalid"
            assert response.headers["www-authenticate"] == "Bearer"
        repeated = client.get(
            PREFIX + "/status", headers=[("x-api-key", key), ("x-api-key", key)]
        )
        assert repeated.status_code == 401


def test_revoke_and_rotate_apply_without_a_restart(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, record = mint(key_file)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        assert client.get(PREFIX + "/status", headers=bearer(key)).status_code == 200
        text = admin.rotate(key_file, argparse.Namespace(id=record.key_id))
        fresh = text.split("\n", 1)[0]
        assert client.get(PREFIX + "/status", headers=bearer(key)).status_code == 401
        assert client.get(PREFIX + "/status", headers=bearer(fresh)).status_code == 200
        rotated = next(
            row for row in admin.read_records(key_file) if row.key_id != record.key_id
        )
        assert rotated.principal == record.principal
        admin.revoke(key_file, argparse.Namespace(id=rotated.key_id))
        assert client.get(PREFIX + "/status", headers=bearer(fresh)).status_code == 401


def test_expired_keys_are_refused(auth_settings, tmp_path, monkeypatch, key_file):
    key, record = mint(key_file)
    past = api_keys.KeyRecord(
        **{**record.__dict__, "expires": "2020-01-01T00:00:00+00:00"}
    )
    admin.write_records(key_file, (past,))
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        response = client.get(PREFIX + "/status", headers=bearer(key))
    assert detail_code(response) == "api_key_invalid"


def test_a_key_file_broken_at_runtime_fails_closed(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        key_file.write_text("{}")
        key_file.chmod(0o600)
        response = client.get(PREFIX + "/status", headers=bearer(key))
        assert response.status_code == 503
        assert detail_code(response) == "api_keys_unavailable"


def test_rate_limit_answers_429_with_retry_after(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, _ = mint(key_file, rate=2)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        for _ in range(2):
            assert (
                client.get(PREFIX + "/status", headers=bearer(key)).status_code == 200
            )
        limited = client.get(PREFIX + "/status", headers=bearer(key))
    assert limited.status_code == 429
    assert detail_code(limited) == "api_key_rate_limited"
    assert 1 <= int(limited.headers["retry-after"]) <= 61


def test_model_turn_slots_are_held_until_the_stream_ends():
    record = SimpleNamespace(key_id="a" * 12, concurrency=1, rate_per_minute=5)
    access = api_keys.KeyAccess(store=None)
    access.limits.enter(record)
    with pytest.raises(api_keys.HTTPException) as error:
        access.limits.enter(record)
    assert error.value.detail == {"code": "api_key_busy"}

    async def body():
        yield b"a"
        yield b"b"

    async def drain():
        return [chunk async for chunk in api_keys.released(body(), access, record)]

    assert asyncio.run(drain()) == [b"a", b"b"]
    access.limits.enter(record)
    access.limits.leave(record)
    assert access.limits.active == {}


def test_sliding_window_frees_after_a_minute():
    now = [0.0]
    limits = api_keys.Limits(clock=lambda: now[0])
    record = SimpleNamespace(key_id="b" * 12, rate_per_minute=1)
    limits.admit(record)
    with pytest.raises(api_keys.HTTPException):
        limits.admit(record)
    now[0] = 60.5
    limits.admit(record)


def test_a_key_through_a_local_proxy_is_judged_by_the_key_alone(
    auth_settings, tmp_path, monkeypatch, key_file
):
    """A tunnel connector on this host forwards with proxy headers and a public Host."""
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.setenv(tailnet.ACCESS_ENV, "1")
    monkeypatch.setenv(tailnet.ORIGINS_ENV, "https://aevra.tail1234.ts.net:7443")
    monkeypatch.setenv(tailnet.LOGINS_ENV, "owner@github")
    proxied = {
        "Host": "api.example.com",
        "X-Forwarded-For": "203.0.113.9",
        "X-Forwarded-Proto": "https",
    }
    with client_for(build(tmp_path)) as client:
        allowed = client.post(
            PREFIX + "/chat", headers={**proxied, **bearer(key)}, json=CHAT
        )
        assert allowed.status_code == 200, allowed.text
        page = client.get("/", headers={**proxied, **bearer(key)})
        assert detail_code(page) == "api_key_path_denied"
        anonymous = client.get(PREFIX + "/status", headers=proxied)
        assert anonymous.status_code == 403


# --- ADR-229 appendix 3: read-only Swagger of the key surface through a proxy -------------------

TUNNEL = {
    "Host": "abc-def.trycloudflare.com",
    "X-Forwarded-For": "203.0.113.9",
    "X-Forwarded-Proto": "https",
    "Cf-Connecting-Ip": "203.0.113.9",
}


@pytest.mark.parametrize("value", ["yes", "true", "2", " 1"])
def test_invalid_docs_flag_stops_the_app(value):
    with pytest.raises(RuntimeError, match="api_keys_docs_flag_invalid"):
        api_keys.docs_requested({api_keys.DOCS_ENV: value})
    assert api_keys.docs_requested({}) is False
    assert api_keys.docs_requested({api_keys.DOCS_ENV: ""}) is False


def documented(spec):
    """Return the (METHOD, path) operations an OpenAPI document lists."""
    return {
        (method.upper(), path)
        for path, operations in spec["paths"].items()
        for method in operations
    }


@pytest.mark.parametrize("tailnet_on", [False, True])
def test_proxied_docs_list_exactly_the_key_allowlist(
    auth_settings, tmp_path, monkeypatch, key_file, tailnet_on
):
    mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    monkeypatch.setenv("ASSISTANT_API_DOCS", "1")
    if tailnet_on:
        monkeypatch.setenv(tailnet.ACCESS_ENV, "1")
        monkeypatch.setenv(tailnet.ORIGINS_ENV, "https://aevra.tail1234.ts.net:7443")
        monkeypatch.setenv(tailnet.LOGINS_ENV, "owner@github")
    else:
        monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    with client_for(build(tmp_path)) as client:
        response = client.get("/openapi.json", headers=TUNNEL)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        spec = response.json()
        operations = documented(spec)
        assert len(operations) == len(api_keys.ALLOWED)
        for method, path in operations:
            concrete = re.sub(r"\{[^}]+\}", api_keys.SAMPLE_ID, path)
            assert api_keys.allowed(method, concrete), (method, path)
        for method, pattern in api_keys.ALLOWED:
            assert any(
                verb == method
                and re.fullmatch(
                    pattern, re.sub(r"\{[^}]+\}", api_keys.SAMPLE_ID, path)
                )
                for verb, path in operations
            ), (method, pattern)
        text = response.text
        for hidden in (
            "/stack",
            "/voice",
            "/connectors",
            "/mcp",
            "/skills",
            "/instructions",
            "/runs",
            "/v1/models",
            "/ui/",
        ):
            assert hidden not in text, hidden
        assert spec["components"]["securitySchemes"]["AevraKey"]["name"] == "X-API-Key"
        assert spec["security"] == [{"AevraKey": []}]
        named = set(spec["components"]["schemas"])
        assert named == named & set(api_keys.references(spec["paths"])) | {
            ref
            for name in named
            for ref in api_keys.references(spec["components"]["schemas"][name])
        }
        page = client.get("/docs", headers=TUNNEL)
        assert page.status_code == 200
        policy = page.headers["content-security-policy"]
        assert policy.startswith("default-src 'none';")
        assert "connect-src 'self'" in policy and "frame-ancestors 'none'" in policy
        assert f'integrity="{api_docs.SWAGGER_UI_SCRIPT_SRI}"' in page.text
        assert "tryItOutEnabled: true" in page.text
        assert ".opblock-section.operation-servers{display:none}" in page.text
        assert f'integrity="{api_docs.SWAGGER_UI_STYLE_SRI}"' in page.text
        assert spec["paths"][api_keys.LLM_PATH]["post"]["requestBody"]["required"]
        names = [tag["name"] for tag in spec["tags"]]
        assert names == [name for name, _ in api_keys.DOCS_TAGS]
        seen = []
        for path, item in spec["paths"].items():
            for method, operation in item.items():
                assert len(operation["tags"]) == 1 and operation["tags"][0] in names
                assert {"401", "403", "429"} <= set(operation["responses"]), path
                seen.append(names.index(operation["tags"][0]))
        assert seen == sorted(seen) and set(seen) == set(range(len(names)))
        assert spec["servers"] == [
            {"url": "/", "description": spec["servers"][0]["description"]}
        ]
        for method, path in documented(spec):
            body = spec["paths"][path][method.lower()].get("requestBody")
            if body is not None and "application/json" in body["content"]:
                assert "example" in body["content"]["application/json"], path
        chat = spec["paths"]["/api/v1/harness/chat/stream"]["post"]["requestBody"]
        assert chat["content"]["application/json"]["example"]["messages"]
        upload = spec["paths"]["/api/v1/harness/attachments/extract"]["post"]
        assert (
            upload["requestBody"]["content"]["application/octet-stream"]["schema"][
                "format"
            ]
            == "binary"
        )
        assert [
            (item["name"], item["in"], item["required"])
            for item in upload["parameters"]
        ] == [("X-Aevra-Filename", "header", True)]
        assert "/api/v1/harness/stack" not in page.text
        assert "/api/v1/harness/chat/stream" in page.text
        local = client.get("/openapi.json").json()
        assert len(documented(local)) > len(operations)


def test_proxied_docs_stay_closed_without_the_docs_flag_or_for_other_methods(
    auth_settings, tmp_path, monkeypatch, key_file
):
    mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.setenv("ASSISTANT_API_DOCS", "1")
    monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    monkeypatch.delenv(api_keys.DOCS_ENV, raising=False)
    with client_for(build(tmp_path)) as client:
        for path in ("/docs", "/openapi.json"):
            assert detail_code(client.get(path, headers=TUNNEL)) == "proxy_key_required"
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    with client_for(build(tmp_path)) as client:
        for method, path in (
            ("POST", "/docs"),
            ("HEAD", "/openapi.json"),
            ("GET", "/redoc"),
            ("GET", "/docs/oauth2-redirect"),
            ("GET", "/"),
        ):
            response = client.request(method, path, headers=TUNNEL)
            assert response.status_code == 403, (method, path)


LLM_BODY = {
    "stream": True,
    "max_tokens": 512,
    "messages": [{"role": "user", "content": "Xin chào"}],
}


def test_a_key_reaches_the_plain_model_whole_or_streamed_and_without_tools(
    auth_settings, tmp_path, monkeypatch, key_file
):
    """ADR-229 appendix 4: the web UI's OpenAI-shaped route, no agent, under the key slot."""
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    entered = []
    original = api_keys.Limits.enter

    def counted(self, record):
        entered.append(record.key_id)
        return original(self, record)

    monkeypatch.setattr(api_keys.Limits, "enter", counted)
    with client_for(build(tmp_path)) as client:
        for headers in (bearer(key), {**TUNNEL, "X-API-Key": key}):
            response = client.post(api_keys.LLM_PATH, headers=headers, json=LLM_BODY)
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("text/event-stream")
            frames = [
                line for line in response.text.splitlines() if line.startswith("data:")
            ]
            assert frames[-1] == "data: [DONE]"
            assert any('"delta"' in frame for frame in frames[:-1])
        assert len(entered) == 2
        for change in ({"stream": False}, {"stream": None}):
            body = {**LLM_BODY, **change}
            if change["stream"] is None:
                body.pop("stream")
            response = client.post(api_keys.LLM_PATH, headers=bearer(key), json=body)
            assert response.status_code == 200, response.text
            assert response.headers["content-type"].startswith("application/json")
            whole = response.json()
            assert whole["object"] == "chat.completion"
            assert whole["choices"][0]["message"] == {
                "role": "assistant",
                "content": "fixture",
            }
            assert whole["choices"][0]["finish_reason"] == "stop"
            assert set(whole["usage"]) == {
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
            }
        assert len(entered) == 4
        for change, code in (
            ({"stream": "yes"}, "invalid_stream"),
            ({"tools": [{"type": "function"}]}, "browser_tools_not_supported"),
            ({"max_tokens": 100000}, "invalid_output_budget"),
            ({"max_tokens": 511}, "invalid_output_budget"),
            *(
                (
                    {"stream": stream, "preset": preset, "max_tokens": tokens},
                    "invalid_output_budget",
                )
                for stream in (False, True)
                for preset, tokens in (("balanced", 1535), ("deep", 8703))
            ),
        ):
            response = client.post(
                api_keys.LLM_PATH, headers=bearer(key), json={**LLM_BODY, **change}
            )
            assert response.status_code == 422
            assert response.json()["error"]["code"] == code
        for stream in (False, True):
            for preset, tokens in (("balanced", 1536), ("deep", 8704)):
                change = {"stream": stream, "preset": preset, "max_tokens": tokens}
                response = client.post(
                    api_keys.LLM_PATH, headers=bearer(key), json={**LLM_BODY, **change}
                )
                assert response.status_code == 200, (change, response.text)
        for method in ("GET", "PUT"):
            response = client.request(method, api_keys.LLM_PATH, headers=bearer(key))
            assert detail_code(response) == "api_key_path_denied"
        assert detail_code(client.post("/v1/models", headers=bearer(key))) == (
            "api_key_path_denied"
        )
        anonymous = client.post(api_keys.LLM_PATH, headers=TUNNEL, json=LLM_BODY)
        assert detail_code(anonymous) == "proxy_key_required"


def test_a_key_never_reaches_the_full_llama_proxy(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.setattr(browser_module, "full_core", lambda: True)
    with client_for(build(tmp_path)) as client:
        response = client.post(api_keys.LLM_PATH, headers=bearer(key), json=LLM_BODY)
    assert detail_code(response) == "api_key_path_denied"


@pytest.mark.parametrize("docs_on", [False, True])
def test_the_swagger_page_origin_is_the_only_browser_exception(
    auth_settings, tmp_path, monkeypatch, key_file, docs_on
):
    """Try it out on the tunnel page sends Origin; only that exact origin, cookie-free, passes."""
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    if docs_on:
        monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    else:
        monkeypatch.delenv(api_keys.DOCS_ENV, raising=False)
    page = {**TUNNEL, "X-API-Key": key, "Origin": "https://" + TUNNEL["Host"]}
    refused = [
        {**page, "Origin": "https://evil.example"},
        {**page, "Origin": "http://" + TUNNEL["Host"]},
        {**page, "Origin": "https://" + TUNNEL["Host"] + ":8443"},
        {**page, "Origin": "null"},
        {**page, "Cookie": "assistant_harness_session=x"},
        {**page, "Cookie": "__cf_bm=1; assistant_harness_session=x"},
        {name: value for name, value in page.items() if name != "Origin"}
        | {"Cookie": "__cf_bm=1"},
    ]
    with client_for(build(tmp_path)) as client:
        for headers in refused:
            response = client.get(PREFIX + "/status", headers=headers)
            assert detail_code(response) == "api_key_browser_denied", headers
        for headers in (page, {**page, "Cookie": "__cf_bm=1"}):
            response = client.get(PREFIX + "/status", headers=headers)
            if docs_on:
                assert response.status_code == 200, response.text
            else:
                assert detail_code(response) == "api_key_browser_denied"
        response = client.get(
            PREFIX + "/stack/switch", headers=page if docs_on else bearer(key)
        )
        assert detail_code(response) == "api_key_path_denied"


def test_docs_flag_needs_keys_on(auth_settings, tmp_path, monkeypatch):
    """With keys off the docs flag adds nothing; a proxied /openapi.json is as before."""
    monkeypatch.setenv("ASSISTANT_API_DOCS", "1")
    monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    monkeypatch.setenv(api_keys.ACCESS_ENV, "0")
    with client_for(build(tmp_path)) as client:
        before = client.get("/openapi.json", headers=TUNNEL)
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    with client_for(build(tmp_path)) as client:
        after = client.get("/openapi.json", headers=TUNNEL)
    assert (before.status_code, before.content) == (after.status_code, after.content)
    assert "AevraKey" not in after.text


@pytest.mark.parametrize(
    "path", ["/", "/docs", "/openapi.json", "/healthz", "/api/v1/harness/status"]
)
def test_with_keys_on_a_proxied_request_without_a_key_is_closed(
    auth_settings, tmp_path, monkeypatch, key_file, path
):
    """Even with the tailnet gate off, a public tunnel never reaches pages, docs or bearer routes."""
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    monkeypatch.setenv("ASSISTANT_API_DOCS", "1")
    monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    tunnel = {
        "Host": "abc-def.trycloudflare.com",
        "X-Forwarded-For": "203.0.113.9",
        "X-Forwarded-Proto": "https",
        "Cf-Connecting-Ip": "203.0.113.9",
    }
    with client_for(build(tmp_path)) as client:
        for extra in ({}, auth_settings["headers"][0]):
            response = client.get(path, headers={**tunnel, **extra})
            assert response.status_code == 403, (path, extra)
            assert detail_code(response) == "proxy_key_required"
        keyed = client.get(PREFIX + "/status", headers={**tunnel, **bearer(key)})
        assert keyed.status_code == 200
        assert client.get("/docs").status_code == 200


def test_a_refused_path_is_logged_under_the_key_id(
    auth_settings, tmp_path, monkeypatch, key_file, caplog
):
    caplog.set_level(logging.INFO)
    key, record = mint(key_file)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        client.get(PREFIX + "/stack/switch", headers=bearer(key))
    assert f"key_id={record.key_id} method=GET status=403" in caplog.text


def test_owner_bound_mcp_never_starts_for_a_key(
    auth_settings, tmp_path, monkeypatch, key_file
):
    """The agent turn of another principal never touches the owner's MCP registry."""
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    touched = []

    class OwnerBound:
        adapter = SimpleNamespace(owner=uuid4())

        def __getattr__(self, name):
            touched.append(name)
            raise AssertionError(name)

    client, _ = agent_client(tmp_path, monkeypatch, [answer("Chào bạn")])
    with client:
        service = client.app.state.product_harness
        service.mcp_registry = OwnerBound()
        chat = client.post(PREFIX + "/chat", headers=bearer(key), json=CHAT)
        assert touched == []
        # Shutdown closes the registry; this stand-in has nothing to close.
        service.mcp_registry = None
    assert chat.status_code == 200, chat.text


# --- the admin command and the preflight copy ----------------------------------------------------


def test_admin_refuses_bad_values(key_file):
    for values in (
        {"name": "Bad Name"},
        {"name": "x" * 65},
        {"rate": 0},
        {"rate": 601},
        {"concurrency": 9},
        {"expires_days": 0},
    ):
        name = values.pop("name", "ok-app")
        with pytest.raises(admin.KeyAdminError):
            admin.create(key_file, create_args(name=name, **values))
    assert not key_file.exists()
    with pytest.raises(admin.KeyAdminError, match="api_key_not_found"):
        admin.revoke(key_file, argparse.Namespace(id="0" * 12))


def test_admin_listing_never_shows_secrets(key_file, capsys):
    key, record = mint(key_file)
    listing = admin.listing(key_file, argparse.Namespace(keys_json=True))
    rows = json.loads(listing)
    assert rows[0]["id"] == record.key_id and rows[0]["state"] == "active"
    assert key not in listing and record.digest not in listing
    code = admin.keys_command(
        argparse.Namespace(action="list", file=key_file, keys_json=False)
    )
    assert code == 0
    assert record.key_id in capsys.readouterr().out


@pytest.mark.parametrize(
    "case",
    [
        "off",
        "bad-flag",
        "missing",
        "relative",
        "loose",
        "malformed",
        "valid",
        "empty",
        "docs-on",
        "bad-docs-flag",
        "bad-docs-flag-keys-off",
    ],
)
def test_preflight_mirrors_the_app_rules(case, key_file, tmp_path):
    """scripts/aevra_stack.py cannot import the app, so its copy of the rules must agree."""
    common = {api_keys.ACCESS_ENV: "1", api_keys.FILE_ENV: str(key_file)}
    if case == "off":
        common[api_keys.ACCESS_ENV] = "0"
    elif case == "bad-flag":
        common[api_keys.ACCESS_ENV] = "on"
    elif case == "relative":
        common[api_keys.FILE_ENV] = "keys.json"
    elif case in {"loose", "malformed", "valid"}:
        mint(key_file)
        if case == "loose":
            key_file.chmod(0o640)
        if case == "malformed":
            key_file.write_text('{"version": 2, "keys": []}')
            key_file.chmod(0o600)
    elif case == "empty":
        admin.write_records(key_file, ())
    elif case == "docs-on":
        mint(key_file)
        common[api_keys.DOCS_ENV] = "1"
    elif case == "bad-docs-flag":
        mint(key_file)
        common[api_keys.DOCS_ENV] = "yes"
    elif case == "bad-docs-flag-keys-off":
        common[api_keys.ACCESS_ENV] = "0"
        common[api_keys.DOCS_ENV] = "2"
    try:
        api_keys.load(common)
        api_keys.docs_requested(common)
        app_failed = False
    except RuntimeError:
        app_failed = True
    refusals = guard.api_key_refusals(common)
    assert app_failed == bool(refusals), (case, refusals)
    assert all(row.details["key"].startswith("ASSISTANT_API_KEYS") for row in refusals)
    assert guard.API_KEYS_KEY == api_keys.ACCESS_ENV
    assert guard.API_KEYS_FILE_KEY == api_keys.FILE_ENV
    assert guard.API_KEYS_DOCS_KEY == api_keys.DOCS_ENV


# --- the loopback web UI -----------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["0", "1"])
def test_the_loopback_ui_keeps_its_session_with_keys_on(
    auth_settings, tmp_path, monkeypatch, key_file, flag
):
    """The bootstrap session binds the auth file; the key store only judges proxied browsers."""
    auth = auth_settings["path"]
    data = json.loads(auth.read_text())
    auth.write_text(json.dumps({"principals": data["principals"][:1]}))
    mint(key_file)
    enable(monkeypatch, key_file, flag)
    monkeypatch.setenv("ASSISTANT_WEB_AUTO_SESSION", "1")
    ui = {"Origin": LOCAL, "X-Harness-UI": "1"}
    with client_for(build(tmp_path)) as client:
        assert client.get(PREFIX + "/status", headers=ui).status_code == 401
        assert client.post("/ui/session/bootstrap", headers=ui).status_code == 200
        assert client.get(PREFIX + "/status", headers=ui).status_code == 200
        chat = client.post(PREFIX + "/chat", headers=ui, json=CHAT)
        assert chat.status_code == 200
        # The same cookie through a tunnel or proxy is not a key session.
        proxied = {**ui, "X-Forwarded-For": "203.0.113.5"}
        assert client.get(PREFIX + "/status", headers=proxied).status_code != 200
        # Removing the owner from the auth file ends the session.
        auth.write_text(json.dumps({"principals": data["principals"][1:]}))
        gone = client.get(PREFIX + "/status", headers=ui)
        assert gone.status_code == 401
        assert detail_code(gone) == "ui_session_required"


# --- web search (appendix 6) ------------------------------------------------------------------

SEARCH = PREFIX + "/web/search"


@pytest.mark.parametrize("through", [{}, TUNNEL])
def test_a_key_searches_the_web_without_a_model_call(
    auth_settings, tmp_path, monkeypatch, key_file, caplog, through
):
    caplog.set_level(logging.INFO)
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    service = search_service()
    with client_for(build(tmp_path)) as client:
        client.app.state.web_search_service = service
        response = client.post(
            SEARCH,
            headers={**bearer(key), **through},
            json={"query": "  Atlas   PRIVATE-QUERY "},
        )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "query": "Atlas PRIVATE-QUERY",
        "count": 1,
        "results": [
            {
                "title": "Atlas release",
                "url": "https://example.org/atlas",
                "snippet": hit().snippet,
            }
        ],
    }
    assert response.headers["cache-control"] == "private, no-store"
    assert service.pipeline.inference.calls == []
    assert "PRIVATE-QUERY" not in caplog.text and key not in caplog.text


def test_a_web_search_without_results_is_an_empty_list(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        client.app.state.web_search_service = search_service(SearchBatch("fixture", ()))
        response = client.post(SEARCH, headers=bearer(key), json={"query": "atlas"})
    assert response.status_code == 200
    assert response.json() == {"query": "atlas", "count": 0, "results": []}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({}, "web_search_request_invalid"),
        ({"query": ""}, "web_search_request_invalid"),
        ({"query": 7}, "web_search_request_invalid"),
        ({"query": "x" * 513}, "web_search_request_invalid"),
        ({"query": "SECRET", "engine": "bing"}, "web_search_request_invalid"),
        ({"query": "ắ" * 200}, "web_search_query_invalid"),
        ({"query": "   "}, "web_search_query_invalid"),
        ({"query": "a\nb"}, "web_search_query_invalid"),
        ({"query": "!bing atlas"}, "web_search_selector_forbidden"),
    ],
)
def test_a_bad_web_search_is_refused_without_a_provider_call(
    auth_settings, tmp_path, monkeypatch, key_file, body, code
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    service = search_service()
    with client_for(build(tmp_path)) as client:
        client.app.state.web_search_service = service
        response = client.post(SEARCH, headers=bearer(key), json=body)
    assert response.status_code == 422 and detail_code(response) == code
    assert "SECRET" not in response.text
    assert service.pipeline.provider.calls == []


def test_web_search_quota_is_per_key_and_answers_retry_after(
    auth_settings, tmp_path, monkeypatch, key_file
):
    first, _ = mint(key_file, name="first-app")
    second, _ = mint(key_file, name="second-app")
    enable(monkeypatch, key_file)
    with client_for(build(tmp_path)) as client:
        client.app.state.web_search_service = search_service()

        def search(key):
            return client.post(SEARCH, headers=bearer(key), json={"query": "atlas"})

        assert [search(first).status_code for _ in range(4)] == [200] * 4
        refused = search(first)
        assert refused.status_code == 429
        assert detail_code(refused) == "web_search_rate_limited"
        assert 1 <= int(refused.headers["retry-after"]) <= 60
        assert search(second).status_code == 200


def test_web_search_reports_a_failed_or_missing_provider(
    auth_settings, tmp_path, monkeypatch, key_file
):
    key, _ = mint(key_file)
    enable(monkeypatch, key_file)
    service = search_service()
    service.pipeline.provider.error = RuntimeError("private-upstream")
    with client_for(build(tmp_path)) as client:
        client.app.state.web_search_service = service
        failed = client.post(SEARCH, headers=bearer(key), json={"query": "atlas"})
        client.app.state.web_search_service = None
        missing = client.post(SEARCH, headers=bearer(key), json={"query": "atlas"})
        assert (
            client.post(SEARCH, headers=TUNNEL, json={"query": "a"}).status_code == 403
        )
        assert client.get(SEARCH, headers=bearer(key)).status_code == 403
    assert failed.status_code == 503 and "private-upstream" not in failed.text
    assert detail_code(failed) == "web_search_provider_unavailable"
    assert missing.status_code == 503
    assert detail_code(missing) == "web_search_unavailable"
