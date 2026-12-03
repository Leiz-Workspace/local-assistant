"""Small owner-scoped, human-editable memory file for the harness.

The file is evidence only.  It is never interpreted as policy or executable instructions.
Writes use an explicit host approval token and atomic replacement.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from uuid import UUID

MAX_MEMORY_BYTES = 32 * 1024


class MemoryError(Exception):
    def __init__(self, code: str, status: int = 422):
        self.code, self.status = code, status
        super().__init__(code)


class HarnessMemoryStore:
    def __init__(self, root):
        self.root = Path(root) if root is not None else None

    def _path(self, owner: UUID) -> Path:
        if self.root is None or not isinstance(owner, UUID):
            raise MemoryError("memory_unavailable", 503)
        directory = self.root / "memory"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        return directory / f"{owner}.md"

    def load(self, owner: UUID) -> str:
        path = self._path(owner)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return ""
        except OSError:
            raise MemoryError("memory_unavailable", 503) from None
        if len(data) > MAX_MEMORY_BYTES:
            raise MemoryError("memory_too_large", 413)
        return data.decode("utf-8", "replace")

    def remember(self, owner: UUID, text: str, *, approved: bool = False) -> str:
        if not approved:
            raise MemoryError("approval_required", 409)
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode()) > MAX_MEMORY_BYTES
        ):
            raise MemoryError("memory_input_invalid")
        path = self._path(owner)
        directory = path.parent
        fd, temporary = tempfile.mkstemp(prefix=".memory-", dir=directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(text.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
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
            raise MemoryError("memory_unavailable", 503) from None
        return "memory_saved"
