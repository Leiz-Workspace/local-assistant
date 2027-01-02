"""Owner-scoped memory store v2 for the harness: entries, summary, settings, journal, proposals.

One JSON document per owner (``<state>/memory/<owner>/memory.json``, mode 0600), written
atomically under a per-owner thread lock plus ``flock`` on ``.lock``. Memory is data about
the user, never instructions (ADR-206, ADR-207). Audit logs carry ids and counts only.
"""

from __future__ import annotations

import copy
import errno
import fcntl
import json
import logging
import os
import stat
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

from src.application.services.memory_policy import (
    GLOBAL_SCOPE,
    KIND_RANK,
    KINDS,
    MAX_ENTRY_CHARS,
    MAX_NOTE_CHARS,
    ORIGINS,
    MemoryError,
    match_key,
    normalize_entry_text,
    normalize_note_text,
    secret_reason,
)

LOGGER = logging.getLogger(__name__)
SCHEMA_VERSION = 2
# The v1 file cap and the memory.remember grammar bound (measured decision bytes); kept.
MAX_MEMORY_BYTES = 32 * 1024
MAX_ENTRIES = 200
MAX_ENTRIES_BYTES = 65536
# All notes together (ADR-262); with the journal they stay below MAX_FILE_BYTES.
MAX_NOTES_BYTES = 196608
MAX_SUMMARY_CHARS = 2000
MAX_CHANGES = 100
MAX_PROPOSALS = 20
PROPOSAL_DAYS = 7
MAX_FILE_BYTES = 1024 * 1024
CHANGE_ORIGINS = frozenset(
    {"auto", "explicit", "owner_edit", "proposal", "undo", "migration"}
)
UNDOABLE = frozenset({"auto", "explicit", "proposal"})
PROPOSAL_REASONS = frozenset({"external_content", "propose_mode"})
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_ENTRY_KEYS = frozenset(
    {
        "id",
        "scope_id",
        "kind",
        "text",
        "origin",
        "reviewed",
        "created_at",
        "updated_at",
        "source",
        "rev",
    }
)

__all__ = [
    "HarnessMemoryStore",
    "MAX_MEMORY_BYTES",
    "MemoryError",
    "MemoryView",
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except (TypeError, ValueError):
        return None


def stable_key(entry):
    """Order entries by kind rank, then creation time, then id."""
    return (KIND_RANK.get(entry["kind"], len(KINDS)), entry["created_at"], entry["id"])


def entries_bytes(entries) -> int:
    return sum(len(entry["text"].encode("utf-8")) for entry in entries)


def notes_bytes(entries) -> int:
    return sum(len(entry.get("body", "").encode("utf-8")) for entry in entries)


def empty_document() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "entries_revision": 0,
        "settings": {"use_memory": True, "auto_save": True},
        "entries": [],
        "summary": {"text": "", "generated_at": None, "revision": 0},
        "changes": [],
        "proposals": [],
    }


def _source(source) -> dict:
    """Keep only the two correlation ids, as strings or None."""
    source = source or {}
    result = {}
    for key in ("conversation_id", "turn_id"):
        value = source.get(key) if isinstance(source, dict) else None
        result[key] = str(value) if isinstance(value, (UUID, str)) and value else None
    return result


def _valid_entry(entry) -> bool:
    return (
        isinstance(entry, dict)
        and set(entry) - {"body"} == _ENTRY_KEYS
        and isinstance(entry["id"], str)
        and entry["scope_id"] == GLOBAL_SCOPE
        and entry["kind"] in KINDS
        and isinstance(entry["text"], str)
        and 0 < len(entry["text"]) <= MAX_ENTRY_CHARS
        and entry["origin"] in ORIGINS
        and isinstance(entry["reviewed"], bool)
        and parse_iso(entry["created_at"]) is not None
        and parse_iso(entry["updated_at"]) is not None
        and isinstance(entry["source"], dict)
        and type(entry["rev"]) is int
        and entry["rev"] >= 1
        and isinstance(entry.get("body", ""), str)
        and len(entry.get("body", "")) <= MAX_NOTE_CHARS
    )


def _valid_notes(notes) -> bool:
    return isinstance(notes, dict) and all(
        isinstance(note, str) and len(note) <= MAX_NOTE_CHARS for note in notes.values()
    )


