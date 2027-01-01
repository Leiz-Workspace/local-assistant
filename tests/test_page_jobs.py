"""Test the background reading of scanned pages with real stores and a fake sandbox and model."""

import asyncio
import contextlib
import logging
import sys
import threading
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from pypdf import PdfWriter
from test_page_probe import FULL, add_page, saved, words

from apps.harness import attachments, document_tools, page_content
from apps.harness import page_jobs as module
from apps.harness.core_pool import BEHIND
from apps.harness.page_jobs import PageJobs, pages_view
from apps.harness.service import CorePausedError, PreemptibleAdmission
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.artifact_store import ArtifactStore, ArtifactStoreError
from src.application.services.page_text import SavedPages
from src.infrastructure.page_store import PageStore, PageStoreError

SECRET = "Hợp đồng riêng tư"
VISION = dict(text=SECRET, tables=[], uncertain_regions=[])


def scans(numbers):
    """Items of scanned pages."""
    return [dict(n=number, why="no_text") for number in numbers]


class World:
    """Real stores, a fake renderer and a fake model that notes what it is asked to read."""

    def __init__(self, root, monkeypatch):
        """Open both stores and replace the sandbox and the model."""
        self.root, self.names = root, {}
        self.artifacts = ArtifactStore(root / "state", free_reserve_bytes=0)
        self.pages = PageStore(root / "state-pages", "reader", reserve_bytes=0)
        self.artifacts.pages = self.pages
        self.admission = PreemptibleAdmission()
        self.service = SimpleNamespace(
            admission=self.admission, profile="core", inference=None
        )
        self.slot = asyncio.Semaphore(1)
        self.jobs = None
        # What was rendered, begun and read, as (file name, page number).
        self.rendered, self.begun, self.read = [], [], []
        self.rendering = self.reading = None
        monkeypatch.setattr(module, "prepare_page", self.render)
        monkeypatch.setattr(document_tools, "open_verified_source", self.open)
        monkeypatch.setattr(attachments, "read_page", self.read_page)

    def open(self, store, owner, kind, row, suffix, reading=False):
        """Open the kept bytes without the verifier's sandbox."""
        assert reading is True and suffix == row["name"].rsplit(".", 1)[-1]
        return store.open(owner, UUID(row["id"]), kind)[1]

    def render(self, source, suffix, number, mode, max_bytes):
        """Note the page and give back something that names it."""
        assert (suffix, mode, max_bytes) == ("pdf", "vlm", 50 * 1024 * 1024)
        source.seek(0)
        page = source.read().decode(), number
        self.rendered.append(page)
        if self.rendering:
            self.rendering(*page)
        return dict(page=page)

    async def read_page(self, service, page, describing):
        """Note the page, let the test act, and answer."""
        assert service is self.service and BEHIND.get()
        self.begun.append(page["page"])
        answer = VISION
        if self.reading:
            answer = await self.reading(*page["page"]) or VISION
        self.read.append(page["page"])
        return answer

    def keep(self, name, owner):
        """Keep a file whose content is its name."""
        return self.artifacts.put(
            owner, name.encode(), name=f"{name} bí mật.pdf", kind="files"
        )

    def add(self, name="a", pages=3, owner=None, surveyed=None, items=None):
        """Keep a PDF of scans and open its record; return (owner, digest, row)."""
        owner = owner or uuid4()
        row = self.keep(name, owner)
        surveyed = pages if surveyed is None else surveyed
        items = scans(range(1, surveyed + 1)) if items is None else items
        self.pages.open_record(owner, row["sha256"], "pdf", pages, surveyed, items, [])
        return owner, row["sha256"], row

    def start(self, **options):
        """Start a worker without a quiet time unless asked."""
        options.setdefault("quiet_seconds", 0)
        self.jobs = PageJobs(
            self.pages, self.artifacts, self.service, self.slot, **options
        )
        self.jobs.start()
        return self.jobs

    async def until(self, condition, seconds=20):
        """Wait until something holds."""
        async with asyncio.timeout(seconds):
            while not condition():
                await asyncio.sleep(0.002)

    async def finish(self, *files):
        """Wait until the worker has nothing left to do for the files."""
        await self.until(
            lambda: all(self.jobs.state(*file[:2]) == "done" for file in files)
        )

    def states(self, file):
        """The saved pages of a file: {number: state}."""
        texts = self.pages.texts(*file[:2])
        return {number: page["state"] for number, page in texts.items()}


@pytest.fixture
def quick(monkeypatch):
    """Shorten every waiting time."""
    for name in ("HOLD_SECONDS", "PAUSE_SECONDS", "CORE_SECONDS", "CORE_MAX_SECONDS"):
        monkeypatch.setattr(module, name, 0.01)
    monkeypatch.setattr(module, "FULL_SECONDS", 0.05)
    monkeypatch.setattr(module, "FAULT_SECONDS", 0.01)
    monkeypatch.setattr(module, "AGAIN_SECONDS", 0.001)
    monkeypatch.setattr(module, "AGAIN_MAX_SECONDS", 0.01)


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch, quick):
    """Yield the stores and close the worker, which must leave nothing held."""
    made = World(tmp_path, monkeypatch)
    yield made
    if made.jobs:
        async with asyncio.timeout(20):
            await made.jobs.close()
        assert made.jobs._source is None and made.jobs._worker.done()
    assert not made.slot.locked()
    made.artifacts.close()
    made.pages.close()


pytestmark = pytest.mark.asyncio


# --- order ------------------------------------------------------------------------------------


async def test_first_pages_of_every_file_come_first_newest_file_first(world):
    owner, *_ = old = world.add("old", 6)
    new = world.add("new", 6, owner=owner)
    world.start()
    await world.finish(old, new)
    assert world.read == [
        *(("new", number) for number in (1, 2, 3, 4)),
        *(("old", number) for number in (1, 2, 3, 4)),
        *(("new", number) for number in (5, 6)),
        *(("old", number) for number in (5, 6)),
    ]
    assert world.states(old) == dict.fromkeys(range(1, 7), "read")
    assert world.pages.texts(*old[:2])[1]["text"] == SECRET


async def test_choosing_a_page_does_not_look_at_every_unread_page(world):
    """It runs on the event loop: thousands of long files must not hold everybody up."""
    looked = []

    class Counted(list):
        """Unread pages that note how many are looked at."""

        def __iter__(self):
            """Note each page."""
            for number in super().__iter__():
                looked.append(number)
                yield number

    jobs = PageJobs(world.pages, world.artifacts, world.service, world.slot)
    items = scans(range(1, 201))
    for place in range(300):
        record = dict(
            kind="pdf", surveyed=200, total=200, items=items, created=f"{place:04}"
        )
        file = module.PageFile(record=record, left=Counted(range(1, 201)))
        jobs._files["owner", str(place)] = file
    first = jobs._next()
    assert (first.sha256, first.number) == ("299", 1)
    following = jobs._next(reading=first)
    assert (following.sha256, following.number) == ("299", 2)
    assert len(looked) < 1000
    # What was asked for, and what was interrupted too often, still counts.
    jobs._files["owner", "299"].late[1] = 3
    jobs._files["owner", "7"].asked = [150, 9]
    chosen = jobs._next()
    assert (chosen.sha256, chosen.number) == ("7", 150)
    jobs._files["owner", "7"].late[150] = 3
    assert jobs._next().number == 9
    jobs._files["owner", "7"].asked = []
    chosen = jobs._next()
    assert (chosen.sha256, chosen.number) == ("299", 2)


async def test_owners_take_turns(world):
    files = [world.add("a", 3), world.add("b", 3), world.add("c", 1)]
    world.start()
    await world.finish(*files)
    turns = [name for name, _ in world.read]
    assert sorted(turns[:3]) == ["a", "b", "c"]
    assert sorted(turns[3:5]) == ["a", "b"] == sorted(turns[5:])


