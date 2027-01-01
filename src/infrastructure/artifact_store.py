"""Keep owner-scoped files and artifacts on the harness disk with JSON manifests, a quota and LRU cleanup (ADR-202)."""

import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import unicodedata
from datetime import UTC, datetime
from uuid import UUID, uuid4

from src.application.services.file_storage_policy import PLAIN_TEXT_SUFFIXES
from src.application.services.recording_text import transcript

LOGGER = logging.getLogger(__name__)
MIB = 1024 * 1024
QUOTA_BYTES = 10 * 1024 * MIB
MAX_ITEM_BYTES = 50 * MIB
MAX_RUN_ARTIFACTS = 4
MAX_OWNER_ITEMS = 5000
MAX_MANIFEST_BYTES = 8192
FREE_RESERVE_BYTES = 2048 * MIB
CHUNK_BYTES = 1024 * 1024
# How the small text begins that is kept in the place of a recording (ADR-257).
RECORDING_HEAD = "Aevra: bản chép lời của tệp ghi âm.\n"
MAX_RECORDING_BYTES = 1024
# Directory names this store owns inside ASSISTANT_HARNESS_STATE_DIR (QĐ-6: harness disk, not Postgres).
KINDS = {"artifacts": "artifact", "files": "file"}
SOURCES = frozenset({"tool", "upload"})
MEDIA_BY_SUFFIX = {
    # Uploads that are only read (ADR-202 D14), served as text and never as their own type.
    **dict.fromkeys(PLAIN_TEXT_SUFFIXES, "text/plain"),
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf",
    "csv": "text/csv",
    "md": "text/markdown",
    "txt": "text/plain",
    "json": "application/json",
    "html": "text/html",
    "svg": "image/svg+xml",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    # Media generation v2 results (ADR-227): written only by the generation job manager.
    "mp4": "video/mp4",
    "wav": "audio/wav",
    # Songs of the chat tool music.generate (ADR-234).
    "mp3": "audio/mpeg",
}
RESERVED_NAMES = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", re.IGNORECASE)
TOOL_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
FIELDS = {
    "schema_version",
    "id",
    "owner_id",
    "kind",
    "name",
    "media_type",
    "size",
    "sha256",
    "source",
    "tool",
    "run_id",
    "created_at",
    "last_used_at",
}
# Only in the manifest of an edited copy: the id of the first file it was made from (ADR-252).
EDITED_FROM = "edited_from"


class ArtifactStoreError(Exception):
    """Carry one finite store failure code and HTTP status without paths or contents."""

    def __init__(self, code, status):
        """Keep only the public code and status."""
        self.code, self.status = code, status
        super().__init__(code)


