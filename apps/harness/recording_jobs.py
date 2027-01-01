"""Hear the recordings and videos people send, in the background beside CORE (ADR-257).

A recording is kept as a small text file whose record in the page store says what is still to be
heard: the page store is the queue. The original and what is taken out of it live in a folder of
their own, ``<media root>/<owner>/<digest of the kept file>``, and only while they are needed:

- ``source`` until its sound and frames are taken out and the record has all its items;
- ``audio.pcm``, ``frames/`` and ``language`` until every item is settled.

One worker does one step at a time, owners in turn. A step begins only while nobody uses CORE, but
is not stopped by a chat: it never takes the CORE slot. Whoever needs the GPU or the memory for
himself asks with ``give_way``. A restart loses at most the step in progress.

Audit lines carry ids, counts and codes, never a file name or a text.
"""

import asyncio
import contextlib
import itertools
import logging
import math
import os
import shutil
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from apps.api.services.files import file_io
from apps.harness.page_jobs import (
    AGAIN_MAX_SECONDS,
    AGAIN_SECONDS,
    ATTEMPTS,
    FAULT_SECONDS,
    FULL_SECONDS,
    HOLD_SECONDS,
    PASSING_ATTEMPTS,
    QUIET_SECONDS,
    blocked,
)
from src.application.services.recording_text import PIECE_SECONDS, clock, prepared
from src.infrastructure import media_prepare, speech_text
from src.infrastructure.artifact_store import RECORDING_HEAD, ArtifactStoreError
from src.infrastructure.audio_cpp import nvidia_devices
from src.infrastructure.image_generation import LocalImageBackend, available_memory_mib
from src.infrastructure.media_mux import MediaMuxError, private_dir
from src.infrastructure.media_prepare import FRAMES_NAME, SOUND_NAME, MediaError
from src.infrastructure.page_store import RECORDINGS, PageStoreError
from src.infrastructure.speech_text import SpeechError

LOGGER = logging.getLogger(__name__)
SOURCE_NAME, LANGUAGE_NAME = "source", "language"
# One item of the record: this much of the recording, by where its speech begins.
ITEM_SECONDS = 180
# What one start of the speech model writes down, and the pieces it names the language of.
ITEMS_AT_ONCE, GUESSED = 4, 3
# How often to look whether a file with working files was deleted.
LOOK_SECONDS = 60.0
# The GPU is given back after every start, and left alone this long for the microphone.
FREE_SECONDS = 20.0
# How long to wait for the GPU before the CPU does it, and how often to look.
GPU_WAIT_SECONDS, GPU_LOOK_SECONDS = 120.0, 5.0
# The model takes up to 4034 MiB of the GPU (measured 2027-01-01); the rest is for the desktop.
GPU_VRAM_MIB, GPU_RAM_MIB, CPU_RAM_MIB = 4608, 8192, 10240
MAX_NAME_BYTES = 255
STUB = (
    f"{RECORDING_HEAD}"
    "SHA-256 của tệp gốc: {sha256}\n"
    "Độ dài: {seconds} giây\n"
    "Nếu chỉ thấy các dòng này thì phiên bản Aevra đang chạy chưa mở được bản chép lời.\n"
)
UNHEARD = "(nghe không rõ)"
# What can fail besides an item, which is named by its number.
PREPARE, START = "prepare", "start"


@dataclass(frozen=True)
class Recording:
    """One recording as the disk has it now: its record and what is left to do."""

    record: dict
    folder: Path
    # The names in its folder, the speech items without a page, and whether a frame has none.
    files: frozenset
    unread: tuple
    frames_left: bool

    @property
    def key(self):
        """What finds it again; one deleted and sent again is another one."""
        return self.record["owner_id"], self.record["sha256"], self.record["created"]

    @property
    def lost(self):
        """Whether what it would be heard from is gone."""
        if not prepared(self.record):
            return SOURCE_NAME not in self.files
        return SOUND_NAME not in self.files

    @property
    def heavy(self):
        """Whether the next step runs a program and not only tidies up."""
        if not prepared(self.record):
            return not self.lost
        return not self.lost and any(item["place"]["pieces"] for item in self.unread)

    @property
    def open(self):
        """Whether anything is left for the worker."""
        if not prepared(self.record) or self.unread or SOURCE_NAME in self.files:
            return True
        return bool(self.files) and not self.frames_left


