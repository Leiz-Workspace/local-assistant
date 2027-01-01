"""Keep what unfinished answers got so far, one private folder per owner (ADR-259).

``<turn_id>.jsonl`` holds one JSON record per line and is only appended; ``<turn_id>.done`` holds
the frames of a finished answer. This is a working copy for a restart, never a saved chat.
"""

import errno
import fcntl
import json
import logging
import os
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from src.infrastructure.artifact_store import (
    FREE_RESERVE_BYTES,
    MIB,
    ArtifactStore,
    canonical_uuid,
)

LOGGER = logging.getLogger(__name__)
# Raised only when the meaning of the records changes; another format is not replayed.
FORMAT = 1
MAX_TURN_BYTES = 16 * MIB
MAX_OWNER_BYTES = 64 * MIB
MAX_OWNER_TURNS = 16
MAX_TOTAL_BYTES = 512 * MIB
UNFINISHED_SECONDS = 24 * 3600
FINISHED_SECONDS = 6 * 3600
# How long an answer that a page has stored stays for the other tabs.
RECEIVED_SECONDS = 300
LOG, DONE = ".jsonl", ".done"
PENDING = "pending-"


class TurnStoreError(Exception):
    """Carry one finite code.

    turn_exists, turn_not_found, turn_closed, turn_too_large, turn_store_full, turn_damaged,
    turn_format, invalid_turn_request or turn_store_unavailable.
    """

    def __init__(self, code):
        """Keep only the code."""
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class KeptTurn:
    """One kept turn as the folder shows it; ``changed`` is its last activity in seconds."""

    owner: str
    turn_id: str
    finished: bool
    size: int
    changed: float


def encode(value):
    """One record as a line; half a surrogate pair, which UTF-8 cannot hold, is escaped."""
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    except UnicodeEncodeError:
        raw = json.dumps(value, separators=(",", ":")).encode()
    return raw + b"\n"


def decode(raw):
    """The whole records of a log; a last line that was torn by a power cut is left out."""
    rows = []
    lines = raw.split(b"\n")
    for place, line in enumerate(lines[:-1]):
        try:
            row = json.loads(line)
            if type(row) is not dict or type(row.get("r")) is not str:
                raise ValueError("record_fields")
        except (ValueError, RecursionError):
            if place == len(lines) - 2:
                break
            raise TurnStoreError("turn_damaged") from None
        rows.append(row)
    return rows


class TurnLog:
    """Write the records of one turn; only its current attempt may, and nobody once it is closed.

    ``close_attempt`` and ``stop`` only set marks, so the event loop may call them. The other
    methods do disk work: call them in a thread, one after another.
    """

    def __init__(self, store, owner, turn_id):
        """Bind the turn; no attempt may write yet."""
        self.store, self.owner, self.turn_id = store, str(owner), str(turn_id)
        self.attempt, self.stopped = None, False

    def close_attempt(self):
        """Refuse every later line of the current attempt."""
        self.attempt = None

    def stop(self):
        """Refuse every later line of this turn for good."""
        self.stopped, self.attempt = True, None

    def start(self, attempt):
        """Write that an attempt begins and let it write."""
        if self.stopped:
            raise TurnStoreError("turn_closed")
        self.store.append(self.owner, self.turn_id, {"r": "run", "a": attempt})
        self.attempt = attempt
        if self.stopped:
            self.attempt = None
            raise TurnStoreError("turn_closed")

    def append(self, attempt, row, sync=False):
        """Write one line of ``attempt``, on disk before it returns with ``sync``."""
        self.store.append(
            self.owner,
            self.turn_id,
            {**row, "a": attempt},
            sync=sync,
            allowed=lambda: not self.stopped and self.attempt == attempt,
        )

    def yielded(self, attempt, why):
        """Write that an attempt ended through no fault of its own; it writes no more."""
        self.attempt = None
        if not self.stopped:
            row = {"r": "yielded", "a": attempt, "why": why}
            self.store.append(self.owner, self.turn_id, row)


