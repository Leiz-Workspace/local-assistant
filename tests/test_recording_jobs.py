"""Test the hearing of recordings with real stores and a fake FFmpeg, detector and speech model."""

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from apps.harness import recording_jobs as module
from apps.harness.recording_jobs import RecordingJobs, kept_name
from apps.harness.service import PreemptibleAdmission
from src.application.services.page_text import SavedPages
from src.infrastructure import media_prepare, speech_text
from src.infrastructure.artifact_store import (
    ArtifactStore,
    ArtifactStoreError,
    display_name,
)
from src.infrastructure.media_prepare import MediaError
from src.infrastructure.page_store import PageStore, PageStoreError
from src.infrastructure.speech_text import SpeechError

pytestmark = pytest.mark.asyncio
DIGEST = "ab" * 32


class Gpu:
    """The GPU admission: free unless told otherwise."""

    def __init__(self):
        """Lend nothing yet."""
        self.lent, self.free = [], True

    def try_image_lease(self):
        """Lend it once."""
        if not self.free or self.lent:
            return None
        self.lent.append(object())
        return self.lent[0]

    def release_image_lease(self, lease):
        """Take it back."""
        assert self.lent == [lease]
        self.lent.clear()


class World:
    """Real stores; what the programs would do is written down here and can be made to fail."""

    def __init__(self, root, monkeypatch):
        """Open the stores and replace the programs."""
        self.root = root
        self.artifacts = ArtifactStore(root / "state", free_reserve_bytes=0)
        self.pages = PageStore(root / "state-pages", "reader", reserve_bytes=0)
        self.artifacts.pages = self.pages
        self.media = root / "state-media"
        self.admission, self.gpu, self.jobs = PreemptibleAdmission(), Gpu(), None
        self.frames, self.sound, self.broken_at = [], True, None
        self.pieces = [[2, 9], [200, 212], [400, 401]]
        # Every start as (items, device, language), and what a test wants to happen.
        self.starts, self.prepared = [], 0
        self.preparing = self.finding = self.hearing = None
        monkeypatch.setattr(media_prepare, "prepare", self.prepare)
        monkeypatch.setattr(speech_text, "find_speech", self.find)
        monkeypatch.setattr(speech_text, "write_down", self.write)
        monkeypatch.setattr(speech_text, "ready", lambda paths: True)
        monkeypatch.setattr(module, "available_memory_mib", lambda: 20000)

    async def prepare(self, source, out, kind):
        """Take the sound and the frames out, as FFmpeg does."""
        assert source.read_bytes().startswith(b"original")
        self.prepared += 1
        if self.preparing:
            await self.preparing()
        frames = self.frames if kind == "video" else []
        (out / "audio.pcm").write_bytes(b"\0\0")
        if frames:
            (out / "frames").mkdir(exist_ok=True)
        for at in frames:
            (out / "frames" / f"{at}.jpg").write_bytes(b"frame")
        return dict(frames=frames, sound=self.sound, broken_at=self.broken_at)

    async def find(self, paths, sound):
        """Say where the speech is."""
        if self.finding:
            await self.finding()
        return self.pieces

    async def write(self, paths, sound, items, *, language, guess, gpu):
        """Answer item by item, as the model does."""
        assert sound.exists()
        self.starts.append(([item["n"] for item in items], gpu, language))
        if language is None:
            yield dict(language="Vietnamese")
        for item in items:
            if self.hearing:
                await self.hearing(item["n"])
            lines = [[at, f"lời {item['n']}"] for at, _ in item["pieces"]]
            yield dict(n=item["n"], lines=lines)

    def upload(self, owner, name="họp.m4a", kind="audio", seconds=420.4, digest=DIGEST):
        """Send a recording and return its row."""
        path = self.root / f"upload-{uuid4()}"
        path.write_bytes(b"original")
        found = dict(kind=kind, seconds=seconds, sound=True, picture=kind == "video")
        row = self.jobs.accept(owner, path, name, digest, found)
        assert not path.exists()
        return row

    def make(self):
        """A worker that waits for nobody."""
        self.jobs = RecordingJobs(
            self.pages,
            self.artifacts,
            self.media,
            admission=self.admission,
            gpu=self.gpu,
            voice_paths=lambda: {},
            quiet_seconds=0,
        )
        self.jobs._free_gpu = self.free_gpu
        return self.jobs

    async def free_gpu(self):
        """A GPU with room."""
        return 0, ("/dev/nvidia0",)

    def text(self, owner, row):
        """The transcript as every reader opens it."""
        opened, stream = self.artifacts.open(owner, UUID(row["id"]), "files")
        with stream:
            text = stream.read()
        assert opened["size"] == len(text)
        return text.decode()

    def states(self, owner, row):
        """The settled items of a recording."""
        texts = self.pages.texts(owner, row["sha256"])
        return {number: page["state"] for number, page in texts.items()}

    def left(self):
        """Every working file on disk."""
        return sorted(path.name for path in self.media.rglob("*") if path.is_file())

    async def until(self, condition, seconds=20):
        """Wait until something holds."""
        async with asyncio.timeout(seconds):
            while not condition():
                await asyncio.sleep(0.002)

    async def finish(self, owner, row):
        """Wait until the worker is done with a recording and its files are gone."""
        folder = self.media / str(owner) / row["sha256"]
        await self.until(
            lambda: (
                self.jobs.state(owner, row["sha256"]) == "done" and not folder.exists()
            )
        )


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    """The stores and a worker that is not started yet, with every waiting time short."""
    for name in ("HOLD_SECONDS", "LOOK_SECONDS", "GPU_LOOK_SECONDS", "FAULT_SECONDS"):
        monkeypatch.setattr(module, name, 0.01)
    for name in ("AGAIN_SECONDS", "FREE_SECONDS", "GPU_WAIT_SECONDS"):
        monkeypatch.setattr(module, name, 0.001)
    monkeypatch.setattr(module, "AGAIN_MAX_SECONDS", 0.01)
    monkeypatch.setattr(module, "FULL_SECONDS", 0.05)
    made = World(tmp_path, monkeypatch)
    made.make()
    yield made
    async with asyncio.timeout(20):
        await made.jobs.close()
    assert made.gpu.lent == []
    made.artifacts.close()
    made.pages.close()


