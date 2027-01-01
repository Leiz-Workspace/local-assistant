"""Keep the conversations of each account in one SQLite file, so that other devices and chats find them (ADR-255).

A file is opened for one call and closed after it, under the lock of its account: closing also
folds the write-ahead log into the file, so removed text leaves the disk with the call that
removed it.
"""

import json
import logging
import os
import re
import sqlite3
import stat
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import quote
from uuid import uuid4

from src.application.services.memory_policy import fold
from src.infrastructure.artifact_store import (
    FREE_RESERVE_BYTES,
    MIB,
    ArtifactStore,
    canonical_uuid,
)

LOGGER = logging.getLogger(__name__)
FILE = "chats.db"
SCHEMA_VERSION = 1
QUOTA_BYTES = 2048 * MIB
MAX_CHATS = 5000
# Deleted conversations that are remembered as deleted.
MAX_GONE_CHATS = 20_000
MESSAGE_BYTES = 1_500_000
CHAT_BYTES = 256 * 1024
# The rows of one answer; one row is always sent, so an exchange always moves on.
ANSWER_BYTES = 1_500_000
MAX_TIME = 2**53
INDEXED_CHARS = 20_000
SPOKEN = frozenset({"user", "assistant"})
# A conversation is finished for a record after this time, and worth one from this many questions.
SETTLED_MS = 15 * 60 * 1000
RECORD_QUESTIONS = 2
# Messages whose text a record can use; of older ones only the file names count.
TRANSCRIPT_MESSAGES = 200
MAX_TERMS = 32
MAX_HITS = 200
FOUND_PAIRS = 2
EXCERPT_CHARS = 600
# The best answer of the best conversation: of a table a question may need every row.
BEST_CHARS = 3000
# The best answer of each other conversation that is found.
OTHER_CHARS = 1500
# So many of the best conversations are looked at for one that only repeats another.
RANKED = 12
# Letters and digits; the marks inside a number or a code belong to it.
WORD = re.compile(r"[^\W_]+(?:[.,/_-][^\W_]+)*")
# ``row`` stands last: a value behind a long one is slow to reach.
SCHEMA = (
    "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)",
    "CREATE TABLE chats(n INTEGER PRIMARY KEY, id TEXT UNIQUE, saved_at INT, rev INT,"
    " changed_at INT, gone_at INT, title TEXT, record_rev INT, record TEXT, row TEXT)",
    "CREATE TABLE messages(n INTEGER PRIMARY KEY, chat TEXT, id TEXT, saved_at INT, rev INT,"
    " at INT, role TEXT, gone INT NOT NULL DEFAULT 0, row TEXT, UNIQUE(chat, id))",
)
WORDS = (
    # One row per message under its number, one per record under the negative number of the chat.
    "CREATE VIRTUAL TABLE words USING fts5(text, tokenize='unicode61 remove_diacritics 0')",
    "INSERT INTO words(words, rank) VALUES('secure-delete', 1)",
)


class ChatStoreError(Exception):
    """Carry one finite code and its HTTP status."""

    def __init__(self, code, status):
        """Keep only the code and the status."""
        self.code, self.status = code, status
        super().__init__(code)


@dataclass(frozen=True)
class FoundChat:
    """A conversation that fits a search; ``at`` is the time of its last message in milliseconds."""

    id: str
    title: str
    at: int
    # {topic, points, other_words, files, first, last, questions}, or None before it is written.
    record: dict | None
    # The passages that fit, oldest first, each {at, user, assistant}.
    pairs: list = field(default_factory=list)


def stamp(row):
    """When the page saved this row, by the page's clock; an older row counts from its creation."""
    for key in ("savedAt", "createdAt"):
        value = row.get(key)
        if type(value) is int and 0 <= value < MAX_TIME:
            return value
    return 0


