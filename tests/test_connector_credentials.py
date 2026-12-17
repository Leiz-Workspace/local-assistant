"""Vault KV client and per-owner connector credential store (ADR-213 section 15, P8 8.3a).

Every test talks to an in-process httpx.MockTransport; no real Vault, file of the owner or network
is touched. All secret-looking values are planted fakes prefixed with SECRET-.
"""

import asyncio
import builtins
import gzip
import importlib
import io
import json
import logging
import os
import pathlib
import pickle
import re
import ssl
import sys
import traceback
from uuid import UUID

import httpx
import pytest

from src.application.ports.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentials,
    ConnectorStatus,
)
from src.infrastructure import connector_credentials as store_module
from src.infrastructure import vault_kv as kv_module
from src.infrastructure.connector_credentials import (
    VaultConnectorCredentialStore,
    owner_path,
)
from src.infrastructure.vault_kv import (
    MAX_RESPONSE_BYTES,
    AppRoleCredentials,
    KvRecord,
    VaultKv,
    VaultToken,
    read_approle_file,
)

ROLE_ID = "SECRET-ROLE-ID-0001"
SECRET_ID = "SECRET-SECRET-ID-0002"
TOKEN = "SECRET-TOKEN-0003"
REFRESH = "SECRET-REFRESH-0004"
CLIENT_SECRET = "SECRET-CLIENT-SECRET-0005"
CLIENT_ID = "SECRET-CLIENT-ID-0006"
ROOT_TOKEN = "SECRET-ROOT-TOKEN-0007"
OWNER = UUID("3f2b8c4e-1d5a-4c7b-9e0f-a1b2c3d4e5f6")
ADDRESS = "https://127.0.0.1:8200"
LOGIN = "/v1/auth/approle/login"
REVOKE = "/v1/auth/token/revoke-self"
LOOKUP = "/v1/auth/token/lookup-self"
DATA = f"/v1/secret/data/aevra/connector/google/{OWNER}"
META = f"/v1/secret/metadata/aevra/connector/google/{OWNER}"
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/presentations",
    "https://www.googleapis.com/auth/calendar",
    "https://mail.google.com/",
]
RECORD = {
    "schema": 1,
    "refresh_token": REFRESH,
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
    "granted_scopes": SCOPES,
    "obtained_at": "2026-12-17T08:00:00+00:00",
}
POLICY = pathlib.Path(__file__).resolve().parents[1] / (
    "docs/ops/vault/aevra-connector-google.hcl"
)


def reply(status, document=None, **headers):
    """Build a JSON reply like Vault's."""
    if document is None:
        return httpx.Response(status, headers=headers)
    return httpx.Response(status, json=document, headers=headers)


def record_reply(data=None, *, version=3, deletion_time="", destroyed=False):
    """Build a KV v2 data read reply."""
    return reply(
        200,
        {
            "data": {
                "data": RECORD if data is None else data,
                "metadata": {
                    "version": version,
                    "created_time": "2026-12-17T08:00:00Z",
                    "deletion_time": deletion_time,
                    "destroyed": destroyed,
                },
            }
        },
    )


def metadata_reply(current=3, deletion_time=""):
    """Build a KV v2 metadata reply."""
    return reply(
        200,
        {
            "data": {
                "current_version": current,
                "created_time": "2026-12-01T00:00:00Z",
                "updated_time": "2026-12-17T08:00:00Z",
                "custom_metadata": None,
                "versions": {
                    str(current): {
                        "created_time": "2026-12-17T08:00:00Z",
                        "deletion_time": deletion_time,
                        "destroyed": False,
                    }
                },
            }
        },
    )


def login_reply(policies=("aevra-connector-google",), token_policies=None):
    """Build an AppRole login reply."""
    policies = list(policies)
    return reply(
        200,
        {
            "auth": {
                "client_token": TOKEN,
                "accessor": "accessor-not-secret",
                "policies": policies,
                "token_policies": policies
                if token_policies is None
                else token_policies,
                "lease_duration": 300,
                "renewable": True,
            }
        },
    )


class FakeVault:
    """Record every request and answer from a route table."""

    def __init__(self):
        self.calls = []
        self.routes = {
            ("POST", LOGIN): login_reply,
            ("POST", REVOKE): lambda: reply(204),
            ("GET", DATA): record_reply,
            ("POST", DATA): lambda: reply(200, {"data": {"version": 4}}),
            ("GET", META): metadata_reply,
            ("DELETE", META): lambda: reply(204),
            ("GET", LOOKUP): lambda: reply(
                200, {"data": {"policies": ["aevra-connector-google"], "ttl": 290}}
            ),
        }

    def set(self, method, path, value):
        """Replace one route with a response, an exception or a callable."""
        self.routes[(method, path)] = value if callable(value) else (lambda: value)

    async def handler(self, request):
        """Serve one request."""
        body = request.content
        self.calls.append(
            {
                "method": request.method,
                "path": request.url.path,
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": json.loads(body) if body else None,
            }
        )
        route = self.routes.get((request.method, request.url.path))
        if route is None:
            return reply(404, {"errors": []})
        result = route()
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
        if hasattr(result, "_content"):
            # A Response built from bytes is pre-read; serve it as an unread wire stream.
            return httpx.Response(
                result.status_code,
                headers=result.headers,
                stream=httpx.ByteStream(result.content),
            )
        return result

    def sequence(self):
        """Return the (method, path) sequence seen."""
        return [(call["method"], call["path"]) for call in self.calls]


def write_approle(directory, document=None, mode=0o600, name="approle.json"):
    """Write an AppRole file with the given mode."""
    path = directory / name
    content = json.dumps(
        {"role_id": ROLE_ID, "secret_id": SECRET_ID} if document is None else document
    )
    path.write_text(content)
    os.chmod(path, mode)
    return path


def make_store(vault, approle):
    """Build a store whose Vault client uses the fake transport."""
    kv = VaultKv(
        ADDRESS, "/nonexistent/ca.crt", transport=httpx.MockTransport(vault.handler)
    )
    return VaultConnectorCredentialStore(str(approle), kv)


def credentials():
    """Return a valid planted record."""
    return ConnectorCredentials(
        refresh_token=REFRESH,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        granted_scopes=tuple(SCOPES),
        obtained_at="2026-12-17T08:00:00+00:00",
    )