async def test_a_recording_is_heard_and_leaves_only_its_transcript(world):
    """The kept file shows how far it is at every moment, and its original goes first."""
    owner, seen = uuid4(), []

    async def hearing(number):
        """Look at what a reader sees while the second item is being heard."""
        if number == 2:
            await world.until(lambda: world.states(owner, row) == {1: "read"})
            seen.append((world.left(), world.text(owner, row)))

    world.hearing = hearing
    row = world.upload(owner)
    assert row["name"] == "họp.m4a.txt" and row["size"] < 1024
    assert world.jobs.queued_bytes(owner) == len(b"original")
    assert "chép lời 0/7 phút" in world.text(owner, row)
    world.jobs.start()
    await world.finish(owner, row)
    files, half = seen[0]
    assert files == ["audio.pcm", "language"] and world.jobs.queued_bytes(owner) == 0
    assert "[00:02] lời 1" in half and "phút 3/7" in half and "lời 2" not in half
    whole = world.text(owner, row)
    assert "[03:20] lời 2" in whole and "[06:40] lời 3" in whole
    assert "Mới chép" not in whole and world.left() == []
    assert world.starts == [([1, 2, 3], (0, ("/dev/nvidia0",)), None)]
    # The bytes on disk are still those of the manifest.
    assert (
        world.artifacts.get(owner, UUID(row["id"]), "files")["sha256"]
        == (row["sha256"])
    )


@pytest.mark.parametrize("step", ["preparing", "finding", "hearing"])
async def test_a_restart_in_any_step_loses_only_that_step(world, step):
    """The next process goes on from what is on disk."""
    owner, reached = uuid4(), asyncio.Event()

    async def stuck(number=2):
        """Stay in the step, in the second item when hearing."""
        if number == 2:
            reached.set()
            await asyncio.Event().wait()

    setattr(world, step, stuck)
    row = world.upload(owner)
    world.jobs.start()
    await reached.wait()
    if step == "hearing":
        await world.until(lambda: world.states(owner, row) == {1: "read"})
    await world.jobs.close()
    setattr(world, step, None)
    world.starts.clear()
    world.make().start()
    await world.finish(owner, row)
    assert world.states(owner, row) == {1: "read", 2: "read", 3: "read"}
    heard, language = ([2, 3], "Vietnamese") if step == "hearing" else ([1, 2, 3], None)
    assert [(start[0], start[2]) for start in world.starts] == [(heard, language)]


