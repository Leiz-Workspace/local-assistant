"""Least-privilege Vault KV v2 client over AppRole: TLS from one CA file, bounded strict-JSON replies.

The client never discovers credentials from the environment, never reads Vault init material and
never accepts a root token. Tokens live only in memory and travel only in the X-Vault-Token header.
"""

import asyncio
import json
import logging
import os
import re
import ssl
import stat
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from src.application.ports.connector_credentials import ConnectorCredentialError

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 65536
MAX_APPROLE_FILE_BYTES = 2048
MAX_TOKEN_CHARS = 512
MAX_APPROLE_FIELD_CHARS = 512
REQUEST_SECONDS = 10
MOUNT_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
CAS_MISMATCH = "check-and-set parameter did not match"


def _printable(value, limit):
    """Accept printable ASCII without whitespace, bounded in length."""
    return (
        type(value) is str
        and 1 <= len(value) <= limit
        and all(33 <= ord(char) <= 126 for char in value)
    )


class VaultToken:
    """Hold one Vault client token in memory; repr and str never show the value."""

    __slots__ = ("_value", "policies")

    def __init__(self, value, policies):
        """Bind a validated token value and its reported policy names."""
        self._value = value
        self.policies = tuple(policies)

    @property
    def value(self):
        """Return the raw token for the X-Vault-Token header only."""
        return self._value

    def __repr__(self):
        """Show policy names only."""
        return f"VaultToken(<redacted>, policies={self.policies!r})"

    __str__ = __repr__

    def __reduce__(self):
        """Refuse pickling so the token cannot be serialized by accident."""
        raise TypeError("VaultToken is not serializable")


@dataclass(frozen=True, slots=True, repr=False)
class AppRoleCredentials:
    """Carry an AppRole role_id and secret_id read from the owner's private file."""

    role_id: str
    secret_id: str

    def __repr__(self):
        """Never show either value."""
        return "AppRoleCredentials(<redacted>)"

    __str__ = __repr__


@dataclass(frozen=True, slots=True, repr=False)
class KvRecord:
    """Carry one KV v2 secret version; the payload is secret and never shown."""

    data: dict
    version: int

    def __repr__(self):
        """Show the version only."""
        return f"KvRecord(version={self.version}, data=<redacted>)"

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class KvMetadata:
    """Carry KV v2 metadata without custom metadata or payload."""

    current_version: int
    current_live: bool
    updated_time: str | None


@dataclass(frozen=True, slots=True)
class TokenInfo:
    """Carry non-secret facts from lookup-self."""

    policies: tuple[str, ...]
    ttl: int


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


def strict_json(raw):
    """Decode UTF-8 JSON into a top-level object, refusing duplicate keys and non-finite numbers.

    The error is raised outside the except block so no decoder exception (whose .doc holds the whole
    payload) stays attached as __context__.
    """
    value = None
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, RecursionError):
        pass
    if type(value) is not dict:
        raise ConnectorCredentialError("vault_unavailable")
    return value


def read_approle_file(path):
    """Read {role_id, secret_id} from a private regular file owned by the current user with mode 0600."""
    if type(path) is not str and not isinstance(path, os.PathLike):
        raise ConnectorCredentialError("vault_config_invalid")
    path = os.fspath(path)
    if type(path) is not str or not os.path.isabs(path):
        raise ConnectorCredentialError("vault_config_invalid")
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
        raise ConnectorCredentialError("vault_config_invalid")
    raw = None
    try:
        info = os.fstat(descriptor)
        if (
            stat.S_ISREG(info.st_mode)
            and (info.st_dev, info.st_ino) == (before.st_dev, before.st_ino)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= MAX_APPROLE_FILE_BYTES
        ):
            raw = bytearray()
            while len(raw) <= MAX_APPROLE_FILE_BYTES:
                chunk = os.read(descriptor, MAX_APPROLE_FILE_BYTES + 1 - len(raw))
                if not chunk:
                    break
                raw.extend(chunk)
    except OSError:
        raw = None
    finally:
        os.close(descriptor)
    if raw is None or len(raw) > MAX_APPROLE_FILE_BYTES:
        raise ConnectorCredentialError("vault_config_invalid")
    document = None
    try:
        document = strict_json(bytes(raw))
    except ConnectorCredentialError:
        pass
    if document is None or set(document) != {"role_id", "secret_id"}:
        raise ConnectorCredentialError("vault_config_invalid")
    role_id = document["role_id"]
    secret_id = document["secret_id"]
    if not _printable(role_id, MAX_APPROLE_FIELD_CHARS) or not _printable(
        secret_id, MAX_APPROLE_FIELD_CHARS
    ):
        raise ConnectorCredentialError("vault_config_invalid")
    return AppRoleCredentials(role_id, secret_id)


