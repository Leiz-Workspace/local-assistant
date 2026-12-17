"""Hand one exclusive GPU job to the host broker and read back its bounded state (ADR-228 §5).

The app never runs aevra-stack, docker or a worker. Like the stack switch (ADR-205) it only drops
request.json ({id, job_kind, stack, requested_at}) into the owner-only directory that the
aevra-gpu.path unit watches. The host handler (scripts/aevra_gpu_broker.py) pauses llama, runs the
worker the owner allowlisted for that job kind, always resumes llama and writes state.json, which
the app polls. A cancel is one more small file, cancel.json ({id}); the request never carries a
command, a path, a flag or an environment variable.
"""

import json
import logging
import os
import re
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from apps.harness.stack_switch import available, expired, remove_quietly, timestamp

# Each name below must equal scripts/aevra_gpu_broker.py; tests/test_gpu_broker_host.py pins them.
DIRECTORY_NAME = "aevra-gpu"
REQUEST = "request.json"
PROCESSING = "processing.json"
STATE = "state.json"
CANCEL = "cancel.json"
REQUEST_BYTES = 512
STATE_BYTES = 4096
CANCEL_BYTES = 256
JOB_KINDS = ("image", "image_edit", "video", "lipsync")
STACKS = ("core", "unrestricted")
# The host handler writes these, in order; done, failed and cancelled are final.
HOST_STATES = ("pausing", "running", "resuming", "done", "failed", "cancelled")
FINAL = frozenset({"done", "failed", "cancelled"})
CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# The host handler refuses a request this old as request_expired (same rule as ADR-205).
STALE_REQUEST_SECONDS = 120
# Job directories live on disk, not on the small tmpfs runtime dir: a video job writes an MP4.
JOB_ROOT = Path(".local/state/aevra/gpu-jobs")

LOGGER = logging.getLogger(__name__)


def broker_directory(environ=None):
    """Return $XDG_RUNTIME_DIR/aevra-gpu, or None when the runtime directory is not set."""
    environ = os.environ if environ is None else environ
    runtime = environ.get("XDG_RUNTIME_DIR", "")
    if not runtime or not os.path.isabs(runtime):
        return None
    return Path(runtime) / DIRECTORY_NAME


def ready(directory):
    """Whether the host broker is installed: a private directory of this user (ADR-205 rule)."""
    return available(directory)


def job_root(environ=None):
    """Return ~/.local/state/aevra/gpu-jobs, or None when HOME is not an absolute path."""
    environ = os.environ if environ is None else environ
    home = environ.get("HOME", "")
    if not home or not os.path.isabs(home):
        return None
    return Path(home) / JOB_ROOT


def unique_object(pairs):
    """Build a JSON object, refusing a duplicated key instead of keeping the last one."""
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_key")
        value[key] = item
    return value


def job_identifier(value):
    """Return the canonical UUID4 text of a job id, or raise ValueError."""
    if not isinstance(value, str):
        raise ValueError("job_id")
    parsed = UUID(value)
    if str(parsed) != value or parsed.version != 4:
        raise ValueError("job_id")
    return value


def request_status(directory, now=None):
    """Classify request.json as "absent", "queued" (waits for the host handler) or "stale"."""
    try:
        info = os.lstat(directory / REQUEST)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "queued"
    return "stale" if expired(info, now) else "queued"


def processing(directory):
    """Whether the host handler is running a job (processing.json exists)."""
    return os.path.lexists(directory / PROCESSING)


def request_body(job_id, job_kind, stack, now=None):
    """Encode exactly {id, job_kind, stack, requested_at}; at most REQUEST_BYTES bytes."""
    job_identifier(job_id)
    if job_kind not in JOB_KINDS:
        raise ValueError("job_kind")
    if stack not in STACKS:
        raise ValueError("stack")
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    body = json.dumps(
        dict(
            id=job_id,
            job_kind=job_kind,
            stack=stack,
            requested_at=moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ),
        separators=(",", ":"),
    ).encode()
    if len(body) > REQUEST_BYTES:
        raise ValueError("request_too_large")
    return body


def publish(directory, name, body):
    """Create ``name`` with ``body`` atomically, mode 0600; FileExistsError when it is there.

    The bytes go to a private temporary file first; a hard link then makes the file appear
    complete in one step and, unlike rename, never replaces a file someone else published.
    """
    temporary = directory / f".{name}-{uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(temporary, flags | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        try:
            os.fchmod(descriptor, 0o600)
            os.write(descriptor, body)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.link(temporary, directory / name)
    finally:
        remove_quietly(temporary)