def assert_token_headers(vault):
    """Login carries no token; every other request carries the AppRole token only in X-Vault-Token."""
    for call in vault.calls:
        headers = call["headers"]
        assert "authorization" not in headers
        assert TOKEN not in call["url"]
        if call["path"] == LOGIN:
            assert "x-vault-token" not in headers
            assert call["body"] == {"role_id": ROLE_ID, "secret_id": SECRET_ID}
        else:
            assert headers["x-vault-token"] == TOKEN
            assert call["body"] is None or TOKEN not in json.dumps(call["body"])


@pytest.fixture
def approle(tmp_path):
    return write_approle(tmp_path)


@pytest.mark.asyncio
async def test_load_sequence_and_token_headers(approle):
    vault = FakeVault()
    loaded = await make_store(vault, approle).load(OWNER)
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]
    assert_token_headers(vault)
    assert loaded == credentials()
    assert vault.calls[0]["url"] == ADDRESS + LOGIN


@pytest.mark.asyncio
async def test_save_sequence_sends_cas_and_returns_version(approle):
    vault = FakeVault()
    version = await make_store(vault, approle).save(
        OWNER, credentials(), expected_version=3
    )
    assert version == 4
    assert vault.sequence() == [("POST", LOGIN), ("POST", DATA), ("POST", REVOKE)]
    assert vault.calls[1]["body"] == {"options": {"cas": 3}, "data": RECORD}
    assert_token_headers(vault)


@pytest.mark.asyncio
async def test_save_zero_creates_only(approle):
    vault = FakeVault()
    await make_store(vault, approle).save(OWNER, credentials(), expected_version=0)
    assert vault.calls[1]["body"]["options"] == {"cas": 0}


@pytest.mark.asyncio
async def test_delete_sequence(approle):
    vault = FakeVault()
    assert await make_store(vault, approle).delete(OWNER) is None
    assert vault.sequence() == [("POST", LOGIN), ("DELETE", META), ("POST", REVOKE)]
    assert_token_headers(vault)


@pytest.mark.asyncio
async def test_status_sequence_returns_metadata_only(approle):
    vault = FakeVault()
    status = await make_store(vault, approle).status(OWNER)
    assert status == ConnectorStatus(True, 3, "2026-12-17T08:00:00Z")
    assert vault.sequence() == [("POST", LOGIN), ("GET", META), ("POST", REVOKE)]
    assert_token_headers(vault)


@pytest.mark.asyncio
async def test_status_absent_and_deleted(approle):
    vault = FakeVault()
    vault.set("GET", META, reply(404, {"errors": []}))
    assert await make_store(vault, approle).status(OWNER) == ConnectorStatus(
        False, 0, None
    )
    assert vault.sequence()[-1] == ("POST", REVOKE)
    vault = FakeVault()
    vault.set("GET", META, metadata_reply(2, deletion_time="2026-12-17T09:00:00Z"))
    status = await make_store(vault, approle).status(OWNER)
    assert status == ConnectorStatus(False, 2, "2026-12-17T08:00:00Z")


@pytest.mark.asyncio
async def test_owner_path_uses_canonical_uuid_only(approle):
    assert owner_path("aevra/connector/google", str(OWNER).upper()) == (
        f"aevra/connector/google/{OWNER}"
    )
    vault = FakeVault()
    store = make_store(vault, approle)
    for bad in ("../../sys/policy/root", "", "x", 42, None, b"abc"):
        with pytest.raises(ValueError):
            await store.load(bad)
    assert vault.calls == []


@pytest.mark.parametrize(
    "response",
    [
        reply(500, {"errors": ["internal"]}),
        reply(503, {"errors": ["sealed"]}),
        reply(403, {"errors": ["permission denied"]}),
        reply(307, location="https://192.168.3.200:8200" + DATA),
        reply(200, None),
        httpx.Response(
            200, content=b"{not json", headers={"content-type": "application/json"}
        ),
        httpx.Response(
            200,
            content=b'{"data": {}, "data": {}}',
            headers={"content-type": "application/json"},
        ),
        httpx.Response(
            200, content=b'{"data": NaN}', headers={"content-type": "application/json"}
        ),
        httpx.Response(
            200, content=b"[]", headers={"content-type": "application/json"}
        ),
        httpx.Response(200, content=b"{}", headers={"content-type": "text/html"}),
        httpx.Response(
            200,
            content=gzip.compress(b"{}"),
            headers={"content-type": "application/json", "content-encoding": "gzip"},
        ),
        reply(200, {"data": "x"}),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.ConnectTimeout("slow"),
        ssl.SSLCertVerificationError("bad cert"),
    ],
)
@pytest.mark.asyncio
async def test_unavailable_outcomes_still_revoke(approle, response):
    vault = FakeVault()
    vault.set("GET", DATA, response)
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "vault_unavailable"
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]


@pytest.mark.parametrize(
    "response",
    [
        reply(404, {"errors": []}),
        record_reply(deletion_time="2026-12-17T09:00:00Z"),
        record_reply(destroyed=True),
    ],
)
@pytest.mark.asyncio
async def test_not_connected(approle, response):
    vault = FakeVault()
    vault.set("GET", DATA, response)
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "connector_not_connected"
    assert vault.sequence()[-1] == ("POST", REVOKE)


@pytest.mark.parametrize(
    "data",
    [
        {**RECORD, "extra": "x"},
        {key: value for key, value in RECORD.items() if key != "client_id"},
        {**RECORD, "schema": 2},
        {**RECORD, "schema": True},
        {**RECORD, "granted_scopes": "https://mail.google.com/"},
        {**RECORD, "granted_scopes": []},
        {**RECORD, "granted_scopes": [SCOPES[0], SCOPES[0]]},
        {**RECORD, "granted_scopes": [[SCOPES[0]]]},
        {**RECORD, "granted_scopes": [SCOPES[0], {"scope": SCOPES[1]}]},
        {**RECORD, "obtained_at": "2026-12-17T08:00:00"},
        {**RECORD, "obtained_at": "yesterday"},
        {**RECORD, "refresh_token": ""},
        {**RECORD, "refresh_token": "has space"},
        {**RECORD, "client_secret": 5},
    ],
)
@pytest.mark.asyncio
async def test_record_invalid(approle, data):
    vault = FakeVault()
    vault.set("GET", DATA, record_reply(data))
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "connector_record_invalid"
    assert vault.sequence()[-1] == ("POST", REVOKE)