def _valid_document(document) -> bool:
    """Check the document shape so a hand-edited or damaged file is never used or overwritten."""
    if not isinstance(document, dict):
        return False
    try:
        settings, summary = document["settings"], document["summary"]
        return (
            document["schema_version"] == SCHEMA_VERSION
            and type(document["revision"]) is int
            and type(document.get("entries_revision", 0)) is int
            and isinstance(settings, dict)
            and type(settings.get("use_memory")) is bool
            and type(settings.get("auto_save")) is bool
            and isinstance(document["entries"], list)
            and all(_valid_entry(entry) for entry in document["entries"])
            and len({entry["id"] for entry in document["entries"]})
            == len(document["entries"])
            and isinstance(summary, dict)
            and isinstance(summary.get("text"), str)
            and type(summary.get("revision")) is int
            and isinstance(document["changes"], list)
            and all(isinstance(item, dict) for item in document["changes"])
            and isinstance(document["proposals"], list)
            and all(isinstance(item, dict) for item in document["proposals"])
            and _valid_notes(document.get("notes", {}))
        )
    except (KeyError, TypeError):
        return False


@dataclass(frozen=True)
class MemoryView:
    """A read-only snapshot of one owner's memory."""

    revision: int
    settings: dict
    entries: tuple
    summary: dict
    proposals: tuple
    usage: dict
    entries_revision: int = 0
    stale: bool = field(default=False)