def _address(address):
    """Normalize an https://host[:port] origin; anything else is configuration error."""
    if type(address) is not str or len(address) > 256:
        raise ConnectorCredentialError("vault_config_invalid")
    parts = port = None
    try:
        parts = urlsplit(address)
        port = parts.port
    except ValueError:
        parts = None
    if (
        parts is None
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or any(char.isspace() for char in address)
    ):
        raise ConnectorCredentialError("vault_config_invalid")
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" + (f":{port}" if port is not None else "")


def _kv_path(mount, path):
    """Validate a mount name and a slash-separated path of plain segments."""
    if type(mount) is not str or not MOUNT_PATTERN.fullmatch(mount):
        raise ConnectorCredentialError("vault_config_invalid")
    if type(path) is not str or not 1 <= len(path) <= 512:
        raise ConnectorCredentialError("vault_config_invalid")
    segments = path.split("/")
    if not all(SEGMENT_PATTERN.fullmatch(segment) for segment in segments):
        raise ConnectorCredentialError("vault_config_invalid")
    return mount, path


class VaultKv:
    """Talk to one Vault server over HTTPS with a pinned CA, no proxies, no redirects, bounded replies."""

    def __init__(self, address, ca_file, *, transport=None):
        """Bind an https origin and CA file; no network or file access happens here."""
        self._origin = _address(address)
        if type(ca_file) is not str and not isinstance(ca_file, os.PathLike):
            raise ConnectorCredentialError("vault_config_invalid")
        self._ca_file = os.fspath(ca_file)
        self._transport = transport
        self._ssl = None

    def ssl_context(self):
        """Build a verifying TLS context that trusts only the configured CA file."""
        if self._ssl is None:
            context = None
            try:
                context = ssl.create_default_context(cafile=self._ca_file)
            except (OSError, ssl.SSLError, ValueError):
                pass
            if context is None:
                raise ConnectorCredentialError("vault_config_invalid")
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.check_hostname = True
            context.verify_mode = ssl.CERT_REQUIRED
            self._ssl = context
        return self._ssl

    def _client(self):
        """Create a single-use client that ignores environment proxies and certificate overrides."""
        verify = True if self._transport is not None else self.ssl_context()
        return httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            verify=verify,
            timeout=httpx.Timeout(5, connect=2),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            transport=self._transport,
        )

    async def _request(self, method, path, *, token=None, body=None):
        """Send one request and return (status, object or None) with a 64 KiB incremental cap."""
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if token is not None:
            if type(token) is not VaultToken:
                raise ConnectorCredentialError("vault_config_invalid")
            headers["X-Vault-Token"] = token.value
        content = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = json.dumps(body, separators=(",", ":")).encode("utf-8")
        # Transport failures are raised after the except block: an httpx exception keeps the request,
        # including the X-Vault-Token header and the body, and must not stay attached as __context__.
        failed = False
        try:
            async with asyncio.timeout(REQUEST_SECONDS):
                async with self._client() as client:
                    async with client.stream(
                        method, self._origin + path, headers=headers, content=content
                    ) as response:
                        status = response.status_code
                        length = response.headers.get("content-length")
                        if length is not None and (
                            not length.isascii()
                            or not length.isdecimal()
                            or int(length) > MAX_RESPONSE_BYTES
                        ):
                            raise ConnectorCredentialError("vault_unavailable")
                        if (
                            response.headers.get("content-encoding", "identity").lower()
                            != "identity"
                        ):
                            raise ConnectorCredentialError("vault_unavailable")
                        raw = bytearray()
                        async for chunk in response.aiter_raw(chunk_size=8192):
                            if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                                raise ConnectorCredentialError("vault_unavailable")
                            raw.extend(chunk)
                        media = (
                            response.headers.get("content-type", "")
                            .split(";", 1)[0]
                            .strip()
                            .lower()
                        )
        except asyncio.CancelledError:
            raise
        except ConnectorCredentialError:
            raise
        except Exception:
            failed = True
        if failed:
            raise ConnectorCredentialError("vault_unavailable")
        if not raw:
            return status, None
        if media != "application/json":
            raise ConnectorCredentialError("vault_unavailable")
        return status, strict_json(bytes(raw))

    @staticmethod
    def _policy_names(container, keys):
        """Collect policy names, identity-inherited ones included; None if any value is malformed.

        A missing key counts as empty; null is accepted only for identity_policies, which Vault omits or
        nulls when no entity or group policy applies.
        """
        names = []
        for key in keys:
            value = container.get(key, [])
            if value is None and key == "identity_policies":
                value = []
            if type(value) is not list or not all(type(name) is str for name in value):
                return None
            names.extend(value)
        return tuple(dict.fromkeys(names))

    @staticmethod
    def _failure(status, *, not_found=None):
        """Map a non-success status to a finite code."""
        if status == 404 and not_found is not None:
            return ConnectorCredentialError(not_found)
        return ConnectorCredentialError("vault_unavailable")

    async def approle_login(self, role_id, secret_id):
        """Exchange AppRole credentials for an in-memory token; a root-policy token is revoked and refused."""
        if not _printable(role_id, MAX_APPROLE_FIELD_CHARS) or not _printable(
            secret_id, MAX_APPROLE_FIELD_CHARS
        ):
            raise ConnectorCredentialError("vault_config_invalid")
        status, document = await self._request(
            "POST",
            "/v1/auth/approle/login",
            body={"role_id": role_id, "secret_id": secret_id},
        )
        if status == 400:
            raise ConnectorCredentialError("vault_config_invalid")
        if status != 200 or document is None:
            raise self._failure(status)
        auth = document.get("auth")
        if type(auth) is not dict:
            raise ConnectorCredentialError("vault_unavailable")
        value = auth.get("client_token")
        if not _printable(value, MAX_TOKEN_CHARS):
            raise ConnectorCredentialError("vault_unavailable")
        policies = self._policy_names(
            auth, ("policies", "token_policies", "identity_policies")
        )
        # A token was issued: any refusal from here on revokes it first.
        token = VaultToken(value, policies or ())
        if policies is None:
            code = "vault_unavailable"
        elif "root" in policies:
            code = "vault_root_token_refused"
            logger.warning("vault_root_token_refused stage=login")
        else:
            return token
        try:
            await self.revoke_self(token)
        except ConnectorCredentialError:
            logger.warning("vault_token_revoke_failed stage=login")
        raise ConnectorCredentialError(code)

    async def lookup_self(self, token):
        """Return the token's policies and TTL; refuse a token carrying the root policy."""
        status, document = await self._request(
            "GET", "/v1/auth/token/lookup-self", token=token
        )
        if status != 200 or document is None:
            raise self._failure(status)
        data = document.get("data")
        if type(data) is not dict:
            raise ConnectorCredentialError("vault_unavailable")
        policies = self._policy_names(data, ("policies", "identity_policies"))
        ttl = data.get("ttl", 0)
        if policies is None or type(ttl) is not int:
            raise ConnectorCredentialError("vault_unavailable")
        if "root" in policies:
            logger.warning("vault_root_token_refused stage=lookup")
            raise ConnectorCredentialError("vault_root_token_refused")
        return TokenInfo(policies, ttl)

    async def revoke_self(self, token):
        """Revoke the token immediately."""
        status, _ = await self._request(
            "POST", "/v1/auth/token/revoke-self", token=token
        )
        if status not in (200, 204):
            raise self._failure(status)

    async def read(self, token, mount, path):
        """Read the current version; 404 or a deleted/destroyed version means connector_not_connected."""
        mount, path = _kv_path(mount, path)
        status, document = await self._request(
            "GET", f"/v1/{mount}/data/{path}", token=token
        )
        if status != 200 or document is None:
            raise self._failure(status, not_found="connector_not_connected")
        outer = document.get("data")
        if type(outer) is not dict:
            raise ConnectorCredentialError("vault_unavailable")
        metadata = outer.get("metadata")
        if type(metadata) is not dict:
            raise ConnectorCredentialError("vault_unavailable")
        if metadata.get("deletion_time") or metadata.get("destroyed") is True:
            raise ConnectorCredentialError("connector_not_connected")
        data = outer.get("data")
        if data is None:
            raise ConnectorCredentialError("connector_not_connected")
        version = metadata.get("version")
        if type(data) is not dict or type(version) is not int or version < 1:
            raise ConnectorCredentialError("vault_unavailable")
        return KvRecord(data, version)

    async def write_cas(self, token, mount, path, data, cas):
        """Write a new version only if the current version equals cas; return the new version."""
        mount, path = _kv_path(mount, path)
        if type(cas) is not int or cas < 0 or type(data) is not dict:
            raise ConnectorCredentialError("vault_config_invalid")
        status, document = await self._request(
            "POST",
            f"/v1/{mount}/data/{path}",
            token=token,
            body={"options": {"cas": cas}, "data": data},
        )
        if status == 400 and document is not None:
            errors = document.get("errors")
            if type(errors) is list and any(
                type(item) is str and CAS_MISMATCH in item for item in errors
            ):
                raise ConnectorCredentialError("vault_cas_conflict")
        if status != 200 or document is None:
            raise self._failure(status)
        outer = document.get("data")
        version = outer.get("version") if type(outer) is dict else None
        if type(version) is not int or version < 1:
            raise ConnectorCredentialError("vault_unavailable")
        return version

    async def read_metadata(self, token, mount, path):
        """Read version metadata only; 404 means connector_not_connected."""
        mount, path = _kv_path(mount, path)
        status, document = await self._request(
            "GET", f"/v1/{mount}/metadata/{path}", token=token
        )
        if status != 200 or document is None:
            raise self._failure(status, not_found="connector_not_connected")
        data = document.get("data")
        if type(data) is not dict:
            raise ConnectorCredentialError("vault_unavailable")
        current = data.get("current_version")
        versions = data.get("versions")
        updated = data.get("updated_time")
        if (
            type(current) is not int
            or current < 0
            or type(versions) is not dict
            or (updated is not None and type(updated) is not str)
        ):
            raise ConnectorCredentialError("vault_unavailable")
        entry = versions.get(str(current))
        live = (
            type(entry) is dict
            and not entry.get("deletion_time")
            and entry.get("destroyed") is not True
        )
        return KvMetadata(current, live, updated)

    async def delete_metadata(self, token, mount, path):
        """Delete every version and the metadata of one path."""
        mount, path = _kv_path(mount, path)
        status, _ = await self._request(
            "DELETE", f"/v1/{mount}/metadata/{path}", token=token
        )
        if status not in (200, 204):
            raise self._failure(status, not_found="connector_not_connected")