@pytest.mark.parametrize("step", ["preparing", "finding", "hearing"])
async def test_a_deleted_recording_leaves_no_file(world, step):
    """Whatever the worker does at that moment."""
    owner, other = uuid4(), uuid4()

    async def delete(number=2):
        """The owner deletes the file now."""
        setattr(world, step, None)
        world.artifacts.remove(owner, UUID(row["id"]), "files")

    setattr(world, step, delete)
    row = world.upload(owner)
    world.jobs.start()
    await world.until(lambda: getattr(world, step) is None and world.left() == [])
    assert world.pages.record(owner, row["sha256"]) is None
    # The worker goes on with others.
    row = world.upload(other)
    await world.finish(other, row)
    assert "lời 3" in world.text(other, row)


@pytest.mark.parametrize("step", ["preparing", "finding", "hearing"])
async def test_a_recording_deleted_and_sent_again_is_heard_anew(world, step):
    """What was found in the deleted one does not become the items of the new one."""
    owner = uuid4()

    async def again(number=2):
        """The owner deletes the file and sends it again now."""
        setattr(world, step, None)
        world.artifacts.remove(owner, UUID(row["id"]), "files")
        rows.append(world.upload(owner))

    setattr(world, step, again)
    row, rows = world.upload(owner), []
    world.jobs.start()
    await world.until(lambda: rows)
    await world.finish(owner, rows[0])
    assert set(world.states(owner, rows[0]).values()) == {"read"}
    assert world.prepared == 2 and "lời 3" in world.text(owner, rows[0])


async def test_a_recording_that_was_cut_off_says_what_is_missing(world):
    """The missing end is not told as silence, however often it is looked at."""
    owner, other = uuid4(), uuid4()
    world.pieces, world.broken_at = [[2, 9]], 200.0
    row = world.upload(owner)
    world.jobs.start()
    await world.finish(owner, row)
    assert world.states(owner, row) == {1: "read", 2: "read", 3: "unreadable"}
    text = world.text(owner, row)
    assert "lời 1" in text and "Chưa chép được lời từ 03:20 đến hết" in text
    assert "Không nghe thấy tiếng nói từ 03" not in text
    # Shorter than one item, and a video whose frames are numbered behind it.
    world.broken_at, world.frames = 29.4, [1500]
    world.jobs.page_jobs = SimpleNamespace(wake=lambda: None, state=lambda *_: "x")
    row = world.upload(other, "clip.mp4", "video", 60)
    await world.until(lambda: len(world.states(other, row)) == 2)
    assert "Chưa chép được lời từ 00:29 đến hết" in world.text(other, row)
    items = world.pages.record(other, row["sha256"])["items"]
    assert [(item["n"], item["why"]) for item in items] == [
        *((1, "speech"), (2, "speech"), (3, "frame"))
    ]


async def test_whoever_needs_the_gpu_gets_it_at_once_and_nothing_is_lost(world):
    """The worker is gone and the lease back before give_way lets anybody in."""
    owner, reached = uuid4(), asyncio.Event()

    async def stuck(number):
        """Stay in the second item."""
        if number == 2:
            reached.set()
            await asyncio.Event().wait()

    world.hearing = stuck
    row = world.upload(owner)
    world.jobs.start()
    await reached.wait()
    assert world.jobs.state(owner, row["sha256"]) == "reading"
    async with world.jobs.give_way():
        assert world.gpu.lent == [] and world.jobs._hearing.done()
        world.hearing = None
        async with world.jobs.give_way():
            pass
        await asyncio.sleep(0.05)
        assert len(world.starts) == 1
        assert world.jobs.state(owner, row["sha256"]) == "waiting"
    await world.finish(owner, row)
    assert [start[0] for start in world.starts] == [[1, 2, 3], [2, 3]]


async def test_a_chat_delays_the_start_but_does_not_stop_it(world):
    """Nothing begins while somebody uses CORE; what runs goes on, without the slot."""
    owner, begun, going = uuid4(), asyncio.Event(), asyncio.Event()

    async def hearing(number):
        """Wait in the first item for the test."""
        begun.set()
        await going.wait()

    world.hearing = hearing
    row = world.upload(owner)
    async with world.admission:
        world.jobs.start()
        await asyncio.sleep(0.05)
        assert world.prepared == 0
    await begun.wait()
    async with asyncio.timeout(1), world.admission:
        going.set()
        await world.until(lambda: len(world.states(owner, row)) == 3)
    await world.finish(owner, row)
    assert len(world.starts) == 1