async def test_asked_pages_go_first_and_past_the_limit(world, monkeypatch):
    monkeypatch.setattr(module, "PAGE_LIMIT", 3)
    file = world.add("a", 9)
    gate = asyncio.Event()

    async def wait(name, number):
        """Hold the first page until the others are asked for."""
        if number == 1:
            await gate.wait()

    world.reading = wait
    jobs = world.start()
    await world.until(lambda: world.begun)
    jobs.ask(file[0], file[1], [8, 9])
    jobs.ask(file[0], file[1], [3, 99, "2"])
    await asyncio.sleep(0.01)
    gate.set()
    await world.until(lambda: len(world.read) == 5)
    await world.finish(file)
    assert [number for _, number in world.read] == [1, 3, 8, 9, 2]


async def test_at_most_sixteen_pages_are_remembered_the_latest_first(world):
    file = world.add("a", 1)
    jobs = world.start()
    await world.finish(file)
    async with world.admission:
        jobs.ask(file[0], file[1], range(1, 13))
        jobs.ask(file[0], file[1], range(20, 30))
        await asyncio.sleep(0)
        asked = jobs._files[str(file[0]), file[1]].asked
    assert asked == [*range(20, 30), *range(1, 7)]


async def test_ask_wakes_a_resting_worker_from_a_tool_thread(world, monkeypatch):
    monkeypatch.setattr(module, "PAGE_LIMIT", 1)
    # In debug mode the loop refuses calls from other threads.
    asyncio.get_running_loop().set_debug(True)
    file = world.add("a", 5)
    jobs = world.start()
    await world.finish(file)
    await world.until(lambda: jobs._source is None)
    await asyncio.to_thread(jobs.ask, file[0], file[1], [5])
    await world.until(lambda: len(world.read) == 2)
    assert world.read == [("a", 1), ("a", 5)]


async def test_a_page_asked_for_while_another_stands_in_line_goes_first(world):
    file = world.add("a", 3)
    jobs = world.start()
    line, asked = world.admission.wait_turn, []

    async def wait_turn(kind):
        """Ask for page 3 when page 1 is ready."""
        if not asked:
            asked.append(3)
            jobs.ask(*file[:2], [3])
            await asyncio.sleep(0.01)
        await line(kind)

    world.admission.wait_turn = wait_turn
    await world.finish(file)
    assert [number for _, number in world.read] == [3, 1, 2]
    # Page 1 was kept ready meanwhile.
    assert world.rendered.count(("a", 1)) == 1


# --- one page ahead ---------------------------------------------------------------------------


async def test_only_the_next_page_is_prepared_while_the_model_reads(world):
    file = world.add("a", 4)
    gate = asyncio.Semaphore(0)

    async def wait(name, number):
        """Read one page for each release."""
        await gate.acquire()

    world.reading = wait
    world.start()
    for number in (1, 2, 3, 4):
        # The page being read and one more; the slot is free again.
        await world.until(
            lambda: (
                len(world.begun) == number
                and len(world.rendered) == min(number + 1, 4)
                and not world.slot.locked()
            )
        )
        await asyncio.sleep(0.03)
        assert len(world.rendered) == min(number + 1, 4)
        gate.release()
    await world.finish(file)
    assert world.rendered == world.read


async def test_the_kept_file_is_opened_once_for_a_run_of_pages(world, monkeypatch):
    opened = []
    keep = world.open
    monkeypatch.setattr(
        document_tools,
        "open_verified_source",
        lambda *arguments, **options: (
            opened.append(1),
            keep(*arguments, **options),
        )[1],
    )
    file = world.add("a", 6)
    jobs = world.start()
    await world.finish(file)
    await world.until(lambda: jobs._source is None)
    assert len(opened) == 1


async def test_a_message_during_a_render_gets_core_at_once(world):
    file = world.add("a", 2)
    gate = threading.Event()
    world.rendering = lambda name, number: gate.wait(20)
    world.start()
    await world.until(lambda: world.rendered)
    async with asyncio.timeout(5):
        await world.admission.acquire()
    gate.set()
    await asyncio.sleep(0.03)
    # The page is ready, but nothing is read while somebody has CORE.
    assert world.begun == []
    world.admission.release()
    await world.finish(file)
    assert world.rendered == [("a", 1), ("a", 2)]


async def test_an_upload_that_holds_the_extraction_slot_does_not_wait_for_the_worker(
    world,
):
    file = world.add("a", 1)
    async with world.slot:
        world.start()
        await asyncio.sleep(0.03)
        async with asyncio.timeout(5):
            async with world.admission:
                pass
        assert world.rendered == []
    await world.finish(file)


# --- people first -----------------------------------------------------------------------------


async def test_a_preempted_page_is_read_later_without_rendering_it_again(world, caplog):
    caplog.set_level(logging.INFO)
    file = world.add("a", 1)
    first = True

    async def hang(name, number):
        """Never finish the first time."""
        nonlocal first
        if first:
            first = False
            await asyncio.sleep(30)

    world.reading = hang
    world.start()
    await world.until(lambda: world.begun)
    async with asyncio.timeout(5):
        await world.admission.acquire()
    await asyncio.sleep(0.02)
    assert len(world.begun) == 1 and world.states(file) == {}
    world.admission.release()
    await world.finish(file)
    assert world.rendered == [("a", 1)] and world.states(file) == {1: "read"}
    assert "page_job_preempted" in caplog.text
    assert "page_job_failed" not in caplog.text


async def test_a_page_interrupted_three_times_goes_behind_the_others(world):
    file = world.add("a", 3)

    async def hang(name, number):
        """Page 1 never comes through while others are left."""
        if number == 1 and len(world.read) < 2:
            await asyncio.sleep(30)

    world.reading = hang
    world.start()
    for times in (1, 2, 3):
        await world.until(lambda: len(world.begun) == times)
        async with world.admission:
            pass
    await world.finish(file)
    assert [number for _, number in world.begun] == [1, 1, 1, 2, 3, 1]


async def test_nothing_starts_until_people_were_quiet_for_a_while(world):
    file = world.add("a", 1)
    await world.admission.acquire()
    world.start(quiet_seconds=0.15)
    await asyncio.sleep(0.2)
    # A long answer: the last release is long ago, but somebody still has CORE.
    assert world.rendered == []
    world.admission.release()
    released = time.monotonic()
    await world.until(lambda: world.begun)
    assert time.monotonic() - released >= 0.15
    await world.finish(file)


async def test_the_quiet_time_is_checked_again_when_the_turn_comes(world):
    """Somebody used CORE while the worker stood in line behind an index job."""
    file = world.add("a", 1)
    jobs = world.start(quiet_seconds=0.15)
    line = world.admission.wait_turn
    used = []

    async def wait_turn(kind):
        """Let a message through just before the first turn comes."""
        if not used:
            async with world.admission:
                pass
            used.append(time.monotonic())
        await line(kind)

    world.admission.wait_turn = wait_turn
    await world.until(lambda: world.begun)
    assert time.monotonic() - used[0] >= 0.15
    await world.finish(file)
    assert jobs.state(*file[:2]) == "done"


async def test_a_page_read_by_a_turn_meanwhile_is_not_read_again(world):
    file = world.add("a", 2)
    line = world.admission.wait_turn

    async def wait_turn(kind):
        """A chat turn saves page 1 after the worker chose it."""
        if not world.begun and not world.states(file):
            world.pages.save_page(*file[:2], dict(n=1, state="read", text="của lượt"))
        await line(kind)

    world.admission.wait_turn = wait_turn
    world.start()
    await world.finish(file)
    assert world.read == [("a", 2)]
    assert world.pages.texts(*file[:2])[1]["text"] == "của lượt"


