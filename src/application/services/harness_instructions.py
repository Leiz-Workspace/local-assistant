"""The owner's AEVRA.md custom instructions: a global file and a per-workspace file (ADR-207).

The global file lives at ``<state>/instructions/<owner>/AEVRA.md`` and is edited in
Settings, through the API, on disk or with the CLI. The workspace file is ``AEVRA.md`` at
the root of a configured workspace and is only read. Both are trusted owner instructions,
escaped (ADR-195, ADR-206) and placed under their headers; neither can grant authority.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import os
import stat
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from src.application.services.assistant_prompt import (
    INSTRUCTIONS_HEADER,
    INSTRUCTIONS_TRUNCATED,
    WORKSPACE_INSTRUCTIONS_HEADER,
    escape_data_tags,
    quote_host_markers,
)
from src.application.services.special_literals import neutralize
from src.application.services.workspace_policy import WorkspaceAccessError

LOGGER = logging.getLogger(__name__)
MAX_INSTRUCTIONS_BYTES = 8192
# Larger files are cut for the prompt without reading (or hashing) the rest.
MAX_HASHED_BYTES = 1024 * 1024
FILE_NAME = "AEVRA.md"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


class InstructionsError(Exception):
    """Carry a finite instructions failure code and HTTP status, never the text."""

    def __init__(self, code: str, status: int = 422):
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True)
class InstructionsView:
    """The global AEVRA.md as loaded: at most 8 KiB of text plus facts about the file."""

    text: str
    bytes: int
    truncated: bool
    sha256: str | None
    updated_at: str | None
    state: str
    path: str

    def public(self) -> dict:
        return {
            "text": self.text,
            "bytes": self.bytes,
            "max_bytes": MAX_INSTRUCTIONS_BYTES,
            "truncated": self.truncated,
            "sha256": self.sha256,
            "updated_at": self.updated_at,
            "state": self.state,
            "path": self.path,
        }


@dataclass(frozen=True)
class WorkspaceInstructionsView:
    """The active workspace's AEVRA.md (read-only through Aevra)."""

    workspace_id: str
    name: str | None
    state: str
    text: str = ""
    bytes: int = 0
    truncated: bool = False
    sha256: str | None = None

    def public(self) -> dict:
        return {
            "workspace_id": self.workspace_id,
            "name": self.name,
            "state": self.state,
            "text": self.text,
            "bytes": self.bytes,
            "truncated": self.truncated,
            "sha256": self.sha256,
            "editable": False,
        }


def decode_head(data: bytes) -> str:
    """Decode the first 8 KiB, cutting an incomplete UTF-8 character at the end."""
    head = data[:MAX_INSTRUCTIONS_BYTES]
    try:
        return head.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.start >= len(head) - 3 and error.reason == "unexpected end of data":
            return head[: error.start].decode("utf-8", "replace")
        return head.decode("utf-8", "replace")


def read_descriptor(descriptor) -> tuple[bytes, str | None, int]:
    """Return (first 8 KiB, sha256, total bytes) from an open descriptor.

    A file over MAX_HASHED_BYTES is not read past that point: its sha256 is None and its
    size comes from fstat, so a huge AEVRA.md cannot stall the event loop on every turn.
    """
    digest, head, total = hashlib.sha256(), bytearray(), 0
    while total <= MAX_HASHED_BYTES and (
        chunk := os.read(descriptor, min(65536, MAX_HASHED_BYTES + 1 - total))
    ):
        digest.update(chunk)
        total += len(chunk)
        if len(head) <= MAX_INSTRUCTIONS_BYTES:
            head.extend(chunk[: MAX_INSTRUCTIONS_BYTES + 1 - len(head)])
    if total > MAX_HASHED_BYTES:
        return bytes(head), None, max(total, os.fstat(descriptor).st_size)
    return bytes(head), digest.hexdigest(), total


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_text(text) -> bytes:
    """Return the UTF-8 bytes of new instructions or raise a finite error."""
    if not isinstance(text, str) or "\x00" in text:
        raise InstructionsError("instructions_input_invalid")
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        raise InstructionsError("instructions_input_invalid") from None
    if len(raw) > MAX_INSTRUCTIONS_BYTES:
        raise InstructionsError("instructions_too_large", 413)
    return raw