async def test_without_a_gpu_the_cpu_hears_and_without_memory_nobody(
    world, monkeypatch
):
    """A refused lease is no failure, and a machine short of memory only waits."""
    owner, memory = uuid4(), [4000]
    monkeypatch.setattr(module, "available_memory_mib", lambda: memory[0])
    world.gpu.free = False
    row = world.upload(owner)
    world.jobs.start()
    await world.until(lambda: world.pages.record(owner, row["sha256"])["items"])
    await asyncio.sleep(0.05)
    assert world.starts == []
    memory[0] = 20000
    await world.finish(owner, row)
    assert world.starts == [([1, 2, 3], None, None)]


async def test_a_piece_that_breaks_the_model_costs_only_its_item(world):
    """Two tries, then it is told as not heard; a silent stretch needs no model."""
    owner = uuid4()
    world.pieces = [[2, 9], [200, 212]]

    async def hearing(number):
        """The second item always ends the worker."""
        if number == 2:
            raise SpeechError("speech_failed", started=True)

    world.hearing = hearing
    row = world.upload(owner)
    world.jobs.start()
    await world.finish(owner, row)
    assert world.states(owner, row) == {1: "read", 2: "unreadable", 3: "read"}
    assert [start[0] for start in world.starts] == [[1, 2], [2]]
    assert "Không chép được lời từ 03:00 đến 06:00" in world.text(owner, row)
    # Sent again it is heard again, from the beginning.
    world.hearing = None
    assert world.upload(owner)["id"] == row["id"]
    await world.finish(owner, row)
    assert set(world.states(owner, row).values()) == {"read"}
    # Heard without a gap, the same file costs nothing more.
    before = world.prepared, len(world.starts)
    assert world.upload(owner)["id"] == row["id"]
    await asyncio.sleep(0.05)
    assert (world.prepared, len(world.starts)) == before and world.left() == []


async def test_a_model_that_does_not_start_is_tried_on_the_other_device(world):
    """After many tries the rest is told as not heard."""
    owner = uuid4()

    async def broken(paths, sound, items, *, language, guess, gpu):
        """End before the first answer."""
        world.starts.append(gpu)
        raise SpeechError("speech_failed")
        yield

    speech_text.write_down = broken
    row = world.upload(owner)
    world.jobs.start()
    await world.finish(owner, row)
    assert len(world.starts) == module.PASSING_ATTEMPTS
    assert [gpu is None for gpu in world.starts[:4]] == [False, True, False, True]
    assert set(world.states(owner, row).values()) == {"unreadable"}
    assert "Hãy gửi lại tệp" in world.text(owner, row)


@pytest.mark.parametrize(
    "code, tries",
    [("invalid_file_content", 2), ("media_timeout", module.PASSING_ATTEMPTS)],
)
async def test_what_cannot_be_prepared_is_closed_and_says_so(world, code, tries):
    """The original does not stay for ever, and the record is complete."""
    owner = uuid4()

    async def failing():
        """FFmpeg fails."""
        raise MediaError(code)

    world.preparing = failing
    row = world.upload(owner)
    world.jobs.start()
    await world.finish(owner, row)
    assert world.prepared == tries and world.left() == []
    assert "Chưa chép được lời từ 00:00 đến hết" in world.text(owner, row)
    assert SavedPages.of(world.artifacts, owner, row["sha256"]).complete


async def test_lost_working_files_end_as_not_heard(world):
    """Somebody cleaned the disk: nothing waits for ever, before and after the preparation."""
    first, second, reached = uuid4(), uuid4(), asyncio.Event()

    async def stuck(number):
        """Stay in the first item."""
        reached.set()
        await asyncio.Event().wait()

    world.hearing = stuck
    row = world.upload(first)
    world.jobs.start()
    await reached.wait()
    await world.jobs.close()
    other = world.make() and world.upload(second)
    module.shutil.rmtree(world.media)
    world.jobs.start()
    await world.finish(first, row)
    await world.finish(second, other)
    assert set(world.states(first, row).values()) == {"unreadable"}
    assert world.states(second, other) == {1: "unreadable"}