@pytest.mark.asyncio
async def test_cas_conflict_maps_and_revokes(approle):
    vault = FakeVault()
    vault.set(
        "POST",
        DATA,
        reply(
            400,
            {
                "errors": [
                    "1 error occurred:\n\t* check-and-set parameter did not match "
                    "the current version\n\n"
                ]
            },
        ),
    )
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).save(OWNER, credentials(), expected_version=1)
    assert raised.value.code == "vault_cas_conflict"
    assert vault.sequence() == [("POST", LOGIN), ("POST", DATA), ("POST", REVOKE)]


@pytest.mark.asyncio
async def test_other_400_on_write_is_unavailable(approle):
    vault = FakeVault()
    vault.set("POST", DATA, reply(400, {"errors": ["no handler for route"]}))
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).save(OWNER, credentials(), expected_version=1)
    assert raised.value.code == "vault_unavailable"


@pytest.mark.asyncio
async def test_save_refuses_bad_inputs_before_network(approle):
    vault = FakeVault()
    store = make_store(vault, approle)
    for bad in (-1, True, 1.0, "1", None):
        with pytest.raises(ValueError):
            await store.save(OWNER, credentials(), expected_version=bad)
    with pytest.raises(ConnectorCredentialError) as raised:
        await store.save(OWNER, dict(RECORD), expected_version=0)
    assert raised.value.code == "connector_record_invalid"
    assert vault.calls == []


@pytest.mark.parametrize(
    ("policies", "token_policies", "identity_policies"),
    [
        (["root"], None, None),
        (["default"], ["root"], None),
        (["aevra-connector-google", "root"], None, None),
        (["aevra-connector-google"], None, ["root"]),
    ],
)
@pytest.mark.asyncio
async def test_root_token_refused_and_revoked(
    approle, policies, token_policies, identity_policies
):
    vault = FakeVault()
    response = login_reply(policies, token_policies)
    if identity_policies is not None:
        document = json.loads(response.content)
        document["auth"]["identity_policies"] = identity_policies
        response = reply(200, document)
    vault.set("POST", LOGIN, response)
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "vault_root_token_refused"
    assert vault.sequence() == [("POST", LOGIN), ("POST", REVOKE)]


@pytest.mark.asyncio
async def test_lookup_self_refuses_root_and_reports_policies():
    vault = FakeVault()
    kv = VaultKv(ADDRESS, "/nonexistent", transport=httpx.MockTransport(vault.handler))
    token = VaultToken(TOKEN, ["aevra-connector-google"])
    info = await kv.lookup_self(token)
    assert info.policies == ("aevra-connector-google",) and info.ttl == 290
    vault.set("GET", LOOKUP, reply(200, {"data": {"policies": ["root"], "ttl": 0}}))
    with pytest.raises(ConnectorCredentialError) as raised:
        await kv.lookup_self(token)
    assert raised.value.code == "vault_root_token_refused"
    vault.set(
        "GET",
        LOOKUP,
        reply(
            200,
            {
                "data": {
                    "policies": ["aevra-connector-google"],
                    "identity_policies": ["root"],
                    "ttl": 290,
                }
            },
        ),
    )
    with pytest.raises(ConnectorCredentialError) as raised:
        await kv.lookup_self(token)
    assert raised.value.code == "vault_root_token_refused"
    vault.set(
        "GET",
        LOOKUP,
        reply(
            200,
            {
                "data": {
                    "policies": ["aevra-connector-google"],
                    "identity_policies": ["group-reader"],
                    "ttl": 290,
                }
            },
        ),
    )
    info = await kv.lookup_self(token)
    assert info.policies == ("aevra-connector-google", "group-reader")
    assert all(call["headers"]["x-vault-token"] == TOKEN for call in vault.calls)


@pytest.mark.parametrize(
    "data",
    [
        {"policies": ["p"], "ttl": "290"},
        {"policies": ["p"], "ttl": 1.5},
        {"policies": ["p"], "ttl": None},
        {"policies": "p", "ttl": 290},
        {"policies": None, "ttl": 290},
        {"policies": ["p"], "identity_policies": "root", "ttl": 290},
        "x",
    ],
)
@pytest.mark.asyncio
async def test_lookup_self_malformed_reply(data):
    vault = FakeVault()
    vault.set("GET", LOOKUP, reply(200, {"data": data}))
    kv = VaultKv(ADDRESS, "/nonexistent", transport=httpx.MockTransport(vault.handler))
    with pytest.raises(ConnectorCredentialError) as raised:
        await kv.lookup_self(VaultToken(TOKEN, []))
    assert raised.value.code == "vault_unavailable"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "vault_config_invalid"),
        (403, "vault_unavailable"),
        (503, "vault_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_login_failures_never_reach_kv(approle, status, code):
    vault = FakeVault()
    vault.set("POST", LOGIN, reply(status, {"errors": ["invalid role or secret ID"]}))
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == code
    assert vault.sequence() == [("POST", LOGIN)]


@pytest.mark.parametrize(
    "auth",
    [
        {"client_token": ""},
        {"client_token": "has space"},
        {"client_token": 5},
        {},
    ],
)
@pytest.mark.asyncio
async def test_malformed_login_reply_without_token(approle, auth):
    vault = FakeVault()
    vault.set("POST", LOGIN, reply(200, {"auth": auth}))
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "vault_unavailable"
    assert vault.sequence() == [("POST", LOGIN)]


@pytest.mark.parametrize(
    "auth",
    [
        {"client_token": TOKEN, "policies": "root"},
        {"client_token": TOKEN, "policies": [1]},
        {"client_token": TOKEN, "policies": None},
        {"client_token": TOKEN, "token_policies": None},
        {"client_token": TOKEN, "token_policies": ["p", ["root"]]},
        {"client_token": TOKEN, "identity_policies": "root"},
        {"client_token": TOKEN, "identity_policies": [None]},
    ],
)
@pytest.mark.asyncio
async def test_malformed_login_policies_revoke_the_issued_token(approle, auth):
    vault = FakeVault()
    vault.set("POST", LOGIN, reply(200, {"auth": auth}))
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "vault_unavailable"
    assert vault.sequence() == [("POST", LOGIN), ("POST", REVOKE)]
    assert vault.calls[1]["headers"]["x-vault-token"] == TOKEN


@pytest.mark.parametrize(
    "auth",
    [
        {"client_token": TOKEN, "policies": ["aevra-connector-google"]},
        {
            "client_token": TOKEN,
            "policies": ["aevra-connector-google"],
            "identity_policies": None,
        },
        {
            "client_token": TOKEN,
            "policies": ["aevra-connector-google"],
            "identity_policies": [],
        },
    ],
)
@pytest.mark.asyncio
async def test_login_accepts_absent_or_null_identity_policies(approle, auth):
    vault = FakeVault()
    vault.set("POST", LOGIN, reply(200, {"auth": auth}))
    assert await make_store(vault, approle).load(OWNER) == credentials()
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]