class HarnessInstructionsStore:
    """Per-owner global AEVRA.md files under ``<root>/instructions``."""

    def __init__(self, root):
        self.root = Path(root) if root is not None else None
        self._cache: dict[UUID, tuple[tuple, InstructionsView]] = {}
        self._locks: dict[UUID, threading.Lock] = {}
        self._guard = threading.Lock()

    def directory(self, owner: UUID) -> Path:
        if self.root is None or not isinstance(owner, UUID):
            raise InstructionsError("instructions_unavailable", 503)
        directory = self.root / "instructions" / str(owner)
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not stat.S_ISDIR(os.lstat(directory).st_mode):
                raise InstructionsError("instructions_unavailable", 503)
            os.chmod(directory.parent, 0o700)
            os.chmod(directory, 0o700)
        except OSError:
            raise InstructionsError("instructions_unavailable", 503) from None
        return directory

    def path(self, owner: UUID) -> Path:
        return self.directory(owner) / FILE_NAME

    def migrated(self, owner: UUID) -> bool:
        try:
            return (self.directory(owner) / "migration.json").is_file()
        except InstructionsError:
            return False

    @contextmanager
    def _locked(self, owner):
        directory = self.directory(owner)
        with self._guard:
            lock = self._locks.setdefault(owner, threading.Lock())
        with lock:
            try:
                descriptor = os.open(
                    directory / ".lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
            except OSError:
                raise InstructionsError("instructions_unavailable", 503) from None
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield directory
            finally:
                os.close(descriptor)

    def read(self, owner: UUID) -> InstructionsView:
        """Load the global file if it is a private regular file owned by this user."""
        path = self.path(owner)

        def view(state, **facts):
            values = dict(
                text="", bytes=0, truncated=False, sha256=None, updated_at=None
            )
            values.update(facts)
            return InstructionsView(state=state, path=str(path), **values)

        try:
            descriptor = os.open(path, _READ_FLAGS)
        except FileNotFoundError:
            self._cache.pop(owner, None)
            return view("absent", sha256=EMPTY_SHA256)
        except OSError as error:
            if error.errno == errno.ELOOP:
                LOGGER.warning("instructions_unsafe owner_id=%s", owner)
                return view("unsafe_permissions")
            LOGGER.warning("instructions_unreadable owner_id=%s", owner)
            return view("unreadable")
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o022
            ):
                LOGGER.warning("instructions_unsafe owner_id=%s", owner)
                return view("unsafe_permissions")
            key = (info.st_ino, info.st_mtime_ns, info.st_size)
            cached = self._cache.get(owner)
            if cached is not None and cached[0] == key and cached[1].path == str(path):
                return cached[1]
            head, digest, total = read_descriptor(descriptor)
        except OSError:
            LOGGER.warning("instructions_unreadable owner_id=%s", owner)
            return view("unreadable")
        finally:
            os.close(descriptor)
        result = view(
            "ok",
            text=decode_head(head),
            bytes=total,
            truncated=total > MAX_INSTRUCTIONS_BYTES,
            sha256=digest,
            updated_at=_iso(info.st_mtime),
        )
        self._cache[owner] = (key, result)
        return result

    def _current_sha256(self, path: Path) -> str | None:
        try:
            descriptor = os.open(path, _READ_FLAGS)
        except FileNotFoundError:
            return EMPTY_SHA256
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
            return read_descriptor(descriptor)[1]
        except OSError:
            return None
        finally:
            os.close(descriptor)

    def _replace(self, directory: Path, name: str, raw: bytes) -> None:
        descriptor, temporary = tempfile.mkstemp(prefix=".aevra-", dir=directory)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, directory / name)
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise InstructionsError("instructions_unavailable", 503) from None

    def write(self, owner: UUID, text, *, sha256_base: str | None) -> InstructionsView:
        """Replace the global file atomically; "" removes it. A stale base is refused."""
        raw = validate_text(text)
        with self._locked(owner) as directory:
            path = directory / FILE_NAME
            if sha256_base is not None and self._current_sha256(path) != sha256_base:
                raise InstructionsError("instructions_changed", 409)
            if raw.strip():
                self._replace(directory, FILE_NAME, raw)
            else:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    raise InstructionsError("instructions_unavailable", 503) from None
            self._cache.pop(owner, None)
        LOGGER.info("instructions_written owner_id=%s bytes=%d", owner, len(raw))
        return self.read(owner)

    def migrate(self, owner: UUID, text) -> tuple[bool, str | None]:
        """Write the browser's old default system message once, only over an empty file."""
        raw = validate_text(text)
        if not raw.strip():
            raise InstructionsError("instructions_input_invalid")
        with self._locked(owner) as directory:
            current = self.read(owner)
            if current.state != "absent" and (
                current.state != "ok" or current.text.strip()
            ):
                return False, "instructions_present"
            self._replace(directory, FILE_NAME, raw)
            record = {
                "source": "browser_system_prompt",
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
            self._replace(
                directory, "migration.json", json.dumps(record).encode("utf-8")
            )
            self._cache.pop(owner, None)
        LOGGER.info("instructions_migrated owner_id=%s bytes=%d", owner, len(raw))
        return True, None


def read_workspace_instructions(catalog, owner, workspace_id):
    """Read AEVRA.md at the root of one owned workspace; an unknown pair is workspace_not_found."""
    identifier = str(workspace_id)
    if catalog is None:
        return WorkspaceInstructionsView(identifier, None, "unavailable")
    name = next(
        (
            spec.name
            for spec in getattr(catalog, "specifications", ())
            if spec.owner_id == owner and spec.workspace_id == workspace_id
        ),
        None,
    )
    try:
        with catalog.open(owner, workspace_id) as workspace:
            try:
                with workspace.entry(FILE_NAME) as descriptor:
                    info = os.fstat(descriptor)
                    if not stat.S_ISREG(info.st_mode):
                        return WorkspaceInstructionsView(identifier, name, "unsafe")
                    head, digest, total = read_descriptor(descriptor)
            except WorkspaceAccessError as error:
                if error.code != "workspace_entry_unavailable":
                    state = (
                        "unsafe"
                        if error.code == "workspace_entry_unsafe"
                        else "unavailable"
                    )
                    return WorkspaceInstructionsView(identifier, name, state)
                # Tell an absent file from a symlink or another entry the kernel refused.
                try:
                    os.stat(FILE_NAME, dir_fd=workspace.fd, follow_symlinks=False)
                except FileNotFoundError:
                    return WorkspaceInstructionsView(
                        identifier, name, "absent", sha256=None
                    )
                except OSError:
                    return WorkspaceInstructionsView(identifier, name, "unavailable")
                return WorkspaceInstructionsView(identifier, name, "unsafe")
            except OSError:
                return WorkspaceInstructionsView(identifier, name, "unavailable")
    except WorkspaceAccessError as error:
        if error.code == "workspace_not_found":
            raise InstructionsError("workspace_not_found", 404) from None
        return WorkspaceInstructionsView(identifier, name, "unavailable")
    LOGGER.info(
        "workspace_instructions_read workspace_id=%s bytes=%d", identifier, total
    )
    return WorkspaceInstructionsView(
        identifier,
        name,
        "ok",
        text=decode_head(head),
        bytes=total,
        truncated=total > MAX_INSTRUCTIONS_BYTES,
        sha256=digest,
    )


def escape_instructions(text: str) -> str:
    """Quote host-marker lines, escape data tags and neutralize special literals (ADR-195)."""
    return neutralize(escape_data_tags(quote_host_markers(text)))[0]


def render_instructions(global_view=None, workspace_view=None) -> str:
    """Return the instruction blocks for the system message, or "" when both files are empty."""
    parts = []
    for view, header in (
        (global_view, INSTRUCTIONS_HEADER),
        (workspace_view, WORKSPACE_INSTRUCTIONS_HEADER),
    ):
        if view is None or view.state != "ok" or not view.text.strip():
            continue
        block = header + escape_instructions(view.text.strip())
        if view.truncated:
            block += INSTRUCTIONS_TRUNCATED
        parts.append(block)
    return "".join(parts)