async def test_two_people_with_the_same_recording_share_nothing(world):
    """Each has a record, a folder and a turn of his own."""
    one, two = uuid4(), uuid4()
    rows = [world.upload(one), world.upload(one, digest="cd" * 32), world.upload(two)]
    assert rows[0]["sha256"] == rows[2]["sha256"]
    world.jobs.start()
    await world.finish(two, rows[2])
    world.artifacts.remove(two, UUID(rows[2]["id"]), "files")
    for row in rows[:2]:
        await world.finish(one, row)
        assert "lời 3" in world.text(one, row)
    with pytest.raises(ArtifactStoreError):
        world.text(two, rows[0])


async def test_a_video_waits_for_its_frames_and_is_then_indexed(world):
    """The frames are read elsewhere; the folder stays until they are settled."""
    owner, asked, indexed = uuid4(), [], []

    async def enqueue(*file):
        """Note what is indexed."""
        indexed.append(file)

    world.jobs.page_jobs = SimpleNamespace(
        wake=lambda: asked.append(1), state=lambda *_: "reading"
    )
    world.jobs.index_jobs = SimpleNamespace(enqueue=enqueue)
    world.frames = [1500, 61000]
    row = world.upload(owner, "clip.mp4", "video", 100)
    world.jobs.start()
    await world.until(lambda: world.states(owner, row) == {1: "read"})
    await asyncio.sleep(0.05)
    assert world.left() == ["1500.jpg", "61000.jpg", "audio.pcm", "language"]
    assert asked and world.jobs.state(owner, row["sha256"]) == "reading" and not indexed
    items = world.pages.record(owner, row["sha256"])["items"]
    assert [item["place"].get("at") for item in items] == [None, 1.5, 61.0]
    for number, state in ((2, "read"), (3, "unreadable")):
        page = dict(n=number, state=state, text="Biển báo")
        world.pages.save_page(owner, row["sha256"], page)
        world.jobs.wake()
    await world.until(lambda: indexed and world.left() == [])
    assert indexed == [(owner, UUID(row["id"]))]
    assert "[00:01] (hình) Biển báo" in world.text(owner, row)


async def test_a_refused_upload_leaves_nothing_behind(world, monkeypatch):
    """No text in the list of files that nobody will ever fill, and no original."""
    owner = uuid4()

    def full(*_, **__):
        """The page store has no room."""
        raise PageStoreError("storage_full")

    path = world.root / "upload"
    path.write_bytes(b"original")
    found = dict(kind="audio", seconds=60, sound=True, picture=False)
    with monkeypatch.context() as patched:
        patched.setattr(world.pages, "open_record", full)
        with pytest.raises(PageStoreError):
            world.jobs.accept(owner, path, "a.mp3", DIGEST, found)
    assert world.artifacts.list(owner, "files") == [] and world.left() == []


async def test_no_room_for_the_text_waits_and_goes_on(world, monkeypatch):
    """What was heard is heard again later; the owner is told why it stands still."""
    owner, save, full = uuid4(), world.pages.save_page, [True]

    def save_page(*arguments):
        """Refuse while there is no room."""
        if full[0]:
            raise PageStoreError("storage_full")
        return save(*arguments)

    monkeypatch.setattr(world.pages, "save_page", save_page)
    row = world.upload(owner)
    world.jobs.start()
    await world.until(lambda: world.jobs.state(owner, row["sha256"]) == "storage_full")
    assert "audio.pcm" in world.left() and world.gpu.lent == []
    full[0] = False
    await world.finish(owner, row)
    assert set(world.states(owner, row).values()) == {"read"}


async def test_silence_and_names(world):
    """A file nobody speaks in is finished without the model; a long name still fits."""
    owner = uuid4()
    world.pieces = []
    row = world.upload(owner)
    world.jobs.start()
    await world.finish(owner, row)
    assert world.starts == []
    assert "Không nghe thấy tiếng nói trong cả tệp" in world.text(owner, row)
    name = kept_name("Buổi họp " + "ệ" * 80 + ".m4a")
    assert len(name.encode()) <= 255 and name.endswith("ệ.m4a.txt")
    assert display_name(name) == (name, "txt")


async def test_small_text_files_open_as_they_are(world):
    """They need no page store; a recording without it is an error and no empty transcript."""
    owner = uuid4()
    note = world.artifacts.put(owner, b"ghi ch\xc3\xba", name="a.txt", kind="files")
    row = world.upload(owner)
    world.pages.close()
    assert world.text(owner, note) == "ghi chú"
    with pytest.raises(ArtifactStoreError) as error:
        world.text(owner, row)
    assert error.value.code == "artifact_unavailable"