def write_request(directory, job_id, job_kind, stack):
    """Publish request.json for one job; FileExistsError while another request waits."""
    body = request_body(job_id, job_kind, stack)
    remove_stale_request(directory)
    publish(directory, REQUEST, body)
    return job_id


def read_small(path, limit):
    """Read a regular file of this user without following links; None when it is absent."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("unreadable") from None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("not_regular")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("too_large")
    return raw


def request_owner(directory):
    """The job id in a waiting request.json, or None when absent or unreadable."""
    try:
        raw = read_small(directory / REQUEST, REQUEST_BYTES)
        if raw is None:
            return None
        data = json.loads(raw, object_pairs_hook=unique_object)
        return job_identifier(data.get("id")) if isinstance(data, dict) else None
    except (ValueError, RecursionError):
        return None


def withdraw_request(directory, job_id):
    """Remove request.json only while it is still this job's and not yet taken; True if removed.

    Between the read and the unlink the host handler may rename it to processing.json; the
    unlink then finds nothing and the job is the handler's to finish.
    """
    if request_owner(directory) != job_id:
        return False
    try:
        os.unlink(directory / REQUEST)
    except FileNotFoundError:
        return False
    LOGGER.info("gpu_broker_request_withdrawn job_id=%s", job_id)
    return True


def write_cancel(directory, job_id):
    """Ask the host handler to stop this job's worker; True when cancel.json names it now."""
    job_identifier(job_id)
    body = json.dumps(dict(id=job_id), separators=(",", ":")).encode()
    try:
        publish(directory, CANCEL, body)
    except FileExistsError:
        # One left from an earlier job is replaced; one naming this job is already enough.
        try:
            raw = read_small(directory / CANCEL, CANCEL_BYTES)
            data = json.loads(raw or b"null", object_pairs_hook=unique_object)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict) and data.get("id") == job_id:
            return True
        remove_quietly(directory / CANCEL)
        publish(directory, CANCEL, body)
    LOGGER.info("gpu_broker_cancel_requested job_id=%s", job_id)
    return True


def remove_stale_request(directory, now=None):
    """Unlink a request.json the host handler left for over STALE_REQUEST_SECONDS."""
    path = directory / REQUEST
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if not expired(info, now):
        return False
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    LOGGER.warning("gpu_broker_request_stale_removed")
    return True


def read_state(directory):
    """Return the validated state.json, None when absent, or raise ValueError when invalid."""
    raw = read_small(directory / STATE, STATE_BYTES)
    if raw is None:
        return None
    data = json.loads(raw, object_pairs_hook=unique_object)
    if not isinstance(data, dict) or data.get("state") not in HOST_STATES:
        raise ValueError("state_invalid")
    identifier = data.get("id")
    if identifier is not None:
        identifier = job_identifier(identifier)
    kind, stack, code = data.get("job_kind"), data.get("stack"), data.get("code")
    if kind is not None and kind not in JOB_KINDS:
        raise ValueError("state_job_kind")
    if stack is not None and stack not in STACKS:
        raise ValueError("state_stack")
    if code is not None and not (isinstance(code, str) and CODE.fullmatch(code)):
        raise ValueError("state_code")
    worker_exit = data.get("worker_exit")
    if worker_exit is not None and not (
        type(worker_exit) is int and -255 <= worker_exit <= 255
    ):
        raise ValueError("state_worker_exit")
    if data["state"] not in FINAL and (identifier is None or kind is None):
        raise ValueError("state_incomplete")
    return dict(
        id=identifier,
        job_kind=kind,
        stack=stack,
        state=data["state"],
        code=code,
        worker_exit=worker_exit,
        started_at=timestamp(data.get("started_at")),
        expected_end=timestamp(data.get("expected_end")),
        finished_at=timestamp(data.get("finished_at")),
    )


def private_directory(path):
    """Whether ``path`` is a real directory of this user with no group or other bits."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_mode & 0o077 == 0
    )


def create_job_dir(root, job_id):
    """Create root/<job id> with mode 0700 (root too, when missing) and return it.

    The host handler accepts only such a directory, so a worker never writes anywhere the
    request named. Raises OSError when the root exists but is not private.
    """
    job_identifier(job_id)
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not private_directory(root):
        raise PermissionError("gpu_job_root_not_private")
    path = root / job_id
    os.mkdir(path, 0o700)
    return path


def remove_job_dir(root, job_id):
    """Delete root/<job id> without following links; True when something was removed."""
    job_identifier(job_id)
    path = Path(root) / job_id
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(info.st_mode):
        # shutil.rmtree does not follow symlinks inside the tree (rmtree is symlink-attack safe).
        shutil.rmtree(path)
    else:
        os.unlink(path)
    return True