@pytest.mark.asyncio
async def test_revoke_failure_does_not_mask_result(approle, caplog):
    caplog.set_level(logging.DEBUG)
    vault = FakeVault()
    vault.set("POST", REVOKE, reply(503, {"errors": []}))
    assert await make_store(vault, approle).load(OWNER) == credentials()
    assert "connector_vault_revoke_failed stage=load" in caplog.text


@pytest.mark.asyncio
async def test_proxy_environment_is_ignored(approle, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/other-ca.pem")
    seen = []
    real = httpx.AsyncClient

    class Spy(real):
        def __init__(self, *args, **kwargs):
            seen.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    vault = FakeVault()
    assert await make_store(vault, approle).load(OWNER) == credentials()
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]
    assert len(seen) == 3
    for kwargs in seen:
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        timeout = kwargs["timeout"]
        assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (
            2,
            5,
            5,
            5,
        )


@pytest.mark.asyncio
async def test_never_reads_root_token_sources(approle, tmp_path, monkeypatch):
    planted = tmp_path / "vault-init.json"
    planted.write_text(json.dumps({"root_token": ROOT_TOKEN}))
    monkeypatch.setenv("VAULT_TOKEN", ROOT_TOKEN)
    monkeypatch.setenv("VAULT_INIT_FILE", str(planted))
    monkeypatch.setenv("VAULT_ADDR", "https://10.0.0.1:8200")

    def guard(name):
        text = os.fsdecode(name) if not isinstance(name, int) else ""
        if "vault-init" in text:
            raise AssertionError("root token source opened")

    real_open = builtins.open
    real_os_open = os.open
    real_read_text = pathlib.Path.read_text
    real_read_bytes = pathlib.Path.read_bytes
    real_path_open = pathlib.Path.open

    def fake_open(file, *args, **kwargs):
        guard(file)
        return real_open(file, *args, **kwargs)

    def fake_os_open(path, *args, **kwargs):
        guard(path)
        return real_os_open(path, *args, **kwargs)

    def fake_read_text(self, *args, **kwargs):
        guard(self)
        return real_read_text(self, *args, **kwargs)

    def fake_read_bytes(self, *args, **kwargs):
        guard(self)
        return real_read_bytes(self, *args, **kwargs)

    def fake_path_open(self, *args, **kwargs):
        guard(self)
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(io, "open", fake_open)
    monkeypatch.setattr(os, "open", fake_os_open)
    monkeypatch.setattr(pathlib.Path, "read_text", fake_read_text)
    monkeypatch.setattr(pathlib.Path, "read_bytes", fake_read_bytes)
    monkeypatch.setattr(pathlib.Path, "open", fake_path_open)
    vault = FakeVault()
    store = make_store(vault, approle)
    await store.load(OWNER)
    await store.save(OWNER, credentials(), expected_version=3)
    await store.status(OWNER)
    await store.delete(OWNER)
    assert len(vault.calls) == 12
    for call in vault.calls:
        assert call["url"].startswith(ADDRESS + "/v1/")
        assert ROOT_TOKEN not in json.dumps(call)
        assert call["headers"].get("x-vault-token") in (None, TOKEN)


def test_sources_never_reference_root_token_paths():
    forbidden = (
        "VAULT_TOKEN",
        "VAULT_INIT_FILE",
        "vault-init",
        "vault_init",
        "vault_static_secret",
        "os.environ",
        "getenv",
        "sys.path",
        "import sys",
        "root_token",
    )
    for module in (kv_module, store_module):
        source = pathlib.Path(module.__file__).read_text()
        for word in forbidden:
            assert not re.search(r"\b" + re.escape(word) + r"\b", source), word


@pytest.mark.asyncio
async def test_sys_path_unchanged(approle):
    before = list(sys.path)
    # Reload rebinds module globals to new class objects; restore the originals afterwards so later
    # tests' identity checks (type(token) is VaultToken) keep matching the names imported above.
    saved = [(module, dict(vars(module))) for module in (kv_module, store_module)]
    try:
        importlib.reload(kv_module)
        importlib.reload(store_module)
        vault = FakeVault()
        kv = kv_module.VaultKv(
            ADDRESS, "/nonexistent", transport=httpx.MockTransport(vault.handler)
        )
        store = store_module.VaultConnectorCredentialStore(str(approle), kv)
        await store.load(OWNER)
        await store.status(OWNER)
        assert sys.path == before
    finally:
        for module, namespace in saved:
            vars(module).clear()
            vars(module).update(namespace)


