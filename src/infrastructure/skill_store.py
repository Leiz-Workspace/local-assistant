"""Persist owner-installed skill manifests in the harness state directory so /skill survives restarts (ADR-202).

Legacy (ADR-210 §5.7): JSON manifests for `/runs` and HAR-008 only; chat uses SKILL.md
skills (src/infrastructure/skill_library.py) and never reads these.
"""

import hashlib
import json
import logging
import os
import re
import stat
from uuid import UUID, uuid4

from src.application.services.skill_contract import (
    MAX_INSTALLATIONS,
    MAX_MANIFEST_BYTES,
)

LOGGER = logging.getLogger(__name__)
DIRECTORY = "skills"
# JSON escaping can at most double the manifest; the rest is fixed metadata.
MAX_RECORD_BYTES = 2 * MAX_MANIFEST_BYTES + 1024
FIELDS = {
    "schema_version",
    "installation_id",
    "owner_id",
    "workspace_id",
    "sha256",
    "manifest",
}


class SkillStoreError(Exception):
    """Expose one finite persistence failure without paths or manifest text."""


def canonical(value):
    """Return True for the canonical text of a UUID."""
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


def validate_record(row, name):
    """Require the exact record schema, a canonical identity and a manifest matching its digest."""
    if type(row) is not dict or set(row) != FIELDS or row["schema_version"] != 1:
        raise ValueError("record_fields")
    if not all(
        canonical(row[key]) for key in ("installation_id", "owner_id", "workspace_id")
    ):
        raise ValueError("record_identity")
    if row["installation_id"] + ".json" != name:
        raise ValueError("record_name")
    if type(row["manifest"]) is not str or type(row["sha256"]) is not str:
        raise ValueError("record_manifest")
    raw = row["manifest"].encode("utf-8")
    if (
        not 0 < len(raw) <= MAX_MANIFEST_BYTES
        or hashlib.sha256(raw).hexdigest() != row["sha256"]
    ):
        raise ValueError("record_digest")
    return row


class SkillStore:
    """Own the skills/ directory: one JSON record per exact owner-reviewed installation."""

    def __init__(self, root):
        """Open or create the owner-only directory and remove unpublished temporaries."""
        self.fd = None
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
            rootfd = os.open(
                root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            )
            try:
                try:
                    os.mkdir(DIRECTORY, 0o700, dir_fd=rootfd)
                except FileExistsError:
                    pass
                self.fd = os.open(
                    DIRECTORY,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=rootfd,
                )
            finally:
                os.close(rootfd)
            info = os.fstat(self.fd)
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("directory_not_private")
            for name in os.listdir(self.fd):
                if name.startswith("pending-"):
                    os.unlink(name, dir_fd=self.fd)
        except (OSError, ValueError):
            self.close()
            LOGGER.error("skill_store_open_failed")
            raise SkillStoreError("skill_store_unavailable") from None
        LOGGER.info("skill_store_opened")

    def close(self):
        """Release the directory descriptor."""
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None

    def load(self):
        """Return valid records; invalid ones stay on disk, are logged and are never restored."""
        records, invalid = [], 0
        for name in sorted(os.listdir(self.fd)):
            try:
                if re.fullmatch(r"[0-9a-f-]{36}\.json", name) is None:
                    raise ValueError("record_name")
                descriptor = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                    dir_fd=self.fd,
                )
                with os.fdopen(descriptor, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("record_file")
                    raw = stream.read(MAX_RECORD_BYTES + 1)
                if len(raw) > MAX_RECORD_BYTES:
                    raise ValueError("record_size")
                records.append(validate_record(json.loads(raw), name))
            except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
                invalid += 1
            if len(records) > MAX_INSTALLATIONS:
                raise SkillStoreError("skill_store_capacity")
        if invalid:
            LOGGER.warning("skill_store_invalid_records count=%d", invalid)
        LOGGER.info("skill_store_loaded records=%d", len(records))
        return records

    def save(self, installed, raw):
        """Publish one installation record atomically."""
        temporary = "pending-" + uuid4().hex
        try:
            record = dict(
                schema_version=1,
                installation_id=str(installed.identifier),
                owner_id=str(installed.owner_id),
                workspace_id=str(installed.workspace_id),
                sha256=hashlib.sha256(raw).hexdigest(),
                manifest=raw.decode("utf-8"),
            )
            name = record["installation_id"] + ".json"
            validate_record(record, name)
            data = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=self.fd,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data.encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        except (OSError, ValueError, TypeError, UnicodeError):
            try:
                os.unlink(temporary, dir_fd=self.fd)
            except (OSError, TypeError):
                pass
            LOGGER.error("skill_store_write_failed")
            raise SkillStoreError("skill_store_unavailable") from None
        LOGGER.info("skill_store_saved install_id=%s", installed.identifier)

    def remove(self, identifier):
        """Delete one installation record; an already absent record is not an error."""
        try:
            os.unlink(str(identifier) + ".json", dir_fd=self.fd)
            os.fsync(self.fd)
        except FileNotFoundError:
            pass
        except (OSError, TypeError):
            LOGGER.error("skill_store_remove_failed install_id=%s", identifier)
            raise SkillStoreError("skill_store_unavailable") from None
        LOGGER.info("skill_store_removed install_id=%s", identifier)
