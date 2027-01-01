"""Provide a loopback-only HTTP client and private credential-file handling for the CLI."""

import hashlib
import json
import logging
import os
import re
import secrets
import stat
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

LOGGER = logging.getLogger(__name__)
DEFAULT_TOKEN = Path.home() / ".local/state/local-assistant/token"
DEFAULT_AUTH = DEFAULT_TOKEN.with_name("principals.json")
ERROR_BODY_LIMIT = 16384
RESPONSE_LIMIT = 524288
# One chat stream as a whole, and one of its records.
STREAM_LIMIT = 16 * 1024 * 1024
RECORD_LIMIT = 1024 * 1024
ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Codes the client raises itself for transport failures; a server cannot claim them.
LOCAL_CODES = frozenset(
    {"server_unavailable", "invalid_server_response", "artifact_integrity_failed"}
)
EXIT_CATEGORIES = {401: 3, 403: 4, 404: 6, 409: 5, 422: 2, 429: 7, 503: 6}


def initialize_auth(token_path, auth_path):
    """Create an isolated local principal without overwriting existing authentication files."""
    token_path, auth_path = Path(token_path), Path(auth_path)
    if (
        token_path.absolute() == auth_path.absolute()
        or token_path.exists()
        or auth_path.exists()
    ):
        raise ClientError("initialization_requires_new_files", 5)
    token, owner = secrets.token_urlsafe(48), uuid4()
    created = []
    try:
        save_token(token_path, token)
        created.append(token_path)
        auth_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(
            auth_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        created.append(auth_path)
        with os.fdopen(descriptor, "w") as output:
            json.dump(
                {
                    "principals": [
                        {
                            "id": str(owner),
                            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                        }
                    ]
                },
                output,
            )
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    LOGGER.info("cli_isolated_auth_initialized principal_id=%s", owner)
    return {
        "principal_id": str(owner),
        "auth_file": str(auth_path),
        "token_file": str(token_path),
        "existing_credentials_changed": False,
    }


class ClientError(Exception):
    """Carry a redacted error code and stable CLI exit category."""

    def __init__(self, code, exit_code=1, reason=None, artifacts=()):
        """Expose only a finite public diagnostic instead of arbitrary HTTP response bodies.

        ``artifacts`` lists files a tool stored before the request failed (id, name, size), and
        ``output`` may carry the answer that was already received, for the caller to print.
        """
        self.code, self.exit_code, self.reason = code, exit_code, reason
        self.artifacts, self.output = tuple(artifacts), None
        super().__init__(code)


def validate_token(value):
    """Require the same bounded non-whitespace ASCII credential shape as the application."""
    if (
        not isinstance(value, str)
        or not 32 <= len(value) <= 512
        or not value.isascii()
        or any(c.isspace() for c in value)
    ):
        raise ClientError("invalid_credential", 3)
    return value


def read_token(path):
    """Load an owner-only regular token file without following its final symlink."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or info.st_size > 514
            ):
                raise ValueError()
            value = stream.read(514).decode().strip()
        return validate_token(value)
    except (OSError, ValueError, UnicodeError):
        raise ClientError("private_token_file_required", 3) from None


def save_token(path, value):
    """Create a new private credential file without overwriting an existing file or symlink."""
    value = validate_token(value)
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w") as stream:
            stream.write(value)
    except OSError:
        raise ClientError("credential_file_exists_or_unwritable", 5) from None
    LOGGER.info("cli_credential_saved")


def server_code(response):
    """Return the finite error code of a small JSON error body, or None when it has no allowlisted code."""
    return body_code(response.content)


def body_code(raw):
    """Return the allowlisted error code of a small JSON error body given as bytes, or None."""
    if len(raw) > ERROR_BODY_LIMIT:
        return None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None
    for envelope in (body.get("detail"), body.get("error"), body):
        code = envelope.get("code") if isinstance(envelope, dict) else None
        if isinstance(code, str):
            if ERROR_CODE.fullmatch(code) is None or code in LOCAL_CODES:
                return None
            return code
    return None


def body_artifacts(raw):
    """Return the (id, name, size) of artifacts a failed /chat reply still reports, validated."""
    if len(raw) > ERROR_BODY_LIMIT:
        return ()
    try:
        detail = json.loads(raw).get("detail")
    except (ValueError, UnicodeError, RecursionError, AttributeError):
        return ()
    rows = detail.get("artifacts") if isinstance(detail, dict) else None
    if not isinstance(rows, list):
        return ()
    kept = []
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        try:
            identifier = str(UUID(str(row.get("id"))))
        except ValueError:
            continue
        name, size = row.get("name"), row.get("size")
        if isinstance(name, str) and 0 < len(name) <= 255 and type(size) is int:
            kept.append(dict(id=identifier, name=name, size=size))
    return tuple(kept)


class ApiClient:
    """Send credentials only to an explicit direct loopback HTTP endpoint with redirects disabled."""

    def __init__(self, url, token=None, *, transport=None):
        """Reject remote hosts, URL credentials, paths, proxy use and insecure redirect credential forwarding."""
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "::1"}
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ClientError("direct_loopback_url_required", 2)
        self.url, self.token, self.transport = url.rstrip("/"), token, transport

    def headers(self, extra=None):
        """Return request headers with the bearer credential; callers may never set it themselves."""
        extra = dict(extra or {})
        if any(name.lower() == "authorization" for name in extra):
            raise ClientError("invalid_request_headers", 2)
        if self.token is not None:
            extra["Authorization"] = "Bearer " + validate_token(self.token)
        return extra

    def request(
        self,
        method,
        path,
        payload=None,
        *,
        timeout=125,
        content=None,
        headers=None,
        limit=RESPONSE_LIMIT,
    ):
        """Return a bounded JSON response and map HTTP failures to safe stable exit categories.

        A raw ``content`` body replaces the JSON payload; ``headers`` may set its media type and
        operation headers but never the credential.
        """
        headers = self.headers({"Content-Type": "application/json", **(headers or {})})
        try:
            with httpx.Client(
                base_url=self.url,
                headers=headers,
                timeout=timeout,
                trust_env=False,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                if content is not None:
                    response = client.request(method, path, content=content)
                else:
                    response = client.request(method, path, json=payload)
        except httpx.HTTPError:
            raise ClientError("server_unavailable", 6) from None
        if response.status_code >= 300:
            raise ClientError(
                server_code(response) or f"http_{response.status_code}",
                EXIT_CATEGORIES.get(response.status_code, 1),
                artifacts=body_artifacts(response.content),
            )
        try:
            if len(response.content) > limit:
                raise ValueError()
            return response.json()
        except ValueError:
            raise ClientError("invalid_server_response", 6) from None

    def download(self, path, sink, *, limit, timeout=300):
        """Stream a binary GET body into sink within limit bytes; return its sha256 hex and size.

        The body never sits in memory as a whole; a declared or actual size above the limit stops
        the transfer with ``artifact_integrity_failed``.
        """
        digest, size = hashlib.sha256(), 0
        try:
            with (
                httpx.Client(
                    base_url=self.url,
                    headers=self.headers(),
                    timeout=timeout,
                    trust_env=False,
                    follow_redirects=False,
                    transport=self.transport,
                ) as client,
                client.stream("GET", path) as response,
            ):
                if response.status_code >= 300:
                    raw = b""
                    for chunk in response.iter_bytes():
                        raw += chunk
                        if len(raw) > ERROR_BODY_LIMIT:
                            break
                    raise ClientError(
                        body_code(raw) or f"http_{response.status_code}",
                        EXIT_CATEGORIES.get(response.status_code, 1),
                    )
                declared = response.headers.get("content-length")
                if declared is not None and (
                    not declared.isdigit() or int(declared) > limit
                ):
                    raise ClientError("artifact_integrity_failed", 6)
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise ClientError("artifact_integrity_failed", 6)
                    digest.update(chunk)
                    sink.write(chunk)
        except httpx.HTTPError:
            raise ClientError("server_unavailable", 6) from None
        return digest.hexdigest(), size

    def stream(self, path, payload, *, timeout=125, opened=None):
        """POST a JSON body and yield the (event, data) text of each server-sent event.

        ``opened`` receives the response once its headers are here, so that another thread can
        break the connection to stop the turn. Comments and records without data are left out.
        """
        headers = self.headers({"Content-Type": "application/json"})
        total, buffer = 0, b""
        try:
            with (
                httpx.Client(
                    base_url=self.url,
                    headers=headers,
                    timeout=timeout,
                    trust_env=False,
                    follow_redirects=False,
                    transport=self.transport,
                ) as client,
                client.stream("POST", path, json=payload) as response,
            ):
                if opened is not None:
                    opened(response)
                if response.status_code >= 300:
                    raw = b""
                    for chunk in response.iter_bytes():
                        raw += chunk
                        if len(raw) > ERROR_BODY_LIMIT:
                            break
                    raise ClientError(
                        body_code(raw) or f"http_{response.status_code}",
                        EXIT_CATEGORIES.get(response.status_code, 1),
                        artifacts=body_artifacts(raw),
                    )
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    buffer = (buffer + chunk).replace(b"\r\n", b"\n")
                    *records, buffer = buffer.split(b"\n\n")
                    if total > STREAM_LIMIT or len(buffer) > RECORD_LIMIT:
                        raise ClientError("invalid_server_response", 6)
                    for record in records:
                        event, data = sse_record(record)
                        if data:
                            yield event, data
        except httpx.HTTPError:
            raise ClientError("server_unavailable", 6) from None


def sse_record(raw):
    """Return the (event, data) of one server-sent event given as bytes."""
    event, data = "message", []
    for line in raw.decode("utf-8", "replace").split("\n"):
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    return event, "\n".join(data)