def packed(row, most):
    """Return the row as the text that is stored; half a surrogate pair becomes a question mark."""
    try:
        raw = json.dumps(
            row, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8", "replace")
    except (ValueError, RecursionError):
        raise ChatStoreError("chat_request_invalid", 422) from None
    if len(raw) > most:
        raise ChatStoreError("chat_row_too_large", 413)
    return raw.decode("utf-8")


def file_names(row):
    """The names of the files a message brought or got."""
    items = [
        item
        for key in ("attachments", "artifacts")
        if isinstance(row.get(key), list)
        for item in row[key]
    ]
    names = [item.get("name") for item in items if isinstance(item, dict)]
    return [name for name in names if isinstance(name, str) and name]


def content(row):
    """The words of a message."""
    return row["content"] if isinstance(row.get("content"), str) else ""


def searchable(*texts):
    """Text as the index holds it: without accents and case, within its limit."""
    return fold("\n".join(texts)[:INDEXED_CHARS])[:INDEXED_CHARS]


def search_terms(words):
    """The different words of a text or of several, as the index holds them."""
    texts = [words] if isinstance(words, str) else words
    found = WORD.findall(fold(" ".join(texts)))
    return list(dict.fromkeys(found))[:MAX_TERMS]


def excerpt(text, terms, limit=EXCERPT_CHARS):
    """The part of a text around the longest of the terms it holds."""
    text = unicodedata.normalize("NFC", text.strip())
    if len(text) <= limit:
        return text
    # One character for each, so that a place in one is the same place in the other.
    flat = "".join((fold(char) or " ")[0] for char in text[:INDEXED_CHARS])
    places = (flat.find(term) for term in sorted(terms, key=len, reverse=True))
    place = next((place for place in places if place >= 0), 0)
    start = max(0, min(place - limit // 3, len(text) - limit))
    end = start + limit
    return (
        ("… " if start else "")
        + text[start:end].strip()
        + (" …" if end < len(text) else "")
    )


class ChatStore:
    """Own one private directory with a database per account.

    The harness history lock already keeps a second process out of the state directory beside it.
    Methods do disk work: call them off the event loop. ``clock`` gives milliseconds.
    """

    def __init__(
        self,
        root,
        clock=lambda: int(time.time() * 1000),
        *,
        quota_bytes=QUOTA_BYTES,
        reserve_bytes=FREE_RESERVE_BYTES,
    ):
        """Open the owner-only directory, creating it at first use."""
        self.root, self.clock = os.path.abspath(root), clock
        self.quota, self.reserve = quota_bytes, reserve_bytes
        self.locks = {}
        # The account whose conversation was last given out for a record.
        self.served = ""
        self.rootfd = None
        try:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
            self.rootfd = ArtifactStore.open_private(self.root)
        except (OSError, ValueError):
            LOGGER.error("chat_store_open_failed")
            raise ChatStoreError("chat_store_unavailable", 503) from None

    def close(self):
        """Release the directory descriptor; later calls are refused."""
        if self.rootfd is not None:
            os.close(self.rootfd)
        self.rootfd = None

    @contextmanager
    def folder(self, owner, create=False):
        """Hold the account's lock and yield a descriptor of its directory, or None without one."""
        name = canonical_uuid(str(owner))
        if name is None:
            raise ChatStoreError("chat_request_invalid", 422)
        dirfd = None
        with self.locks.setdefault(name, threading.Lock()):
            if self.rootfd is None:
                raise ChatStoreError("chat_store_unavailable", 503)
            try:
                if create:
                    try:
                        os.mkdir(name, 0o700, dir_fd=self.rootfd)
                    except FileExistsError:
                        pass
                try:
                    dirfd = ArtifactStore.open_private(name, self.rootfd)
                except FileNotFoundError:
                    pass
                yield dirfd
            except (sqlite3.Error, OSError, ValueError) as error:
                reason = getattr(error, "sqlite_errorname", type(error).__name__)
                LOGGER.error("chat_store_failed owner_id=%s error=%s", name, reason)
                if reason == "SQLITE_FULL":
                    raise ChatStoreError("chat_store_full", 507) from None
                raise ChatStoreError("chat_store_unavailable", 503) from None
            finally:
                if dirfd is not None:
                    os.close(dirfd)

    @staticmethod
    def has_file(dirfd):
        """Whether the directory holds a database; a link or a file others can read is refused."""
        names = [] if dirfd is None else os.listdir(dirfd)
        for name in names:
            info = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise ValueError("file_not_private")
        return FILE in names

    @contextmanager
    def account(self, owner, create=False):
        """Yield the account's database inside one transaction, or None when it has none."""
        with self.folder(owner, create) as dirfd:
            if create:
                flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
                os.close(os.open(FILE, flags, 0o600, dir_fd=dirfd))
            if not self.has_file(dirfd):
                yield None
                return
            path = quote(os.path.join(self.root, str(owner), FILE))
            db = sqlite3.connect(
                f"file:{path}?mode=rw", uri=True, timeout=2, isolation_level=None
            )
            try:
                db.row_factory = sqlite3.Row
                # Before the first page is written, or the file would never shrink.
                db.execute("PRAGMA auto_vacuum=FULL")
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
                try:
                    self.prepare(db)
                    yield db
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
                db.execute("COMMIT")
            finally:
                db.close()

    @staticmethod
    def prepare(db):
        """Create the tables of a new file, and refuse one written by a later version."""
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            for statement in (*SCHEMA, *WORDS):
                db.execute(statement)
            db.executemany(
                "INSERT INTO meta VALUES(?, ?)", [("store", str(uuid4())), ("rev", 0)]
            )
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            raise ValueError("schema_version")

    @contextmanager
    def existing(self, owner):
        """Yield the database of an account that keeps its conversations here, or refuse."""
        with self.account(owner) as db:
            if db is None:
                raise ChatStoreError("chat_store_off", 409)
            yield db

    @staticmethod
    def store_id(db):
        """The random name of this file: a new file never looks like the one before it."""
        return db.execute("SELECT value FROM meta WHERE key='store'").fetchone()[0]

    def changed(self, db, chat):
        """Give a conversation its next revision and return it."""
        db.execute("UPDATE meta SET value=CAST(value AS INTEGER) + 1 WHERE key='rev'")
        rev = int(db.execute("SELECT value FROM meta WHERE key='rev'").fetchone()[0])
        db.execute(
            "UPDATE chats SET rev=?, changed_at=? WHERE id=?", (rev, self.clock(), chat)
        )
        return rev

    def room(self, db, size):
        """Refuse what does not fit the account or the disk; nothing is removed to make room."""
        pages, page = (
            db.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("page_count", "page_size")
        )
        disk = os.fstatvfs(self.rootfd)
        if (
            pages * page + size > self.quota
            or disk.f_bavail * disk.f_frsize - size < self.reserve
        ):
            raise ChatStoreError("chat_store_full", 507)

    @staticmethod
    def chat(db, identifier):
        """The stored conversation, living or deleted, or None."""
        return db.execute("SELECT * FROM chats WHERE id=?", (identifier,)).fetchone()

    @staticmethod
    def forget_record(db, chat):
        """Drop the record of a conversation that had read something now removed or changed."""
        db.execute(
            "UPDATE chats SET record=NULL, record_rev=NULL WHERE id=?", (chat["id"],)
        )
        db.execute("DELETE FROM words WHERE rowid=?", (-chat["n"],))

    @staticmethod
    def tidy(db):
        """Rewrite the index after a removal: its inner pages may repeat a removed word."""
        db.execute("INSERT INTO words(words) VALUES('optimize')")

    def open(self, owner, create=False):
        """Return whether the account keeps its conversations here; ``create`` starts that."""
        with self.account(owner, create) as db:
            return db is not None

    def listing(self, owner):
        """What the page compares with its own: every conversation with its revision."""
        with self.account(owner) as db:
            if db is None:
                return dict(owner=str(owner), on=False, store=None, chats=[])
            rows = db.execute(
                "SELECT id, rev, gone_at FROM chats ORDER BY changed_at DESC, n DESC"
            )
            return dict(
                owner=str(owner),
                on=True,
                store=self.store_id(db),
                chats=[list(row) for row in rows],
            )

    def merge(self, owner, identifier, *, row=None, have=(), gone=(), back=False):
        """Bring one conversation together with the page's copy.

        ``have`` lists the page's messages with their stamps, those received so far included;
        ``gone`` the ones deleted there. The answer holds what the page lacks, and in ``want``
        what this store lacks. A deleted conversation is answered with ``gone_at`` unless
        ``back`` says that somebody went on with it.
        """
        data = None if row is None else packed(row, CHAT_BYTES)
        have, gone = dict(have), set(gone)
        with self.existing(owner) as db:
            answer = dict(store=self.store_id(db), rev=0, done=True, chat=None)
            answer |= dict(messages=[], gone=[], want=[], more=False, gone_at=None)
            chat = self.chat(db, identifier)
            if chat is not None and chat["gone_at"] is not None and not back:
                return answer | dict(rev=chat["rev"], gone_at=chat["gone_at"])
            living = chat is not None and chat["gone_at"] is None
            if not living and row is None:
                raise ChatStoreError("chat_not_found", 404)
            changed = False
            if row is not None and (not living or stamp(row) > chat["saved_at"]):
                self.save_chat(db, identifier, row, data, living)
                changed = True
            elif row is None or stamp(row) < chat["saved_at"]:
                answer["chat"] = json.loads(chat["row"])
            if gone:
                changed |= self.remove_messages(db, identifier, gone)
            rev = self.changed(db, identifier) if changed else chat["rev"]
            stored = {
                message["id"]: message
                for message in db.execute(
                    "SELECT id, n, saved_at, gone FROM messages WHERE chat=? ORDER BY n",
                    (identifier,),
                )
            }
            answer["gone"] = [
                name for name in have if name in stored and stored[name]["gone"]
            ]
            answer["want"] = [
                name
                for name, saved_at in have.items()
                if name not in stored
                or not stored[name]["gone"]
                and stored[name]["saved_at"] < saved_at
            ]
            room = ANSWER_BYTES
            for name, message in stored.items():
                if message["gone"] or have.get(name, -1) >= message["saved_at"]:
                    continue
                text = db.execute(
                    "SELECT row FROM messages WHERE n=?", (message["n"],)
                ).fetchone()[0]
                room -= len(text.encode("utf-8"))
                if room < 0 and answer["messages"]:
                    answer["more"] = True
                    break
                answer["messages"].append(json.loads(text))
            done = not answer["want"] and not answer["more"]
            return answer | dict(rev=rev, done=done)

    def save_chat(self, db, identifier, row, data, living):
        """Store the row of a conversation that is new, came back or was changed on the page."""
        self.room(db, len(data.encode("utf-8")))
        if not living:
            count = "SELECT count(*) FROM chats WHERE gone_at IS NULL"
            if db.execute(count).fetchone()[0] >= MAX_CHATS:
                raise ChatStoreError("chat_store_full", 507)
        title = row.get("title") if isinstance(row.get("title"), str) else ""
        title = title.encode("utf-8", "replace").decode("utf-8")
        db.execute(
            "INSERT INTO chats(id, saved_at, title, row) VALUES(?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET saved_at=excluded.saved_at,"
            " title=excluded.title, row=excluded.row, gone_at=NULL",
            (identifier, stamp(row), title, data),
        )

    def remove_messages(self, db, identifier, gone):
        """Empty the messages deleted on the page; return whether any was still here or unknown."""
        removed = False
        chat = self.chat(db, identifier)
        for name in gone:
            old = db.execute(
                "SELECT n, rev, gone FROM messages WHERE chat=? AND id=?",
                (identifier, name),
            ).fetchone()
            if old is not None and old["gone"]:
                continue
            removed = True
            if old is None:
                # Another device may still bring it.
                db.execute(
                    "INSERT INTO messages(chat, id, gone) VALUES(?, ?, 1)",
                    (identifier, name),
                )
                continue
            db.execute(
                "UPDATE messages SET gone=1, row=NULL, role=NULL, at=NULL WHERE n=?",
                (old["n"],),
            )
            db.execute("DELETE FROM words WHERE rowid=?", (old["n"],))
            if old["rev"] <= (chat["record_rev"] or 0):
                self.forget_record(db, chat)
        if removed:
            self.tidy(db)
        return removed

    def add_messages(self, owner, identifier, base, rows):
        """Take messages the store asked for; ``same`` says that nobody else wrote since ``base``.

        Of two versions of one message the later stays, and a deleted one is never taken again.
        """
        ready = [(row, packed(row, MESSAGE_BYTES)) for row in rows]
        with self.existing(owner) as db:
            chat = self.chat(db, identifier)
            if chat is None:
                raise ChatStoreError("chat_not_found", 404)
            answer = dict(store=self.store_id(db), rev=chat["rev"], same=False)
            if chat["gone_at"] is not None:
                return answer
            self.room(db, sum(len(data.encode("utf-8")) for _, data in ready))
            answer["same"] = chat["rev"] == base
            newer, edited = [], False
            for row, data in ready:
                old = db.execute(
                    "SELECT n, saved_at, rev, gone FROM messages WHERE chat=? AND id=?",
                    (identifier, row["id"]),
                ).fetchone()
                if old is not None and (old["gone"] or old["saved_at"] >= stamp(row)):
                    continue
                newer.append((row, data, old))
            if not newer:
                return answer
            answer["rev"] = self.changed(db, identifier)
            for row, data, old in newer:
                if self.save_message(db, identifier, answer["rev"], row, data, old):
                    edited = True
                    if old["rev"] <= (chat["record_rev"] or 0):
                        self.forget_record(db, chat)
            if edited:
                self.tidy(db)
            return answer

    @staticmethod
    def save_message(db, identifier, rev, row, data, old):
        """Store one message and its words; return whether words that were there have changed."""
        role = row["role"] if row["role"] in SPOKEN else ""
        at = row.get("createdAt")
        at = at if type(at) is int and 0 <= at < MAX_TIME else stamp(row)
        number = db.execute(
            "INSERT INTO messages(chat, id, saved_at, rev, at, role, row)"
            " VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat, id) DO UPDATE SET"
            " saved_at=excluded.saved_at, rev=excluded.rev, at=excluded.at,"
            " role=excluded.role, row=excluded.row RETURNING n",
            (identifier, row["id"], stamp(row), rev, at, role, data),
        ).fetchone()[0]
        text = searchable(*file_names(row), content(row)) if role else ""
        text = text.encode("utf-8", "replace").decode("utf-8")
        if old is None:
            db.execute("INSERT INTO words(rowid, text) VALUES(?, ?)", (number, text))
            return False
        before = db.execute(
            "SELECT text FROM words WHERE rowid=?", (number,)
        ).fetchone()
        if before is not None and before[0] == text:
            return False
        db.execute(
            "INSERT OR REPLACE INTO words(rowid, text) VALUES(?, ?)", (number, text)
        )
        return True

    def delete(self, owner, chats):
        """Delete conversations everywhere, given as (id, revision); return how many were here.

        Only the id and the time stay, so that the other devices delete them too. One with a
        message later than the revision the page last had stays: somebody went on with it on
        another device, and the page gets it back.
        """
        with self.account(owner) as db:
            if db is None:
                return 0
            now = self.clock()
            living = "SELECT count(*) FROM chats WHERE gone_at IS NULL"
            before = db.execute(living).fetchone()[0]
            later = "SELECT 1 FROM messages WHERE chat=? AND gone=0 AND rev>? LIMIT 1"
            for identifier, had in chats:
                chat = self.chat(db, identifier)
                if chat is not None and chat["gone_at"] is not None:
                    continue
                if db.execute(later, (identifier, had)).fetchone():
                    continue
                if chat is not None:
                    db.execute(
                        "DELETE FROM words WHERE rowid=? OR rowid IN"
                        " (SELECT n FROM messages WHERE chat=?)",
                        (-chat["n"], identifier),
                    )
                    db.execute("DELETE FROM messages WHERE chat=?", (identifier,))
                db.execute(
                    "INSERT INTO chats(id, gone_at) VALUES(?, ?) ON CONFLICT(id) DO UPDATE"
                    " SET gone_at=excluded.gone_at, title=NULL, row=NULL, record=NULL,"
                    " record_rev=NULL, saved_at=0",
                    (identifier, now),
                )
                self.changed(db, identifier)
            db.execute(
                "DELETE FROM chats WHERE gone_at IS NOT NULL AND n NOT IN (SELECT n FROM chats"
                " WHERE gone_at IS NOT NULL ORDER BY gone_at DESC, n DESC LIMIT ?)",
                (MAX_GONE_CHATS,),
            )
            self.tidy(db)
            return before - db.execute(living).fetchone()[0]

    def drop(self, owner):
        """Remove the account's file and nothing else: every device keeps its conversations.

        Also a damaged file goes this way. Return whether there was one.
        """
        with self.folder(owner) as dirfd:
            if dirfd is None:
                return False
            names = os.listdir(dirfd)
            for name in names:
                os.unlink(name, dir_fd=dirfd)
            os.rmdir(str(owner), dir_fd=self.rootfd)
            return FILE in names

    def search(self, owner, words, *, skip=None, since=None, chats=3):
        """The conversations that fit the words best, with their record and best passages.

        ``since`` is a time in milliseconds; when nothing after it fits, the search goes on
        without it. ``skip`` is the conversation the question comes from.
        """
        terms = search_terms(words)
        if not terms:
            return []
        query = " OR ".join(f'"{term}"' for term in terms)
        with self.account(owner) as db:
            if db is None:
                return []
            for earliest in dict.fromkeys((since or 0, 0)):
                scores, places = {}, {}
                for number, name, score in db.execute(
                    "SELECT m.n, m.chat, -bm25(words) AS score FROM words"
                    " JOIN messages m ON m.n = words.rowid"
                    " WHERE words MATCH ? AND m.chat IS NOT ? AND m.at >= ?"
                    " ORDER BY score DESC LIMIT ?",
                    (query, skip, earliest, MAX_HITS),
                ):
                    # The best passage counts, not how many a long conversation has.
                    scores.setdefault(name, score)
                    places.setdefault(name, []).append(number)
                for name, score in db.execute(
                    "SELECT c.id, -bm25(words) AS score FROM words"
                    " JOIN chats c ON c.n = -words.rowid"
                    " WHERE words MATCH ? AND c.id IS NOT ? AND"
                    " (SELECT max(at) FROM messages WHERE chat=c.id) >= ?"
                    " ORDER BY score DESC LIMIT ?",
                    (query, skip, earliest, MAX_HITS),
                ):
                    scores[name] = scores.get(name, 0) + 2 * score
                if scores:
                    break
            best = sorted(scores, key=scores.get, reverse=True)[:RANKED]
            # "Hôm trước tôi hỏi gì" was asked before, and its answer only repeats a part of the
            # conversation it looked up: the words themselves come first.
            second_hand = {
                name for name in best if self.repeats(db, name, places.get(name), best)
            }
            best.sort(key=second_hand.__contains__)
            return [
                self.found(
                    db,
                    name,
                    self.passages(
                        db,
                        name,
                        places.get(name, ()),
                        terms,
                        BEST_CHARS if name == best[0] else OTHER_CHARS,
                    ),
                )
                for name in best[:chats]
            ]

    @staticmethod
    def repeats(db, name, numbers, others):
        """Whether the best answer of a conversation was made from another one of these."""
        if not numbers:
            return False
        row = db.execute(
            "SELECT coalesce(a.row, m.row) FROM messages m LEFT JOIN messages a"
            " ON a.chat = m.chat AND a.role = 'assistant' AND m.role = 'user'"
            " AND json_extract(a.row, '$.parent') = m.id WHERE m.n = ?"
            " ORDER BY a.at DESC, a.n DESC LIMIT 1",
            (numbers[0],),
        ).fetchone()
        told = json.loads(row[0]).get("earlierChats") if row else None
        return isinstance(told, list) and any(
            isinstance(chat, dict) and chat.get("id") in others and chat["id"] != name
            for chat in told
        )

    def found(self, db, identifier, pairs=()):
        """Describe one conversation of a search."""
        chat = self.chat(db, identifier)
        last = db.execute(
            "SELECT max(at) FROM messages WHERE chat=?", (identifier,)
        ).fetchone()[0]
        record = json.loads(chat["record"]) if chat["record"] else None
        return FoundChat(identifier, chat["title"], last or 0, record, list(pairs))

    @staticmethod
    def passages(db, identifier, numbers, terms, longest=EXCERPT_CHARS):
        """The best questions with their answers, cut around the words that were found.

        The first answer may be as long as ``longest``.

        Each brings the question after it: "À nhầm, 18 triệu mới đúng" shares no word with the
        question that finds the value it corrects.
        """
        pairs = {}
        for number in numbers:
            row = json.loads(
                db.execute("SELECT row FROM messages WHERE n=?", (number,)).fetchone()[
                    0
                ]
            )
            question, answer = (row, None) if row["role"] == "user" else (None, row)
            if answer is not None:
                other = db.execute(
                    "SELECT row FROM messages WHERE chat=? AND id=? AND role='user'",
                    (identifier, str(row.get("parent"))),
                ).fetchone()
                question = json.loads(other[0]) if other else None
            else:
                other = db.execute(
                    "SELECT row FROM messages WHERE chat=? AND role='assistant'"
                    " AND json_extract(row, '$.parent')=? ORDER BY at DESC, n DESC LIMIT 1",
                    (identifier, row["id"]),
                ).fetchone()
                answer = json.loads(other[0]) if other else None
            key = (question or answer)["id"]
            if key not in pairs:
                pairs[key] = dict(
                    at=stamp({"createdAt": (question or answer).get("createdAt")}),
                    user=excerpt(content(question or {}), terms),
                    assistant=excerpt(
                        content(answer or {}),
                        terms,
                        EXCERPT_CHARS if pairs else longest,
                    ),
                )
            if len(pairs) == FOUND_PAIRS:
                break
        for at in [pair["at"] for pair in pairs.values()]:
            later = db.execute(
                "SELECT row FROM messages WHERE chat=? AND role='user' AND at>?"
                " ORDER BY at, n LIMIT 1",
                (identifier, at),
            ).fetchone()
            if later and (row := json.loads(later[0]))["id"] not in pairs:
                pairs[row["id"]] = dict(
                    at=stamp({"createdAt": row.get("createdAt")}),
                    user=excerpt(content(row), terms),
                    assistant="",
                )
        return sorted(pairs.values(), key=lambda pair: pair["at"])

    def latest(self, owner, limit, *, skip=None, since=None):
        """The conversations somebody last wrote in, newest first, without passages."""
        with self.account(owner) as db:
            if db is None:
                return []
            rows = db.execute(
                "SELECT id, (SELECT max(at) FROM messages WHERE chat=chats.id) AS last"
                " FROM chats WHERE gone_at IS NULL AND id IS NOT ? AND last >= ?"
                " ORDER BY last DESC LIMIT ?",
                (skip, since or 0, limit),
            ).fetchall()
            return [self.found(db, row["id"]) for row in rows]

    def standing(self, owner, identifiers):
        """{id: [revision, whether it has its record]} of those conversations still there."""
        found = {}
        with self.account(owner) as db:
            for identifier in identifiers if db is not None else ():
                row = db.execute(
                    "SELECT rev, record IS NOT NULL AS told FROM chats"
                    " WHERE id=? AND gone_at IS NULL",
                    (identifier,),
                ).fetchone()
                if row is not None:
                    found[identifier] = [row["rev"], bool(row["told"])]
        return found

    def owners(self):
        """Every account with a directory, beginning after the one served last."""
        if self.rootfd is None:
            raise ChatStoreError("chat_store_unavailable", 503)
        names = filter(canonical_uuid, os.listdir(self.rootfd))
        return sorted(names, key=lambda name: (name <= self.served, name))

    def due(self, now=None, leave=frozenset()):
        """The next finished conversation that needs a record, as (owner, id, rev), or None.

        Accounts take turns, and ``leave`` names what the caller gave up. A new title or pin
        asks for no record: only messages later than the last one do.
        """
        before = (self.clock() if now is None else now) - SETTLED_MS
        for owner in self.owners():
            try:
                with self.account(owner) as db:
                    rows = (
                        ()
                        if db is None
                        else db.execute(
                            "SELECT id, rev FROM chats c WHERE gone_at IS NULL"
                            " AND record_rev IS NOT rev AND changed_at <= ? AND EXISTS"
                            " (SELECT 1 FROM messages WHERE chat=c.id AND gone=0"
                            " AND rev > coalesce(c.record_rev, 0)) AND"
                            " (SELECT count(*) FROM messages WHERE chat=c.id AND role='user')"
                            " >= ? ORDER BY changed_at DESC",
                            (before, RECORD_QUESTIONS),
                        ).fetchall()
                    )
            except ChatStoreError:
                # Logged where it happened; one damaged file must not stop the others.
                continue
            for identifier, rev in rows:
                if (owner, identifier, rev) not in leave:
                    self.served = owner
                    return owner, identifier, rev
        return None

    def transcript(self, owner, identifier):
        """What a record is written from, or None when the conversation is gone.

        ``messages`` holds what came after the last record as (role, text, file names), newest
        first; ``record`` is that last one.
        """
        with self.account(owner) as db:
            chat = None if db is None else self.chat(db, identifier)
            if chat is None or chat["gone_at"] is not None:
                return None
            messages = []
            for place, (role, data) in enumerate(
                db.execute(
                    "SELECT role, row FROM messages WHERE chat=? AND gone=0 AND role<>''"
                    " AND rev > ? ORDER BY at DESC, n DESC",
                    (identifier, chat["record_rev"] or 0),
                )
            ):
                row = json.loads(data)
                text = content(row) if place < TRANSCRIPT_MESSAGES else ""
                messages.append((role, text, file_names(row)))
            first, last, questions = db.execute(
                "SELECT min(at), max(at), sum(role='user') FROM messages"
                " WHERE chat=? AND gone=0",
                (identifier,),
            ).fetchone()
            return dict(
                rev=chat["rev"],
                title=chat["title"],
                record=json.loads(chat["record"]) if chat["record"] else None,
                messages=messages,
                first=first,
                last=last,
                questions=questions,
            )

    def save_record(self, owner, identifier, rev, record):
        """Keep the record written from revision ``rev``; False when the conversation changed since."""
        with self.account(owner) as db:
            chat = None if db is None else self.chat(db, identifier)
            if chat is None or chat["gone_at"] is not None or chat["rev"] != rev:
                return False
            data = packed(record, CHAT_BYTES)
            self.room(db, len(data))
            record = json.loads(data)
            db.execute(
                "UPDATE chats SET record=?, record_rev=? WHERE id=?",
                (data, rev, identifier),
            )
            db.execute(
                "INSERT OR REPLACE INTO words(rowid, text) VALUES(?, ?)",
                (
                    -chat["n"],
                    searchable(
                        chat["title"],
                        record["topic"],
                        *record["points"],
                        *record["other_words"],
                        *record["files"],
                    ),
                ),
            )
            return True