@pytest.mark.asyncio
async def test_secrets_never_logged_or_shown(approle, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    errors = []
    vault = FakeVault()
    store = make_store(vault, approle)
    loaded = await store.load(OWNER)
    await store.save(OWNER, loaded, expected_version=3)
    await store.status(OWNER)
    await store.delete(OWNER)
    for method, path, response in (
        ("GET", DATA, reply(503, {"errors": [TOKEN, REFRESH]})),
        ("GET", DATA, record_reply({**RECORD, "extra": REFRESH})),
        ("GET", DATA, httpx.ConnectError(f"refused {TOKEN}")),
        (
            "POST",
            DATA,
            reply(400, {"errors": [f"check-and-set parameter did not match {TOKEN}"]}),
        ),
        ("POST", LOGIN, reply(400, {"errors": [SECRET_ID]})),
        ("POST", LOGIN, login_reply(["root"])),
    ):
        vault = FakeVault()
        vault.set(method, path, response)
        with pytest.raises(ConnectorCredentialError) as raised:
            if method == "POST" and path == DATA:
                await make_store(vault, approle).save(OWNER, loaded, expected_version=1)
            else:
                await make_store(vault, approle).load(OWNER)
        errors.append(raised.value)
    bad_file = write_approle(
        tmp_path, {"role_id": ROLE_ID, "secret_id": 5}, name="bad.json"
    )
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(bad_file))
    errors.append(raised.value)
    shown = [caplog.text]
    for error in errors:
        assert list(walk_chain(error)) == [error], error
        shown += [str(error), repr(error), "".join(traceback.format_exception(error))]
    token = VaultToken(TOKEN, ["p"])
    shown += [
        repr(loaded),
        str(loaded),
        f"{loaded}",
        repr(token),
        str(token),
        repr(AppRoleCredentials(ROLE_ID, SECRET_ID)),
        str(read_approle_file(str(approle))),
        repr(KvRecord(dict(RECORD), 1)),
    ]
    for text in shown:
        assert "SECRET-" not in text, text
    assert {error.code for error in errors} == {
        "vault_unavailable",
        "connector_record_invalid",
        "vault_cas_conflict",
        "vault_config_invalid",
        "vault_root_token_refused",
    }
    with pytest.raises(TypeError):
        pickle.dumps(token)


@pytest.mark.asyncio
async def test_cancel_during_operation_still_revokes(approle):
    vault = FakeVault()
    entered = asyncio.Event()

    async def hang():
        entered.set()
        await asyncio.Event().wait()

    vault.set("GET", DATA, hang)
    task = asyncio.create_task(make_store(vault, approle).load(OWNER))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]


@pytest.mark.asyncio
async def test_repeated_cancel_during_revoke_still_revokes(approle):
    vault = FakeVault()
    entered = asyncio.Event()
    revoke_entered = asyncio.Event()
    release = asyncio.Event()

    async def hang():
        entered.set()
        await asyncio.Event().wait()

    completed = []

    async def slow_revoke():
        revoke_entered.set()
        await release.wait()
        completed.append(True)
        return reply(204)

    vault.set("GET", DATA, hang)
    vault.set("POST", REVOKE, slow_revoke)
    task = asyncio.create_task(make_store(vault, approle).load(OWNER))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    await asyncio.wait_for(revoke_entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    for _ in range(50):
        if store_module._background:
            await asyncio.sleep(0.01)
    assert not store_module._background
    assert completed == [True]
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]


@pytest.mark.asyncio
async def test_cancel_during_login_revokes_issued_token(approle):
    vault = FakeVault()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_login():
        entered.set()
        await release.wait()
        return login_reply()

    vault.set("POST", LOGIN, slow_login)
    task = asyncio.create_task(make_store(vault, approle).load(OWNER))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The pending login task is strongly held until it completes and its token is revoked.
    pending = [item for item in store_module._background if not item.done()]
    assert len(pending) == 1
    release.set()
    for _ in range(100):
        if len(vault.calls) < 2 or store_module._background:
            await asyncio.sleep(0.01)
    assert vault.sequence() == [("POST", LOGIN), ("POST", REVOKE)]
    assert vault.calls[1]["headers"]["x-vault-token"] == TOKEN


def padded_record(size):
    """Return a JSON record reply body of exactly size bytes."""
    body = json.dumps(
        {
            "data": {
                "data": RECORD,
                "metadata": {"version": 3, "deletion_time": "", "destroyed": False},
            }
        }
    ).encode()
    return body + b" " * (size - len(body))


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.asyncio
async def test_response_cap_boundary(approle, streamed):
    def build(size):
        body = padded_record(size)
        if not streamed:
            return httpx.Response(
                200, content=body, headers={"content-type": "application/json"}
            )

        async def chunks():
            for start in range(0, len(body), 4096):
                yield body[start : start + 4096]

        return httpx.Response(
            200, content=chunks(), headers={"content-type": "application/json"}
        )

    vault = FakeVault()
    vault.set("GET", DATA, lambda: build(MAX_RESPONSE_BYTES))
    assert await make_store(vault, approle).load(OWNER) == credentials()
    vault = FakeVault()
    vault.set("GET", DATA, lambda: build(MAX_RESPONSE_BYTES + 1))
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "vault_unavailable"
    assert vault.sequence()[-1] == ("POST", REVOKE)


@pytest.mark.parametrize(
    "length",
    [str(MAX_RESPONSE_BYTES + 1), "70000", "+5", "-1", "1_0", " 10", "1e3"],
)
@pytest.mark.asyncio
async def test_content_length_precheck_refuses_before_reading(approle, length):
    # The body itself is a small valid record, so only the header check can refuse it.
    body = padded_record(0)
    consumed = []

    async def chunks():
        consumed.append(True)
        yield body

    vault = FakeVault()
    vault.set(
        "GET",
        DATA,
        lambda: httpx.Response(
            200,
            content=chunks(),
            headers={"content-type": "application/json", "content-length": length},
        ),
    )
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "vault_unavailable"
    assert consumed == []
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]


@pytest.mark.asyncio
async def test_content_length_at_cap_is_accepted(approle):
    body = padded_record(0)
    vault = FakeVault()
    vault.set(
        "GET",
        DATA,
        lambda: httpx.Response(
            200,
            content=body,
            headers={
                "content-type": "application/json",
                "content-length": str(MAX_RESPONSE_BYTES),
            },
        ),
    )
    assert await make_store(vault, approle).load(OWNER) == credentials()


@pytest.mark.asyncio
async def test_overall_request_limit_bounds_a_slow_drip(approle, monkeypatch):
    monkeypatch.setattr(kv_module, "REQUEST_SECONDS", 0.2)

    async def drip():
        yield b"{"
        await asyncio.Event().wait()

    vault = FakeVault()
    vault.set(
        "GET",
        DATA,
        lambda: httpx.Response(
            200, content=drip(), headers={"content-type": "application/json"}
        ),
    )
    with pytest.raises(ConnectorCredentialError) as raised:
        await asyncio.wait_for(make_store(vault, approle).load(OWNER), 5)
    assert raised.value.code == "vault_unavailable"
    assert raised.value.__context__ is None
    assert vault.sequence() == [("POST", LOGIN), ("GET", DATA), ("POST", REVOKE)]


