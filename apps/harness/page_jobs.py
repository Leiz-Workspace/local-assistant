"""Read the scanned pages and pictures of kept files in the background of CORE (ADR-254, ADR-258).

One worker task walks the records of the page store, which is the queue: what has no saved page
is still to be read, so a restart loses nothing but the pages in progress. It starts up to three
readers, and each takes a place of CORE that is spare; a person who needs it cancels the page.
With one place there is one reader, and it works only while CORE has been free of people for a
moment. A page is rendered before CORE is asked for, and the next one while the model reads. An
extraction slot is never held while waiting for CORE. Finding out which pages of a PDF are scans
needs no CORE and goes on while people have it.

Audit lines carry ids, page numbers, counts and codes, never a file name or a text.
"""

import asyncio
import contextlib
import errno
import itertools
import logging
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from uuid import UUID

from apps.api.services.files import file_io
from apps.harness import gpu_broker
from apps.harness.picture_description import DescriptionTime
from apps.harness.service import AdmissionBusy, AdmissionPreempted
from src.application.services import recording_text
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.special_literals import SpecialLiteralsStale
from src.infrastructure.artifact_store import KINDS as KEPT_KINDS
from src.infrastructure.artifact_store import ArtifactStoreError
from src.infrastructure.inference.core_request_seal import CoreRequestRejected
from src.infrastructure.office_pictures import picture_page
from src.infrastructure.page_draft import DRAFT_PAGES
from src.infrastructure.page_ocr import prepare_page
from src.infrastructure.page_store import (
    KINDS,
    PAGE_LIMIT,
    RECORDINGS,
    TEXT,
    PageStoreError,
)
from src.infrastructure.pdf_extractor import extract_pdf_range

LOGGER = logging.getLogger(__name__)
QUIET_SECONDS = 5.0
# How often a measurement lock or a paused CORE is looked at again.
HOLD_SECONDS = 15.0
PAUSE_SECONDS = 5.0
# After trouble with CORE itself: doubling from the first to the second.
CORE_SECONDS, CORE_MAX_SECONDS = 5.0, 300.0
# How long an owner whose page data has no room, or a file whose data is damaged, waits.
FULL_SECONDS = 300.0
# After a fault of the worker itself.
FAULT_SECONDS = 30.0
SURVEY_PAGES = 25
# The first items of every file come before the rest of any.
FIRST_ITEMS = 4
MAX_ASKED = 16
# Failures of a page or a file before the worker lets it be.
ATTEMPTS = 2
# The same for failures that may pass by themselves, and the wait after each: doubling from the
# first to the second. Only that page or file waits.
PASSING_ATTEMPTS = 8
AGAIN_SECONDS, AGAIN_MAX_SECONDS = 5.0, 300.0
# A page interrupted this often goes behind the owner's other pages.
INTERRUPTIONS = 3
# Pages read at once: a fourth would only wait for room in the memory of CORE.
READERS = 3
# The pages being read and the one after them.
READY_PAGES = READERS + 1
BLOCKING = frozenset(
    {"measurement_lock_held", "measurement_lock_foreign", "measurement_lock_invalid"}
)
# What is given up in a file besides its pages.
OPEN, SURVEY = "open", "survey"


def passing(error):
    """Whether a failure says that it did not work now, not that it never will."""
    status = getattr(error, "status_code", getattr(error, "status", None))
    code = str(getattr(error, "code", ""))
    return isinstance(error, OSError) or status == 503 or code.endswith("_timeout")


def blocked(admission, measurement_root):
    """The code of what keeps all background work on kept files back, or None."""
    code = gpu_broker.measurement_refusal(measurement_root)
    if code in BLOCKING:
        return code
    return "core_paused" if admission.paused() is not None else None


def frame_name(seconds):
    """The file of the frame of a video at this time: its milliseconds."""
    return f"{round(seconds * 1000)}.jpg"


def open_frame(root, owner, sha256, seconds):
    """Open one frame taken from a video, below the directory of the working files of recordings.

    A sandbox that read a stranger's file wrote it, so no link is followed. One that is gone will
    never come back: that is no failure which may pass by itself.
    """
    opened = []
    try:
        opened.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC))
        for name in (owner, sha256, "frames"):
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            opened.append(os.open(name, flags, dir_fd=opened[-1]))
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        return os.fdopen(os.open(frame_name(seconds), flags, dir_fd=opened[-1]), "rb")
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise
        raise StoragePolicyError("recording_frame_missing", 410) from None
    finally:
        for descriptor in opened:
            os.close(descriptor)


class Unopened(Exception):
    """The kept file itself could not be opened; ``code`` is finite."""

    def __init__(self, code, passes=False):
        """Keep only the code and whether the failure may pass by itself."""
        self.code, self.passes = code, passes
        super().__init__(code)


