"""Keep the text read from scanned pages and pictures of kept files, one file per page."""

import errno
import hashlib
import json
import logging
import math
import os
import re
import threading
from contextlib import contextmanager

from src.infrastructure.artifact_store import (
    FREE_RESERVE_BYTES,
    MIB,
    ArtifactStore,
    canonical_uuid,
    now_text,
)

LOGGER = logging.getLogger(__name__)
QUOTA_BYTES = 256 * MIB
# Items of one file that are read without being asked for.
PAGE_LIMIT = 200
MAX_PAGE_NUMBER = 99_999
MAX_TEXT_BYTES = 128 * 1024
MAX_NATIVE_BYTES = MIB
# Room for a page whose text and typed text are both full of characters that JSON escapes.
MAX_FILE_BYTES = 2 * MIB
KINDS = frozenset({"pdf", "docx", "xlsx", "pptx"})
# Kinds of record that are no file suffix: a recording, whose items are stretches of speech and
# chosen frames, and a plain text file, which has a record only to keep notes beside it.
RECORDINGS = frozenset({"audio", "video"})
TEXT = "text"
RECORD_KINDS = KINDS | RECORDINGS | {TEXT}
STATES = frozenset({"read", "unreadable"})
DIGEST = re.compile(r"[0-9a-f]{64}")
NOTES_KEY = re.compile(r"[0-9a-f]{12}")
NOTES_NAME = re.compile(r"notes-([0-9a-f]{12})\.json")
# Readings of one file whose notes are kept.
MAX_READINGS = 8
WAYS = frozenset({"overview", "list"})
# What two readings share whose parts may stand together.
NOTES_OF = ("way", "row", "columns")
# Pieces of speech in one item of a recording.
MAX_PIECES = 400
DOC, NATIVE = "doc.json", "native.json"
# Rough texts that only choose pages (page_draft); part of a file is enough.
DRAFTS, MAX_DRAFTS_BYTES = "drafts.json", MIB
# Raised by hand when the rules that turn a model reply into page text change.
READER_RULE = 1


class PageStoreError(Exception):
    """Carry one finite code: storage_full, page_record_gone, invalid_page_request or page_store_unavailable."""

    def __init__(self, code):
        """Keep only the code."""
        self.code = code
        super().__init__(code)