@pytest.mark.parametrize("mode", [0o640, 0o400, 0o644, 0o700, 0o660, 0o4600])
def test_approle_file_mode_must_be_0600(tmp_path, mode):
    path = write_approle(tmp_path, mode=mode)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(path))
    assert raised.value.code == "vault_config_invalid"


def test_approle_file_accepts_exact_shape(tmp_path):
    path = write_approle(tmp_path)
    role = read_approle_file(path)
    assert (role.role_id, role.secret_id) == (ROLE_ID, SECRET_ID)


def test_approle_file_size_boundary(tmp_path):
    base = json.dumps({"role_id": ROLE_ID, "secret_id": SECRET_ID})
    exact = tmp_path / "exact.json"
    exact.write_text(base + " " * (2048 - len(base)))
    os.chmod(exact, 0o600)
    assert read_approle_file(str(exact)).role_id == ROLE_ID
    over = tmp_path / "over.json"
    over.write_text(base + " " * (2049 - len(base)))
    os.chmod(over, 0o600)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(over))
    assert raised.value.code == "vault_config_invalid"


def test_approle_file_symlink_hardlink_directory_fifo_refused(tmp_path):
    target = write_approle(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(target)
    hard = tmp_path / "hard.json"
    os.link(write_approle(tmp_path, name="other.json"), hard)
    directory = tmp_path / "dir"
    directory.mkdir(mode=0o700)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo, 0o600)
    for path in (link, hard, directory, fifo, tmp_path / "missing.json"):
        with pytest.raises(ConnectorCredentialError) as raised:
            read_approle_file(str(path))
        assert raised.value.code == "vault_config_invalid"


def test_approle_file_other_owner_refused(tmp_path, monkeypatch):
    path = write_approle(tmp_path)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(path))
    assert raised.value.code == "vault_config_invalid"


@pytest.mark.parametrize(
    "content",
    [
        {"role_id": ROLE_ID},
        {"role_id": ROLE_ID, "secret_id": SECRET_ID, "token": "x"},
        {"role_id": ROLE_ID, "secret_id": 5},
        {"role_id": "", "secret_id": SECRET_ID},
        {"role_id": "has space", "secret_id": SECRET_ID},
        [ROLE_ID, SECRET_ID],
    ],
)
def test_approle_file_shape_refused(tmp_path, content):
    path = write_approle(tmp_path, content)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(path))
    assert raised.value.code == "vault_config_invalid"


@pytest.mark.parametrize(
    "raw",
    [
        b'{"role_id": "a", "role_id": "b", "secret_id": "c"}',
        b"\xff\xfe",
        b"",
        b'{"role_id": "a", "secret_id": NaN}',
    ],
)
def test_approle_file_strict_json(tmp_path, raw):
    path = tmp_path / "raw.json"
    path.write_bytes(raw)
    os.chmod(path, 0o600)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(path))
    assert raised.value.code == "vault_config_invalid"


def test_approle_file_relative_path_refused(tmp_path, monkeypatch):
    write_approle(tmp_path)
    monkeypatch.chdir(tmp_path)
    for path in ("approle.json", b"/x", None, 3):
        with pytest.raises(ConnectorCredentialError) as raised:
            read_approle_file(path)
        assert raised.value.code == "vault_config_invalid"


@pytest.mark.asyncio
async def test_bad_approle_file_makes_no_request(tmp_path):
    path = write_approle(tmp_path, mode=0o640)
    vault = FakeVault()
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, path).load(OWNER)
    assert raised.value.code == "vault_config_invalid"
    assert vault.calls == []


@pytest.mark.parametrize(
    "address",
    [
        "http://127.0.0.1:8200",
        "https://user:pw@127.0.0.1:8200",
        "https://127.0.0.1:8200/v1",
        "https://127.0.0.1:8200?x=1",
        "https://127.0.0.1:8200#f",
        "https://127.0.0.1:99999",
        "https://",
        "127.0.0.1:8200",
        "https://127.0.0.1:8200 ",
        None,
    ],
)
def test_address_must_be_https_origin(address):
    with pytest.raises(ConnectorCredentialError) as raised:
        VaultKv(address, "/x")
    assert raised.value.code == "vault_config_invalid"


def test_address_normalized():
    for address in ("https://127.0.0.1:8200", "https://127.0.0.1:8200/"):
        assert VaultKv(address, "/x")._origin == ADDRESS
    assert VaultKv("https://[::1]:8200", "/x")._origin == "https://[::1]:8200"


def test_ssl_context_trusts_only_the_ca_file(tmp_path):
    import certifi

    cafile = certifi.where()
    context = VaultKv(ADDRESS, cafile).ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
    expected = pathlib.Path(cafile).read_text().count("BEGIN CERTIFICATE")
    assert context.cert_store_stats()["x509_ca"] == expected
    with pytest.raises(ConnectorCredentialError) as raised:
        VaultKv(ADDRESS, tmp_path / "missing.crt").ssl_context()
    assert raised.value.code == "vault_config_invalid"
    garbage = tmp_path / "garbage.crt"
    garbage.write_text("not a certificate")
    with pytest.raises(ConnectorCredentialError):
        VaultKv(ADDRESS, garbage).ssl_context()


@pytest.mark.asyncio
async def test_kv_paths_are_validated_before_network():
    vault = FakeVault()
    kv = VaultKv(ADDRESS, "/x", transport=httpx.MockTransport(vault.handler))
    token = VaultToken(TOKEN, [])
    for mount, path in (
        ("secret", "../sys/policy"),
        ("secret", "a//b"),
        ("secret", "a/./b"),
        ("secret", "a?b"),
        ("secret", ""),
        ("Secret", "a"),
        ("sys/", "a"),
    ):
        with pytest.raises(ConnectorCredentialError) as raised:
            await kv.read(token, mount, path)
        assert raised.value.code == "vault_config_invalid"
    with pytest.raises(ConnectorCredentialError):
        await kv.read("raw-string-token", "secret", "a")
    assert vault.calls == []


@pytest.mark.parametrize(
    ("mount", "prefix"),
    [
        ("Secret", "aevra/connector/google"),
        ("secret", "../x"),
        ("secret", "a//b"),
        ("secret", ""),
    ],
)
def test_store_configuration_validated(mount, prefix):
    with pytest.raises(ConnectorCredentialError) as raised:
        VaultConnectorCredentialStore("/x", object(), mount=mount, prefix=prefix)
    assert raised.value.code == "vault_config_invalid"