def kept_name(name):
    """The name the transcript of a recording is kept under: its own with ".txt" behind it."""
    stem, _, suffix = name.rpartition(".")
    room = MAX_NAME_BYTES - len(f".{suffix}.txt".encode())
    stem = stem.encode("utf-8")[:room].decode("utf-8", "ignore").rstrip(" .")
    return f"{stem}.{suffix}.txt"


def recorded_items(record, pieces, frames, broken_at=None):
    """The items of a prepared recording: one for every three minutes, then its frames.

    When the sound breaks off at ``broken_at`` one item stands for all that is missing from there.
    """
    total, seconds = record["total"], record["seconds"]
    ends = seconds if broken_at is None else min(broken_at, seconds)
    groups = [[] for _ in range(total)]
    for first, last in pieces:
        groups[min(int(first // ITEM_SECONDS), total - 1)].append([first, last])
    items = [
        dict(
            n=place + 1,
            why="speech",
            place={
                "from": place * ITEM_SECONDS,
                "to": min((place + 1) * ITEM_SECONDS, ends),
                "pieces": group,
            },
        )
        for place, group in enumerate(groups)
        if place * ITEM_SECONDS < ends
    ]
    if broken_at is not None:
        place = {"from": ends, "to": seconds, "pieces": [], "lost": True}
        items.append(dict(n=len(items) + 1, why="speech", place=place))
    return items + [
        dict(n=max(total, len(items)) + place, why="frame", place={"at": at / 1000})
        for place, at in enumerate(frames, 1)
    ]


class RecordingJobs:
    """Prepare and hear what the page store says is unheard, one step at a time."""

    def __init__(
        self,
        store,
        artifacts,
        root,
        *,
        admission,
        gpu,
        voice_paths,
        measurement_root=None,
        quiet_seconds=QUIET_SECONDS,
    ):
        """Bind the page store, the kept files, the working folder and the two admissions.

        ``gpu`` lends the GPU for a moment (HarnessGPUAdmission). ``voice_paths()`` gives the
        places of the speech models, or None while the voice manifest is not loaded.
        """
        self.store, self.artifacts, self.root = store, artifacts, Path(root)
        self.admission, self.gpu, self.voice_paths = admission, gpu, voice_paths
        self.measurement_root, self.quiet_seconds = measurement_root, quiet_seconds
        # Set by the app once they exist: the reader of frames, the index and the exclusive jobs.
        self.page_jobs = self.index_jobs = self.gpu_jobs = None
        self.closed = False
        self._loop = self._worker = self._hearing = None
        self._wake = asyncio.Event()
        # Those inside give_way().
        self._guests = 0
        self._free_at = 0.0
        # Failures by recording and what failed, and when each recording may be tried again.
        self._faults: dict[tuple, Counter] = {}
        self._again: dict[tuple, float] = {}
        # Owners whose text has no room, until a time; and the turns the owners had.
        self._full: dict[str, float] = {}
        self._turns, self._count = {}, itertools.count(1)
        self._held = None

    # -- what the app asks --------------------------------------------------------------------

    @property
    def available(self):
        """Whether recordings can be heard here at all."""
        paths = self.voice_paths()
        return not self.closed and paths is not None and speech_text.ready(paths)

    def start(self):
        """Start the worker, which goes on with what an earlier process left."""
        if self.closed or self._worker is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._worker = self._loop.create_task(self._run(), name="recording-jobs")
        LOGGER.info("recording_jobs_started")

    async def close(self):
        """Stop the worker and its sandbox; what is saved stays."""
        self.closed = True
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.wait({self._worker})
        LOGGER.info("recording_jobs_closed")

    def wake(self):
        """Say, from any thread, that there may be something to do."""
        if self._loop is not None and not self.closed:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._wake.set)

    @contextlib.asynccontextmanager
    async def give_way(self):
        """Keep the GPU and the memory free of the speech model while inside."""
        self._guests += 1
        try:
            hearing = self._hearing
            if hearing is not None and not hearing.done():
                LOGGER.info("recording_job_gave_way")
                hearing.cancel()
                await asyncio.wait({hearing})
            yield
        finally:
            self._guests -= 1
            self._wake.set()

    def _folder(self, owner, sha256):
        """Where the working files of one recording are."""
        return self.root / str(owner) / sha256

    def queued_bytes(self, owner):
        """The bytes of the owner's originals that are still to be prepared. Runs in a thread."""
        size = 0
        for path in (self.root / str(owner)).glob(f"*/{SOURCE_NAME}"):
            with contextlib.suppress(FileNotFoundError):
                size += path.stat().st_size
        return size

    def accept(self, owner, path, name, original_sha256, found):
        """Take the file at ``path`` over and return the row of the text kept in its place.

        ``found`` is what ``media_prepare.probe`` says of it. The same file sent again is heard
        again only when something of it could not be heard. Runs in a thread.
        """
        seconds = found["seconds"]
        text = STUB.format(sha256=original_sha256, seconds=round(seconds))
        with self.artifacts.lock:
            known = {row["id"] for row in self.artifacts.list(owner, "files")}
            row = self.artifacts.put(
                owner,
                text.encode("utf-8"),
                name=kept_name(name),
                kind="files",
                source="upload",
                reuse=True,
            )
            digest = row["sha256"]
            try:
                again = self._usable(owner, digest)
                if again:
                    os.unlink(path)
                else:
                    self._take(owner, digest, path, found["kind"], seconds)
            except (OSError, MediaMuxError, PageStoreError) as error:
                if row["id"] not in known:
                    self.artifacts.remove(owner, UUID(row["id"]), "files")
                if isinstance(error, PageStoreError):
                    raise
                LOGGER.error("recording_take_failed error=%s", type(error).__name__)
                raise ArtifactStoreError("artifact_store_unavailable", 503) from None
        LOGGER.info(
            "recording_job_accepted owner_id=%s file=%s kind=%s seconds=%d again=%s",
            owner,
            digest[:12],
            found["kind"],
            seconds,
            "yes" if again else "no",
        )
        if again and self.page_jobs is not None:
            self.page_jobs.sent_again(owner, digest)
        self.wake()
        return row

    def _usable(self, owner, sha256):
        """Whether the recording was heard without a gap, or still can be."""
        record = self.store.record(owner, sha256)
        if record is None:
            return False
        work = self._recording(record)
        if not prepared(record) or work.unread:
            return not work.lost
        if work.frames_left:
            return FRAMES_NAME in work.files
        saved = self.store.texts(owner, sha256).values()
        return all(page["state"] == "read" for page in saved)

    def _take(self, owner, sha256, path, kind, seconds):
        """Put the original into a new folder and open its record; both or neither."""
        folder = self._folder(owner, sha256)
        self.store.forget(owner, sha256)
        for place in (self.root, folder.parent):
            os.close(private_dir(place))
        if os.path.lexists(folder):
            shutil.rmtree(folder)
        os.close(private_dir(folder))
        try:
            os.rename(path, folder / SOURCE_NAME)
            total = max(1, math.ceil(seconds / ITEM_SECONDS))
            self.store.open_record(
                owner, sha256, kind, total, 0, [], [], seconds=seconds
            )
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def state(self, owner, sha256):
        """What happens to the rest of a recording: reading, waiting, storage_full or done."""
        try:
            record = self.store.record(owner, sha256)
            work = None if record is None else self._recording(record)
        except PageStoreError:
            return "waiting"
        if self.closed or work is None:
            return "done"
        if prepared(record) and not work.unread:
            if work.frames_left and self.page_jobs is not None:
                return self.page_jobs.state(owner, sha256)
            return "done"
        now = time.monotonic()
        if self._full.get(str(owner), 0.0) > now:
            return "storage_full"
        if self._again.get(work.key, 0.0) > now or self._blocked():
            return "waiting"
        return "reading"

    # -- the worker ---------------------------------------------------------------------------

    def _blocked(self):
        """The code of what keeps all hearing back, or None."""
        if self._guests or (self.gpu_jobs is not None and self.gpu_jobs.busy()):
            return "gpu_busy"
        if not self.available:
            return "speech_models_missing"
        return blocked(self.admission, self.measurement_root)

    def _hold(self):
        """How many seconds to wait before the next step; 0 when it may start now."""
        code = self._blocked()
        if code != self._held:
            self._held = code
            LOGGER.info("recording_job_waiting code=%s", code or "none")
        if code:
            return HOLD_SECONDS
        if self.admission.in_use() or self.admission.waited_for:
            return max(self.quiet_seconds, 0.01)
        quiet = self.admission.last_foreground + self.quiet_seconds
        return max(0.0, quiet - time.monotonic())

    async def _run(self):
        """Do one step after another until the app closes."""
        while True:
            try:
                await self._step()
            except Exception as error:
                LOGGER.error("recording_worker_failed error=%s", type(error).__name__)
                await asyncio.sleep(FAULT_SECONDS)

    async def _step(self):
        """Look at the disk and do the next step, or wait for one."""
        self._wake.clear()
        found, any_folder = await file_io(self._scan)
        work, seconds = self._next(found, time.monotonic())
        if work is not None:
            seconds = self._hold() if work.heavy else 0
        elif seconds is None and any_folder:
            seconds = LOOK_SECONDS
        if work is None or seconds:
            # Looked at again meanwhile, since a deleted file must not wait for a free CORE.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(
                    None if seconds is None else min(seconds, LOOK_SECONDS)
                ):
                    await self._wake.wait()
            return
        owner = work.record["owner_id"]
        self._turns[owner] = next(self._count)
        try:
            await self._advance(work)
        except PageStoreError as error:
            # A record that is gone was deleted by its owner; the next look takes the folder.
            if error.code == "storage_full":
                self._full[owner] = time.monotonic() + FULL_SECONDS
            elif error.code != "page_record_gone":
                raise

    def _scan(self):
        """(recordings, whether any has a folder), after removing the folders of deleted files.

        Runs in a thread. The lock keeps a file that is being accepted from being taken for one
        that was deleted.
        """
        any_folder = False
        for folder in self.root.glob("*/*"):
            owner, sha256 = folder.parent.name, folder.name
            if len(sha256) != 64 or not folder.is_dir():
                # Uploads on their way have a folder beside those of the owners.
                continue
            any_folder = True
            with self.artifacts.lock, contextlib.suppress(PageStoreError):
                if self.store.record(owner, sha256) is None:
                    self._remove(folder)
        found = []
        for record in self.store.records():
            if record["kind"] in RECORDINGS:
                with contextlib.suppress(PageStoreError):
                    work = self._recording(record)
                    if work.open:
                        found.append(work)
        return found, any_folder

    def _recording(self, record):
        """What the disk says is left to do for one record."""
        owner, sha256 = record["owner_id"], record["sha256"]
        folder = self._folder(owner, sha256)
        files = frozenset(os.listdir(folder)) if folder.is_dir() else frozenset()
        saved = self.store.texts(owner, sha256)
        left = [item for item in record["items"] if item["n"] not in saved]
        return Recording(
            record,
            folder,
            files,
            tuple(item for item in left if item["why"] == "speech"),
            any(item["why"] == "frame" for item in left),
        )

    @staticmethod
    def _remove(folder):
        """Remove the working files of one recording."""
        try:
            shutil.rmtree(folder)
            with contextlib.suppress(OSError):
                folder.parent.rmdir()
        except FileNotFoundError:
            pass
        except OSError as error:
            LOGGER.error("recording_folder_kept error=%s", type(error).__name__)
            return
        LOGGER.info("recording_folder_removed file=%s", folder.name[:12])

    def _drop(self, work, name=None):
        """Remove one file, or all, of a recording unless it was deleted and sent again meanwhile."""
        with self.artifacts.lock:
            record = self.store.record(*work.key[:2])
            if record is not None and record["created"] != work.key[2]:
                return
            if name is not None:
                (work.folder / name).unlink(missing_ok=True)
                return
            self._remove(work.folder)
        self._faults.pop(work.key, None)
        self._again.pop(work.key, None)

    def _next(self, found, now):
        """(the next recording, None) or (None, seconds until one may be tried again)."""
        waits, ready = [], []
        for work in found:
            owner = work.record["owner_id"]
            until = max(self._again.get(work.key, 0.0), self._full.get(owner, 0.0))
            if until > now:
                waits.append(until - now)
            else:
                ready.append(work)
        if not ready:
            return None, min(waits, default=None)
        # The owner who waited longest, and of his files the newest.
        ready.sort(key=lambda work: work.record["created"], reverse=True)
        return min(
            ready,
            key=lambda work: (
                self._turns.get(work.record["owner_id"], 0),
                work.record["owner_id"],
            ),
        ), None

    async def _advance(self, work):
        """Do the next step of one recording."""
        if not prepared(work.record):
            if work.lost:
                await self._give_up(work)
            else:
                await self._prepare(work)
            return
        if SOURCE_NAME in work.files:
            await file_io(self._drop, work, SOURCE_NAME)
        if not work.unread:
            await self._finish(work)
            return
        silent = [item for item in work.unread if not item["place"]["pieces"]]
        for item in silent:
            lost = item["place"].get("lost")
            await self._save(work, item["n"], "unreadable" if lost else "read")
        if len(silent) == len(work.unread):
            return
        if work.lost:
            LOGGER.warning("recording_sound_gone file=%s", work.key[1][:12])
            await self._unreadable(work, work.unread)
            return
        self._hearing = asyncio.create_task(self._hear(work))
        try:
            await asyncio.wait({self._hearing})
        finally:
            # Only when the app closes; otherwise it is done.
            self._hearing.cancel()
            await asyncio.wait({self._hearing})
        if not self._hearing.cancelled():
            self._hearing.result()

    async def _save(self, work, number, state, text=""):
        """Keep the text of one item."""
        owner, sha256, _ = work.key
        page = dict(n=number, state=state, text=text)
        await file_io(self.store.save_page, owner, sha256, page)

    async def _unreadable(self, work, items):
        """Say of these items that nobody can hear them."""
        for item in items:
            if item["place"]["pieces"] or not prepared(work.record):
                await self._save(work, item["n"], "unreadable")

    def _extend(self, work, items):
        """Give the record its items; False when it was deleted, or sent again, meanwhile."""
        owner, sha256, created = work.key
        with self.artifacts.lock:
            record = self.store.record(owner, sha256)
            if record is None or record["created"] != created:
                return False
            self.store.extend(owner, sha256, work.record["total"], items, [])
        return True

    async def _give_up(self, work):
        """Close a recording that cannot be prepared: one item over all of it, not heard."""
        owner, sha256, _ = work.key
        place = {"from": 0, "to": work.record["seconds"], "pieces": []}
        items = [dict(n=1, why="speech", place=place)]
        if not await file_io(self._extend, work, items):
            return
        await self._unreadable(work, items)
        await file_io(self._drop, work)
        LOGGER.warning("recording_given_up owner_id=%s file=%s", owner, sha256[:12])

    async def _finish(self, work):
        """Let the working files go and have the transcript indexed, now that all of it is there."""
        await file_io(self._drop, work)
        owner, sha256, _ = work.key
        LOGGER.info("recording_finished owner_id=%s file=%s", owner, sha256[:12])
        if self.index_jobs is None:
            return
        for row in await file_io(self.artifacts.list, owner, "files"):
            if row["sha256"] == sha256:
                await self.index_jobs.enqueue(UUID(owner), UUID(row["id"]))

    def _failed(self, work, what, code, passes):
        """Count a failure and say when to try again; True when it was the last try."""
        faults = self._faults.setdefault(work.key, Counter())
        faults[what] += 1
        tries = PASSING_ATTEMPTS if passes else ATTEMPTS
        wait = min(AGAIN_SECONDS * 2 ** (faults[what] - 1), AGAIN_MAX_SECONDS)
        self._again[work.key] = time.monotonic() + wait
        LOGGER.warning(
            "recording_job_failed owner_id=%s file=%s step=%s code=%s try=%d",
            work.key[0],
            work.key[1][:12],
            what,
            code,
            faults[what],
        )
        return faults[what] >= tries

    async def _prepare(self, work):
        """Take the sound and the frames out of the original and find the speech in it."""
        record, folder, started = work.record, work.folder, time.monotonic()
        # Without a reader of frames none are taken.
        kind = "audio" if self.page_jobs is None else record["kind"]
        try:
            made = await media_prepare.prepare(folder / SOURCE_NAME, folder, kind)
            pieces = []
            if made["sound"]:
                sound = folder / SOUND_NAME
                pieces = await speech_text.find_speech(self.voice_paths(), sound)
        except (MediaError, SpeechError) as error:
            passes = isinstance(error, SpeechError) or (
                error.code in media_prepare.PASSING
            )
            if self._failed(work, PREPARE, error.code, passes):
                await self._give_up(work)
            return
        items = recorded_items(record, pieces, made["frames"], made["broken_at"])
        owner, sha256, _ = work.key
        if not await file_io(self._extend, work, items):
            return
        await file_io(self._drop, work, SOURCE_NAME)
        LOGGER.info(
            "recording_prepared owner_id=%s file=%s pieces=%d frames=%d broken=%s elapsed_ms=%d",
            owner,
            sha256[:12],
            len(pieces),
            len(made["frames"]),
            "no" if made["broken_at"] is None else "yes",
            round((time.monotonic() - started) * 1000),
        )
        if made["frames"]:
            self.page_jobs.wake()

    async def _device(self, work):
        """(lease, gpu) for one start of the model, (None, None) for the CPU, None for not now."""
        await asyncio.sleep(max(0.0, self._free_at - time.monotonic()))
        faults = self._faults.get(work.key, {})
        until = time.monotonic() + GPU_WAIT_SECONDS
        # After a start that failed on the GPU the next one is on the CPU.
        while faults.get(START, 0) % 2 == 0:
            if (lease := self.gpu.try_image_lease()) is not None:
                gpu = None
                try:
                    gpu = await self._free_gpu()
                finally:
                    if gpu is None:
                        self.gpu.release_image_lease(lease)
                if gpu is not None:
                    return lease, gpu
            if time.monotonic() >= until:
                break
            await asyncio.sleep(GPU_LOOK_SECONDS)
        return (None, None) if (available_memory_mib() or 0) >= CPU_RAM_MIB else None

    async def _free_gpu(self):
        """(index, device nodes) of a GPU with room for the model, or None."""
        if (available_memory_mib() or 0) < GPU_RAM_MIB:
            return None
        gpus = await LocalImageBackend(environ=os.environ).probe_gpus()
        for index, free in sorted(gpus, key=lambda gpu: -gpu[1])[:1]:
            nodes = nvidia_devices(index)
            if free >= GPU_VRAM_MIB and nodes is not None:
                return index, nodes
        return None

    async def _hear(self, work):
        """Write down the next items with one start of the model, keeping each as it comes."""
        items = [item for item in work.unread if item["place"]["pieces"]]
        batch = items[:ITEMS_AT_ONCE]
        left = [item["n"] for item in batch]
        device = await self._device(work)
        if device is None:
            LOGGER.info("recording_job_waiting code=memory_short")
            self._again[work.key] = time.monotonic() + HOLD_SECONDS
            return
        lease, gpu = device
        noted = work.folder / LANGUAGE_NAME
        try:
            language, guess = None, ()
            if noted.is_file():
                language = await file_io(noted.read_text, "utf-8")
            else:
                guess = self._telling(work.record)
            async with contextlib.aclosing(
                speech_text.write_down(
                    self.voice_paths(),
                    work.folder / SOUND_NAME,
                    [
                        dict(n=item["n"], pieces=item["place"]["pieces"])
                        for item in batch
                    ],
                    language=language,
                    guess=guess,
                    gpu=gpu,
                )
            ) as answers:
                async for answer in answers:
                    if "language" in answer:
                        await file_io(noted.write_text, answer["language"], "utf-8")
                        continue
                    lines = [
                        f"[{clock(at)}] {UNHEARD if text is None else text}"
                        for at, text in answer["lines"]
                    ]
                    await self._save(work, answer["n"], "read", "\n".join(lines))
                    left.remove(answer["n"])
        except SpeechError as error:
            if not left:
                return
            what = left[0] if error.started else START
            if self._failed(work, what, error.code, not error.started):
                lost = [item for item in items if item["n"] == what or what == START]
                await self._unreadable(work, lost)
        else:
            self._faults.pop(work.key, None)
        finally:
            if lease is not None:
                self.gpu.release_image_lease(lease)
                self._free_at = time.monotonic() + FREE_SECONDS

    @staticmethod
    def _telling(record):
        """The pieces that best tell the language: the longest that end with a pause."""
        pieces = [
            piece
            for item in record["items"]
            if item["why"] == "speech"
            for piece in item["place"]["pieces"]
        ]
        pieces.sort(
            key=lambda piece: (
                piece[1] - piece[0] < PIECE_SECONDS - 0.1,
                piece[1] - piece[0],
            ),
            reverse=True,
        )
        return pieces[:GUESSED]