@dataclass(frozen=True)
class Job:
    """One thing to do: a page or picture to read, a file to survey further, or one to open."""

    owner: str
    sha256: str | None
    number: int | None = None
    file_id: UUID | None = None

    @property
    def key(self):
        """What finds the record of the file."""
        return self.owner, self.sha256


@dataclass(eq=False)
class PageFile:
    """What the worker remembers of one record until the app stops."""

    record: dict | None = None
    # Numbers still to read, those somebody asked for, and those known to be saved.
    left: list = field(default_factory=list)
    asked: list = field(default_factory=list)
    saved: set = field(default_factory=set)
    # Failures by page number, OPEN or SURVEY; what failed too often is in ``skipped``.
    faults: Counter = field(default_factory=Counter)
    skipped: set = field(default_factory=set)
    # The same for failures that may pass, and when to try again.
    passed: Counter = field(default_factory=Counter)
    again: dict = field(default_factory=dict)
    # Interruptions by page, and how many pages CORE had read when it last failed on a page.
    late: Counter = field(default_factory=Counter)
    trouble: dict = field(default_factory=dict)
    # Extracted pages that are not surveyed yet.
    extracted: list = field(default_factory=list)

    @property
    def to_survey(self):
        """Whether pages of this PDF are still to be examined."""
        return (
            self.record is not None
            and self.record["kind"] == "pdf"
            and self.record["surveyed"] < self.record["total"]
            and not self.skipped & {OPEN, SURVEY}
        )

    @property
    def pages(self):
        """The numbers that can be read, in reading order."""
        if OPEN in self.skipped:
            return []
        return [number for number in self.left if number not in self.skipped]

    @property
    def settled(self):
        """Whether the worker has nothing more to do for this file by itself."""
        return self.record is not None and not self.to_survey and not self.pages

    def due(self, what, now):
        """Whether a page number, OPEN or SURVEY may be tried at this time."""
        return what not in self.skipped and self.again.get(what, 0.0) <= now

    def rests(self, now):
        """Whether all that is left to do waits for its next try."""
        if self.to_survey and self.due(SURVEY, now):
            return False
        return not self.due(OPEN, now) or not any(
            self.due(number, now) for number in self.pages
        )

    def worked(self, *names):
        """Forget the passing failures of what has worked now."""
        for what in names:
            self.passed.pop(what, None)
            self.again.pop(what, None)


def max_file_bytes():
    """The size bound the upload route verified the files with."""
    from apps.harness.attachments import SOURCE_POLICY

    return SOURCE_POLICY.max_file_bytes