async def test_a_page_prepared_ahead_and_read_by_a_turn_is_dropped(world):
    file = world.add("a", 3)

    async def save_next(name, number):
        """A turn saves page 2, which is ready, while page 1 is read."""
        if number == 1:
            await world.until(lambda: ("a", 2) in world.rendered)
            await asyncio.sleep(0.02)
            world.pages.save_page(*file[:2], dict(n=2, state="read"))

    world.reading = save_next
    jobs = world.start()
    await world.finish(file)
    assert world.read == [("a", 1), ("a", 3)] and jobs._ready == {}


# --- held back --------------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["held", "foreign", "invalid"])
async def test_a_measurement_keeps_all_work_back(world, monkeypatch, caplog, code):
    caplog.set_level(logging.INFO)
    lock = ["measurement_lock_" + code]
    roots = []
    monkeypatch.setattr(
        module.gpu_broker,
        "measurement_refusal",
        lambda root: (roots.append(root), lock[0])[1],
    )
    file = world.add("a", 1)
    jobs = world.start(measurement_root="root")
    await asyncio.sleep(0.05)
    assert world.rendered == [] and jobs.state(*file[:2]) == "waiting"
    lock[0] = None
    await world.finish(file)
    assert set(roots) == {"root"}
    lines = [r.getMessage() for r in caplog.records if "job_waiting" in r.getMessage()]
    assert lines == [
        f"page_job_waiting code=measurement_lock_{code}",
        "page_job_waiting code=none",
    ]


async def test_an_unknown_state_root_does_not_hold_the_worker_back(world):
    file = world.add("a", 1)
    world.start(measurement_root=None)
    await world.finish(file)
    assert world.read


@pytest.mark.parametrize("known", [False, True])
async def test_a_packaged_app_without_benchmarks_reads_pages(world, monkeypatch, known):
    """The packages ship no benchmarks, where the reader of the measurement lock lives."""
    monkeypatch.setitem(sys.modules, "benchmarks.measurement_lock", None)
    file = world.add("a", 2)
    root = world.root if known else None
    assert module.gpu_broker.measurement_refusal(root) == "measurement_lock_unverified"
    jobs = world.start(measurement_root=root)
    view = pages_view(world.artifacts, jobs, file[0], file[2])
    assert (view["total"], view["state"]) == (2, "reading")
    await world.finish(file)
    assert world.states(file) == {1: "read", 2: "read"}


async def test_core_paused_for_a_clip_waits_and_goes_on(world):
    file = world.add("a", 1)
    pause = SimpleNamespace(retry_after=600)
    world.admission.pause_gate = lambda: pause
    jobs = world.start()
    await asyncio.sleep(0.05)
    assert world.begun == [] and jobs.state(*file[:2]) == "waiting"
    assert isinstance(world.admission.paused(), CorePausedError)
    pause = None
    await world.finish(file)


# --- failures ---------------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["vision_incomplete_result", "vision_invalid_result"])
async def test_a_page_the_model_fails_on_twice_is_unreadable(world, code):
    file = world.add("a", 2)

    async def fail(name, number):
        """Page 1 is too much for the model."""
        if number == 1:
            raise StoragePolicyError(code, 502)

    world.reading = fail
    world.start()
    await world.finish(file)
    assert world.begun == [("a", 1), ("a", 1), ("a", 2)]
    assert world.states(file) == {1: "unreadable", 2: "read"}


async def test_core_trouble_counts_no_attempt_and_waits_longer_each_time(
    world, monkeypatch
):
    monkeypatch.setattr(module, "CORE_SECONDS", 0.02)
    monkeypatch.setattr(module, "CORE_MAX_SECONDS", 0.08)
    file = world.add("a", 1)
    times = []

    async def fail(name, number):
        """CORE is down for a while."""
        times.append(time.monotonic())
        if len(times) <= 5:
            raise StoragePolicyError("vision_unavailable", 503)

    world.reading = fail
    jobs = world.start()
    await world.until(lambda: len(times) == 5)
    assert jobs.state(*file[:2]) == "waiting"
    await world.finish(file)
    waits = [after - before for before, after in zip(times, times[1:])]
    assert all(
        wait >= least for wait, least in zip(waits, (0.02, 0.04, 0.08, 0.08, 0.08))
    )
    assert world.states(file) == {1: "read"}
    assert jobs._core_delay == 0


async def test_a_page_core_never_answers_for_does_not_block_other_files(world):
    """It is left until a restart once others were read in between, and not called unreadable."""
    owner, *_ = old = world.add("old", 6)
    new = world.add("new", 1, owner=owner)

    async def fail(name, number):
        """CORE refuses this one picture for ever."""
        if name == "new":
            raise StoragePolicyError("vision_unavailable", 503)

    world.reading = fail
    jobs = world.start()
    await world.finish(old)
    assert world.states(old) == dict.fromkeys(range(1, 7), "read")
    remembered = jobs._files[str(owner), new[1]]
    await world.until(lambda: remembered.faults[1] == 1)
    more = world.add("more", 1, owner=owner)
    jobs.wake()
    await world.finish(new, more)
    assert world.states(more) == {1: "read"}
    assert world.states(new) == {}
    view = pages_view(world.artifacts, jobs, owner, new[2])
    assert (view["read"], view["unreadable"], view["state"]) == (0, 0, "done")


@pytest.mark.parametrize(
    "error,tries,states",
    [
        (
            StoragePolicyError("invalid_ocr_content", 415),
            2,
            {1: "unreadable", 2: "read"},
        ),
        (StoragePolicyError("ocr_processing_unavailable", 503), 8, {2: "read"}),
        (StoragePolicyError("ocr_processing_timeout", 413), 8, {2: "read"}),
        (OSError(28, "No space left"), 8, {2: "read"}),
    ],
)
async def test_a_page_that_cannot_be_rendered_is_tried_a_few_times(
    world, error, tries, states
):
    file = world.add("a", 2)

    def fail(name, number):
        """The sandbox refuses page 1."""
        if number == 1:
            raise error

    world.rendering = fail
    world.start()
    await world.finish(file)
    assert world.rendered.count(("a", 1)) == tries
    assert world.states(file) == states


@pytest.mark.parametrize("where", ["rendering", "opening"])
async def test_a_short_outage_of_the_sandbox_gives_up_no_page(
    world, monkeypatch, where
):
    """Every page fails at first; each waits longer before its next try, and none is lost."""
    monkeypatch.setattr(module, "AGAIN_SECONDS", 0.05)
    monkeypatch.setattr(module, "AGAIN_MAX_SECONDS", 0.2)
    # On a busy machine the first pages come back sooner than the last ones have their turn.
    monkeypatch.setattr(module, "PASSING_ATTEMPTS", 100)
    files = [world.add("a", 20), world.add("b", 20)]
    broken, calls, keep = [True], [], world.open

    def fail(*arguments, **options):
        """The sandbox does not start."""
        if broken:
            calls.append(1)
            raise StoragePolicyError("sandbox_unavailable", 503)

    if where == "rendering":
        world.rendering = fail
    else:
        monkeypatch.setattr(
            document_tools,
            "open_verified_source",
            lambda *arguments, **options: (
                fail(),
                keep(*arguments, **options),
            )[1],
        )
    jobs = world.start()
    # Each page twice, or each file twice.
    await world.until(lambda: len(calls) >= (80 if where == "rendering" else 4))
    assert [jobs.state(*file[:2]) for file in files] != ["done", "done"]
    broken.clear()
    await world.finish(*files)
    for file in files:
        assert world.states(file) == dict.fromkeys(range(1, 21), "read")