def now_text():
    """Return a fixed-width UTC timestamp that sorts in time order."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def canonical_uuid(value):
    """Return the canonical text of a UUID or None for anything else."""
    try:
        text = str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        return None
    return text if text == value else None


def display_name(value):
    """Validate a host-chosen download name: NFC, no path or control syntax, a known suffix."""
    if type(value) is not str:
        raise ArtifactStoreError("invalid_artifact_name", 422)
    name = unicodedata.normalize("NFC", value)
    if (
        not name
        or name != value
        or name != name.strip()
        or name.startswith(".")
        or name.endswith(".")
        or "." not in name
        or len(name.encode("utf-8")) > 255
        or any(
            character in '/\\:%*?"<>|' or unicodedata.category(character)[0] == "C"
            for character in name
        )
        or RESERVED_NAMES.fullmatch(name.split(".", 1)[0])
    ):
        raise ArtifactStoreError("invalid_artifact_name", 422)
    suffix = name.rsplit(".", 1)[1].lower()
    if suffix not in MEDIA_BY_SUFFIX:
        raise ArtifactStoreError("artifact_type_unsupported", 415)
    return name, suffix


def validate_manifest(row, owner, kind, identifier):
    """Require the exact manifest schema bound to its directory owner, kind and identifier."""
    if (
        type(row) is not dict
        or set(row) - {EDITED_FROM} != FIELDS
        or row["schema_version"] != 1
    ):
        raise ValueError("manifest_fields")
    if (
        row["id"] != identifier
        or row["owner_id"] != owner
        or row["kind"] != KINDS[kind]
    ):
        raise ValueError("manifest_binding")
    _, suffix = display_name(row["name"])
    if row["media_type"] != MEDIA_BY_SUFFIX[suffix]:
        raise ValueError("manifest_media")
    if type(row["size"]) is not int or not 0 < row["size"] <= MAX_ITEM_BYTES:
        raise ValueError("manifest_size")
    if (
        type(row["sha256"]) is not str
        or re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) is None
    ):
        raise ValueError("manifest_digest")
    if row["source"] not in SOURCES:
        raise ValueError("manifest_source")
    if row["tool"] is not None and (
        type(row["tool"]) is not str or TOOL_NAME.fullmatch(row["tool"]) is None
    ):
        raise ValueError("manifest_tool")
    if row["run_id"] is not None and canonical_uuid(row["run_id"]) is None:
        raise ValueError("manifest_run")
    if EDITED_FROM in row and canonical_uuid(row[EDITED_FROM]) is None:
        raise ValueError("manifest_edited_from")
    for key in ("created_at", "last_used_at"):
        if type(row[key]) is not str:
            raise ValueError("manifest_time")
        datetime.fromisoformat(row[key])
    return row


def public(row):
    """Project a manifest for its owner without the owner identifier."""
    return {key: value for key, value in row.items() if key != "owner_id"}


class ArtifactStore:
    """Own the artifacts/ and files/ directories of one private harness state directory."""

    def __init__(
        self,
        root,
        *,
        quota_bytes=QUOTA_BYTES,
        free_reserve_bytes=FREE_RESERVE_BYTES,
        clock=now_text,
    ):
        """Open owner-only directories, take the process lock and index valid manifests."""
        self.quota, self.reserve, self.clock = quota_bytes, free_reserve_bytes, clock
        self.lock = threading.RLock()
        self.rootfd, self.kindfds, self.lockfd = None, {}, None
        self.items, self.unindexed = {}, {}
        # Page text of the kept files (PageStore), set by the app; None when there is none.
        self.pages = None
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
            self.rootfd = self.open_private(root)
            for kind in KINDS:
                try:
                    os.mkdir(kind, 0o700, dir_fd=self.rootfd)
                except FileExistsError:
                    pass
                self.kindfds[kind] = self.open_private(kind, self.rootfd)
            self.lockfd = os.dup(self.kindfds["artifacts"])
            fcntl.flock(self.lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.scan()
        except (OSError, ValueError):
            self.close()
            LOGGER.error("artifact_store_open_failed")
            raise ArtifactStoreError("artifact_store_unavailable", 503) from None
        LOGGER.info(
            "artifact_store_opened items=%d owners=%d",
            len(self.items),
            len({row["owner_id"] for row in self.items.values()}),
        )

    @staticmethod
    def open_private(name, dirfd=None):
        """Open one owner-only directory without following a symbolic link."""
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=dirfd,
        )
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            os.close(descriptor)
            raise ValueError("directory_not_private")
        return descriptor

    def close(self):
        """Release the process lock and every retained directory descriptor."""
        for descriptor in [self.lockfd, *self.kindfds.values(), self.rootfd]:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        self.lockfd, self.kindfds, self.rootfd = None, {}, None

    def owner_dir(self, kind, owner, create=False):
        """Open the owner's directory under one kind, creating it only for writes."""
        if create:
            try:
                os.mkdir(owner, 0o700, dir_fd=self.kindfds[kind])
            except FileExistsError:
                pass
        return self.open_private(owner, self.kindfds[kind])

    def scan(self):
        """Index valid manifests, delete unpublished temporaries and content without a manifest."""
        invalid = 0
        for kind, kindfd in self.kindfds.items():
            for owner in os.listdir(kindfd):
                if canonical_uuid(owner) is None:
                    invalid += 1
                    continue
                ownerfd = self.owner_dir(kind, owner)
                try:
                    names = set(os.listdir(ownerfd))
                    for name in sorted(names):
                        info = os.stat(name, dir_fd=ownerfd, follow_symlinks=False)
                        if name.startswith("pending-"):
                            os.unlink(name, dir_fd=ownerfd)
                            continue
                        if canonical_uuid(name) is not None:
                            if name + ".json" not in names:
                                os.unlink(name, dir_fd=ownerfd)
                                LOGGER.warning("artifact_store_orphan_removed")
                            continue
                        identifier = name[:-5] if name.endswith(".json") else ""
                        row = None
                        if canonical_uuid(identifier) is not None:
                            row = self.load_manifest(kind, owner, identifier, ownerfd)
                        if row is None:
                            # Unreadable entries keep counting against the quota until removed by hand.
                            invalid += 1
                            size = info.st_size
                            if identifier in names:
                                size += os.stat(
                                    identifier, dir_fd=ownerfd, follow_symlinks=False
                                ).st_size
                            self.unindexed[owner] = self.unindexed.get(owner, 0) + size
                            continue
                        self.items[UUID(identifier)] = row
                finally:
                    os.close(ownerfd)
        # Page text is only swept when every entry could be read.
        self.invalid = invalid
        if invalid:
            LOGGER.warning("artifact_store_invalid_entries count=%d", invalid)

    def load_manifest(self, kind, owner, identifier, ownerfd):
        """Return a manifest whose content file is a single private regular file of the declared size."""
        try:
            descriptor = os.open(
                identifier + ".json",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=ownerfd,
            )
            with os.fdopen(descriptor, "rb") as stream:
                raw = stream.read(MAX_MANIFEST_BYTES + 1)
            if len(raw) > MAX_MANIFEST_BYTES:
                raise ValueError("manifest_size")
            row = validate_manifest(json.loads(raw), owner, kind, identifier)
            info = os.stat(identifier, dir_fd=ownerfd, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size != row["size"]
            ):
                raise ValueError("content_mismatch")
            return row
        except (OSError, ValueError, TypeError, KeyError, ArtifactStoreError):
            return None

    def usage(self, owner):
        """Return the bytes the owner holds, including entries the store could not index."""
        key = str(owner)
        return self.unindexed.get(key, 0) + sum(
            row["size"] for row in self.items.values() if row["owner_id"] == key
        )

    def owned(self, owner, kind, identifier):
        """Return one indexed manifest of this owner and kind, hiding all others as absent."""
        row = self.items.get(identifier) if type(identifier) is UUID else None
        if (
            row is None
            or row["owner_id"] != str(owner)
            or row["kind"] != KINDS.get(kind)
        ):
            raise ArtifactStoreError(f"{KINDS.get(kind, 'artifact')}_not_found", 404)
        return row

    def list(self, owner, kind="artifacts"):
        """List the owner's manifests of one kind, newest first."""
        with self.lock:
            rows = [
                public(row)
                for row in self.items.values()
                if row["owner_id"] == str(owner) and row["kind"] == KINDS[kind]
            ]
        return sorted(rows, key=lambda row: row["created_at"], reverse=True)

    def get(self, owner, identifier, kind="artifacts"):
        """Return one owned manifest without counting it as a use."""
        with self.lock:
            return public(self.owned(owner, kind, identifier))

    def of_run(self, owner, run_id):
        """The manifests of everything one turn stored for its owner."""
        with self.lock:
            return [
                public(row)
                for row in self.items.values()
                if row["owner_id"] == str(owner) and row["run_id"] == str(run_id)
            ]

    def remove_unused(self, owner, identifiers):
        """Delete those of the named artifacts nobody has used yet; return how many.

        One that was opened since it was made, or that another file is an edited copy of, stays.
        """
        removed = 0
        with self.lock:
            sources = {
                row.get(EDITED_FROM)
                for row in self.items.values()
                if row["owner_id"] == str(owner)
            }
            for identifier in identifiers:
                row = self.items.get(UUID(str(identifier)))
                if (
                    row is None
                    or row["owner_id"] != str(owner)
                    or row["kind"] != KINDS["artifacts"]
                    or row["last_used_at"] != row["created_at"]
                    or row["id"] in sources
                ):
                    continue
                try:
                    self.delete(row)
                except OSError:
                    LOGGER.error(
                        "artifact_store_delete_failed artifact_id=%s", row["id"]
                    )
                    continue
                removed += 1
        LOGGER.info("artifact_unused_removed owner_id=%s count=%d", owner, removed)
        return removed

    def summary(self, owner):
        """Report the owner's usage against the quota."""
        with self.lock:
            return dict(used_bytes=self.usage(owner), quota_bytes=self.quota)

    def plan_eviction(self, owner, needed, source="upload"):
        """Return the owner's least recently used items to delete so the new item fits quota and count.

        A tool write (``source="tool"``) may only evict earlier tool-made artifacts, never the
        owner's kept uploads or other files; when that is not enough it is refused with
        artifact_quota_exceeded. Nothing is deleted here, so a refusal leaves every item in place.
        """
        key = str(owner)
        rows = [row for row in self.items.values() if row["owner_id"] == key]
        candidates = sorted(
            (
                row
                for row in rows
                if source != "tool"
                or (row["source"] == "tool" and row["kind"] == KINDS["artifacts"])
            ),
            key=lambda row: row["last_used_at"],
        )
        used, count, victims = self.usage(owner), len(rows), []
        for row in candidates:
            if used + needed <= self.quota and count < MAX_OWNER_ITEMS:
                break
            victims.append(row)
            used -= row["size"]
            count -= 1
        if used + needed > self.quota or count >= MAX_OWNER_ITEMS:
            raise ArtifactStoreError("artifact_quota_exceeded", 413)
        return victims

    def evict(self, owner, victims):
        """Delete planned items; callers hold the lock and checked free space first."""
        for row in victims:
            try:
                self.delete(row)
            except OSError:
                LOGGER.error("artifact_store_evict_failed owner_id=%s", owner)
                raise ArtifactStoreError("artifact_store_unavailable", 503) from None
        if victims:
            LOGGER.info(
                "artifact_store_evicted owner_id=%s count=%d", owner, len(victims)
            )

    def admit(self, owner, kind, run_id, size, staged, source="upload"):
        """Check run limit, quota and free-space reserve before anything is deleted; return the victims.

        ``staged`` says whether the new bytes are already on disk, so free space already paid them.
        """
        if self.rootfd is None:
            raise ArtifactStoreError("artifact_store_unavailable", 503)
        if (
            kind == "artifacts"
            and run_id is not None
            and sum(
                row["run_id"] == str(run_id) and row["kind"] == "artifact"
                for row in self.items.values()
            )
            >= MAX_RUN_ARTIFACTS
        ):
            raise ArtifactStoreError("artifact_run_limit", 429)
        victims = self.plan_eviction(owner, size, source)
        try:
            free = self.free_bytes()
        except OSError:
            raise ArtifactStoreError("artifact_store_unavailable", 503) from None
        released = sum(row["size"] for row in victims)
        if free + released - (0 if staged else size) < self.reserve:
            raise ArtifactStoreError("artifact_store_full", 507)
        return victims

    def free_bytes(self):
        """Return the bytes an unprivileged writer may still use on the store's filesystem."""
        info = os.fstatvfs(self.rootfd)
        return info.f_bavail * info.f_frsize

    def put(
        self,
        owner,
        content,
        *,
        name,
        kind="artifacts",
        source="tool",
        tool=None,
        run_id=None,
        reuse=False,
        unless=(),
        edited_from=None,
    ):
        """Publish one new item atomically: content first, then the manifest that makes it visible.

        With ``reuse`` an existing item of the same owner, kind, name and digest is marked as used
        and returned instead, so re-attaching one file does not fill the quota with copies;
        the ids in ``unless`` are not taken for it. ``edited_from`` is the id of the file an
        edited copy was made from; a copy of a copy keeps the first one.
        """
        if type(owner) is not UUID or kind not in KINDS:
            raise ArtifactStoreError("invalid_artifact_request", 422)
        name, suffix = display_name(name)
        if type(content) is not bytes or not content:
            raise ArtifactStoreError("artifact_empty", 422)
        if len(content) > min(MAX_ITEM_BYTES, self.quota):
            raise ArtifactStoreError("artifact_too_large", 413)
        if source not in SOURCES or (
            tool is not None
            and (type(tool) is not str or TOOL_NAME.fullmatch(tool) is None)
        ):
            raise ArtifactStoreError("invalid_artifact_request", 422)
        if any(
            value is not None and type(value) is not UUID
            for value in (run_id, edited_from)
        ):
            raise ArtifactStoreError("invalid_artifact_request", 422)
        with self.lock:
            self.admit(owner, kind, run_id, len(content), False, source)
        identifier = uuid4()
        digest = hashlib.sha256(content).hexdigest()
        if reuse:
            with self.lock:
                if self.rootfd is None:
                    raise ArtifactStoreError("artifact_store_unavailable", 503)
                same = [
                    row
                    for row in self.items.values()
                    if row["owner_id"] == str(owner)
                    and row["kind"] == KINDS[kind]
                    and row["name"] == name
                    and row["sha256"] == digest
                    and row["id"] not in unless
                ]
                if same:
                    try:
                        row = self.touch(max(same, key=lambda item: item["created_at"]))
                    except (OSError, ValueError):
                        LOGGER.error("artifact_store_write_failed owner_id=%s", owner)
                        raise ArtifactStoreError(
                            "artifact_store_unavailable", 503
                        ) from None
                    LOGGER.info(
                        "artifact_reused kind=%s artifact_id=%s owner_id=%s bytes=%d",
                        row["kind"],
                        row["id"],
                        owner,
                        row["size"],
                    )
                    return public(row)
        ownerfd = temporary = None
        try:
            # Write and sync the bytes outside the lock so listings never wait on disk I/O.
            ownerfd = self.owner_dir(kind, str(owner), create=True)
            temporary = self.stage(ownerfd, content)
            with self.lock:
                self.evict(
                    owner, self.admit(owner, kind, run_id, len(content), True, source)
                )
                stamp = self.clock()
                row = dict(
                    schema_version=1,
                    id=str(identifier),
                    owner_id=str(owner),
                    kind=KINDS[kind],
                    name=name,
                    media_type=MEDIA_BY_SUFFIX[suffix],
                    size=len(content),
                    sha256=digest,
                    source=source,
                    tool=tool,
                    run_id=None if run_id is None else str(run_id),
                    created_at=stamp,
                    last_used_at=stamp,
                )
                if edited_from is not None:
                    before = self.items.get(edited_from) or {}
                    own = before.get("owner_id") == str(owner)
                    row[EDITED_FROM] = (own and before.get(EDITED_FROM)) or str(
                        edited_from
                    )
                try:
                    os.replace(
                        temporary,
                        str(identifier),
                        src_dir_fd=ownerfd,
                        dst_dir_fd=ownerfd,
                    )
                    temporary = None
                    os.fsync(ownerfd)
                    self.publish(ownerfd, str(identifier) + ".json", self.encode(row))
                except (OSError, ValueError):
                    for item in (str(identifier) + ".json", str(identifier)):
                        try:
                            os.unlink(item, dir_fd=ownerfd)
                        except OSError:
                            pass
                    raise
                self.items[identifier] = row
        except (OSError, ValueError):
            LOGGER.error("artifact_store_write_failed owner_id=%s", owner)
            raise ArtifactStoreError("artifact_store_unavailable", 503) from None
        finally:
            if ownerfd is not None:
                if temporary is not None:
                    try:
                        os.unlink(temporary, dir_fd=ownerfd)
                    except OSError:
                        pass
                os.close(ownerfd)
        LOGGER.info(
            "artifact_stored kind=%s artifact_id=%s owner_id=%s media_type=%s bytes=%d source=%s tool=%s",
            row["kind"],
            identifier,
            owner,
            row["media_type"],
            row["size"],
            source,
            tool,
        )
        return public(row)

    @staticmethod
    def encode(row):
        """Serialize a manifest compactly within its size bound."""
        raw = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ValueError("manifest_size")
        return raw

    @staticmethod
    def stage(dirfd, data):
        """Write and sync a private temporary that the next scan removes if it is never published."""
        temporary = "pending-" + uuid4().hex
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dirfd,
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=dirfd)
            except OSError:
                pass
            raise
        return temporary

    @staticmethod
    def publish(dirfd, name, data):
        """Write a private temporary, sync it and rename it into place, then sync the directory."""
        temporary = "pending-" + uuid4().hex
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dirfd,
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
            os.fsync(dirfd)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=dirfd)
            except OSError:
                pass
            raise

    def open(self, owner, identifier, kind="artifacts"):
        """Open owned content after checking its size and digest, and record the use for LRU.

        For a recording that is its transcript as far as it goes, and the row says the size and the
        digest of that text (ADR-257).

        The digest is computed outside the lock, so listings never wait on a large hash.
        Content files are never rewritten in place, so the checked descriptor stays valid.
        """
        with self.lock:
            row = self.owned(owner, kind, identifier)
        ownerfd = None
        stream = None
        touched = None
        try:
            ownerfd = self.owner_dir(kind, row["owner_id"])
            descriptor = os.open(
                row["id"],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=ownerfd,
            )
            stream = os.fdopen(descriptor, "rb")
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != row["size"]:
                raise ValueError("content_mismatch")
            digest = hashlib.sha256()
            while chunk := stream.read(CHUNK_BYTES):
                digest.update(chunk)
            if digest.hexdigest() != row["sha256"]:
                raise ValueError("content_mismatch")
            stream.seek(0)
            with self.lock:
                current = self.items.get(identifier)
                if current is not None and current["sha256"] == row["sha256"]:
                    touched = self.touch(current)
        except (OSError, ValueError):
            if stream is not None:
                stream.close()
            LOGGER.error("artifact_store_read_failed artifact_id=%s", identifier)
            raise ArtifactStoreError("artifact_unavailable", 503) from None
        finally:
            if ownerfd is not None:
                os.close(ownerfd)
        if touched is None:
            # Removed or evicted while it was being checked: absent, like any other id.
            stream.close()
            raise ArtifactStoreError(f"{row['kind']}_not_found", 404)
        LOGGER.info(
            "artifact_opened kind=%s artifact_id=%s owner_id=%s bytes=%d",
            row["kind"],
            identifier,
            owner,
            row["size"],
        )
        return self.opened(public(touched), owner, stream)

    def opened(self, row, owner, stream):
        """(row, stream) as given, or with the transcript when the file stands for a recording."""
        if self.pages is None or row["size"] > MAX_RECORDING_BYTES:
            return row, stream
        try:
            kept = stream.read()
            stream.seek(0)
            if not kept.startswith(RECORDING_HEAD.encode("utf-8")):
                return row, stream
            record = self.pages.record(owner, row["sha256"])
            if record is None or "seconds" not in record:
                return row, stream
            saved = self.pages.texts(owner, row["sha256"])
            text = transcript(record, row["name"], saved).encode("utf-8")
            heard = tempfile.TemporaryFile()
            heard.write(text)
            heard.seek(0)
        except Exception as error:
            stream.close()
            LOGGER.error(
                "artifact_transcript_failed artifact_id=%s error=%s",
                row["id"],
                type(error).__name__,
            )
            raise ArtifactStoreError("artifact_unavailable", 503) from None
        stream.close()
        digest = hashlib.sha256(text).hexdigest()
        return {**row, "size": len(text), "sha256": digest}, heard

    def touch(self, row):
        """Record one use of an indexed item for LRU; callers hold the lock."""
        kind = next(key for key, value in KINDS.items() if value == row["kind"])
        ownerfd = self.owner_dir(kind, row["owner_id"])
        try:
            touched = {**row, "last_used_at": self.clock()}
            self.publish(ownerfd, row["id"] + ".json", self.encode(touched))
        finally:
            os.close(ownerfd)
        self.items[UUID(row["id"])] = touched
        return touched

    def delete(self, row):
        """Unpublish the manifest first, then remove the content; callers hold the lock."""
        kind = next(key for key, value in KINDS.items() if value == row["kind"])
        ownerfd = self.owner_dir(kind, row["owner_id"])
        try:
            os.unlink(row["id"] + ".json", dir_fd=ownerfd)
            try:
                os.unlink(row["id"], dir_fd=ownerfd)
            except FileNotFoundError:
                pass
            os.fsync(ownerfd)
        finally:
            os.close(ownerfd)
        self.items.pop(UUID(row["id"]), None)
        self.forget_pages(row)

    def forget_pages(self, row):
        """Drop the page text of a deleted item unless the owner keeps the same bytes elsewhere.

        Still under the lock, so a new upload of the same file cannot come in between.
        """
        if self.pages is None or any(
            item["owner_id"] == row["owner_id"] and item["sha256"] == row["sha256"]
            for item in self.items.values()
        ):
            return
        try:
            self.pages.forget(row["owner_id"], row["sha256"])
        except Exception as error:
            LOGGER.error(
                "artifact_pages_forget_failed artifact_id=%s error=%s",
                row["id"],
                type(error).__name__,
            )

    def remove(self, owner, identifier, kind="artifacts"):
        """Delete one owned item on request."""
        with self.lock:
            row = self.owned(owner, kind, identifier)
            try:
                self.delete(row)
            except OSError:
                LOGGER.error("artifact_store_delete_failed artifact_id=%s", identifier)
                raise ArtifactStoreError("artifact_store_unavailable", 503) from None
        LOGGER.info(
            "artifact_removed kind=%s artifact_id=%s owner_id=%s",
            row["kind"],
            identifier,
            owner,
        )
        return {"removed": True}