class PageJobs:
    """Read what the page store says is unread, a few pages at once, people always first."""

    def __init__(
        self,
        store,
        artifacts,
        service,
        slot,
        *,
        quiet_seconds=QUIET_SECONDS,
        measurement_root=None,
        media_root=None,
        draft_pages=None,
    ):
        """Bind the page store, the kept files, the product service and the extraction slots.

        ``media_root`` holds the working files of recordings; without it no frame is read.
        ``draft_pages`` reads pages roughly on the CPU; without it no draft is made.
        """
        self.store, self.artifacts, self.service = store, artifacts, service
        self.slot, self.quiet_seconds = slot, quiet_seconds
        self.measurement_root, self.media_root = measurement_root, media_root
        # What hears recordings, once there is one: told of every frame that is settled.
        self.recordings = None
        self.closed = False
        self._loop = self._worker = self._ahead = None
        self._wake = asyncio.Event()
        self._files: dict[tuple, PageFile] = {}
        # Kept files to be opened for the first time, with their failures, and those given up.
        self._wanted: dict[Job, PageFile] = {}
        self._refused: set[Job] = set()
        # Rendered pages waiting for CORE.
        self._ready: dict[Job, dict] = {}
        # The readers by page, and the pages of those that have a place of CORE.
        self._reading: dict[Job, asyncio.Task] = {}
        self._inside: set[Job] = set()
        # The kept file last opened, used only by the holder of the lock: there are several
        # extraction slots, and a page must come from its own file.
        self._source, self._render_lock = None, asyncio.Lock()
        # Owners in turn: the number of the last job of each.
        self._turns, self._count = {}, itertools.count(1)
        # Owners who wait until a time because nothing can be saved, and those who have no room.
        self._resting, self._full = {}, set()
        self._core_at = self._core_delay = 0.0
        # When to look again at files whose saved pages could not be read; 0 without any.
        self._look_at = 0.0
        self._good = 0
        self._held = None
        self._draft_pages, self._drafts = draft_pages, None
        # Set when there may be more to draft; and how far each file was surveyed when
        # there was nothing more, or when it was given up.
        self._undrafted = asyncio.Event()
        self._drafted: dict[tuple, tuple] = {}

    def start(self):
        """Start the worker, which first looks for what an earlier process left unread."""
        if self.closed or self._worker is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._worker = self._loop.create_task(self._run(), name="page-jobs")
        if self._draft_pages is not None:
            self._drafts = self._loop.create_task(self._draft(), name="page-drafts")
        LOGGER.info("page_jobs_started")

    def _post(self, function, *arguments):
        """Run a change on the worker's loop, from any thread; without a worker it is dropped."""
        if self.closed or self._loop is None:
            return
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(function, *arguments)

    def wake(self):
        """Say that a record was added."""
        self._post(self._wake.set)
        self._post(self._undrafted.set)

    def sent_again(self, owner, sha256):
        """Say that a file with a record was uploaded: what was given up in it is tried again."""
        self._post(self._sent_again, (str(owner), sha256))

    def _sent_again(self, key):
        """Forget the failures of the file; those that last only cost their tries once more."""
        if (file := self._files.get(key)) is not None:
            for notes in (file.skipped, file.faults, file.passed, file.again):
                notes.clear()
        self._wake.set()

    def ask(self, owner, sha256, numbers):
        """Read these pages of a file before others; the latest request goes first."""
        numbers = [number for number in numbers or () if type(number) is int]
        if numbers:
            self._post(self._asked, (str(owner), sha256), numbers)

    def _asked(self, key, numbers):
        """Note the request; a file without a record is dropped by the next look."""
        file = self._files.setdefault(key, PageFile())
        file.asked = list(dict.fromkeys([*numbers, *file.asked]))[:MAX_ASKED]
        for what in (OPEN, SURVEY, *numbers):
            if what in file.skipped and file.passed[what] >= PASSING_ATTEMPTS:
                # It may have passed since then: one more try.
                file.skipped.discard(what)
                file.passed[what] = PASSING_ATTEMPTS - 1
        self._wake.set()

    def want(self, owner, file_id):
        """Examine a kept upload that has no record yet, such as one from before this worker.

        False when that was given up, so nobody will read its pages before a restart.
        """
        try:
            job = Job(str(owner), None, file_id=UUID(str(file_id)))
        except ValueError:
            return False
        self._post(self._want, job)
        return job not in self._refused

    def _want(self, job):
        """Queue the file once; one that can never be opened is left until a restart."""
        if job not in self._wanted and job not in self._refused:
            self._wanted[job] = PageFile()
            self._wake.set()

    def wanted(self, owner, file_id):
        """Whether a kept upload is still to be examined for the first time."""
        return Job(str(owner), None, file_id=UUID(str(file_id))) in self._wanted

    def state(self, owner, sha256):
        """Say what happens to a file's unread pages: reading, waiting, storage_full or done."""
        try:
            record = self.store.record(owner, sha256)
        except PageStoreError:
            return "waiting"
        if record is None or self.closed:
            return "done"
        file = self._files.get((str(owner), sha256))
        now, rests = time.monotonic(), False
        known = file is not None and file.record is not None
        if known and file.record["created"] == record["created"]:
            if file.settled:
                return "done"
            rests = file.rests(now)
        elif not record["items"] and record["surveyed"] >= record["total"]:
            return "done"
        if str(owner) in self._full:
            return "storage_full"
        waits = max(self._core_at, self._resting.get(str(owner), 0.0))
        if rests or self._blocked() or waits > now:
            return "waiting"
        return "reading"

    def _blocked(self):
        """The code of what keeps all background reading back, or None."""
        return blocked(self.service.admission, self.measurement_root)

    def _held_back(self):
        """How many seconds to wait while all background work is kept back, else 0."""
        code = self._blocked()
        if code != self._held:
            self._held = code
            LOGGER.info("page_job_waiting code=%s", code or "none")
        if code:
            return PAUSE_SECONDS if code == "core_paused" else HOLD_SECONDS
        return 0.0

    def _hold(self):
        """How many seconds to wait before the next page; 0 when it may start now."""
        if seconds := self._held_back():
            return seconds
        admission = self.service.admission
        if admission.places > 1:
            # A spare place is really spare, also beside people.
            return 0.0
        quiet = admission.last_foreground + self.quiet_seconds
        return max(0.0, quiet - time.monotonic())

    async def _clear(self):
        """Return once nothing is measured and CORE is not paused.

        With one place also not before people have been quiet for a while.
        """
        while True:
            if self.service.admission.places == 1:
                # While somebody holds CORE the time of the last release says nothing.
                await self.service.admission.wait_idle()
            seconds = self._hold()
            if not seconds:
                return
            await asyncio.sleep(seconds)

    async def _clear_or_asked(self):
        """Return once a page may be read, or something is asked that may go first."""
        clear = asyncio.create_task(self._clear())
        asked = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait({clear, asked}, return_when=asyncio.FIRST_COMPLETED)
            if clear.done():
                clear.result()
        finally:
            clear.cancel()
            asked.cancel()

    async def _run(self):
        """Do one job after another until the app closes."""
        while True:
            try:
                await self._step()
            except Exception as error:
                LOGGER.error("page_job_worker_failed error=%s", type(error).__name__)
                await asyncio.sleep(FAULT_SECONDS)

    def _crowded(self):
        """Whether no further page may be started beside those being read."""
        readers = max(1, min(READERS, self.service.admission.places - 1))
        return len(self._reading) >= readers or any(map(self._alone, self._reading))

    def _alone(self, job):
        """Whether CORE failed on this page before: it is read by itself the next time.

        So a time when CORE was slow, with much to do, is not taken for a fault of the page.
        """
        file = self._files.get(job.key)
        return file is not None and job.number in file.trouble

    async def _call_back(self):
        """End the readers that still wait for a place; their rendered pages are kept."""
        waiting = [
            task for job, task in self._reading.items() if job not in self._inside
        ]
        for task in waiting:
            task.cancel()
        if waiting:
            await asyncio.wait(waiting)

    async def _until(self, seconds=None):
        """Sleep until something is asked, a reader has ended or so many seconds are over."""
        asked = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait(
                {asked, *self._reading.values()},
                timeout=seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            asked.cancel()

    async def _step(self):
        """Look at the store and do or start the next job, or wait for one."""
        if self._wake.is_set():
            # What was asked for may go before the pages that wait.
            await self._call_back()
        self._wake.clear()
        await self._look()
        now, crowded = time.monotonic(), self._crowded()
        admission = self.service.admission
        busy = crowded or admission.places == 1 and (admission.taken or self._hold())
        # While no page can be read, the files that need no CORE go on.
        job = (self._next(pages=False) if busy else None) or self._next()
        if job is not None and job.number is None:
            self._turns[job.owner] = next(self._count)
            while seconds := self._held_back():
                await asyncio.sleep(seconds)
            await self._examine(job)
            return
        if crowded or (job is not None and self._reading and self._alone(job)):
            await self._until()
            return
        if job is None:
            await self._rest(now)
            return
        self._turns[job.owner] = next(self._count)
        if job not in self._ready:
            await self._clear_or_asked()
            if self._wake.is_set():
                return
            while self._ahead is not None and not self._ahead.done():
                # It may be this very page. A reader may start the next one before this goes on.
                await asyncio.wait({self._ahead})
            if not self._due(job, time.monotonic()):
                return
            if job not in self._ready:
                # As the one page being prepared, so that no reader starts on it too.
                self._ahead = self._loop.create_task(self._prepare(job))
                await asyncio.wait({self._ahead})
                self._ahead.result()
        page = self._ready.get(job)
        if page is not None:
            reader = self._loop.create_task(self._reader(job, page), name="page-reader")
            self._reading[job] = reader
            reader.add_done_callback(lambda _: self._reading.pop(job, None))

    async def _reader(self, job, page):
        """Read one page as a task of its own; a fault of the worker costs it some time."""
        try:
            await self._read(job, page)
        except Exception as error:
            LOGGER.error("page_job_worker_failed error=%s", type(error).__name__)
            await asyncio.sleep(FAULT_SECONDS)

    async def _rest(self, now):
        """Sleep until something happens or a waiting time is over that was not at ``now``.

        ``now`` is from before the look for a job: a time that ended since then still counts.
        """
        waits = [self._core_at, self._look_at, *self._resting.values()]
        for file in (*self._files.values(), *self._wanted.values()):
            waits += file.again.values()
        times = [at for at in waits if at > now]
        if not times and self._source is not None:
            # Nothing left to render: let the file go.
            async with self._render_lock:
                await file_io(self._close_source)
        await self._until(min(times) - time.monotonic() if times else None)

    async def _look(self):
        """Bring what is remembered of each file up to the store."""
        known = {
            key: (file.record, set(file.saved), list(file.asked))
            for key, file in self._files.items()
        }
        found, damaged = await file_io(self._scan, known)
        self._look_at = time.monotonic() + FULL_SECONDS if damaged else 0.0
        for key in known:
            if key not in found:
                self._files.pop(key, None)
        for key, (record, left, saved) in found.items():
            file = self._files.setdefault(key, PageFile())
            if file.record and file.record["created"] != record["created"]:
                # Deleted and sent again in the meantime.
                file = self._files[key] = PageFile(asked=file.asked)
            file.record = record
            file.saved |= saved
            file.left = [number for number in left if number not in file.saved]
            looked = known[key][2] if key in known else ()
            file.asked = [
                number
                for number in file.asked
                if number in file.left or number not in looked
            ]
        self._ready = {
            job: page
            for job, page in self._ready.items()
            if job.key in self._files and job.number in self._files[job.key].left
        }

    def _scan(self, known):
        """({key: (record, unread numbers, saved numbers)}, damaged) of every record.

        ``damaged`` says that the saved pages of some file could not be read; it has nothing to
        do for now, and the others go on. Runs in a thread.
        """
        found, damaged = {}, False
        for record in self.store.records():
            key = record["owner_id"], record["sha256"]
            before, saved, asked = known.get(key, (None, set(), ()))
            if before is None or before["created"] != record["created"]:
                saved = set()
            items = record["items"]
            if record["kind"] in RECORDINGS:
                # Speech is written down elsewhere; only the frames are pictures.
                items = [
                    item
                    for item in items
                    if item["why"] == "frame" and self.media_root is not None
                ]
            # A figure on a typed page is read when somebody names the page.
            alone = [item["n"] for item in items if item["why"] != "figure"]
            alone = set(alone[:PAGE_LIMIT])
            numbers = [
                item["n"]
                for item in items
                if (item["n"] in alone or item["n"] in asked) and item["n"] not in saved
            ]
            if numbers:
                try:
                    saved |= self.store.texts(*key, numbers).keys()
                except PageStoreError:
                    numbers, damaged = [], True
            found[key] = (
                record,
                [number for number in numbers if number not in saved],
                saved,
            )
        return found, damaged

    def _next(self, reading=None, pages=True):
        """The next job, owners in turn; while ``reading`` a page, the next page to prepare.

        Pages that a reader has are left out, and all of them without ``pages``.
        """
        now = time.monotonic()
        owners = {job.owner for job in self._wanted} | {key[0] for key in self._files}
        for owner in sorted(owners, key=lambda name: (self._turns.get(name, 0), name)):
            if self._resting.get(owner, 0.0) > now:
                continue
            # Newest first.
            files = sorted(
                (
                    (key, file)
                    for key, file in self._files.items()
                    if key[0] == owner and file.record is not None
                ),
                key=lambda entry: entry[1].record["created"],
                reverse=True,
            )
            if reading is None:
                for job, file in self._wanted.items():
                    if job.owner == owner and file.due(OPEN, now):
                        return job
                for key, file in files:
                    if file.to_survey and file.due(SURVEY, now):
                        return Job(*key)
            if self._core_at > now or not pages:
                continue
            best = None
            for age, (key, file) in enumerate(files):
                if not file.due(OPEN, now):
                    continue
                for late, group, place, number in self._line(file, now):
                    job = Job(*key, number)
                    if job == reading or job in self._reading:
                        continue
                    rank = late, group, age, place
                    if best is None or rank < best[0]:
                        best = rank, job
                    if not late:
                        # All that follows in this file comes later: an owner may have thousands
                        # of long files, and this runs on the event loop.
                        break
            if best is not None:
                return best[1]
        return None

    @staticmethod
    def _line(file, now):
        """The pages of a file that may be tried now, as (lateness, group, place, number).

        The asked ones, then the first ones, then the rest; only lateness is out of order.
        """
        first = {item["n"] for item in file.record["items"][:FIRST_ITEMS]}
        asked = (
            (0, *entry) for entry in enumerate(file.asked) if entry[1] in file.left
        )
        rest = (
            (1 if number in first else 2, place, number)
            for place, number in enumerate(file.left)
        )
        for group, place, number in itertools.chain(asked, rest):
            if file.due(number, now):
                yield file.late.get(number, 0) // INTERRUPTIONS, group, place, number

    def _due(self, job, now):
        """Whether a page may still be tried now."""
        file = self._files.get(job.key)
        return file is not None and file.due(OPEN, now) and file.due(job.number, now)

    def _log(self, event, job, **values):
        """Write one audit line about a job."""
        LOGGER.info(
            "page_job_%s owner_id=%s file=%s page=%s%s",
            event,
            job.owner,
            (job.sha256 or "-")[:12],
            job.number or "-",
            "".join(f" {name}={value}" for name, value in values.items()),
        )

    def _kept(self, owner, sha256):
        """(kind, manifest) of the kept file, or None after forgetting a record without one.

        Under the file store's lock, so the same file sent again cannot come in between. While the
        store has entries it could not read, one of them may be this file: its pages are kept.
        """
        with self.artifacts.lock:
            for kind in KEPT_KINDS:
                for row in self.artifacts.list(owner, kind):
                    if row["sha256"] == sha256:
                        return kind, row
            if self.artifacts.invalid:
                raise Unopened("file_not_listed")
            self.store.forget(owner, sha256)
        return None

    def _close_source(self):
        """Close the kept file last opened."""
        source, self._source = self._source, None
        if source is not None:
            source[1].close()

    def _stream(self, job, suffix):
        """The verified kept file, opened once for a run of pages, or None when it is gone.

        Runs in a thread, under ``_render_lock``.
        """
        from apps.harness.document_tools import open_verified_source

        kept = self._kept(job.owner, job.sha256)
        if kept is None:
            self._close_source()
            return None
        if self._source is None or self._source[0] != job.key:
            self._close_source()
            try:
                stream = open_verified_source(
                    self.artifacts, job.owner, *kept, suffix, reading=True
                )
            except ArtifactStoreError as error:
                if error.status == 404:
                    return None
                raise Unopened(error.code, passing(error)) from None
            except StoragePolicyError as error:
                raise Unopened(error.code, passing(error)) from None
            self._source = job.key, stream
        return self._source[1]

    def _render(self, job, record):
        """The raster of one page or picture, or None when the file is gone. Runs in a thread."""
        kind = record["kind"]
        if kind in RECORDINGS:
            if self._kept(job.owner, job.sha256) is None:
                return None
            at = next(
                item["place"]["at"]
                for item in record["items"]
                if item["n"] == job.number
            )
            with open_frame(self.media_root, *job.key, at) as stream:
                return prepare_page(stream, "jpg", 1, "vlm", max_file_bytes())
        stream = self._stream(job, kind)
        if stream is None:
            return None
        if kind == "pdf":
            return prepare_page(stream, "pdf", job.number, "vlm", max_file_bytes())
        return picture_page(stream, kind, job.number, max_file_bytes=max_file_bytes())

    async def _prepare(self, job):
        """Render one page into ``_ready``; a failure is counted and logged, never raised."""
        file = self._files.get(job.key)
        if file is None:
            return
        try:
            async with self._render_lock, self.slot:
                page = await file_io(self._render, job, file.record)
        except Unopened as error:
            self._fault(file, job, OPEN, error.code, error.passes)
        except Exception as error:
            if passing(error):
                code = getattr(error, "code", type(error).__name__)
                self._fault(file, job, job.number, code, True)
            elif isinstance(error, StoragePolicyError):
                await self._page_fault(file, job, error.code, True)
            else:
                self._skip(file, job, type(error).__name__)
        else:
            file.worked(OPEN, job.number)
            if page is None:
                self._forget(job)
                return
            if self._files.get(job.key) is not file:
                # Deleted after it was rendered: nothing would take the page away again.
                return
            while len(self._ready) >= READY_PAGES:
                self._ready.pop(next(iter(self._ready)))
            self._ready[job] = page

    def _forget(self, job):
        """Drop what is remembered of a file whose record is gone."""
        self._files.pop(job.key, None)
        self._ready.pop(job, None)
        self._log("dropped", job)

    def _fault(self, file, job, what, code, passes=False):
        """Count one failure; return whether ``what`` is now left alone.

        What fails for a reason that ``passes`` gets more tries, each after a longer wait, and one
        more whenever somebody asks for it; anything else is left alone until a restart.
        """
        faults = file.passed if passes else file.faults
        faults[what] += 1
        count = faults[what]
        self._log("failed", job, code=code, attempt=count)
        if count < (PASSING_ATTEMPTS if passes else ATTEMPTS):
            if passes:
                seconds = min(AGAIN_MAX_SECONDS, AGAIN_SECONDS * 2 ** (count - 1))
                file.again[what] = time.monotonic() + seconds
            return False
        file.skipped.add(what)
        return True

    def _skip(self, file, job, code):
        """Leave one page until a restart after a failure nobody foresaw."""
        file.skipped.add(job.number)
        self._ready.pop(job, None)
        LOGGER.error(
            "page_job_skipped owner_id=%s file=%s page=%s error=%s",
            job.owner,
            job.sha256[:12],
            job.number,
            code,
        )

    async def _page_fault(self, file, job, code, lasting):
        """Count a failure of the page itself; a lasting one is saved as unreadable in the end."""
        if self._fault(file, job, job.number, code):
            self._ready.pop(job, None)
            if lasting:
                await self._save(file, job, dict(state="unreadable"))

    async def _read(self, job, page):
        """Have CORE read a prepared page when a place is spare; a new request ends the wait."""
        from apps.harness.attachments import UNREAD_PAGE_CODES, page_result, read_page

        admission = self.service.admission
        file = self._files.get(job.key)
        if file is None:
            return
        while not self._wake.is_set():
            await self._clear()
            await admission.wait_turn("pages")
            # Nothing may be awaited from here to background().
            if self._wake.is_set() or self._hold():
                continue
            started = time.monotonic()
            try:
                async with admission.background():
                    self._inside.add(job)
                    # A turn may have read this page, or the file may be gone.
                    typed = await file_io(self._typed, job)
                    if typed is None:
                        file.saved.add(job.number)
                        self._ready.pop(job, None)
                        return
                    self._prepare_ahead(job)
                    vision = await read_page(self.service, page, DescriptionTime())
                self._good += 1
                self._core_at = self._core_delay = 0.0
                if vision.get("description", "") is None and not self._fault(
                    file, job, job.number, "description_failed"
                ):
                    # The words are only half of a picture: one more try before they are kept.
                    return
                file.skipped.discard(job.number)
                await self._save(file, job, page_result(vision, typed))
                self._log("read", job, ms=round((time.monotonic() - started) * 1000))
            except AdmissionBusy:
                continue
            except AdmissionPreempted:
                file.late[job.number] += 1
                self._log("preempted", job, times=file.late[job.number])
            except (
                StoragePolicyError,
                SpecialLiteralsStale,
                CoreRequestRejected,
            ) as error:
                if error.code in UNREAD_PAGE_CODES:
                    await self._page_fault(file, job, error.code, True)
                else:
                    await self._trouble(file, job, error.code)
            except Exception as error:
                self._skip(file, job, type(error).__name__)
            finally:
                self._inside.discard(job)
            return

    def _typed(self, job):
        """The typed letters over a scan still to be read, or None when there is nothing to read."""
        record = self.store.record(*job.key)
        why = {item["n"]: item["why"] for item in record["items"]} if record else {}
        if job.number not in why or self.store.texts(*job.key, [job.number]):
            return None
        if why[job.number] not in ("typed_over_scan", "figure"):
            # Whatever the page holds as text is garbled, or there is none.
            return ""
        for number, _, lines in self.store.native(*job.key) or ():
            if number == job.number:
                return "\n".join(lines).strip()
        return ""

    def _prepare_ahead(self, job):
        """Start to render the page after ``job``, unless one is being rendered or ready."""
        if self._ahead is not None and not self._ahead.done():
            return
        following = self._next(reading=job)
        if following is not None and following not in self._ready:
            self._ahead = self._loop.create_task(self._prepare(following))

    async def _trouble(self, file, job, code):
        """Wait after a failure of CORE, which is not the page's fault unless others are read."""
        before = file.trouble.get(job.number)
        file.trouble[job.number] = self._good
        file.late[job.number] += INTERRUPTIONS
        if self._core_at <= time.monotonic():
            # Several readers meet one failure of CORE: it counts once.
            delay = self._core_delay * 2 or CORE_SECONDS
            self._core_delay = min(CORE_MAX_SECONDS, delay)
            self._core_at = time.monotonic() + self._core_delay
        self._log("core_failed", job, code=code, seconds=round(self._core_delay))
        if before is not None and before < self._good:
            await self._page_fault(file, job, code, False)

    async def _save(self, file, job, page):
        """Keep one page, or let its owner rest when there is no room."""
        self._ready.pop(job, None)
        try:
            await file_io(self.store.save_page, *job.key, dict(page, n=job.number))
        except PageStoreError as error:
            if not self._refused_by_store(job, error.code):
                self._fault(file, job, job.number, error.code)
            return
        file.saved.add(job.number)
        file.left = [number for number in file.left if number != job.number]
        self._full.discard(job.owner)
        if self.recordings is not None and file.record["kind"] in RECORDINGS:
            # Its working files go after the last item.
            self.recordings.wake()

    def _refused_by_store(self, job, code):
        """Act on a refusal of the page store; False when it also counts as a failure of the job."""
        if code == "page_record_gone":
            self._forget(job)
            return True
        self._log("not_saved", job, code=code)
        self._resting[job.owner] = time.monotonic() + FULL_SECONDS
        if code == "storage_full":
            self._full.add(job.owner)
        return code == "storage_full"

    async def _examine(self, job):
        """Survey the next pages of a PDF, or open a kept file that has no record yet."""
        opens = job.file_id is not None
        file = self._wanted.get(job) if opens else self._files.get(job.key)
        if file is None:
            return
        try:
            async with self._render_lock, self.slot:
                if opens:
                    await file_io(self._open, job)
                    del self._wanted[job]
                else:
                    rest = await file_io(self._survey, job, file.record, file.extracted)
                    if rest is None:
                        self._forget(job)
                        return
                    file.extracted = rest
                    file.worked(SURVEY)
                self._undrafted.set()
            self._full.discard(job.owner)
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            if isinstance(error, PageStoreError) and self._refused_by_store(job, code):
                return
            passes = error.passes if isinstance(error, Unopened) else passing(error)
            if (
                self._fault(file, job, OPEN if opens else SURVEY, code, passes)
                and opens
            ):
                del self._wanted[job]
                if not passes:
                    self._refused.add(job)

    def _open(self, job):
        """Create the record of a kept file; one that is gone or not read by pages needs none.

        Runs in a thread that holds an extraction slot.
        """
        from apps.harness.document_tools import open_verified_source
        from apps.harness.page_content import open_file_record

        try:
            row = self.artifacts.get(job.owner, job.file_id, "files")
            suffix = row["name"].rsplit(".", 1)[-1].lower()
            if suffix not in KINDS or self.store.record(job.owner, row["sha256"]):
                return
            stream = open_verified_source(
                self.artifacts, job.owner, "files", row, suffix, reading=True
            )
        except ArtifactStoreError as error:
            if error.status == 404:
                return
            raise
        with stream:
            open_file_record(self.artifacts, job.owner, row, stream, suffix)

    def _survey(self, job, record, extracted):
        """Add the next pages of a PDF to its record; return the extracted pages left over.

        None when the file is gone. Runs in a thread, under ``_render_lock``.
        """
        from apps.harness.attachments import ATTACHMENT_BYTES
        from apps.harness.page_content import native_pages, scanned_items

        stream = self._stream(job, "pdf")
        if stream is None:
            return None
        first = record["surveyed"] + 1
        if not extracted or extracted[0]["page_number"] != first:
            extracted, _ = extract_pdf_range(
                stream,
                max_file_bytes=max_file_bytes(),
                first=first,
                text_budget=ATTACHMENT_BYTES,
            )
        pages = extracted[:SURVEY_PAGES]
        items = scanned_items(stream, pages)
        self.store.extend(
            *job.key, pages[-1]["page_number"], items, native_pages(pages)
        )
        return extracted[SURVEY_PAGES:]

    async def _draft(self):
        """Read long scans roughly on the CPU, some pages at a time, until the app closes.

        A turn finds the pages a question is about in it long before CORE has read them all. It
        needs neither CORE nor an extraction slot, so it goes on while people chat.
        """
        while True:
            self._undrafted.clear()
            found = None
            try:
                found = await file_io(self._to_draft)
                if found is None:
                    await self._undrafted.wait()
                    continue
                while self._blocked():
                    await asyncio.sleep(HOLD_SECONDS)
                await file_io(self._draft_some, *found)
            except Exception as error:
                owner, sha256 = found[0] if found else ("-", "-")
                LOGGER.warning(
                    "page_draft_failed owner_id=%s file=%s code=%s",
                    owner,
                    sha256[:12],
                    getattr(error, "code", type(error).__name__),
                )
                if found is None:
                    await asyncio.sleep(FAULT_SECONDS)
                else:
                    self._drafted[found[0]] = found[1]

    def _to_draft(self):
        """(key, how far it is surveyed, page numbers) to draft next, or None. Runs in a thread.

        The newest file goes first. A few unread pages are read as fast by the turn itself.
        """
        records = [row for row in self.store.records() if row["kind"] == "pdf"]
        for record in sorted(records, key=lambda row: row["created"], reverse=True):
            key = record["owner_id"], record["sha256"]
            state = record["created"], record["surveyed"]
            if self._drafted.get(key) == state:
                continue
            with contextlib.suppress(PageStoreError):
                numbers = self.store.unread(*key, None)
                if len(numbers) > FIRST_ITEMS:
                    known = self.store.drafts(*key)
                    numbers = [number for number in numbers if number not in known]
                    if numbers:
                        return key, state, numbers[:DRAFT_PAGES]
            self._drafted[key] = state
        return None

    def _draft_some(self, key, state, numbers):
        """Draft these pages of a kept file and save them. Runs in a thread."""
        from apps.harness.document_tools import open_verified_source

        started = time.monotonic()
        kept = self._kept(*key)
        if kept is None:
            return
        with open_verified_source(
            self.artifacts, key[0], *kept, "pdf", reading=True
        ) as source:
            texts = self._draft_pages(source, numbers, max_file_bytes=max_file_bytes())
        self.store.save_drafts(*key, texts)
        LOGGER.info(
            "page_draft_done owner_id=%s file=%s pages=%d ms=%d",
            key[0],
            key[1][:12],
            len(texts),
            (time.monotonic() - started) * 1000,
        )

    async def close(self):
        """Stop the worker and wait for the work it handed out; only pages in progress are lost."""
        self.closed = True
        # The worker first, then its readers: each may have just started the next task.
        for find in (
            lambda: [self._worker],
            lambda: [*self._reading.values()],
            lambda: [self._ahead, self._drafts],
        ):
            tasks = [task for task in find() if task is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        await file_io(self._close_source)
        self._ready.clear()
        LOGGER.info("page_jobs_closed")


def pages_view(store, jobs, owner, row, recordings=None):
    """How many pages or pictures of a kept file are read, or None for a file without a record.

    ``store`` is the artifact store, ``jobs`` the PageJobs or None, ``recordings`` what hears
    recordings or None. A text file has no pages, whatever is kept beside it. It reads the disk:
    call it off the event loop.
    """
    pages = getattr(store, "pages", None)
    if pages is None:
        return None
    try:
        record = pages.record(owner, row["sha256"])
        if record is None or record["kind"] == TEXT:
            return None
        if record["kind"] in RECORDINGS:
            # Whoever hears it says what happens. Without that nobody waits for the rest.
            jobs = recordings
        # Before the pages are counted: one saved in between must not leave "done" beside a
        # count without it, at which the page stops asking.
        state = "done" if jobs is None else jobs.state(owner, row["sha256"])
        view = pages.progress(owner, row["sha256"])
        if view is None:
            return None
        if record["kind"] in RECORDINGS:
            told = recording_text.progress(record, pages.texts(owner, row["sha256"]))
            view["recording"] = told
    except PageStoreError:
        return None
    unread = view["scanned"] - view["read"] - view["unreadable"]
    if not unread and record["surveyed"] >= record["total"]:
        state = "done"
    return dict(view, state=state)