async def test_what_waits_for_its_next_try_holds_back_nothing_else(world, monkeypatch):
    """One page waits long; the rest of the file and other files are read, and the view says so."""
    monkeypatch.setattr(module, "AGAIN_SECONDS", 60.0)
    monkeypatch.setattr(module, "AGAIN_MAX_SECONDS", 60.0)
    bad, good = world.add("bad", 3), world.add("good", 3)

    def fail(name, number):
        """The sandbox runs out of time on one page."""
        if (name, number) == ("bad", 1):
            raise StoragePolicyError("ocr_processing_timeout", 413)

    world.rendering = fail
    jobs = world.start()
    await world.finish(good)
    await world.until(lambda: world.states(bad) == {2: "read", 3: "read"})
    await world.until(lambda: jobs.state(*bad[:2]) == "waiting")
    await asyncio.sleep(0.05)
    assert world.rendered.count(("bad", 1)) == 1


@pytest.mark.parametrize("where", ["rendering", "opening"])
async def test_what_was_given_up_in_an_outage_is_tried_again_when_asked(
    world, monkeypatch, where
):
    file = world.add("a", 2)
    broken, calls, keep = [True], [], world.open

    def fail(*arguments, **options):
        """The sandbox does not start."""
        if broken:
            calls.append(1)
            raise StoragePolicyError("sandbox_unavailable", 503)

    def opened(*arguments, **options):
        """Open the file when the sandbox starts."""
        fail()
        return keep(*arguments, **options)

    if where == "rendering":
        world.rendering = fail
    else:
        monkeypatch.setattr(document_tools, "open_verified_source", opened)
    jobs = world.start()
    await world.finish(file)
    tries = len(calls)
    assert tries == (16 if where == "rendering" else 8) and world.states(file) == {}
    # Still broken: one more try and no more.
    jobs.ask(*file[:2], [2])
    await world.until(lambda: len(calls) == tries + 1)
    await world.finish(file)
    await asyncio.sleep(0.03)
    assert len(calls) == tries + 1
    broken.clear()
    jobs.ask(*file[:2], [2])
    await world.until(lambda: 2 in world.states(file))


async def test_a_page_that_will_never_work_is_not_tried_again_when_asked(world):
    file = world.add("a", 1)

    def fail(name, number):
        """A bug on this page."""
        raise RuntimeError

    world.rendering = fail
    jobs = world.start()
    await world.finish(file)
    jobs.ask(*file[:2], [1])
    await asyncio.sleep(0.03)
    assert world.rendered == [("a", 1)]


@pytest.mark.parametrize("where", ["rendering", "reading"])
async def test_an_unforeseen_error_skips_the_page_and_the_worker_goes_on(
    world, caplog, where
):
    file = world.add("a", 3)

    def fail(name, number):
        """A bug on page 2."""
        if number == 2:
            raise RuntimeError(SECRET)

    async def fail_later(name, number):
        """The same while CORE is held."""
        fail(name, number)

    setattr(world, where, fail if where == "rendering" else fail_later)
    world.start()
    await world.finish(file)
    assert world.states(file) == {1: "read", 3: "read"}
    assert "error=RuntimeError" in caplog.text and SECRET not in caplog.text


async def test_a_picture_without_its_description_gets_one_more_try(world):
    file = world.add("a", 2)

    async def undescribed(name, number):
        """Describe nothing, but page 2 at the second try."""
        done = number == 2 and world.begun.count((name, number)) == 2
        return dict(VISION, description="Một ngôi nhà." if done else None)

    world.reading = undescribed
    world.start()
    await world.finish(file)
    assert world.begun == [("a", 1), ("a", 1), ("a", 2), ("a", 2)]
    texts = world.pages.texts(*file[:2])
    assert texts[1]["text"] == SECRET and "Một ngôi nhà." in texts[2]["text"]


async def test_no_room_stops_the_owner_and_removes_nothing(world):
    file = world.add("a", 2)
    other = world.add("b", 1)
    save, full, tries = world.pages.save_page, [True], []

    def refuse(owner, sha256, page):
        """Have no room for the first owner."""
        if full[0] and sha256 == file[1]:
            tries.append(time.monotonic())
            raise PageStoreError("storage_full")
        return save(owner, sha256, page)

    world.pages.save_page = refuse
    jobs = world.start()
    await world.finish(other)
    await world.until(lambda: jobs.state(*file[:2]) == "storage_full")
    await world.until(lambda: len(tries) == 3)
    assert all(b - a >= 0.05 for a, b in zip(tries, tries[1:]))
    assert world.pages.record(*file[:2]) and world.states(file) == {}
    full[0] = False
    await world.finish(file)
    assert world.states(file) == {1: "read", 2: "read"}
    # There is room again, also for the state of the owner's next file.
    more = world.add("c", 1, owner=file[0])
    async with world.admission:
        assert jobs.state(*more[:2]) == "reading"


async def test_a_page_that_can_never_be_saved_is_given_up(world):
    file = world.add("a", 2)
    save = world.pages.save_page

    def refuse(owner, sha256, page):
        """The disk fails on page 1."""
        if page["n"] == 1:
            raise PageStoreError("page_store_unavailable")
        return save(owner, sha256, page)

    world.pages.save_page = refuse
    world.start()
    await world.finish(file)
    assert world.states(file) == {2: "read"} and world.read.count(("a", 1)) == 2


async def test_a_fault_of_the_walk_does_not_end_the_worker(world, caplog):
    file = world.add("a", 1)
    records, failed = world.pages.records, []

    def fail():
        """Fail once."""
        if not failed:
            failed.append(1)
            raise OSError(SECRET)
        return records()

    world.pages.records = fail
    world.start()
    await world.finish(file)
    assert "page_job_worker_failed error=OSError" in caplog.text


# --- deleted files ----------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["chosen", "rendering", "turn", "reading", "saving"])
async def test_a_file_deleted_at_any_step_leaves_nothing_behind(
    world, monkeypatch, step
):
    # The owner's other files must not wait as if there were no room.
    monkeypatch.setattr(module, "FULL_SECONDS", 30)
    other = world.add("b", 1)
    file = world.add("a", 3, owner=other[0])

    def delete(*_):
        """Delete the file as its owner."""
        with contextlib.suppress(ArtifactStoreError):
            world.artifacts.remove(file[0], UUID(file[2]["id"]), "files")

    async def delete_later(name, number):
        """The same while the model reads."""
        if name == "a":
            delete()

    line, save = world.admission.wait_turn, world.pages.save_page
    look = PageJobs._look

    async def wait_turn(kind):
        """Delete while the worker stands in line."""
        delete()
        await line(kind)

    def save_page(*arguments):
        """Delete just before the page is saved."""
        delete()
        return save(*arguments)

    async def looked(jobs):
        """Delete between the look at the store and the choice."""
        await look(jobs)
        delete()

    if step == "rendering":
        world.rendering = lambda name, number: name == "a" and delete()
    elif step == "turn":
        world.admission.wait_turn = wait_turn
    elif step == "reading":
        world.reading = delete_later
    elif step == "saving":
        world.pages.save_page = save_page
    jobs = PageJobs(
        world.pages, world.artifacts, world.service, world.slot, quiet_seconds=0
    )
    world.jobs = jobs
    if step == "chosen":
        jobs._look = lambda: looked(jobs)
    jobs.start()
    await world.finish(file, other)
    await world.until(lambda: world.states(other) == {1: "read"})
    assert world.pages.record(*file[:2]) is None
    left = list((world.root / "state-pages" / str(file[0])).iterdir())
    assert [path.name for path in left] == [other[1]]
    await world.until(lambda: (str(file[0]), file[1]) not in jobs._files)
    await world.until(lambda: not jobs._ready)