def test_error_codes_are_finite():
    assert ConnectorCredentialError("something_else").code == "vault_unavailable"
    assert ConnectorCredentialError(None).code == "vault_unavailable"
    assert str(ConnectorCredentialError("vault_cas_conflict")) == "vault_cas_conflict"


def test_policy_draft_grants_exactly_the_connector_paths():
    text = POLICY.read_text()
    assert text.lstrip().startswith("# DRAFT")
    blocks = dict(
        re.findall(r'path "([^"]+)" \{\s*capabilities = \[([^\]]*)\]\s*\}', text)
    )
    parsed = {
        path: sorted(item.strip().strip('"') for item in caps.split(","))
        for path, caps in blocks.items()
    }
    assert parsed == {
        "secret/data/aevra/connector/google/*": ["create", "read", "update"],
        "secret/metadata/aevra/connector/google/*": ["delete", "read"],
        "auth/token/lookup-self": ["read"],
        "auth/token/renew-self": ["update"],
        "auth/token/revoke-self": ["update"],
    }
    assert text.count('path "') == 5
    assert "list" not in re.sub(r"#.*", "", text)


@pytest.mark.parametrize(
    "response",
    [
        reply(403, {"errors": ["permission denied"]}),
        reply(503, {"errors": ["Vault is sealed"]}),
        reply(500, {"errors": []}),
        reply(200, {"data": "x"}),
        reply(200, {"data": {"current_version": "3", "versions": {}}}),
        reply(200, {"data": {"current_version": -1, "versions": {}}}),
        reply(200, {"data": {"current_version": 3, "versions": []}}),
        reply(200, {"data": {"current_version": 3, "versions": {}, "updated_time": 5}}),
        httpx.ConnectError("refused"),
    ],
)
@pytest.mark.asyncio
async def test_status_propagates_every_error_but_not_found(approle, response):
    vault = FakeVault()
    vault.set("GET", META, response)
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).status(OWNER)
    assert raised.value.code == "vault_unavailable"
    assert vault.sequence() == [("POST", LOGIN), ("GET", META), ("POST", REVOKE)]


@pytest.mark.parametrize(
    "entry",
    [
        {"deletion_time": "", "destroyed": True},
        {"deletion_time": "2026-12-17T09:00:00Z", "destroyed": False},
        None,
    ],
)
@pytest.mark.asyncio
async def test_status_reports_destroyed_or_missing_current_version_as_not_live(
    approle, entry
):
    document = json.loads(metadata_reply(3).content)
    if entry is None:
        document["data"]["versions"] = {"2": {"deletion_time": "", "destroyed": False}}
    else:
        document["data"]["versions"]["3"].update(entry)
    vault = FakeVault()
    vault.set("GET", META, reply(200, document))
    status = await make_store(vault, approle).status(OWNER)
    assert status == ConnectorStatus(False, 3, "2026-12-17T08:00:00Z")


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (reply(403, {"errors": ["permission denied"]}), "vault_unavailable"),
        (reply(503, {"errors": ["Vault is sealed"]}), "vault_unavailable"),
        (reply(200, None), None),
        (reply(404, {"errors": []}), "connector_not_connected"),
        (httpx.ConnectError("refused"), "vault_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_delete_maps_status_and_still_revokes(approle, response, code):
    vault = FakeVault()
    vault.set("DELETE", META, response)
    store = make_store(vault, approle)
    if code is None:
        assert await store.delete(OWNER) is None
    else:
        with pytest.raises(ConnectorCredentialError) as raised:
            await store.delete(OWNER)
        assert raised.value.code == code
    assert vault.sequence() == [("POST", LOGIN), ("DELETE", META), ("POST", REVOKE)]


@pytest.mark.parametrize(
    "document",
    [
        {"data": {}},
        {"data": {"version": 0}},
        {"data": {"version": "4"}},
        {"data": {"version": True}},
        {"data": None},
        {},
    ],
)
@pytest.mark.asyncio
async def test_write_reply_without_a_version_is_unavailable(approle, document):
    vault = FakeVault()
    vault.set("POST", DATA, reply(200, document))
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).save(OWNER, credentials(), expected_version=3)
    assert raised.value.code == "vault_unavailable"
    assert vault.sequence() == [("POST", LOGIN), ("POST", DATA), ("POST", REVOKE)]


@pytest.mark.asyncio
async def test_read_with_null_data_is_not_connected(approle):
    vault = FakeVault()
    vault.set(
        "GET",
        DATA,
        reply(
            200,
            {
                "data": {
                    "data": None,
                    "metadata": {"version": 3, "deletion_time": "", "destroyed": False},
                }
            },
        ),
    )
    with pytest.raises(ConnectorCredentialError) as raised:
        await make_store(vault, approle).load(OWNER)
    assert raised.value.code == "connector_not_connected"
    assert vault.sequence()[-1] == ("POST", REVOKE)


@pytest.mark.asyncio
async def test_every_kv_method_validates_paths_before_network():
    vault = FakeVault()
    kv = VaultKv(ADDRESS, "/x", transport=httpx.MockTransport(vault.handler))
    token = VaultToken(TOKEN, [])
    calls = (
        lambda mount, path: kv.read(token, mount, path),
        lambda mount, path: kv.write_cas(token, mount, path, {"a": "b"}, 0),
        lambda mount, path: kv.read_metadata(token, mount, path),
        lambda mount, path: kv.delete_metadata(token, mount, path),
    )
    for call in calls:
        for mount, path in (("secret", "../sys/policy"), ("sys/", "a"), ("secret", "")):
            with pytest.raises(ConnectorCredentialError) as raised:
                await call(mount, path)
            assert raised.value.code == "vault_config_invalid"
    assert vault.calls == []


def test_approle_file_swapped_after_lstat_is_refused(tmp_path, monkeypatch):
    path = write_approle(tmp_path)
    decoy = write_approle(tmp_path, name="decoy.json")
    real_lstat = os.lstat

    def lstat(name, *args, **kwargs):
        if os.fspath(name) == str(path):
            return real_lstat(decoy)
        return real_lstat(name, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(path))
    assert raised.value.code == "vault_config_invalid"