def reader_version(*parts):
    """Name one way of reading pages: 12 hex digits over everything that shapes its result."""
    raw = json.dumps([READER_RULE, *parts], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def encode(value):
    """Serialize compactly; half a surrogate pair, which UTF-8 cannot hold, becomes a question mark."""
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return raw.encode("utf-8", "replace")


def bounded(text):
    """Return the text within its byte limit, and whether it was cut."""
    raw = text.encode("utf-8", "replace")
    return raw[:MAX_TEXT_BYTES].decode("utf-8", "ignore"), len(raw) > MAX_TEXT_BYTES


def fitting(entries, by_line):
    """Return the typed text in order, up to the last entry that still fits the limit.

    ``by_line`` also keeps the first lines of the entry that does not fit: one long sheet or Word
    document can be larger than the limit by itself. A PDF page is kept whole or not at all.
    """
    kept, room = [], MAX_NATIVE_BYTES - 2
    for number, name, lines in entries:
        size = len(encode([number, name, lines])) + 1
        if size <= room:
            kept.append([number, name, lines])
            room -= size
            continue
        if by_line:
            room -= len(encode([number, name, []])) + 1
            part = []
            for line in lines:
                room -= len(encode(line)) + 1
                if room < 0:
                    break
                part.append(line)
            if part:
                kept.append([number, name, part])
        break
    return kept


def page_name(number):
    """Name the file of one page."""
    return f"{number:04d}.json"


def valid_number(value):
    """Return whether the value can number a page or a picture."""
    return type(value) is int and 1 <= value <= MAX_PAGE_NUMBER


def valid_time(value):
    """Return whether the value is a time in a recording, in seconds."""
    return type(value) in (int, float) and 0 <= value < math.inf


def check_recorded(item):
    """Require the time of one item of a recording: ``from`` to ``to``, or ``at`` of a frame."""
    place = item.get("place") or {}
    times = [place.get("at")]
    if item["why"] == "speech":
        pieces = place.get("pieces")
        if type(pieces) is not list or len(pieces) > MAX_PIECES:
            raise ValueError("record_item")
        times = [place.get("from"), place.get("to")]
        for piece in pieces:
            if type(piece) not in (list, tuple) or len(piece) != 2:
                raise ValueError("record_item")
            times += piece
    elif item["why"] != "frame":
        raise ValueError("record_item")
    if not all(map(valid_time, times)):
        raise ValueError("record_item")


def check_doc(doc):
    """Require one consistent record whose items are numbered in reading order."""
    if (
        type(doc) is not dict
        or doc.get("schema") != 1
        or doc.get("kind") not in RECORD_KINDS
    ):
        raise ValueError("record_fields")
    recording = doc["kind"] in RECORDINGS
    if recording and not valid_time(doc.get("seconds")):
        raise ValueError("record_fields")
    total, surveyed, items = (doc.get(key) for key in ("total", "surveyed", "items"))
    if type(total) is not int or type(surveyed) is not int or type(items) is not list:
        raise ValueError("record_fields")
    if (
        not 0 <= surveyed <= total <= MAX_PAGE_NUMBER
        or type(doc.get("created")) is not str
        or type(doc.get("note", "")) is not str
        or type(doc.get("part", False)) is not bool
        or type(doc.get("blank", [])) is not list
        or not all(map(valid_number, doc.get("blank", [])))
    ):
        raise ValueError("record_fields")
    before = 0
    for item in items:
        if (
            type(item) is not dict
            or not valid_number(item.get("n"))
            or item["n"] <= before
            or (doc["kind"] == "pdf" and item["n"] > surveyed)
            or type(item.get("why")) is not str
            or type(item.get("place") or {}) is not dict
            or type(item.get("hidden", False)) is not bool
        ):
            raise ValueError("record_item")
        if recording:
            check_recorded(item)
        before = item["n"]
    return doc


def check_native(entries):
    """Require a list of [number, name, lines]."""
    if type(entries) is not list or not all(
        type(entry) in (list, tuple) and len(entry) == 3 and valid_number(entry[0])
        for entry in entries
    ):
        raise ValueError("native_fields")
    return entries


def check_drafts(entries):
    """Require a list of [page number, rough text]."""
    if type(entries) is not list or not all(
        type(entry) is list
        and len(entry) == 2
        and valid_number(entry[0])
        and type(entry[1]) is str
        for entry in entries
    ):
        raise ValueError("draft_fields")
    return entries


def check_page(page, number):
    """Require a stored page that belongs to its file name."""
    if (
        type(page) is not dict
        or page.get("schema") != 1
        or type(page.get("n")) is not int
        or page["n"] != number
        or page.get("state") not in STATES
        or type(page.get("reader")) is not str
        or type(page.get("text")) is not str
        or type(page.get("typed")) is not str
    ):
        raise ValueError("page_fields")
    return page


def check_notes(value):
    """Require the notes of one reading: its way, its columns and a cell for each of them."""
    if (
        type(value) is not dict
        or value.get("schema") != 1
        or value.get("way") not in WAYS
        or type(value.get("row")) is not str
        or type(value.get("at")) is not str
    ):
        raise ValueError("notes_fields")
    columns, parts = value.get("columns"), value.get("parts")
    if type(columns) not in (list, tuple) or type(parts) is not dict:
        raise ValueError("notes_fields")
    if not all(
        type(column) in (list, tuple)
        and len(column) == 2
        and all(type(word) is str for word in column)
        for column in columns
    ):
        raise ValueError("notes_fields")
    for part in parts.values():
        if (
            type(part) is not dict
            or type(part.get("first")) is not int
            or type(part.get("last")) is not int
            or type(part.get("gist")) is not str
            or type(part.get("notes")) not in (list, tuple)
        ):
            raise ValueError("notes_part")
        for note in part["notes"]:
            if type(note) is not dict or type(note.get("at")) is not int:
                raise ValueError("notes_note")
            if value["way"] == "overview":
                if type(note.get("text")) is not str:
                    raise ValueError("notes_note")
                continue
            cells, unsure = note.get("cells"), note.get("unsure")
            if (
                type(cells) not in (list, tuple)
                or len(cells) != len(columns)
                or not all(type(cell) is str for cell in cells)
                or type(unsure) not in (list, tuple)
                or not all(type(place) is int for place in unsure)
            ):
                raise ValueError("notes_note")
    return value


def blank_pages(doc, native):
    """The surveyed pages of a PDF without letters that are no item either: nothing is on them."""
    known = {item["n"] for item in doc["items"]}
    return {
        number
        for number, _, lines in native
        if number <= doc["surveyed"]
        and number not in known
        and not "".join(lines).strip()
    }


def numbers_read_alone(record):
    """The items somebody reads without being asked: all but the figures on typed pages."""
    return [item["n"] for item in record["items"] if item["why"] != "figure"]


class PageStore:
    """Own one private directory of page text, by owner and digest of the kept file.

    The harness history lock already keeps a second process out of the state directory beside it.
    ``reader`` comes from ``reader_version``. Methods do disk work: call them off the event loop.
    """

    def __init__(
        self, root, reader, *, quota_bytes=QUOTA_BYTES, reserve_bytes=FREE_RESERVE_BYTES
    ):
        """Open the owner-only directory, creating it at first use."""
        self.reader, self.quota, self.reserve = reader, quota_bytes, reserve_bytes
        self.lock = threading.RLock()
        self.used = {}
        self.rootfd = None
        try:
            os.makedirs(root, mode=0o700, exist_ok=True)
            self.rootfd = ArtifactStore.open_private(root)
        except (OSError, ValueError):
            LOGGER.error("page_store_open_failed")
            raise PageStoreError("page_store_unavailable") from None

    def close(self):
        """Release the directory descriptor; later calls are refused."""
        with self.lock:
            if self.rootfd is not None:
                os.close(self.rootfd)
            self.rootfd = None

    @contextmanager
    def folder(self, owner, sha256=None, create=False):
        """Hold the lock and yield a descriptor of the owner's or the file's directory, or None."""
        names = [str(owner)] if sha256 is None else [str(owner), sha256]
        if canonical_uuid(names[0]) is None or (
            sha256 is not None
            and (type(sha256) is not str or DIGEST.fullmatch(sha256) is None)
        ):
            raise PageStoreError("invalid_page_request")
        opened = []
        with self.lock:
            if self.rootfd is None:
                raise PageStoreError("page_store_unavailable")
            try:
                current = self.rootfd
                for name in names:
                    if create:
                        try:
                            os.mkdir(name, 0o700, dir_fd=current)
                            os.fsync(current)
                        except FileExistsError:
                            pass
                    try:
                        current = ArtifactStore.open_private(name, current)
                    except FileNotFoundError:
                        current = None
                        break
                    opened.append(current)
                yield current
            except (OSError, ValueError) as error:
                full = getattr(error, "errno", None) in (errno.ENOSPC, errno.EDQUOT)
                code = "storage_full" if full else "page_store_unavailable"
                LOGGER.error("page_store_failed owner_id=%s code=%s", names[0], code)
                raise PageStoreError(code) from None
            finally:
                for descriptor in opened:
                    os.close(descriptor)

    @staticmethod
    def load(dirfd, name, check):
        """Return one checked file, or None when it is missing or damaged."""
        try:
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=dirfd,
            )
            with os.fdopen(descriptor, "rb") as stream:
                raw = stream.read(MAX_FILE_BYTES + 1)
            if len(raw) > MAX_FILE_BYTES:
                raise ValueError("file_size")
            return check(json.loads(raw))
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError):
            LOGGER.warning("page_store_damaged file=%s", name)
            return None
        except OSError as error:
            # A link in place of the file. Any other fault may pass, so it is not "no such page".
            if error.errno != errno.ELOOP:
                raise
            LOGGER.warning("page_store_damaged file=%s", name)
            return None

    def load_page(self, dirfd, number, kind=None):
        """Return one saved page that still counts, or None when it has to be read.

        Text counts whatever reader made it; a failure only counts for the reader that failed.
        That of a recording always counts: what it was heard and seen from is gone by then.
        """
        page = self.load(
            dirfd, page_name(number), lambda value: check_page(value, number)
        )
        if (
            page
            and page["state"] == "unreadable"
            and page["reader"] != self.reader
            and kind not in RECORDINGS
        ):
            return None
        return page

    def usage(self, owner):
        """Return the bytes the owner's pages take, measured once and then kept up to date."""
        key = str(owner)
        with self.folder(key) as ownerfd:
            if ownerfd is None:
                return 0
            if key not in self.used:
                self.used[key] = sum(
                    os.stat(name, dir_fd=fd, follow_symlinks=False).st_size
                    for _, _, names, fd in os.fwalk(".", dir_fd=ownerfd)
                    for name in names
                )
            return self.used[key]

    def write(self, owner, dirfd, files):
        """Publish the files in order, after checking that all of them fit; nothing is evicted."""
        key, before = str(owner), 0
        for name, data in files:
            if len(data) > MAX_FILE_BYTES:
                raise PageStoreError("invalid_page_request")
            try:
                before += os.stat(name, dir_fd=dirfd, follow_symlinks=False).st_size
            except FileNotFoundError:
                pass
        size = sum(len(data) for _, data in files)
        used = self.usage(key) - before + size
        info = os.fstatvfs(dirfd)
        if used > self.quota or info.f_bavail * info.f_frsize - size < self.reserve:
            LOGGER.warning("page_store_full owner_id=%s bytes=%d", key, size)
            raise PageStoreError("storage_full")
        # Measured again after a fault that leaves only some of the files in place.
        self.used.pop(key)
        for name, data in files:
            ArtifactStore.publish(dirfd, name, data)
        self.used[key] = used

    def write_record(self, owner, sha256, dirfd, doc, native):
        """Publish the typed text and then the record that makes it count."""
        try:
            check_doc(doc)
            check_native(native)
        except ValueError:
            raise PageStoreError("invalid_page_request") from None
        if doc["kind"] == "pdf":
            # Said here because the typed text is not kept of every page.
            blank = blank_pages(doc, native).union(doc.get("blank", ()))
            doc = {**doc, "blank": sorted(blank)}
        files = [(DOC, encode(doc))]
        # The typed text only serves files with something to read, but later pages may still show that.
        needed = bool(doc["items"]) or doc["surveyed"] < doc["total"]
        if needed:
            files.insert(0, (NATIVE, encode(fitting(native, doc["kind"] != "pdf"))))
        self.write(owner, dirfd, files)
        if not needed:
            try:
                os.unlink(NATIVE, dir_fd=dirfd)
                self.used.pop(str(owner), None)
            except FileNotFoundError:
                pass
        LOGGER.info(
            "page_record_saved owner_id=%s file=%s total=%d surveyed=%d items=%d",
            owner,
            sha256[:12],
            doc["total"],
            doc["surveyed"],
            len(doc["items"]),
        )
        return self.shown(owner, sha256, doc)

    @staticmethod
    def shown(owner, sha256, doc):
        """Return the record with the two values that find it again."""
        return {**doc, "owner_id": str(owner), "sha256": sha256}

    def open_record(
        self,
        owner,
        sha256,
        kind,
        total,
        surveyed,
        items,
        native,
        seconds=None,
        note="",
        part=False,
    ):
        """Return the record of one kept file, creating it when there is none.

        ``items`` lists what needs the reader as ``{"n", "why"}``, with ``place`` for a picture;
        ``native`` is the typed text as ``[number, name, lines]``; ``seconds`` is the length of a
        recording. ``note`` is what every reader of the file is told above its text, and ``part``
        says that the typed text is only the first part of a file too long to be read whole.
        """
        with self.folder(owner, sha256, create=True) as dirfd:
            doc = self.load(dirfd, DOC, check_doc)
            if doc is not None:
                return self.shown(owner, sha256, doc)
            doc = dict(
                schema=1,
                kind=kind,
                total=total,
                surveyed=surveyed,
                items=items,
                created=now_text(),
            )
            if seconds is not None:
                doc["seconds"] = seconds
            if note:
                doc["note"] = note
            if part:
                doc["part"] = True
            return self.write_record(owner, sha256, dirfd, doc, native)

    def extend(self, owner, sha256, surveyed, items, native):
        """Add the pages surveyed since the last call; a slice already added changes nothing."""
        with self.folder(owner, sha256) as dirfd:
            doc = self.existing(dirfd)
            if type(surveyed) is int and surveyed <= doc["surveyed"]:
                return self.shown(owner, sha256, doc)
            doc = {**doc, "surveyed": surveyed, "items": [*doc["items"], *items]}
            # By number: a crash between the two files leaves typed text of this slice behind.
            known = self.load(dirfd, NATIVE, check_native) or []
            merged = {entry[0]: entry for entry in [*known, *native]}
            return self.write_record(
                owner, sha256, dirfd, doc, [merged[number] for number in sorted(merged)]
            )

    def existing(self, dirfd):
        """Return the record in this directory or refuse, so nothing outlives a deleted file."""
        doc = None if dirfd is None else self.load(dirfd, DOC, check_doc)
        if doc is None:
            raise PageStoreError("page_record_gone")
        return doc

    def record(self, owner, sha256):
        """Return one record with its owner_id and sha256, or None."""
        with self.folder(owner, sha256) as dirfd:
            doc = None if dirfd is None else self.load(dirfd, DOC, check_doc)
            return None if doc is None else self.shown(owner, sha256, doc)

    def native(self, owner, sha256):
        """Return the typed text as [number, name, lines], or None when it is not kept.

        A surveyed PDF page without an entry did not fit the limit. In an Office file the last
        entry may then hold only its first lines, and later sheets or slides are absent.
        """
        with self.folder(owner, sha256) as dirfd:
            if dirfd is None or self.load(dirfd, DOC, check_doc) is None:
                return None
            return self.load(dirfd, NATIVE, check_native)

    def texts(self, owner, sha256, numbers=None):
        """Return the saved pages by number, all or those asked for; pages still to read are absent."""
        with self.folder(owner, sha256) as dirfd:
            doc = None if dirfd is None else self.load(dirfd, DOC, check_doc)
            if doc is None:
                return {}
            wanted = [item["n"] for item in doc["items"]]
            if numbers is not None:
                asked = set(numbers)
                wanted = [number for number in wanted if number in asked]
            pages = (
                (number, self.load_page(dirfd, number, doc["kind"]))
                for number in wanted
            )
            return {number: page for number, page in pages if page is not None}

    def unread(self, owner, sha256, limit=PAGE_LIMIT):
        """Return the numbers still to read in reading order, among the first items or, with None, all."""
        with self.lock:
            record = self.record(owner, sha256)
            if record is None:
                return []
            numbers = numbers_read_alone(record)[:limit]
            saved = self.texts(owner, sha256, numbers)
        return [number for number in numbers if number not in saved]

    def progress(self, owner, sha256):
        """Count the first items of a file by state, and those past the limit; None without a record."""
        with self.lock:
            record = self.record(owner, sha256)
            if record is None:
                return None
            alone = numbers_read_alone(record)
            numbers = alone[:PAGE_LIMIT]
            saved = self.texts(owner, sha256, numbers)
        states = [page["state"] for page in saved.values()]
        return dict(
            total=record["total"],
            scanned=len(numbers),
            read=states.count("read"),
            unreadable=states.count("unreadable"),
            over_limit=len(alone) - len(numbers),
        )

    def save_page(self, owner, sha256, page):
        """Keep one page: ``n``, ``state``, ``text``, and ``tables``, ``uncertain`` and ``typed`` if any.

        A page that was read is never replaced; the saved one is returned.
        """
        with self.folder(owner, sha256) as dirfd:
            doc = self.existing(dirfd)
            number = page["n"]
            if number not in [item["n"] for item in doc["items"]]:
                raise PageStoreError("invalid_page_request")
            saved = self.load_page(dirfd, number, doc["kind"])
            if saved is not None and saved["state"] == "read":
                return saved
            text, cut = bounded(page.get("text", ""))
            row = dict(
                schema=1,
                n=number,
                reader=self.reader,
                state=page["state"],
                text=text,
                tables=page.get("tables", 0),
                uncertain=page.get("uncertain", 0),
                typed=bounded(page.get("typed", ""))[0],
                at=now_text(),
            )
            if cut:
                row["cut"] = True
            try:
                check_page(row, number)
            except ValueError:
                raise PageStoreError("invalid_page_request") from None
            self.write(owner, dirfd, [(page_name(number), encode(row))])
        LOGGER.info(
            "page_saved owner_id=%s file=%s page=%d state=%s bytes=%d",
            owner,
            sha256[:12],
            number,
            row["state"],
            len(text.encode("utf-8")),
        )
        return row

    def drafts(self, owner, sha256):
        """Return {number: rough text} of the pages of one file that were drafted.

        They choose the pages a turn reads first. Nobody may show, quote or index them.
        """
        with self.folder(owner, sha256) as dirfd:
            if dirfd is None or self.load(dirfd, DOC, check_doc) is None:
                return {}
            return dict(self.load(dirfd, DRAFTS, check_drafts) or ())

    def save_drafts(self, owner, sha256, texts):
        """Add rough texts by page number; past MAX_DRAFTS_BYTES none is added."""
        with self.folder(owner, sha256) as dirfd:
            self.existing(dirfd)
            pages = {**dict(self.load(dirfd, DRAFTS, check_drafts) or ()), **texts}
            data = encode([[number, pages[number]] for number in sorted(pages)])
            if len(data) > MAX_DRAFTS_BYTES:
                raise PageStoreError("storage_full")
            self.write(owner, dirfd, [(DRAFTS, data)])

    def notes(self, owner, sha256):
        """Return the notes kept beside the pages of one file, {key: value}, one per reading."""
        with self.folder(owner, sha256) as dirfd:
            if dirfd is None or self.load(dirfd, DOC, check_doc) is None:
                return {}
            found = {}
            for name in sorted(os.listdir(dirfd)):
                if match := NOTES_NAME.fullmatch(name):
                    value = self.load(dirfd, name, check_notes)
                    if value is not None:
                        found[match[1]] = value
            return found

    def save_notes(self, owner, sha256, key, value, add=False):
        """Keep the notes of one reading: ``way``, ``row``, ``columns`` and ``parts`` by their keys.

        They take the place of those saved before under ``key``; with ``add`` the parts saved
        there that ``value`` lacks stay, since two turns may read one file at once. Of more than
        MAX_READINGS the list saved longest ago goes, an overview only when there is no list.
        """
        if type(key) is not str or NOTES_KEY.fullmatch(key) is None:
            raise PageStoreError("invalid_page_request")
        row = {**value, "schema": 1, "at": now_text()}
        try:
            check_notes(row)
        except ValueError:
            raise PageStoreError("invalid_page_request") from None
        with self.folder(owner, sha256) as dirfd:
            self.existing(dirfd)
            name = f"notes-{key}.json"
            if add and (old := self.load(dirfd, name, check_notes)) is not None:
                if all(encode(old[of]) == encode(row[of]) for of in NOTES_OF):
                    row["parts"] = {**old["parts"], **row["parts"]}
            self.write(owner, dirfd, [(name, encode(row))])
            others = [
                other
                for other in os.listdir(dirfd)
                if other != name and NOTES_NAME.fullmatch(other)
            ]
            if len(others) >= MAX_READINGS:
                ages = {}
                for other in others:
                    # Damaged notes say nothing any more: they go first.
                    old = self.load(dirfd, other, check_notes) or {"way": "", "at": ""}
                    ages[other] = old["way"] == "overview", old["at"]
                others.sort(key=ages.get)
                for other in others[: len(others) + 1 - MAX_READINGS]:
                    os.unlink(other, dir_fd=dirfd)
                self.used.pop(str(owner), None)
        LOGGER.info(
            "page_notes_saved owner_id=%s file=%s way=%s parts=%d",
            owner,
            sha256[:12],
            row["way"],
            len(row["parts"]),
        )
        return row

    def directories(self):
        """Return every (owner, digest) on disk, leaving names this store never writes alone."""
        found = []
        with self.lock:
            if self.rootfd is None:
                raise PageStoreError("page_store_unavailable")
            for owner in sorted(os.listdir(self.rootfd)):
                if canonical_uuid(owner) is None:
                    LOGGER.warning("page_store_unknown_entry")
                    continue
                try:
                    with self.folder(owner) as ownerfd:
                        names = sorted(os.listdir(ownerfd))
                except PageStoreError:
                    continue
                found += [(owner, name) for name in names if DIGEST.fullmatch(name)]
        return found

    def records(self):
        """Return every readable record, one damaged file never hiding the others."""
        rows = []
        for owner, sha256 in self.directories():
            try:
                rows.append(self.record(owner, sha256))
            except PageStoreError:
                continue
        return [row for row in rows if row is not None]

    def forget(self, owner, sha256):
        """Remove everything kept for one file; doing it again is harmless."""
        with self.folder(owner, sha256) as dirfd:
            if dirfd is None:
                return
            self.used.pop(str(owner), None)
            # The record goes first: what an interrupted removal leaves is taken by the sweep.
            try:
                os.unlink(DOC, dir_fd=dirfd)
                os.fsync(dirfd)
            except FileNotFoundError:
                pass
            for name in os.listdir(dirfd):
                os.unlink(name, dir_fd=dirfd)
            with self.folder(owner) as ownerfd:
                os.rmdir(sha256, dir_fd=ownerfd)
        LOGGER.info("page_record_forgotten owner_id=%s file=%s", owner, sha256[:12])

    def sweep(self, kept):
        """Remove temporaries, directories without a record and records of files no longer kept.

        ``kept`` holds the (owner, digest) of every kept item. Call it at startup, and only when the
        file store could read all its entries: a file it cannot see would lose its pages here.
        """
        kept = {(str(owner), sha256) for owner, sha256 in kept}
        removed = 0
        for owner, sha256 in self.directories():
            try:
                with self.folder(owner, sha256) as dirfd:
                    names = os.listdir(dirfd)
                    if (owner, sha256) not in kept or DOC not in names:
                        self.forget(owner, sha256)
                        removed += 1
                        continue
                    for name in names:
                        if name.startswith("pending-"):
                            os.unlink(name, dir_fd=dirfd)
            except PageStoreError:
                # Logged where it happened; one stubborn directory must not stop the start.
                continue
        LOGGER.info("page_store_swept removed=%d", removed)
        return removed