async def test_a_record_without_its_file_is_forgotten(world):
    """The deletion could not forget the pages."""
    file = world.add("a", 2)
    world.artifacts.pages = None
    world.artifacts.remove(file[0], UUID(file[2]["id"]), "files")
    world.start()
    await world.until(lambda: world.pages.record(*file[:2]) is None)
    assert world.begun == []


async def test_pages_of_a_file_the_store_could_not_read_are_kept(world):
    """A damaged manifest hides the file: what was read of it waits for the repair."""
    file = world.add("a", 6)
    for number in (1, 2, 3):
        world.pages.save_page(*file[:2], dict(n=number, state="read", text=SECRET))
    world.artifacts.close()
    manifest = next((world.root / "state").rglob(file[2]["id"] + ".json"))
    good = manifest.read_bytes()
    manifest.write_bytes(b"{")
    world.artifacts = ArtifactStore(world.root / "state", free_reserve_bytes=0)
    world.artifacts.pages = world.pages
    assert world.artifacts.invalid == 1
    jobs = world.start()
    await world.finish(file)
    assert world.states(file) == dict.fromkeys((1, 2, 3), "read")
    assert world.rendered == [] and world.begun == []
    # Repaired: the next start goes on after them.
    await jobs.close()
    world.artifacts.close()
    manifest.write_bytes(good)
    world.artifacts = ArtifactStore(world.root / "state", free_reserve_bytes=0)
    world.artifacts.pages = world.pages
    world.start()
    await world.finish(file)
    assert world.read == [("a", 4), ("a", 5), ("a", 6)]


async def test_a_file_that_was_given_up_is_read_when_it_is_sent_again(world):
    """The record is still there, so the upload adds none and must clear the failures."""
    file = world.add("a", 6)
    world.pages.save_page(*file[:2], dict(n=1, state="read", text=SECRET))
    world.artifacts.close()
    manifest = next((world.root / "state").rglob(file[2]["id"] + ".json"))
    manifest.write_bytes(b"{")
    world.artifacts = ArtifactStore(world.root / "state", free_reserve_bytes=0)
    world.artifacts.pages = world.pages
    jobs = world.start()
    await world.finish(file)
    assert world.read == []
    world.artifacts.put(file[0], b"a", name="a.pdf", kind="files")
    jobs.sent_again(*file[:2])
    await world.until(lambda: len(world.states(file)) == 6)
    assert world.read == [("a", number) for number in range(2, 7)]
    jobs.sent_again(file[0], "0" * 64)


async def test_an_open_file_is_not_read_further_once_it_is_gone(world):
    """The pages could not be forgotten, and the worker still has the file open."""
    file = world.add("a", 6)

    async def delete(name, number):
        """Delete the file on page 2, without telling the page store."""
        if number == 2:
            await world.until(lambda: ("a", 3) in waiting())
            world.artifacts.pages = None
            world.artifacts.remove(file[0], UUID(file[2]["id"]), "files")

    def waiting():
        """The pages waiting for CORE."""
        return [page["page"] for page in jobs._ready.values()]

    world.reading = delete
    jobs = world.start()
    await world.until(lambda: world.pages.record(*file[:2]) is None)
    await world.until(lambda: not jobs._files)
    assert world.rendered == [("a", 1), ("a", 2), ("a", 3)]


async def test_garbled_letters_of_a_scan_are_not_kept_beside_its_text(world):
    owner = uuid4()
    row = world.keep("a", owner)
    native = [[1, None, ["(cid:12)(cid:7)"]]]
    world.pages.open_record(owner, row["sha256"], "pdf", 1, 1, scans([1]), native)
    world.start()
    await world.finish((owner, row["sha256"]))
    assert world.pages.texts(owner, row["sha256"])[1]["typed"] == ""


async def test_the_same_file_sent_again_is_read_again(world):
    file = world.add("a", 2)
    jobs = world.start()
    await world.finish(file)
    world.artifacts.remove(file[0], UUID(file[2]["id"]), "files")
    again = world.add("a", 2, owner=file[0])
    assert again[1] == file[1]
    # Known before the worker looked: the old file being done says nothing.
    assert jobs.state(*again[:2]) == "reading"
    jobs.wake()
    await world.finish(again)
    assert world.states(again) == {1: "read", 2: "read"} and len(world.read) == 4


async def test_two_owners_of_the_same_file_are_apart(world):
    one, two = world.add("a", 2), world.add("a", 2)
    assert one[1] == two[1]
    jobs = world.start()
    await world.finish(one, two)
    assert len(world.read) == 4
    world.artifacts.remove(one[0], UUID(one[2]["id"]), "files")
    assert world.states(one) == {} and world.states(two) == {1: "read", 2: "read"}
    assert jobs.state(*one[:2]) == "done"


# --- the rest of a file, and files without a record -------------------------------------------


def typed_and_scanned(monkeypatch, total, scanned, text="chữ gõ"):
    """Replace the extractor and the survey; return the slices and first pages asked for."""
    slices, firsts = [], []

    def extract(source, *, max_file_bytes, first, text_budget):
        """Give every page from the first one on."""
        firsts.append(first)
        numbers = range(first, total + 1)
        return [dict(page_number=n, text=text) for n in numbers], total

    def survey(source, pages, *, max_file_bytes):
        """Call the listed pages scans with letters over them."""
        slices.append([page["page_number"] for page in pages])
        return {n: "typed_over_scan" if n in scanned else "typed" for n in slices[-1]}

    monkeypatch.setattr(module, "extract_pdf_range", extract)
    monkeypatch.setattr(page_content, "survey", survey)
    return slices, firsts


async def test_the_rest_of_a_long_file_is_surveyed_in_slices(world, monkeypatch):
    slices, firsts = typed_and_scanned(monkeypatch, 60, {30, 60}, "Trang")
    file = world.add("a", 60, surveyed=4, items=[])
    world.start()
    await world.finish(file)
    assert [(part[0], part[-1]) for part in slices] == [(5, 29), (30, 54), (55, 60)]
    assert firsts == [5]
    record = world.pages.record(*file[:2])
    assert record["surveyed"] == 60
    assert record["items"] == [dict(n=n, why="typed_over_scan") for n in (30, 60)]
    # The typed letters are kept beside what was read.
    assert world.pages.texts(*file[:2])[30]["typed"] == "Trang"
    assert world.read == [("a", 30), ("a", 60)]


@pytest.mark.parametrize(
    "code,status,tries",
    [("extraction_limits_exceeded", 413, 2), ("extraction_timeout", 413, 8)],
)
async def test_a_survey_that_keeps_failing_leaves_the_known_pages(
    world, monkeypatch, code, status, tries
):
    calls = []

    def fail(*arguments, **options):
        """The rest of the file cannot be extracted."""
        calls.append(1)
        raise StoragePolicyError(code, status)

    monkeypatch.setattr(module, "extract_pdf_range", fail)
    file = world.add("a", 60, surveyed=2)
    jobs = world.start()
    await world.finish(file)
    assert len(calls) == tries and world.states(file) == {1: "read", 2: "read"}
    assert pages_view(world.artifacts, jobs, file[0], file[2])["state"] == "done"


async def test_a_page_saved_while_it_is_counted_is_not_lost(world, monkeypatch):
    """CI 2027-01-01: five of six pages were counted, then "done" was said of all six."""
    owner, sha256, row = world.add("a", 1)
    pages = world.artifacts.pages
    count = pages.progress

    def counted_then_saved(*args):
        view = count(*args)
        pages.save_page(owner, sha256, dict(n=1, state="read", text="chữ"))
        return view

    def state(*args):
        return "done" if pages.texts(owner, sha256) else "reading"

    monkeypatch.setattr(pages, "progress", counted_then_saved)
    jobs = SimpleNamespace(state=state)
    first = pages_view(world.artifacts, jobs, owner, row)
    assert (first["read"], first["state"]) == (0, "reading")
    last = pages_view(world.artifacts, jobs, owner, row)
    assert (last["read"], last["state"]) == (1, "done")


