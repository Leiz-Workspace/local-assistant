"""Hand a stack switch request to the host switcher and read back its bounded state (ADR-205).

The app never runs systemctl or aevra-stack: stopping the running stack would kill any child
in the app unit's cgroup. It only drops request.json into the owner-only directory that the
aevra-shell path unit watches, and reads state.json to report progress.
"""

import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

PROFILES = ("core", "unrestricted")
DIRECTORY_NAME = "aevra-switch"
REQUEST = "request.json"
PROCESSING = "processing.json"
STATE = "state.json"
REQUEST_BYTES = 512
STATE_BYTES = 4096
STATES = frozenset({"running", "done", "failed"})
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
TIMESTAMP_CHARS = 64


def switch_directory():
    """Return $XDG_RUNTIME_DIR/aevra-switch, or None when the runtime directory is not set."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if not runtime or not os.path.isabs(runtime):
        return None
    return Path(runtime) / DIRECTORY_NAME


def available(directory):
    """Whether the switcher is installed: a real directory owned by this user with no group/other bits."""
    if directory is None:
        return False
    try:
        info = os.lstat(directory)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_mode & 0o077 == 0
    )


def pending(directory):
    """Whether a request is waiting or being handled (request.json or processing.json exists)."""
    return any(os.path.lexists(directory / name) for name in (REQUEST, PROCESSING))


def timestamp(value):
    """Accept a bounded ISO 8601 string, or None when absent."""
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > TIMESTAMP_CHARS:
        raise ValueError("timestamp")
    datetime.fromisoformat(value)
    return value


def read_state(directory):
    """Return the validated state.json, None when absent, or raise ValueError when it is invalid."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(directory / STATE, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("state_unreadable") from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("state_not_regular")
        raw = stream.read(STATE_BYTES + 1)
    if len(raw) > STATE_BYTES:
        raise ValueError("state_too_large")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("state") not in STATES:
        raise ValueError("state_invalid")
    identifier, profile, code = data.get("id"), data.get("profile"), data.get("code")
    if identifier is not None:
        if not isinstance(identifier, str):
            raise ValueError("state_id")
        identifier = str(UUID(identifier))
    if profile is not None and profile not in PROFILES:
        raise ValueError("state_profile")
    # The exit code of aevra-stack, or a finite word such as request_invalid.
    if code is not None and not (
        (type(code) is int and -255 <= code <= 255)
        or (isinstance(code, str) and CODE.fullmatch(code))
    ):
        raise ValueError("state_code")
    if data["state"] != "failed" and (identifier is None or profile is None):
        raise ValueError("state_incomplete")
    return dict(
        id=identifier,
        profile=profile,
        state=data["state"],
        code=code,
        started_at=timestamp(data.get("started_at")),
        finished_at=timestamp(data.get("finished_at")),
    )


def request_body(profile, identifier=None, now=None):
    """Encode exactly {id, profile, requested_at}; at most REQUEST_BYTES bytes."""
    if profile not in PROFILES:
        raise ValueError("profile")
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    body = json.dumps(
        dict(
            id=str(identifier or uuid4()),
            profile=profile,
            requested_at=moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        separators=(",", ":"),
    ).encode()
    if len(body) > REQUEST_BYTES:
        raise ValueError("request_too_large")
    return body


def write_request(directory, profile, identifier=None):
    """Publish request.json atomically with mode 0600; FileExistsError when one is already waiting.

    The content goes to a private temporary file in the same directory first. A hard link then
    makes request.json appear complete in one step and, unlike rename, never replaces a request
    that another caller published in the meantime.
    """
    identifier = identifier or uuid4()
    body = request_body(profile, identifier)
    temporary = directory / f".request-{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        try:
            os.fchmod(descriptor, 0o600)
            os.write(descriptor, body)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.link(temporary, directory / REQUEST)
    finally:
        remove_quietly(temporary)
    return str(identifier)


def remove_quietly(path):
    """Remove one temporary file, ignoring that it is already gone."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