class TurnStore:
    """Own one private directory of unfinished and undelivered answers.

    Methods do disk work: call them off the event loop. ``clock`` gives seconds since 1970.
    """

    def __init__(
        self,
        root,
        *,
        clock=time.time,
        turn_bytes=MAX_TURN_BYTES,
        owner_bytes=MAX_OWNER_BYTES,
        owner_turns=MAX_OWNER_TURNS,
        total_bytes=MAX_TOTAL_BYTES,
        reserve_bytes=FREE_RESERVE_BYTES,
    ):
        """Open the owner-only directory, lock it and measure what it holds."""
        self.clock, self.reserve = clock, reserve_bytes
        self.turn_bytes, self.owner_bytes = turn_bytes, owner_bytes
        self.owner_turns, self.total_bytes = owner_turns, total_bytes
        self.lock = threading.RLock()
        self.rootfd = None
        # {(owner, turn id, suffix): [size, last activity]}.
        self.sizes = {}
        # The one writer of each turn in use, so that a new attempt shuts the one before it out.
        self.logs = {}
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
            self.rootfd = ArtifactStore.open_private(root)
            fcntl.flock(self.rootfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._scan()
        except (OSError, ValueError):
            self.close()
            LOGGER.error("turn_store_open_failed")
            raise TurnStoreError("turn_store_unavailable") from None
        LOGGER.info(
            "turn_store_opened turns=%d bytes=%d", len(self.sizes), self.total()
        )

    def close(self):
        """Release the directory and its lock; later calls are refused."""
        with self.lock:
            if self.rootfd is not None:
                os.close(self.rootfd)
            self.rootfd = None

    def total(self):
        """How many bytes all kept turns take."""
        with self.lock:
            return sum(size for size, _ in self.sizes.values())

    def _scan(self):
        """Measure every kept turn and remove what a killed app left half written."""
        for owner in os.listdir(self.rootfd):
            if canonical_uuid(owner) is None:
                continue
            try:
                folder = ArtifactStore.open_private(owner, self.rootfd)
            except (OSError, ValueError):
                # A link or a folder others can read: it is never followed.
                LOGGER.warning("turn_store_folder_refused")
                continue
            try:
                names = set(os.listdir(folder))
                for name in names:
                    turn_id, suffix = os.path.splitext(name)
                    if name.startswith(PENDING):
                        os.unlink(name, dir_fd=folder)
                    elif suffix == LOG and turn_id + DONE in names:
                        # The finished answer wins over the record it was made from.
                        os.unlink(name, dir_fd=folder)
                    elif suffix in (LOG, DONE) and canonical_uuid(turn_id) is not None:
                        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode):
                            row = [info.st_size, info.st_mtime]
                            self.sizes[owner, turn_id, suffix] = row
            finally:
                os.close(folder)

    @contextmanager
    def _folder(self, owner, *turn_ids, create=False):
        """Hold the lock and yield a descriptor of the owner's folder; finite errors only."""
        if any(canonical_uuid(name) is None for name in (owner, *turn_ids)):
            raise TurnStoreError("invalid_turn_request")
        with self.lock:
            if self.rootfd is None:
                raise TurnStoreError("turn_store_unavailable")
            folder = None
            try:
                if create:
                    try:
                        os.mkdir(owner, 0o700, dir_fd=self.rootfd)
                        os.fsync(self.rootfd)
                    except FileExistsError:
                        pass
                folder = ArtifactStore.open_private(owner, self.rootfd)
                yield folder
            except FileNotFoundError:
                raise TurnStoreError("turn_not_found") from None
            except (OSError, ValueError) as error:
                full = getattr(error, "errno", None) in (errno.ENOSPC, errno.EDQUOT)
                code = "turn_store_full" if full else "turn_store_unavailable"
                LOGGER.error("turn_store_failed owner_id=%s code=%s", owner, code)
                raise TurnStoreError(code) from None
            finally:
                if folder is not None:
                    os.close(folder)

    def _admit(self, owner, turn_id, more, before=0, new=False):
        """Refuse ``more`` bytes over a limit; delivered or waiting finished answers go first."""
        if before + more > self.turn_bytes:
            raise TurnStoreError("turn_too_large")
        info = os.fstatvfs(self.rootfd)
        if info.f_bavail * info.f_frsize - more < self.reserve:
            raise TurnStoreError("turn_store_full")

        def over(own):
            kept = [
                (key, size)
                for key, (size, _) in self.sizes.items()
                if not own or key[0] == owner
            ]
            used = sum(size for _, size in kept) + more
            if own:
                return used > self.owner_bytes or len(kept) + new > self.owner_turns
            return used > self.total_bytes

        for own in (True, False):
            old = sorted(
                (row[1], key)
                for key, row in self.sizes.items()
                if key[2] == DONE and key[1] != turn_id and (not own or key[0] == owner)
            )
            while over(own):
                if not old:
                    raise TurnStoreError("turn_store_full")
                _, (other, gone, _) = old.pop(0)
                LOGGER.info("turn_store_evicted owner_id=%s turn_id=%s", other, gone)
                self.delete(other, gone)

    def create(self, owner, turn_id, head):
        """Write the first line of a new turn to disk; return the log for its later lines.

        ``head`` is {"conversation_id", "run_id", "body"}.
        """
        owner, turn_id = str(owner), str(turn_id)
        raw = encode({"r": "head", "v": FORMAT, "at": self.clock(), **head})
        with self._folder(owner, turn_id, create=True) as folder:
            if any((owner, turn_id, suffix) in self.sizes for suffix in (LOG, DONE)):
                raise TurnStoreError("turn_exists")
            self._admit(owner, turn_id, len(raw), new=True)
            try:
                descriptor = os.open(
                    turn_id + LOG,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                    dir_fd=folder,
                )
            except FileExistsError:
                raise TurnStoreError("turn_exists") from None
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(folder)
            except BaseException:
                self._unlink(folder, turn_id + LOG)
                raise
            self.sizes[owner, turn_id, LOG] = [len(raw), self.clock()]
            self.logs.pop((owner, turn_id), None)
        return self.log(owner, turn_id)

    def log(self, owner, turn_id):
        """The writer of a turn that is there already."""
        with self.lock:
            key = str(owner), str(turn_id)
            return self.logs.setdefault(key, TurnLog(self, *key))

    def append(self, owner, turn_id, row, *, sync=True, allowed=None):
        """Add one line to a turn that is there; a deleted one never comes back.

        ``allowed`` is asked under the lock, right before the line is written.
        """
        raw = encode(row)
        key = (owner, turn_id, LOG)
        with self._folder(owner, turn_id) as folder:
            if allowed is not None and not allowed():
                raise TurnStoreError("turn_closed")
            if key not in self.sizes:
                raise TurnStoreError("turn_not_found")
            size = self.sizes[key][0]
            self._admit(owner, turn_id, len(raw), before=size)
            descriptor = os.open(
                turn_id + LOG,
                os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=folder,
            )
            try:
                if os.write(descriptor, raw) != len(raw):
                    # A part of a line in the middle would spoil what comes after it.
                    os.ftruncate(descriptor, size)
                    raise OSError(errno.ENOSPC, "short_write")
            except BaseException:
                os.close(descriptor)
                raise
            self.sizes[key] = [size + len(raw), self.clock()]
        # Outside the lock: a slow disk must not hold up the other turns.
        try:
            if sync:
                os.fsync(descriptor)
        except OSError:
            LOGGER.error("turn_store_failed owner_id=%s code=sync", owner)
            raise TurnStoreError("turn_store_unavailable") from None
        finally:
            os.close(descriptor)

    def read(self, owner, turn_id):
        """Every record of an unfinished turn, its head first; what was torn is cut off."""
        owner, turn_id = str(owner), str(turn_id)
        with self._folder(owner, turn_id) as folder:
            raw = self._bytes(folder, turn_id + LOG)
            rows = decode(raw)
            if not rows or rows[0]["r"] != "head":
                raise TurnStoreError("turn_damaged")
            if rows[0].get("v") != FORMAT:
                raise TurnStoreError("turn_format")
            whole = sum(
                len(line) + 1 for line in raw.split(b"\n", len(rows))[: len(rows)]
            )
            if whole < len(raw):
                # The next line must not be added to half a line.
                descriptor = os.open(
                    turn_id + LOG,
                    os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=folder,
                )
                try:
                    os.ftruncate(descriptor, whole)
                finally:
                    os.close(descriptor)
                LOGGER.warning("turn_store_torn_line_removed turn_id=%s", turn_id)
                self.sizes[owner, turn_id, LOG][0] = whole
        return rows

    def _bytes(self, folder, name):
        """The content of one private regular file."""
        descriptor = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=folder,
        )
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("not_a_file")
            return stream.read(self.turn_bytes + 1)

    def finish(self, owner, turn_id, frames, conversation_id=None):
        """Keep the frames of a finished answer in the place of its record."""
        owner, turn_id = str(owner), str(turn_id)
        raw = encode(
            {
                "r": "done",
                "v": FORMAT,
                "conversation_id": conversation_id and str(conversation_id),
                "frames": list(frames),
            }
        )
        with self._folder(owner, turn_id) as folder:
            if (owner, turn_id, LOG) not in self.sizes:
                raise TurnStoreError("turn_not_found")
            self._admit(owner, turn_id, len(raw))
            temporary = PENDING + turn_id
            self._unlink(folder, temporary)
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=folder,
            )
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(
                    temporary, turn_id + DONE, src_dir_fd=folder, dst_dir_fd=folder
                )
            except BaseException:
                self._unlink(folder, temporary)
                raise
            os.fsync(folder)
            self.sizes[owner, turn_id, DONE] = [len(raw), self.clock()]
            self._unlink(folder, turn_id + LOG)
            self.sizes.pop((owner, turn_id, LOG), None)
            self.logs.pop((owner, turn_id), None)

    def finished(self, owner, turn_id):
        """{"conversation_id", "frames"} of a finished answer."""
        owner, turn_id = str(owner), str(turn_id)
        with self._folder(owner, turn_id) as folder:
            try:
                row = json.loads(self._bytes(folder, turn_id + DONE))
                if row["v"] != FORMAT or type(row["frames"]) is not list:
                    raise ValueError("record_fields")
            except (ValueError, KeyError, TypeError, RecursionError):
                raise TurnStoreError("turn_damaged") from None
        return {key: row.get(key) for key in ("conversation_id", "frames")}

    def received(self, owner, turn_id):
        """Let a finished answer that a page has stored go in RECEIVED_SECONDS."""
        owner, turn_id = str(owner), str(turn_id)
        with self._folder(owner, turn_id) as folder:
            row = self.sizes.get((owner, turn_id, DONE))
            if row is None:
                raise TurnStoreError("turn_not_found")
            at = min(row[1], self.clock() - FINISHED_SECONDS + RECEIVED_SECONDS)
            os.utime(turn_id + DONE, (at, at), dir_fd=folder, follow_symlinks=False)
            row[1] = at

    @staticmethod
    def _unlink(folder, name):
        """Remove a file that may be gone already."""
        try:
            os.unlink(name, dir_fd=folder)
        except FileNotFoundError:
            pass

    def delete(self, owner, turn_id):
        """Remove whatever is kept of a turn; True when something was."""
        owner, turn_id = str(owner), str(turn_id)
        with self.lock:
            log = self.logs.pop((owner, turn_id), None)
        if log is not None:
            log.stop()
        try:
            with self._folder(owner, turn_id) as folder:
                known = [
                    self.sizes.pop((owner, turn_id, suffix), None)
                    for suffix in (LOG, DONE)
                ]
                for suffix in (LOG, DONE):
                    self._unlink(folder, turn_id + suffix)
                os.fsync(folder)
        except TurnStoreError as error:
            if error.code == "turn_not_found":
                return False
            raise
        return any(known)

    def turns(self, owner=None):
        """The kept turns of one owner or of all, the oldest activity first."""
        with self.lock:
            rows = [
                KeptTurn(key[0], key[1], key[2] == DONE, size, changed)
                for key, (size, changed) in self.sizes.items()
                if owner is None or key[0] == str(owner)
            ]
        return sorted(rows, key=lambda row: (row.changed, row.turn_id))

    def sweep(self, skip=()):
        """Remove the turns whose time is over; return them. ``skip`` holds (owner, turn id)."""
        now, gone = self.clock(), []
        for row in self.turns():
            kept = FINISHED_SECONDS if row.finished else UNFINISHED_SECONDS
            if now - row.changed >= kept and (row.owner, row.turn_id) not in skip:
                try:
                    self.delete(row.owner, row.turn_id)
                except TurnStoreError:
                    # One folder that cannot be changed does not keep the others.
                    continue
                gone.append(row)
        LOGGER.info(
            "turn_store_swept removed=%d turns=%d bytes=%d",
            len(gone),
            len(self.sizes),
            self.total(),
        )
        return gone