async def test_a_file_without_a_record_is_opened_on_request(world, monkeypatch):
    monkeypatch.setattr(
        page_content,
        "extract_pdf_prefix",
        lambda source, **options: ([dict(page_number=1, text="")], 1),
    )
    monkeypatch.setattr(
        page_content, "survey", lambda source, pages, **options: {1: "no_text"}
    )
    owner = uuid4()
    row = world.keep("a", owner)
    text = world.artifacts.put(owner, b"chu", name="a.txt", kind="files")
    jobs = world.start()
    jobs.want(owner, UUID(text["id"]))
    jobs.want(owner, "not an id")
    jobs.want(uuid4(), UUID(row["id"]))
    jobs.want(owner, row["id"])
    jobs.want(owner, UUID(row["id"]))
    await world.until(lambda: world.read)
    await world.finish((owner, row["sha256"]))
    assert world.read == [("a", 1)] and not jobs._wanted and not jobs._refused
    assert world.pages.record(owner, text["sha256"]) is None


async def test_a_file_that_cannot_be_opened_is_tried_twice(world, monkeypatch):
    calls = []

    def refuse(*arguments, **options):
        """The verifier refuses the file."""
        calls.append(1)
        raise StoragePolicyError("invalid_file_content", 415)

    monkeypatch.setattr(document_tools, "open_verified_source", refuse)
    owner = uuid4()
    row = world.keep("new", owner)
    file = world.add("a", 5, owner=owner)
    jobs = world.start()
    jobs.want(owner, UUID(row["id"]))
    await world.until(lambda: jobs._refused)
    await world.finish(file)
    # Twice for each file, not for each page.
    assert len(calls) == 4
    jobs.want(owner, UUID(row["id"]))
    await asyncio.sleep(0.02)
    assert len(calls) == 4


async def test_a_file_not_opened_in_an_outage_can_be_wanted_again(world, monkeypatch):
    calls = []

    def fail(*arguments, **options):
        """The verifier does not start."""
        calls.append(1)
        raise StoragePolicyError("verification_unavailable", 503)

    monkeypatch.setattr(document_tools, "open_verified_source", fail)
    owner = uuid4()
    row = world.keep("a", owner)
    jobs = world.start()
    assert not jobs.wanted(owner, row["id"])
    for tries in (8, 16):
        jobs.want(owner, row["id"])
        await world.until(lambda: jobs.wanted(owner, row["id"]))
        await world.until(lambda: not jobs.wanted(owner, row["id"]))
        assert len(calls) == tries and not jobs._refused


async def test_pictures_of_an_office_file_are_read_too(world, monkeypatch):
    asked = []

    def picture(source, suffix, number, *, max_file_bytes):
        """Render one picture."""
        asked.append((suffix, number))
        return dict(page=("deck", number))

    monkeypatch.setattr(module, "picture_page", picture)
    owner = uuid4()
    row = world.artifacts.put(owner, b"deck", name="deck.pptx", kind="files")
    items = [dict(n=n, why="picture", place={"slide": 5}) for n in (1, 2)]
    world.pages.open_record(owner, row["sha256"], "pptx", 3, 3, items, [])
    world.start()
    await world.finish((owner, row["sha256"]))
    assert asked == [("pptx", 1), ("pptx", 2)] and world.rendered == []
    assert world.states((owner, row["sha256"])) == {1: "read", 2: "read"}


# --- restart and closing ----------------------------------------------------------------------


async def test_a_restart_goes_on_where_the_last_one_stopped(world):
    file = world.add("a", 4)

    async def stop(name, number):
        """Hang on page 3."""
        if number == 3:
            await asyncio.sleep(30)

    world.reading = stop
    first = world.start()
    await world.until(lambda: ("a", 3) in world.begun)
    async with asyncio.timeout(10):
        await first.close()
    assert not world.admission.taken
    assert world.states(file) == {1: "read", 2: "read"}
    world.reading = None
    world.start()
    await world.finish(file)
    assert world.read == [("a", number) for number in (1, 2, 3, 4)]


async def test_closing_during_a_render_waits_for_the_sandbox(world):
    file = world.add("a", 2)
    done = []

    def slow(name, number):
        """Take a moment."""
        time.sleep(0.1)
        done.append(number)

    world.rendering = slow
    jobs = world.start()
    await world.until(lambda: world.rendered)
    await jobs.close()
    # The thread has ended and nothing started after it.
    assert done == [1] and world.begun == [] and world.states(file) == {}
    assert not world.slot.locked()


async def test_closing_while_the_next_page_is_prepared_ends_both(world):
    world.add("a", 3)

    async def hang(name, number):
        """Read for ever."""
        await asyncio.sleep(30)

    world.reading = hang
    world.rendering = lambda name, number: number == 2 and time.sleep(0.1)
    jobs = world.start()
    await world.until(lambda: len(world.rendered) == 2)
    async with asyncio.timeout(10):
        await jobs.close()
    assert jobs._ahead.done() and not world.slot.locked()
    assert not world.admission.taken


async def test_closing_while_a_message_preempts_the_page(world):
    world.add("a", 1)

    async def hang(name, number):
        """Read for ever."""
        await asyncio.sleep(30)

    world.reading = hang
    jobs = world.start()
    await world.until(lambda: world.begun)
    message = asyncio.create_task(world.admission.acquire())
    await asyncio.sleep(0)
    async with asyncio.timeout(10):
        await jobs.close()
        await message
    world.admission.release()


async def test_requests_before_the_start_and_after_the_end_do_nothing(world):
    file = world.add("a", 1)
    jobs = PageJobs(world.pages, world.artifacts, world.service, world.slot)
    jobs.ask(*file[:2], [1])
    jobs.want(file[0], UUID(file[2]["id"]))
    jobs.wake()
    await jobs.close()
    jobs.start()
    jobs.ask(*file[:2], [1])
    jobs.ask(*file[:2], None)
    jobs.wake()
    assert jobs._worker is None and jobs.state(*file[:2]) == "done"
    started = world.start()
    await world.finish(file)
    await started.close()
    jobs.ask(*file[:2], [1])
    started.ask(*file[:2], [1])
    await asyncio.sleep(0.01)
    assert started._files[str(file[0]), file[1]].asked == []


# --- what others see --------------------------------------------------------------------------


async def test_the_view_counts_pages_and_says_what_happens(world):
    owner, sha256, row = world.add("a", 3)
    unknown = world.keep("b", owner)
    assert pages_view(world.artifacts, None, owner, unknown) is None
    view = pages_view(world.artifacts, None, owner, row)
    assert view == dict(
        total=3, scanned=3, read=0, unreadable=0, over_limit=0, state="done"
    )
    async with world.admission:
        jobs = world.start()
        assert pages_view(world.artifacts, jobs, owner, row)["state"] == "reading"
        for number in (1, 2, 3):
            state = "unreadable" if number == 3 else "read"
            world.pages.save_page(owner, sha256, dict(n=number, state=state))
        # Read by a turn before the worker looked: the disk says it is done.
        view = pages_view(world.artifacts, jobs, owner, row)
    assert (view["read"], view["unreadable"], view["state"]) == (2, 1, "done")
    world.artifacts.pages = None
    assert pages_view(world.artifacts, jobs, owner, row) is None


async def test_a_file_without_scans_is_done_before_anybody_looked(world):
    file = world.add("a", 3, items=[])
    async with world.admission:
        jobs = world.start()
        assert jobs.state(*file[:2]) == "done"
        assert jobs.state(uuid4(), file[1]) == "done"