def test_approle_file_symlink_swapped_in_after_lstat_is_refused(tmp_path, monkeypatch):
    target = write_approle(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(target)
    real_lstat = os.lstat

    def lstat(name, *args, **kwargs):
        # Pretend the path was still the regular target file when lstat ran.
        if os.fspath(name) == str(link):
            return real_lstat(target)
        return real_lstat(name, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(link))
    assert raised.value.code == "vault_config_invalid"


@pytest.mark.asyncio
async def test_production_client_pins_tls_to_the_ca_file(monkeypatch):
    import certifi

    seen = []

    class Spy:
        def __init__(self, *args, **kwargs):
            seen.append(kwargs)
            raise httpx.ConnectError("stop before any network")

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    kv = VaultKv(ADDRESS, certifi.where())
    with pytest.raises(ConnectorCredentialError) as raised:
        await kv.lookup_self(VaultToken(TOKEN, []))
    assert raised.value.code == "vault_unavailable"
    assert len(seen) == 1
    kwargs = seen[0]
    assert kwargs["transport"] is None
    assert isinstance(kwargs["verify"], ssl.SSLContext)
    assert kwargs["verify"] is kv.ssl_context()
    assert kwargs["verify"].verify_mode == ssl.CERT_REQUIRED
    assert kwargs["trust_env"] is False
    assert kwargs["follow_redirects"] is False


@pytest.mark.asyncio
async def test_production_client_with_bad_ca_never_connects(tmp_path, monkeypatch):
    seen = []

    class Spy:
        def __init__(self, *args, **kwargs):
            seen.append(kwargs)
            raise AssertionError("client built without a CA context")

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    kv = VaultKv(ADDRESS, tmp_path / "missing.crt")
    with pytest.raises(ConnectorCredentialError) as raised:
        await kv.lookup_self(VaultToken(TOKEN, []))
    assert raised.value.code == "vault_config_invalid"
    assert seen == []


def walk_chain(error):
    """Yield an exception and everything chained to it."""
    seen = set()
    stack = [error]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        stack += [current.__cause__, current.__context__]


@pytest.mark.parametrize("stage", ["login", "read", "write", "revoke_root"])
@pytest.mark.asyncio
async def test_transport_errors_are_not_chained(approle, stage):
    vault = FakeVault()
    if stage == "login":
        vault.set("POST", LOGIN, httpx.ConnectError("refused"))
    elif stage == "read":
        vault.set("GET", DATA, httpx.ConnectError("refused"))
    elif stage == "write":
        vault.set("POST", DATA, httpx.ConnectError("refused"))
    else:
        vault.set("POST", LOGIN, login_reply(["root"]))
        vault.set("POST", REVOKE, httpx.ConnectError("refused"))
    store = make_store(vault, approle)
    with pytest.raises(ConnectorCredentialError) as raised:
        if stage == "write":
            await store.save(OWNER, credentials(), expected_version=3)
        else:
            await store.load(OWNER)
    error = raised.value
    assert error.__context__ is None and error.__cause__ is None
    assert list(walk_chain(error)) == [error]


@pytest.mark.asyncio
async def test_kv_errors_do_not_carry_the_request():
    vault = FakeVault()
    vault.set("POST", LOGIN, httpx.ConnectError("refused"))
    vault.set("GET", DATA, httpx.ConnectError("refused"))
    kv = VaultKv(ADDRESS, "/x", transport=httpx.MockTransport(vault.handler))
    with pytest.raises(ConnectorCredentialError) as raised:
        await kv.approle_login(ROLE_ID, SECRET_ID)
    assert raised.value.__context__ is None
    with pytest.raises(ConnectorCredentialError) as raised:
        await kv.read(VaultToken(TOKEN, []), "secret", "a/b")
    assert raised.value.__context__ is None


def test_json_and_file_errors_are_not_chained(tmp_path):
    with pytest.raises(ConnectorCredentialError) as raised:
        kv_module.strict_json(b'{"refresh_token": "' + REFRESH.encode() + b'", }')
    assert raised.value.__context__ is None
    path = tmp_path / "broken.json"
    path.write_text('{"role_id": "' + ROLE_ID + '", "secret_id": "' + SECRET_ID)
    os.chmod(path, 0o600)
    with pytest.raises(ConnectorCredentialError) as raised:
        read_approle_file(str(path))
    assert list(walk_chain(raised.value)) == [raised.value]
    for bad in (tmp_path / "missing.json", tmp_path):
        with pytest.raises(ConnectorCredentialError) as raised:
            read_approle_file(str(bad))
        assert raised.value.__context__ is None
    with pytest.raises(ConnectorCredentialError) as raised:
        VaultKv("https://127.0.0.1:99999", "/x")
    assert raised.value.__context__ is None
    with pytest.raises(ConnectorCredentialError) as raised:
        VaultKv(ADDRESS, tmp_path / "missing.crt").ssl_context()
    assert raised.value.__context__ is None
    with pytest.raises(ConnectorCredentialError) as raised:
        ConnectorCredentials(REFRESH, CLIENT_ID, CLIENT_SECRET, ("s",), "not a date")
    assert raised.value.__context__ is None


class ExplodingKv:
    """A KV client whose operation fails with an unexpected exception carrying a planted secret."""

    def __init__(self):
        self.revoked = []

    async def approle_login(self, role_id, secret_id):
        return VaultToken(TOKEN, ["aevra-connector-google"])

    async def read(self, token, mount, path):
        raise RuntimeError(f"unexpected {REFRESH}")

    async def revoke_self(self, token):
        self.revoked.append(token.value)


@pytest.mark.asyncio
async def test_unexpected_exception_becomes_unchained_vault_unavailable(
    approle, caplog
):
    caplog.set_level(logging.DEBUG)
    kv = ExplodingKv()
    store = VaultConnectorCredentialStore(str(approle), kv)
    with pytest.raises(ConnectorCredentialError) as raised:
        await store.load(OWNER)
    error = raised.value
    assert error.code == "vault_unavailable"
    assert list(walk_chain(error)) == [error]
    assert kv.revoked == [TOKEN]
    assert "op=load outcome=vault_unavailable" in caplog.text
    assert "SECRET-" not in "".join(traceback.format_exception(error)) + caplog.text