class HarnessMemoryStore:
    """Per-owner memory documents under ``<root>/memory``; every method re-reads under the lock."""

    def __init__(self, root, *, on_change=None, clock=utc_now):
        self.root = Path(root) if root is not None else None
        self.on_change = on_change
        self.clock = clock
        self._locks: dict[UUID, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # --- paths, locking, reading and writing -------------------------------------------------

    def _base(self, owner: UUID) -> Path:
        if self.root is None or not isinstance(owner, UUID):
            raise MemoryError("memory_unavailable", 503)
        base = self.root / "memory"
        try:
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(base, 0o700)
        except OSError:
            raise MemoryError("memory_unavailable", 503) from None
        return base

    def _directory(self, owner: UUID) -> Path:
        directory = self._base(owner) / str(owner)
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                raise MemoryError("memory_unavailable", 503)
            os.chmod(directory, 0o700)
        except OSError:
            raise MemoryError("memory_unavailable", 503) from None
        return directory

    def path(self, owner: UUID) -> Path:
        return self._directory(owner) / "memory.json"

    def _lock(self, owner: UUID) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(owner, threading.Lock())

    @contextmanager
    def _locked(self, owner: UUID):
        directory = self._directory(owner)
        with self._lock(owner):
            try:
                descriptor = os.open(
                    directory / ".lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
            except OSError:
                raise MemoryError("memory_unavailable", 503) from None
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield directory
            finally:
                os.close(descriptor)

    def _read_bytes(self, path: Path, limit: int) -> bytes | None:
        """Read a regular file without following links; None when absent."""
        try:
            descriptor = os.open(path, _READ_FLAGS)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise MemoryError("memory_corrupt", 503) from None
            raise MemoryError("memory_unavailable", 503) from None
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise MemoryError("memory_corrupt", 503)
            if info.st_size > limit:
                raise MemoryError("memory_too_large", 413)
            chunks, total = [], 0
            while chunk := os.read(descriptor, 65536):
                total += len(chunk)
                if total > limit:
                    raise MemoryError("memory_too_large", 413)
                chunks.append(chunk)
            return b"".join(chunks)
        except OSError:
            raise MemoryError("memory_unavailable", 503) from None
        finally:
            os.close(descriptor)

    def _load(self, owner: UUID, directory: Path) -> tuple[dict, bool]:
        """Return (document, needs_write); a v1 file is migrated into a new document."""
        raw = self._read_bytes(directory / "memory.json", MAX_FILE_BYTES)
        if raw is None:
            return self._migrate_v1(owner)
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            document = None
        if not _valid_document(document):
            LOGGER.error("memory_load_failed owner_id=%s code=memory_corrupt", owner)
            raise MemoryError("memory_corrupt", 503)
        document.setdefault("entries_revision", 0)
        # The notes lie beside the entries in the file: code from before ADR-262 reads the
        # entries as it knows them and keeps the rest, so going back loses nothing.
        notes = document.pop("notes", {})
        for entry in document["entries"]:
            entry["body"] = notes.get(entry["id"], entry.get("body", ""))
        return document, False

    def _migrate_v1(self, owner: UUID) -> tuple[dict, bool]:
        document = empty_document()
        legacy = self._base(owner) / f"{owner}.md"
        raw = self._read_bytes(legacy, MAX_FILE_BYTES)
        if raw is None:
            return document, False
        now = iso(self.clock())
        text = raw.decode("utf-8", "replace")
        added, dropped, keys = [], 0, set()
        for line in text.splitlines():
            line = line.strip()
            for prefix in ("- ", "* ", "• "):
                if line.startswith(prefix):
                    line = line[len(prefix) :].strip()
                    break
            for chunk in _chunks(line):
                try:
                    value = normalize_entry_text(chunk)
                except MemoryError:
                    dropped += 1
                    continue
                key = match_key(value)
                if (
                    secret_reason(value) is not None
                    or key in keys
                    or len(added) >= MAX_ENTRIES
                    or entries_bytes(added) + len(value.encode()) > MAX_ENTRIES_BYTES
                ):
                    dropped += 1
                    continue
                keys.add(key)
                added.append(self._entry(value, "fact", "owner_edit", None, now))
        document["entries"] = added
        if added:
            document["entries_revision"] = 1
            document["changes"].append(
                self._change(
                    "migration",
                    None,
                    [
                        {
                            "op": "add",
                            "entry_id": entry["id"],
                            "before": None,
                            "after": copy.deepcopy(entry),
                        }
                        for entry in added
                    ],
                    now,
                )
            )
        document["_migrated_from"] = str(legacy)
        LOGGER.info(
            "memory_v1_migrated owner_id=%s entries=%d dropped=%d",
            owner,
            len(added),
            dropped,
        )
        return document, True

    def _write(self, directory: Path, document: dict) -> None:
        entries = document["entries"]
        stored = {
            **document,
            "entries": [
                {key: value for key, value in entry.items() if key != "body"}
                for entry in entries
            ],
            "notes": {entry["id"]: entry["body"] for entry in entries if entry["body"]},
        }
        payload = json.dumps(stored, ensure_ascii=False, indent=1).encode("utf-8")
        while len(payload) > MAX_FILE_BYTES and len(stored["changes"]) > 1:
            # Long notes in the journal: the oldest changes can no longer be undone.
            stored["changes"] = stored["changes"][len(stored["changes"]) // 2 :]
            payload = json.dumps(stored, ensure_ascii=False, indent=1).encode("utf-8")
        if len(payload) > MAX_FILE_BYTES:
            raise MemoryError("memory_too_large", 413)
        descriptor, temporary = tempfile.mkstemp(prefix=".memory-", dir=directory)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, directory / "memory.json")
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

    def _transaction(self, owner, mutate, *, entries_changed=True):
        """Run ``mutate(document)`` under the lock and commit; return its result.

        ``mutate`` returns (result, changed) or (result, changed, entries_changed). Nothing
        is written when ``changed`` is false (except a pending v1 migration). on_change
        fires after the lock is released, only when entries changed.
        """
        with self._locked(owner) as directory:
            document, migrated = self._load(owner, directory)
            legacy = document.pop("_migrated_from", None)
            self._prune(document)
            outcome = mutate(document)
            result, changed = outcome[0], outcome[1]
            if len(outcome) > 2:
                entries_changed = outcome[2]
            if changed:
                document["revision"] += 1
                if entries_changed:
                    document["entries_revision"] = document["revision"]
            if changed or migrated:
                self._write(directory, document)
            if legacy is not None:
                try:
                    os.rename(legacy, legacy + ".v1-migrated")
                except OSError:
                    LOGGER.warning("memory_v1_rename_failed owner_id=%s", owner)
            revision = document["revision"]
        if (changed and entries_changed) or (migrated and document["entries"]):
            self._notify(owner, revision)
        return result

    def _notify(self, owner, revision):
        if self.on_change is None:
            return
        try:
            self.on_change(owner, revision)
        except Exception:
            LOGGER.exception("memory_on_change_failed owner_id=%s", owner)

    # --- document helpers ----------------------------------------------------------------

    def _entry(self, text, kind, origin, source, now, *, reviewed=False, body=""):
        return {
            "id": str(uuid4()),
            "scope_id": GLOBAL_SCOPE,
            "kind": kind,
            "text": text,
            "body": body,
            "origin": origin,
            "reviewed": reviewed,
            "created_at": now,
            "updated_at": now,
            "source": _source(source),
            "rev": 1,
        }

    def _change(self, origin, source, ops, now):
        source = _source(source)
        return {
            "id": str(uuid4()),
            "at": now,
            "origin": origin,
            "conversation_id": source["conversation_id"],
            "turn_id": source["turn_id"],
            "ops": ops,
            "undone": False,
        }

    def _journal(self, document, change):
        document["changes"].append(change)
        del document["changes"][:-MAX_CHANGES]

    def _prune(self, document):
        """Drop expired proposals."""
        now = self.clock()
        document["proposals"] = [
            item
            for item in document["proposals"]
            if (parse_iso(item.get("expires_at")) or now) > now
        ]

    def _view(self, document) -> MemoryView:
        entries = tuple(
            copy.deepcopy(entry)
            for entry in sorted(document["entries"], key=stable_key)
        )
        summary = dict(document["summary"])
        entries_revision = document.get("entries_revision", 0)
        return MemoryView(
            revision=document["revision"],
            settings=dict(document["settings"]),
            entries=entries,
            summary=summary,
            proposals=tuple(copy.deepcopy(item) for item in document["proposals"]),
            usage={"entries": len(entries), "bytes": entries_bytes(entries)},
            entries_revision=entries_revision,
            # Fewer than three entries need no summary, so an empty one is current.
            stale=summary.get("revision", 0) < entries_revision
            and not (len(entries) < 3 and not summary.get("text")),
        )

    @staticmethod
    def _find(document, entry_id):
        entry_id = str(entry_id)
        for entry in document["entries"]:
            if entry["id"] == entry_id:
                return entry
        return None

    @staticmethod
    def _kind(kind):
        if kind not in KINDS:
            raise MemoryError("memory_input_invalid")
        return kind

    @staticmethod
    def _clean(text):
        value = normalize_entry_text(text)
        if secret_reason(value) is not None:
            raise MemoryError("memory_secret_refused")
        return value

    @staticmethod
    def _duplicate(document, text, exclude=None):
        key = match_key(text)
        return any(
            entry["id"] != exclude and match_key(entry["text"]) == key
            for entry in document["entries"]
        )

    @staticmethod
    def _fits(document, extra_bytes, extra_entries):
        return (
            len(document["entries"]) + extra_entries <= MAX_ENTRIES
            and entries_bytes(document["entries"]) + extra_bytes <= MAX_ENTRIES_BYTES
        )

    @staticmethod
    def _note_fits(document, body, before=""):
        grown = len(body.encode()) - len(before.encode())
        return grown <= 0 or notes_bytes(document["entries"]) + grown <= MAX_NOTES_BYTES

    # --- public API ---------------------------------------------------------------------

    def view(self, owner: UUID) -> MemoryView:
        return self._transaction(owner, lambda document: (self._view(document), False))

    def of_turn(self, owner, turn_id):
        """(the saved changes, the pending proposals) that one turn made, oldest first."""
        turn_id = None if turn_id is None else str(turn_id)

        def mine(document):
            found = [
                [
                    copy.deepcopy(item)
                    for item in document[name]
                    if turn_id is not None
                    and item.get("turn_id") == turn_id
                    and not item.get("undone")
                ]
                for name in ("changes", "proposals")
            ]
            return found, False

        return self._transaction(owner, mine)

    def stands(self, owner, revs, turn_id=None):
        """Whether memory is on and the entries of ``revs`` ({id: rev}) are there unchanged.

        What the turn itself changed in them does not count.
        """
        own, _ = self.of_turn(owner, turn_id)
        revs = dict(revs)
        for op in (op for change in own for op in change["ops"]):
            before, after = op.get("before"), op.get("after")
            if before and revs.get(op["entry_id"]) == before["rev"]:
                del revs[op["entry_id"]]
                if after:
                    revs[op["entry_id"]] = after["rev"]
        view = self.view(owner)
        now = {entry["id"]: entry["rev"] for entry in view.entries}
        return view.settings["use_memory"] and revs.items() <= now.items()

    def add(
        self,
        owner,
        text,
        kind,
        *,
        origin,
        source=None,
        journal=True,
        scope_id=GLOBAL_SCOPE,
        reviewed=False,
        body="",
    ):
        """Add one entry; returns (entry, change) and change is None when not journaled."""
        if scope_id != GLOBAL_SCOPE:
            raise MemoryError("memory_scope_unsupported")
        if origin not in ORIGINS:
            raise MemoryError("memory_input_invalid")
        kind = self._kind(kind)
        value, note = self._clean(text), normalize_note_text(body)

        def mutate(document):
            if self._duplicate(document, value):
                raise MemoryError("memory_entry_duplicate", 409)
            if not self._fits(document, len(value.encode()), 1) or not self._note_fits(
                document, note
            ):
                raise MemoryError("memory_capacity", 409)
            now = iso(self.clock())
            entry = self._entry(
                value, kind, origin, source, now, reviewed=reviewed, body=note
            )
            document["entries"].append(entry)
            change = None
            if journal:
                change = self._change(
                    origin,
                    source,
                    [
                        {
                            "op": "add",
                            "entry_id": entry["id"],
                            "before": None,
                            "after": copy.deepcopy(entry),
                        }
                    ],
                    now,
                )
                self._journal(document, change)
            return (copy.deepcopy(entry), copy.deepcopy(change)), True

        entry, change = self._transaction(owner, mutate)
        LOGGER.info(
            "memory_entry_added owner_id=%s entry_id=%s origin=%s chars=%d",
            owner,
            entry["id"],
            origin,
            len(value),
        )
        return entry, change

    def update(
        self,
        owner,
        entry_id,
        *,
        text=None,
        kind=None,
        body=None,
        rev,
        origin="owner_edit",
    ):
        """Change an entry's text, kind or note if its rev still matches; returns (entry, change)."""
        if text is None and kind is None and body is None:
            raise MemoryError("memory_input_invalid")
        if origin not in ORIGINS:
            raise MemoryError("memory_input_invalid")
        value = self._clean(text) if text is not None else None
        note = normalize_note_text(body) if body is not None else None
        if kind is not None:
            self._kind(kind)

        def mutate(document):
            entry = self._find(document, entry_id)
            if entry is None:
                raise MemoryError("memory_entry_not_found", 404)
            if type(rev) is not int or entry["rev"] != rev:
                raise MemoryError("memory_entry_changed", 409)
            text_changed = value is not None and value != entry["text"]
            kind_changed = kind is not None and kind != entry["kind"]
            note_changed = note is not None and note != entry["body"]
            if not text_changed and not kind_changed and not note_changed:
                return (copy.deepcopy(entry), None), False
            if text_changed:
                if self._duplicate(document, value, exclude=entry["id"]):
                    raise MemoryError("memory_entry_duplicate", 409)
                growth = len(value.encode()) - len(entry["text"].encode())
                if not self._fits(document, growth, 0):
                    raise MemoryError("memory_capacity", 409)
            if note_changed and not self._note_fits(document, note, entry["body"]):
                raise MemoryError("memory_capacity", 409)
            before = copy.deepcopy(entry)
            now = iso(self.clock())
            if text_changed:
                entry["text"] = value
            if note_changed:
                entry["body"] = note
            if text_changed or note_changed:
                entry["origin"] = origin
            if kind_changed:
                entry["kind"] = kind
            entry["rev"] += 1
            entry["updated_at"] = now
            change = self._change(
                origin,
                None,
                [
                    {
                        "op": "update",
                        "entry_id": entry["id"],
                        "before": before,
                        "after": copy.deepcopy(entry),
                    }
                ],
                now,
            )
            self._journal(document, change)
            return (copy.deepcopy(entry), copy.deepcopy(change)), True

        result = self._transaction(owner, mutate)
        LOGGER.info(
            "memory_entry_updated owner_id=%s entry_id=%s origin=%s",
            owner,
            entry_id,
            origin,
        )
        return result

    def set_note(self, owner, entry_id, rev, body) -> bool:
        """Put the written note behind an entry that is still as it was saved and has none.

        Not journaled: undoing the change that saved the entry takes the note with it.
        """
        note = normalize_note_text(body)

        def mutate(document):
            entry = self._find(document, entry_id)
            if (
                entry is None
                or entry["rev"] != rev
                or entry["body"]
                or entry["origin"] == "owner_edit"
                or not note
                or not self._note_fits(document, note)
            ):
                return False, False
            entry["body"] = note
            return True, True

        written = self._transaction(owner, mutate, entries_changed=False)
        LOGGER.info(
            "memory_note_set owner_id=%s entry_id=%s written=%s chars=%d",
            owner,
            entry_id,
            written,
            len(note),
        )
        return written

    def delete(self, owner, entry_id, *, origin="owner_edit"):
        """Remove one entry; returns the journaled change."""
        if origin not in ORIGINS:
            raise MemoryError("memory_input_invalid")

        def mutate(document):
            entry = self._find(document, entry_id)
            if entry is None:
                raise MemoryError("memory_entry_not_found", 404)
            document["entries"].remove(entry)
            now = iso(self.clock())
            change = self._change(
                origin,
                None,
                [
                    {
                        "op": "delete",
                        "entry_id": entry["id"],
                        "before": copy.deepcopy(entry),
                        "after": None,
                    }
                ],
                now,
            )
            self._journal(document, change)
            return copy.deepcopy(change), True

        change = self._transaction(owner, mutate)
        LOGGER.info(
            "memory_entry_deleted owner_id=%s entry_id=%s origin=%s",
            owner,
            entry_id,
            origin,
        )
        return change

    def _apply_ops(self, document, ops, *, entry_origin, reviewed, source, now):
        """Apply valid ops in order; return (journal ops, drop codes). Invalid ops are dropped."""
        applied, dropped = [], []
        for op in ops if isinstance(ops, (list, tuple)) else ():
            kind_of = op.get("op") if isinstance(op, dict) else None
            try:
                if kind_of == "add":
                    value = self._clean(op.get("text"))
                    kind = self._kind(op.get("kind"))
                    if self._duplicate(document, value):
                        raise MemoryError("memory_entry_duplicate", 409)
                    if not self._fits(document, len(value.encode()), 1):
                        raise MemoryError("memory_capacity", 409)
                    entry = self._entry(
                        value, kind, entry_origin, source, now, reviewed=reviewed
                    )
                    document["entries"].append(entry)
                    applied.append(
                        {
                            "op": "add",
                            "entry_id": entry["id"],
                            "before": None,
                            "after": copy.deepcopy(entry),
                        }
                    )
                elif kind_of in {"update", "delete"}:
                    entry = self._find(document, op.get("entry_id"))
                    if entry is None:
                        raise MemoryError("memory_entry_not_found", 404)
                    if entry["origin"] == "owner_edit":
                        raise MemoryError("owner_edit_protected", 409)
                    before = copy.deepcopy(entry)
                    if kind_of == "delete":
                        document["entries"].remove(entry)
                        after = None
                    else:
                        value = self._clean(op.get("text"))
                        kind = self._kind(op.get("kind", entry["kind"]))
                        if self._duplicate(document, value, exclude=entry["id"]):
                            raise MemoryError("memory_entry_duplicate", 409)
                        growth = len(value.encode()) - len(entry["text"].encode())
                        if not self._fits(document, growth, 0):
                            raise MemoryError("memory_capacity", 409)
                        if value == entry["text"] and kind == entry["kind"]:
                            raise MemoryError("memory_entry_duplicate", 409)
                        entry.update(
                            text=value,
                            kind=kind,
                            # The note told of the old text; the turn's job writes a new one.
                            body="",
                            origin=entry_origin,
                            reviewed=reviewed or entry["reviewed"],
                            rev=entry["rev"] + 1,
                            updated_at=now,
                        )
                        after = copy.deepcopy(entry)
                    applied.append(
                        {
                            "op": kind_of,
                            "entry_id": entry["id"],
                            "before": before,
                            "after": after,
                        }
                    )
                else:
                    raise MemoryError("memory_input_invalid")
            except MemoryError as error:
                dropped.append(error.code)
        return applied, dropped

    def apply(self, owner, ops, *, origin, source=None):
        """Apply extractor or tool ops atomically; invalid ops are dropped; None when none remain."""
        if origin not in {"auto", "explicit"}:
            raise MemoryError("memory_input_invalid")

        def mutate(document):
            now = iso(self.clock())
            applied, dropped = self._apply_ops(
                document,
                ops,
                entry_origin=origin,
                reviewed=False,
                source=source,
                now=now,
            )
            if not applied:
                return (None, dropped), False
            change = self._change(origin, source, applied, now)
            self._journal(document, change)
            return (copy.deepcopy(change), dropped), True

        change, dropped = self._transaction(owner, mutate)
        LOGGER.info(
            "memory_ops_applied owner_id=%s origin=%s applied=%d dropped=%d",
            owner,
            origin,
            0 if change is None else len(change["ops"]),
            len(dropped),
        )
        return change

    def undo(self, owner, change_id):
        """Revert one auto, explicit or proposal change if its entries are unchanged since."""

        def mutate(document):
            change = next(
                (
                    item
                    for item in document["changes"]
                    if item.get("id") == str(change_id)
                ),
                None,
            )
            if change is None:
                raise MemoryError("memory_change_not_found", 404)
            if change.get("undone") or change.get("origin") not in UNDOABLE:
                raise MemoryError("memory_change_not_undoable", 409)
            now = iso(self.clock())
            entries = [copy.deepcopy(entry) for entry in document["entries"]]
            inverse = []
            for op in reversed(change.get("ops") or []):
                index = next(
                    (
                        position
                        for position, entry in enumerate(entries)
                        if entry["id"] == op.get("entry_id")
                    ),
                    None,
                )
                after, before = op.get("after"), op.get("before")
                if op.get("op") == "delete":
                    if index is not None or not _valid_entry(before):
                        raise MemoryError("memory_entry_changed", 409)
                    restored = {
                        "body": "",
                        **before,
                        "rev": before["rev"] + 1,
                        "updated_at": now,
                    }
                    entries.append(restored)
                    inverse.append(
                        {
                            "op": "add",
                            "entry_id": restored["id"],
                            "before": None,
                            "after": copy.deepcopy(restored),
                        }
                    )
                    continue
                current = entries[index] if index is not None else None
                if (
                    current is None
                    or not isinstance(after, dict)
                    or current["rev"] != after.get("rev")
                ):
                    raise MemoryError("memory_entry_changed", 409)
                if op.get("op") == "add":
                    del entries[index]
                    inverse.append(
                        {
                            "op": "delete",
                            "entry_id": current["id"],
                            "before": copy.deepcopy(current),
                            "after": None,
                        }
                    )
                elif op.get("op") == "update" and _valid_entry(before):
                    restored = {
                        "body": "",
                        **before,
                        "rev": current["rev"] + 1,
                        "updated_at": now,
                    }
                    entries[index] = restored
                    inverse.append(
                        {
                            "op": "update",
                            "entry_id": current["id"],
                            "before": copy.deepcopy(current),
                            "after": copy.deepcopy(restored),
                        }
                    )
                else:
                    raise MemoryError("memory_change_not_undoable", 409)
            keys = [match_key(entry["text"]) for entry in entries]
            if len(set(keys)) != len(keys):
                raise MemoryError("memory_entry_changed", 409)
            if (
                len(entries) > MAX_ENTRIES
                or entries_bytes(entries) > MAX_ENTRIES_BYTES
                or notes_bytes(entries) > MAX_NOTES_BYTES
            ):
                raise MemoryError("memory_capacity", 409)
            document["entries"] = entries
            change["undone"] = True
            record = self._change(
                "undo",
                {
                    "conversation_id": change.get("conversation_id"),
                    "turn_id": change.get("turn_id"),
                },
                inverse,
                now,
            )
            self._journal(document, record)
            return copy.deepcopy(record), True

        record = self._transaction(owner, mutate)
        LOGGER.info(
            "memory_change_undone owner_id=%s change_id=%s ops=%d",
            owner,
            change_id,
            len(record["ops"]),
        )
        return record

    def _proposal_ops(self, document, ops):
        cleaned = []
        for op in ops if isinstance(ops, (list, tuple)) else ():
            if not isinstance(op, dict):
                continue
            try:
                if op.get("op") == "add":
                    cleaned.append(
                        {
                            "op": "add",
                            "kind": self._kind(op.get("kind")),
                            "text": self._clean(op.get("text")),
                        }
                    )
                elif op.get("op") == "update":
                    entry = self._find(document, op.get("entry_id"))
                    if entry is None or entry["origin"] == "owner_edit":
                        continue
                    cleaned.append(
                        {
                            "op": "update",
                            "entry_id": entry["id"],
                            "text": self._clean(op.get("text")),
                            "kind": self._kind(op.get("kind", entry["kind"])),
                        }
                    )
                elif op.get("op") == "delete":
                    entry = self._find(document, op.get("entry_id"))
                    if entry is None or entry["origin"] == "owner_edit":
                        continue
                    cleaned.append({"op": "delete", "entry_id": entry["id"]})
            except MemoryError:
                continue
        return cleaned

    def propose(self, owner, ops, *, origin, reason, source=None):
        """Store a pending proposal for a tainted turn or propose mode; returns the proposal."""
        if origin not in {"auto", "explicit"} or reason not in PROPOSAL_REASONS:
            raise MemoryError("memory_input_invalid")

        def mutate(document):
            cleaned = self._proposal_ops(document, ops)
            if not cleaned:
                raise MemoryError("memory_proposal_empty", 409)
            now = self.clock()
            ids = _source(source)
            proposal = {
                "id": str(uuid4()),
                "created_at": iso(now),
                "expires_at": iso(now + timedelta(days=PROPOSAL_DAYS)),
                "origin": origin,
                "reason": reason,
                "conversation_id": ids["conversation_id"],
                "turn_id": ids["turn_id"],
                "ops": cleaned,
            }
            document["proposals"].append(proposal)
            overflow = len(document["proposals"]) - MAX_PROPOSALS
            if overflow > 0:
                del document["proposals"][:overflow]
                LOGGER.warning(
                    "memory_proposals_dropped owner_id=%s count=%d", owner, overflow
                )
            return copy.deepcopy(proposal), True

        proposal = self._transaction(owner, mutate, entries_changed=False)
        LOGGER.info(
            "memory_proposal_created owner_id=%s proposal_id=%s reason=%s ops=%d",
            owner,
            proposal["id"],
            reason,
            len(proposal["ops"]),
        )
        return proposal

    def accept(self, owner, proposal_id):
        """Apply a pending proposal's ops with reviewed=True; returns the change."""
        outcome = {}

        def mutate(document):
            proposal = next(
                (
                    item
                    for item in document["proposals"]
                    if item.get("id") == str(proposal_id)
                ),
                None,
            )
            if proposal is None:
                expired = outcome.get("expired")
                raise MemoryError(
                    "memory_proposal_expired"
                    if expired
                    else "memory_proposal_not_found",
                    409 if expired else 404,
                )
            now = iso(self.clock())
            applied, dropped = self._apply_ops(
                document,
                proposal.get("ops"),
                entry_origin=proposal.get("origin")
                if proposal.get("origin") in {"auto", "explicit"}
                else "auto",
                reviewed=True,
                source=proposal,
                now=now,
            )
            if not applied:
                if "memory_capacity" in dropped:
                    raise MemoryError("memory_capacity", 409)
                document["proposals"].remove(proposal)
                return None, True, False
            document["proposals"].remove(proposal)
            change = self._change("proposal", proposal, applied, now)
            self._journal(document, change)
            return copy.deepcopy(change), True

        # An expired proposal is pruned on load; tell it apart from an unknown id first.
        outcome["expired"] = self._expired(owner, proposal_id)
        change = self._transaction(owner, mutate)
        if change is None:
            raise MemoryError("memory_proposal_empty", 409)
        LOGGER.info(
            "memory_proposal_accepted owner_id=%s proposal_id=%s ops=%d",
            owner,
            proposal_id,
            len(change["ops"]),
        )
        return change

    def _expired(self, owner, proposal_id) -> bool:
        with self._locked(owner) as directory:
            document, _ = self._load(owner, directory)
        now = self.clock()
        return any(
            item.get("id") == str(proposal_id)
            and (parse_iso(item.get("expires_at")) or now) <= now
            for item in document["proposals"]
        )

    def reject(self, owner, proposal_id) -> None:
        def mutate(document):
            for item in document["proposals"]:
                if item.get("id") == str(proposal_id):
                    document["proposals"].remove(item)
                    return None, True
            raise MemoryError("memory_proposal_not_found", 404)

        self._transaction(owner, mutate, entries_changed=False)
        LOGGER.info(
            "memory_proposal_rejected owner_id=%s proposal_id=%s", owner, proposal_id
        )

    def set_settings(self, owner, *, use_memory=None, auto_save=None) -> dict:
        for value in (use_memory, auto_save):
            if value is not None and type(value) is not bool:
                raise MemoryError("memory_input_invalid")

        def mutate(document):
            settings = document["settings"]
            changed = False
            for key, value in (("use_memory", use_memory), ("auto_save", auto_save)):
                if value is not None and settings[key] != value:
                    settings[key] = value
                    changed = True
            return dict(settings), changed

        settings = self._transaction(owner, mutate, entries_changed=False)
        LOGGER.info(
            "memory_settings_set owner_id=%s use_memory=%s auto_save=%s",
            owner,
            settings["use_memory"],
            settings["auto_save"],
        )
        return settings

    def set_summary(self, owner, text, *, built_from_revision) -> None:
        """Store the generated summary; not journaled."""
        if (
            not isinstance(text, str)
            or len(text) > MAX_SUMMARY_CHARS
            or type(built_from_revision) is not int
        ):
            raise MemoryError("memory_input_invalid")
        if secret_reason(text) is not None:
            raise MemoryError("memory_secret_refused")

        def mutate(document):
            document["summary"] = {
                "text": text.strip(),
                "generated_at": iso(self.clock()),
                "revision": built_from_revision,
            }
            return None, True

        self._transaction(owner, mutate, entries_changed=False)
        LOGGER.info(
            "memory_summary_set owner_id=%s revision=%d chars=%d",
            owner,
            built_from_revision,
            len(text),
        )

    def reset(self, owner) -> int:
        """Delete entries, summary, journal and proposals; settings stay."""

        def mutate(document):
            deleted = len(document["entries"])
            settings = document["settings"]
            fresh = empty_document()
            for key in ("entries", "summary", "changes", "proposals"):
                document[key] = fresh[key]
            document["settings"] = settings
            return deleted, True

        deleted = self._transaction(owner, mutate)
        LOGGER.info("memory_reset owner_id=%s deleted=%d", owner, deleted)
        return deleted


def _chunks(line: str):
    """Split a long v1 line at whitespace into pieces of at most MAX_ENTRY_CHARS."""
    if len(line) <= MAX_ENTRY_CHARS:
        if line:
            yield line
        return
    current = ""
    for word in line.split():
        while len(word) > MAX_ENTRY_CHARS:
            if current:
                yield current
                current = ""
            yield word[:MAX_ENTRY_CHARS]
            word = word[MAX_ENTRY_CHARS:]
        candidate = f"{current} {word}" if current else word
        if len(candidate) > MAX_ENTRY_CHARS:
            yield current
            current = word
        else:
            current = candidate
    if current:
        yield current