async def test_log_lines_hold_no_name_text_or_whole_digest(world, caplog):
    caplog.set_level(logging.INFO)
    file = world.add("a", 2)
    world.start()
    await world.finish(file)
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "apps.harness.page_jobs"
    ]
    assert any(
        line.startswith(
            f"page_job_read owner_id={file[0]} file={file[1][:12]} page=1 ms="
        )
        for line in lines
    )
    for hidden in (SECRET, "bí mật", file[1]):
        assert not any(hidden in line for line in lines)


async def test_a_real_file_goes_through_the_real_sandboxes(world, monkeypatch):
    """A scan, a typed page and a scan with a typed page number, opened, rendered and saved."""
    monkeypatch.undo()
    pages = []

    async def read_page(service, page, describing):
        """Check the raster and answer."""
        pages.append((page["page_number"], page["method"], bool(page["image_base64"])))
        return VISION

    monkeypatch.setattr(attachments, "read_page", read_page)
    writer = PdfWriter()
    body = "\n".join("Line of a page typed by hand" for _ in range(12))
    for content in (FULL, words(body), FULL + words("Page 3")):
        add_page(writer, content)
    owner = uuid4()
    row = world.artifacts.put(owner, saved(writer), name="scan.pdf", kind="files")
    jobs = world.start()
    jobs.want(owner, UUID(row["id"]))
    await world.until(lambda: len(world.pages.texts(owner, row["sha256"])) == 2, 60)
    assert pages == [(1, "vlm_pending", True), (3, "vlm_pending", True)]
    texts = world.pages.texts(owner, row["sha256"])
    assert (texts[1]["typed"], texts[3]["typed"]) == ("", "Page 3")
    view = await asyncio.to_thread(pages_view, world.artifacts, jobs, owner, row)
    assert (view["total"], view["scanned"], view["read"]) == (3, 2, 2)
    assert view["state"] == "done"


async def test_a_wait_that_ends_during_the_look_does_not_put_the_worker_to_sleep(
    world, monkeypatch
):
    """The time after CORE trouble is over just after the worker found nothing to do yet."""
    file = world.add("a", 1)
    jobs = PageJobs(
        world.pages, world.artifacts, world.service, world.slot, quiet_seconds=0
    )
    world.jobs = jobs
    late, choose = [], jobs._next

    def slow(reading=None):
        """Find the page held back, and be done only after that time."""
        if not late:
            jobs._core_at = time.monotonic() + 0.02
            late.append(choose())
            time.sleep(0.03)
            return late[0]
        return choose(reading)

    jobs._next = slow
    jobs.start()
    async with asyncio.timeout(5):
        await world.finish(file)
    assert late == [None] and world.states(file) == {1: "read"}


async def test_a_page_rendered_for_a_file_deleted_meanwhile_is_not_kept(world):
    """The next page was still being prepared when the file and all other work were gone."""
    file = world.add("a", 2)
    gate = threading.Event()
    world.rendering = lambda name, number: number == 2 and gate.wait(20)

    async def delete(name, number):
        """Delete the file while page 1 is read and page 2 is rendered."""
        await world.until(lambda: ("a", 2) in world.rendered)
        world.artifacts.remove(file[0], UUID(file[2]["id"]), "files")

    world.reading = delete
    jobs = world.start()
    await world.until(lambda: world.read and not jobs._files)
    gate.set()
    await world.until(lambda: jobs._ahead.done() and jobs._source is None)
    assert jobs._ready == {}


async def test_one_damaged_page_file_does_not_stop_the_other_files(world):
    """A page file that cannot be opened is no reason to read nothing for anybody."""
    bad, good = world.add("bad", 2), world.add("good", 2)
    folder = world.root / "state-pages" / str(bad[0]) / bad[1]
    (folder / "0002.json").mkdir()
    jobs = world.start()
    await world.finish(good)
    assert world.states(good) == {1: "read", 2: "read"}
    await world.until(lambda: jobs.state(*bad[:2]) == "done")
    # Looked at again by itself.
    (folder / "0002.json").rmdir()
    await world.until(lambda: world.states(bad) == {1: "read", 2: "read"})


# --- recordings -------------------------------------------------------------------------------


def video(world, name="clip", owner=None):
    """Keep the text of a video with one stretch of speech and two frames."""
    owner = owner or uuid4()
    row = world.artifacts.put(
        owner, name.encode(), name=f"{name}.mp4.txt", kind="files"
    )
    place = {"from": 0.0, "to": 90.0, "pieces": [[1.0, 9.0]]}
    items = [dict(n=1, why="speech", place=place)]
    items += [
        dict(n=2 + at, why="frame", place=dict(at=30.0 * at + 0.5)) for at in range(2)
    ]
    world.pages.open_record(
        owner, row["sha256"], "video", 1, 1, items, [], seconds=90.0
    )
    folder = world.root / "media" / str(owner) / row["sha256"] / "frames"
    folder.mkdir(parents=True)
    return (owner, row["sha256"], row), folder


async def test_only_the_frames_of_a_video_are_read_here(world, monkeypatch):
    """One that is gone, or a link in its place, is settled: it would never come back."""
    seen, woken = [], []

    def render(stream, suffix, number, mode, max_bytes):
        assert (suffix, number, mode) == ("jpg", 1, "vlm")
        seen.append(stream.read())
        return dict(page=("frame", len(seen)))

    monkeypatch.setattr(module, "prepare_page", render)
    file, folder = video(world)
    (folder / "500.jpg").write_bytes(b"frame")
    secret = world.root / "secret"
    secret.write_bytes(b"secret")
    (folder / "30500.jpg").symlink_to(secret)
    jobs = world.start(media_root=world.root / "media")
    jobs.recordings = SimpleNamespace(wake=lambda: woken.append(1))
    await world.until(lambda: len(woken) == 2)
    assert world.states(file) == {2: "read", 3: "unreadable"} and seen == [b"frame"]
    # The speech is still to be written down, by somebody else.
    jobs.ask(*file[:2], [1])
    await asyncio.sleep(0.01)
    assert world.pages.unread(*file[:2]) == [1]


async def test_no_frame_is_given_up_where_nobody_knows_the_working_files(world):
    file, _ = video(world)
    world.start()
    await asyncio.sleep(0.02)
    assert world.states(file) == {}


async def test_a_deleted_video_is_not_looked_at(world):
    file, folder = video(world)
    (folder / "500.jpg").write_bytes(b"frame")
    jobs = PageJobs(
        world.pages,
        world.artifacts,
        world.service,
        world.slot,
        media_root=world.root / "media",
    )
    world.artifacts.remove(file[0], UUID(file[2]["id"]), "files")
    world.pages.open_record(file[0], file[1], "video", 1, 0, [], [], seconds=90.0)
    job = module.Job(str(file[0]), file[1], 2)
    assert jobs._render(job, dict(kind="video", items=[])) is None
    assert world.pages.record(*file[:2]) is None


async def test_the_view_of_a_recording_follows_the_one_who_hears_it(world):
    (owner, sha256, row), _ = video(world)
    view = pages_view(world.artifacts, None, owner, row)
    # Without anybody to hear it no message may wait for the rest.
    assert view["state"] == "done"
    assert view["recording"] == dict(minutes=2, done=0, frames=2, seen=0)
    hears = SimpleNamespace(state=lambda *key: "reading")
    view = pages_view(world.artifacts, None, owner, row, hears)
    assert view["state"] == "reading"
    for number in (1, 2, 3):
        page = dict(n=number, state="read", text="[00:01] Xin chào")
        world.pages.save_page(owner, sha256, page)
    view = pages_view(world.artifacts, None, owner, row, hears)
    assert view["state"] == "done"
    assert view["recording"] == dict(minutes=2, done=2, frames=2, seen=2)


async def test_a_text_file_with_notes_has_no_pages_to_show(world):
    owner = uuid4()
    row = world.artifacts.put(owner, b"chu", name="ghi.txt", kind="files")
    world.pages.open_record(owner, row["sha256"], "text", 0, 0, [], [])
    assert pages_view(world.artifacts, None, owner, row) is None


# --- several places of CORE -------------------------------------------------------------------


@pytest.fixture
def many(world):
    """The same stores beside a CORE with four places and two extraction slots."""
    world.admission = world.service.admission = PreemptibleAdmission(4)
    world.slot = asyncio.Semaphore(2)
    return world


async def test_three_pages_are_read_at_once_and_a_person_takes_one_back(many):
    file, gate = many.add("a", 6), asyncio.Event()

    async def wait(name, number):
        """Read until the test lets go."""
        await gate.wait()

    many.reading = wait
    many.start()
    await many.until(lambda: len(many.begun) == 3 and len(many.rendered) == 4)
    await asyncio.sleep(0.03)
    # The three being read and the one after them.
    assert [n for _, n in many.begun] == [1, 2, 3] and len(many.rendered) == 4
    async with many.admission:
        # A place was free: nobody is stopped, and no fourth page starts.
        await asyncio.sleep(0.02)
        assert many.admission.taken == 4 and len(many.begun) == 3
        async with asyncio.timeout(5):
            async with many.admission:
                # The newest makes way; beside two people one page may still start.
                assert many.jobs._files[str(file[0]), file[1]].late == {3: 1}
    gate.set()
    await many.finish(file)
    assert sorted(many.read) == [("a", number) for number in range(1, 7)]
    assert many.states(file) == dict.fromkeys(range(1, 7), "read")
    assert not many.admission.taken


async def test_people_with_every_place_wait_for_no_page_and_an_asked_one_goes_first(
    many,
):
    file = many.add("a", 6)
    people = [await many.admission.acquire() for _ in range(3)]
    many.start()
    await many.until(lambda: many.jobs._reading)
    many.jobs.ask(*file[:2], [5])
    await many.until(lambda: any(job.number == 5 for job in many.jobs._reading))
    await asyncio.sleep(0.02)
    assert many.begun == []
    for _ in people:
        many.admission.release()
    await many.finish(file)
    # With 1 and 2, which start in the same moment.
    assert ("a", 5) in many.begun[:3] and len(many.read) == 6
    # What waited was kept: no page was rendered twice.
    assert sorted(many.rendered) == [("a", number) for number in range(1, 7)]


async def test_a_deleted_file_ends_all_its_readers(many):
    file = many.add("a", 6)

    async def delete(name, number):
        """The file goes while three of its pages are read."""
        await many.until(lambda: len(many.begun) == 3)
        if number == 1:
            many.artifacts.remove(file[0], UUID(file[2]["id"]), "files")

    many.reading = delete
    jobs = many.start()
    await many.until(lambda: len(many.read) >= 3 and not jobs._files)
    await many.until(lambda: not jobs._reading and not jobs._ready)
    assert len(many.begun) == 3 and many.states(file) == {}


async def test_a_page_core_failed_on_is_read_alone_the_next_time(many):
    file, now, beside = many.add("a", 6), [], []

    async def fail(name, number):
        """Page 2 is too slow beside others."""
        now.append(number)
        try:
            if number != 2:
                await many.until(lambda: beside)
            elif beside:
                beside.append(len(now))
            else:
                await many.until(lambda: len(now) > 1)
                beside.append(len(now))
                raise StoragePolicyError("vision_unavailable", 503)
        finally:
            now.remove(number)

    many.reading = fail
    many.start()
    await many.finish(file)
    assert many.states(file) == dict.fromkeys(range(1, 7), "read")
    assert beside[0] > 1 and beside[-1] == 1 and len(beside) == 2


async def test_one_failure_of_core_counts_once_for_all_readers(many):
    file, failed = many.add("a", 3), []

    async def fail(name, number):
        """CORE ends all three calls together."""
        if len(failed) < 3:
            failed.append(number)
            await many.until(lambda: len(failed) == 3)
            raise StoragePolicyError("vision_unavailable", 503)

    many.reading = fail
    jobs, delays = many.start(), []
    trouble = jobs._trouble

    async def noted(*arguments):
        """Note how long the worker keeps away."""
        await trouble(*arguments)
        delays.append(jobs._core_delay)

    jobs._trouble = noted
    await many.finish(file)
    assert delays == [module.CORE_SECONDS] * 3
    assert many.states(file) == dict.fromkeys((1, 2, 3), "read")


async def test_pages_of_two_peoples_files_come_each_from_its_own_file(many):
    """One open file is shared by everything that renders."""
    files = {name: many.add(name, 5) for name in ("a", "b")}
    now, most = [], []

    def slow(name, number):
        """Note how many renders run together."""
        now.append(number)
        most.append(len(now))
        time.sleep(0.005)
        now.remove(number)

    async def told(name, number):
        """The text of a page names the file it was rendered from."""
        await asyncio.sleep(0.01)
        return dict(VISION, text=f"{name} {number}")

    many.rendering, many.reading = slow, told
    many.start()
    await many.finish(*files.values())
    for name, file in files.items():
        texts = many.pages.texts(*file[:2])
        assert {n: page["text"] for n, page in texts.items()} == {
            number: f"{name} {number}" for number in range(1, 6)
        }
    assert set(most) == {1}


async def test_closing_ends_every_reader(many):
    many.add("a", 6)

    async def hang(name, number):
        """Read for ever."""
        await asyncio.sleep(30)

    many.reading = hang
    jobs = many.start()
    await many.until(lambda: len(many.begun) == 3)
    async with asyncio.timeout(10):
        await jobs.close()
    assert not jobs._reading and not many.admission.taken


async def test_a_long_file_is_looked_at_to_its_end_while_people_have_core(
    world, monkeypatch
):
    """Finding out which pages are blank takes no CORE: a turn of minutes held it back."""
    scan = world.add("a", 1)
    typed_and_scanned(monkeypatch, 60, {60}, "")
    monkeypatch.setattr(
        page_content,
        "survey",
        lambda source, pages, **options: {
            page["page_number"]: "no_text" if page["page_number"] == 60 else "blank"
            for page in pages
        },
    )
    async with world.admission:
        world.start(quiet_seconds=30)
        await asyncio.sleep(0.02)
        # Sent while the worker already waits for CORE for the page of another file.
        long = world.add("b", 60, surveyed=2, items=[])
        world.jobs.wake()
        await world.until(lambda: world.pages.record(*long[:2])["surveyed"] == 60)
        assert world.begun == [] and scan[1] != long[1]
    saved = SavedPages.of(world.artifacts, long[0], long[1])
    assert saved.blank() == [*range(3, 60)] and list(saved.items) == [60]


@pytest.mark.parametrize("lock", [True, False])
async def test_a_survey_waits_for_a_measurement_and_a_pause(world, monkeypatch, lock):
    slices, _ = typed_and_scanned(monkeypatch, 30, set())
    held = [True]
    if lock:
        monkeypatch.setattr(
            module.gpu_broker,
            "measurement_refusal",
            lambda root: "measurement_lock_held" if held[0] else None,
        )
    else:
        pause = SimpleNamespace(retry_after=600)
        world.admission.pause_gate = lambda: pause if held[0] else None
    file = world.add("a", 30, surveyed=2, items=[])
    world.start()
    await asyncio.sleep(0.05)
    assert slices == []
    held[0] = False
    await world.finish(file)
    assert world.pages.record(*file[:2])["surveyed"] == 30
