"""A chat turn shows the saved text of scanned pages and reads the pages its message needs."""

import asyncio
import json
import logging
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import (
    attachments,
    document_tools,
    gpu_broker,
    page_jobs,
    routes,
    turn_pages,
)
from apps.harness.service import PreemptibleAdmission
from src.application.services.context_files import shortened_file
from src.application.services.earlier_files import label_name, parse
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.page_store import PageStore, PageStoreError
from tests.test_agent_create_tools import agent_client, answer
from tests.test_harness_artifacts import PREFIX, bearer, principal

SECRET = "MA-SO-7781"
NOTE = "ghi chú của trình duyệt"


def vision(text, **more):
    """What the model read on one page."""
    return dict(text=text, tables=[], uncertain_regions=[], **more)


class Jobs:
    """The page worker as a turn sees it."""

    def __init__(self):
        """Note every request."""
        self.asked, self.wanted, self.refused = [], [], []

    def ask(self, owner, sha256, numbers):
        """Note the pages."""
        self.asked.append((sha256, list(numbers)))

    def want(self, owner, file_id):
        """Note the file."""
        self.wanted.append(str(file_id))
        return str(file_id) not in self.refused


class World:
    """Real stores, a fake renderer and a fake model, for one owner."""

    def __init__(self, root, monkeypatch):
        """Open both stores and replace the sandbox and the model."""
        self.owner, self.jobs = uuid4(), Jobs()
        self.store = ArtifactStore(root / "state", free_reserve_bytes=0)
        self.pages = PageStore(root / "state-pages", "reader", reserve_bytes=0)
        self.store.pages = self.pages
        self.slot = asyncio.Semaphore(1)
        self.admission = PreemptibleAdmission()
        self.reply, self.questions = {"words": "", "need": "none", "pages": []}, []
        self.service = SimpleNamespace(
            profile="core",
            admission=self.admission,
            inference=SimpleNamespace(plan=self.plan, transport=None),
        )
        state = SimpleNamespace(
            artifact_store=self.store, page_jobs=self.jobs, attachment_slot=self.slot
        )
        self.request = SimpleNamespace(app=SimpleNamespace(state=state))
        self.read, self.reading = [], None
        monkeypatch.setattr(document_tools, "open_verified_source", self.open)
        monkeypatch.setattr(turn_pages, "prepare_page", self.render)
        monkeypatch.setattr(turn_pages, "picture_page", self.picture)
        monkeypatch.setattr(attachments, "read_page", self.read_page)

    async def plan(self, messages, *, schema, **options):
        """Answer the closed question."""
        self.questions.append((messages[0]["content"], schema))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return json.dumps(self.reply), {}

    def open(self, store, owner, kind, row, suffix, reading=False):
        """Open the kept bytes without the verifier's sandbox."""
        assert reading is True and self.slot.locked()
        return store.open(owner, UUID(row["id"]), kind)[1]

    def render(self, source, suffix, number, mode, max_bytes):
        """Give back something that names the page."""
        assert (suffix, mode) == ("pdf", "vlm") and self.slot.locked()
        return source.read().decode(), number

    def picture(self, source, suffix, number, *, max_file_bytes):
        """The same for a picture of an Office file."""
        return source.read().decode(), number

    async def read_page(self, service, page, describing):
        """Note the page, let the test act, and answer."""
        assert service is self.service
        # Beside several readers another page may be rendered now.
        assert self.admission.places > 1 or not self.slot.locked()
        found = await self.reading(*page) if self.reading else None
        self.read.append(page)
        return found or vision(f"Chữ của {page[0]} trang {page[1]}")

    def keep(self, name="a", total=40, items=None, saved=(), native=(), owner=None):
        """Keep a file whose content is its name and open its record; return the manifest."""
        name = name if "." in name else f"{name}.pdf"
        owner = owner or self.owner
        row = self.store.put(owner, name.encode(), name=name, kind="files")
        kind = name.rsplit(".", 1)[-1]
        if items is None:
            items = [dict(n=n, why="no_text") for n in range(1, total + 1)]
        self.pages.open_record(
            owner, row["sha256"], kind, total, total, items, list(native)
        )
        for number in saved:
            self.save(row, number, f"Đã lưu trang {number}", owner)
        return row

    def save(self, row, number, text, owner=None):
        """Save one page as the worker does."""
        self.pages.save_page(
            owner or self.owner, row["sha256"], dict(n=number, state="read", text=text)
        )

    async def refresh(self, body):
        """The request with the present text."""
        return await turn_pages.refresh(self.request, self.owner, body)

    async def turn(self, body):
        """Run the reading of one turn as a route does; (body, statuses)."""
        reading = turn_pages.AskedPages(self.request, self.owner, self.service, body)
        async with self.admission.held(self.owner):
            frames = [frame async for frame in reading.frames()]
        assert not self.slot.locked()
        told = [json.loads(x.decode().split("data: ")[1]) for x in frames]
        self.note, self.searched = reading.note, reading.searched
        return reading.body, told


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Yield the stores and the fakes."""
    made = World(tmp_path, monkeypatch)
    yield made
    made.store.close()
    made.pages.close()


def sent(row, content=NOTE, **more):
    """One file as the browser sends it."""
    return dict(name=row["name"], content=content, file_id=row["id"], **more)


def chat(text="Tóm tắt giúp tôi", files=(), earlier=()):
    """A request with files of this message and of earlier ones."""
    return routes.ChatInput(
        messages=[
            {"role": "user", "content": "Xem tệp này"},
            {"role": "assistant", "content": "Đã xem."},
            {"role": "user", "content": text},
        ],
        attachments=list(files),
        earlier_files=list(earlier),
    )


def named(*pages, need="named", **unit):
    """The answer that names (file, page) pairs, all with the same unit if one is given."""
    return {
        "words": "các trang này",
        "need": need,
        "pages": [{"file": f, "first": p, "last": p, **unit} for f, p in pages],
    }


def checked(body):
    """The request passes the limits of the route when it is read again."""
    return routes.ChatInput.model_validate(body.model_dump())


def turn_of(body):
    """All evidence of a turn as text."""
    return b"\n".join(routes.turn_evidence(body)).decode()


# --- refresh ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_saved_pages_replace_the_text_of_new_and_earlier_files(world):
    """The request the route got stays as it was, and what the host marked stays marked."""
    first, second = world.keep("a", saved=[1, 2]), world.keep("b", saved=[3])
    body = chat(files=[sent(first)], earlier=[sent(second, told=True)])
    body.earlier_files[0]._sent_again = True
    seen = await world.refresh(body)
    assert "Đã lưu trang 2" in seen.attachments[0].content
    assert "3–40" in seen.attachments[0].content and not seen.attachments[0].cut
    assert "Đã lưu trang 3" in seen.earlier_files[0].content
    assert seen.earlier_files[0].told and seen.earlier_files[0]._sent_again
    assert body.attachments[0].content == body.earlier_files[0].content == NOTE
    checked(seen)
    # Nothing is new the second time.
    assert await world.refresh(seen) is seen
    assert world.jobs.wanted == []


@pytest.mark.asyncio
async def test_files_the_store_cannot_tell_more_of_keep_their_text(world):
    """An unexamined file is handed to the worker; a foreign, lost or plain one is not."""
    old = world.store.put(world.owner, b"old", name="cu.pdf", kind="files")
    text = world.store.put(world.owner, b"text", name="a.txt", kind="files")
    typed = world.keep("typed", items=[], native=[[1, None, ["chữ"]]])
    foreign = world.keep("theirs", saved=[1], owner=uuid4())
    lost = dict(name="mat.pdf", id=str(uuid4()))
    rows = (old, text, typed, foreign, lost)
    body = chat(files=[sent(row) for row in rows], earlier=[sent(old), sent(foreign)])
    body.attachments.append(routes.ChatAttachment(name="x.pdf", content="không có id"))
    assert await world.refresh(body) is body
    assert set(world.jobs.wanted) == {old["id"]}


@pytest.mark.asyncio
async def test_without_a_page_store_or_with_damaged_data_nothing_changes(
    world, monkeypatch, caplog
):
    """A fault of the page data never costs the turn."""
    items = [dict(n=1, why="picture", place=None)]
    row = world.keep("a.docx", total=1, items=items, saved=[1])
    body = chat(files=[sent(row)])
    folder = world.pages.folder

    monkeypatch.setattr(world.pages, "native", lambda owner, sha256: None)
    assert await world.refresh(body) is body
    monkeypatch.setattr(world.pages, "native", lambda owner, sha256: [[1, None, 5]])
    assert await world.refresh(body) is body
    assert "turn_pages_refresh_failed error=TypeError" in caplog.text
    assert folder is not None
    world.store.pages = None
    assert await world.refresh(body) is body
    assert await turn_pages.refresh(None, world.owner, body) is body


@pytest.mark.asyncio
async def test_a_scan_with_damaged_typed_text_still_shows_what_was_read(
    world, monkeypatch
):
    """The typed page is named; before anything was read the text of the client says more."""
    items = [dict(n=n, why="no_text") for n in (2, 3)]
    row = world.keep("a", total=3, items=items, native=[[1, None, ["Mở đầu"]]])
    monkeypatch.setattr(world.pages, "native", lambda owner, sha256: None)
    body = chat(files=[sent(row)])
    assert await world.refresh(body) is body
    world.save(row, 2, "Số 766/CV")
    (item,) = (await world.refresh(body)).attachments
    assert "Số 766/CV" in item.content and "trang PDF 1. Đọc tiếp" in item.content

    def fail(owner, sha256):
        """The disk does not answer."""
        raise PageStoreError("page_store_unavailable")

    monkeypatch.setattr(world.pages, "native", fail)
    assert await world.refresh(body) is body


@pytest.mark.asyncio
async def test_a_text_from_before_gives_no_old_limit_as_the_reason(world):
    """The worker has just been told of the file, so its scans are on their way."""
    row = world.store.put(world.owner, b"old", name="cu.pdf", kind="files")
    lines = "PDF (40 trang).\nTrang quét chưa đọc ({}): 5–40."
    quoted = "Trang quét chưa đọc (vượt giới hạn 4 trang quét mỗi tệp): 9."
    old = lines.format("vượt giới hạn 4 trang quét mỗi tệp") + "\n\n" + quoted
    new = lines.format("đang được đọc dần ở nền") + "\n\n" + quoted
    scan = world.keep("b", saved=[1])
    for more in ([], [sent(scan)]):
        body = chat(files=[sent(row, old), *more], earlier=[sent(row, old)])
        seen = await world.refresh(body)
        assert seen.attachments[0].content == seen.earlier_files[0].content == new
        assert body.attachments[0].content == old and len(new) <= len(old)
        assert await world.refresh(seen) is seen
    # Nobody reads a file that is no longer kept.
    lost = chat(files=[dict(name="cu.pdf", content=old, file_id=str(uuid4()))])
    assert await world.refresh(lost) is lost


@pytest.mark.asyncio
async def test_ten_files_share_the_limit_of_all_attachments(world):
    """Short files stay whole, the long ones get the same, and typed files lose nothing."""
    rows = []
    for index in range(9):
        rows.append(world.keep(f"f{index}", total=3))
        for number in (1, 2, 3):
            text = "ngắn" if index == 8 else f"{index}{number} " + "dài " * 12000
            world.save(rows[-1], number, text)
    plain = dict(name="a.txt", content="x" * 60000)
    seen = await world.refresh(chat(files=[*map(sent, rows), plain]))
    sizes = [turn_pages.size_of(item) for item in seen.attachments]
    assert sizes[9] == 60000 + len("Attached file: a.txt\n\n")
    assert sum(sizes) <= routes.ATTACHMENTS_TOTAL_BYTES and max(sizes) <= 65536
    assert not seen.attachments[8].cut and all(x.cut for x in seen.attachments[:8])
    assert max(sizes[:8]) - min(sizes[:8]) < 64 and min(sizes[:8]) > 12000
    checked(seen)
    assert await world.refresh(seen) is seen


@pytest.mark.asyncio
async def test_one_long_file_stays_within_the_limit_of_a_file(world):
    """What does not fit is told, and the file counts as cut."""
    row = world.keep("a", total=3)
    for number in (1, 2, 3):
        world.save(row, number, "dài " * 12000)
    (item,) = (await world.refresh(chat(files=[sent(row)]))).attachments
    assert 60000 < turn_pages.size_of(item) <= 65536
    assert item.cut and "không đủ chỗ" in item.content


@pytest.mark.asyncio
async def test_full_files_make_room_for_a_scan_that_was_only_a_note(world):
    """Else its pages would be read and then not be shown; the cut files say that they are."""
    row = world.keep("a")
    world.save(row, 1, "dài " * 2000)
    full = [dict(name=f"{n}.txt", content="x" * 65500) for n in "abc"]
    full[2]["content"] = "x" * 65000
    body = chat(files=[*full, sent(row)])
    seen = await world.refresh(body)
    assert seen.attachments[3].content.count("dài") == 2000
    assert [item.cut for item in seen.attachments] == [True, True, True, False]
    assert all(len(item.content) > 60000 for item in seen.attachments[:3])
    assert not body.attachments[0].cut and len(body.attachments[0].content) == 65500
    checked(seen)
    assert await world.refresh(seen) is seen


@pytest.mark.asyncio
async def test_earlier_files_share_their_one_limit_newest_first(world):
    """The short file and the newest stay whole, the next is cut, the last keeps its name."""
    rows = [world.keep(name) for name in ("moi", "ngan", "cu", "cu-hon")]
    for row, words in zip(rows, (4000, 1, 9000, 9000)):
        world.save(row, 1, "từ " * words)
    body = chat(earlier=map(sent, rows))
    seen = await world.refresh(body)
    sizes = [turn_pages.size_of(item) for item in seen.earlier_files]
    assert sum(sizes) <= routes.EARLIER_FILES_BYTES
    assert [item.cut for item in seen.earlier_files] == [False, False, True, True]
    assert sizes[0] > 20000 and "từ" in seen.earlier_files[1].content
    assert 9000 < sizes[2] < 13000 and seen.earlier_files[3].content == ""
    checked(seen)
    (block,) = routes.turn_evidence(seen)
    assert [label_name(part.label) for part in parse(block)] == [
        r["name"] for r in rows
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("newest", ["typed", "scan"])
@pytest.mark.parametrize("page,frames", [(31, 2), (19, 0), (None, 8)])
async def test_a_long_earlier_file_leaves_room_for_the_pages_of_the_turn(
    world, newest, page, frames
):
    """The browser gave the long file all the room beside the note of the scan.

    The page is read now, or was read before, or the scan gives its first four.
    """
    row = world.keep("quet")
    for number in range(1, 21) if page else ():
        world.save(row, number, f"Trang số {number} " + "từ " * 1200)

    async def reading(name, number):
        """A full page of text."""
        return vision(f"Trang số {number} " + "từ " * 1200)

    world.reading = reading
    long = dict(name="dai.txt", content="Dòng chữ.\n" * 2480, cut=True)
    files = [long, sent(row)] if newest == "typed" else [sent(row), long]
    place = files.index(long)
    world.reply = named((2 - place, page)) if page else named(need="whole")
    seen, told = await world.turn(chat("Bản quét nói gì?", earlier=files))
    scan, other = seen.earlier_files[1 - place], seen.earlier_files[place]
    assert len(told) == frames and f"Trang số {page or 1} " in scan.content
    assert turn_pages.size_of(scan) > 12000
    assert other.cut and len(other.content.encode()) > 12000
    assert sum(map(turn_pages.size_of, seen.earlier_files)) <= 32768
    checked(seen)


@pytest.mark.asyncio
async def test_the_pages_of_the_turn_take_the_room_others_leave(world):
    """Half of the room is the least they get, not the most."""
    row = world.keep("quet")
    for number in range(1, 21):
        world.save(row, number, "từ " * 1200)
    world.reply = named((2, 31))
    short = dict(name="ngan.txt", content="Ngắn")
    seen, _ = await world.turn(chat("Trang 31?", earlier=[short, sent(row)]))
    assert turn_pages.size_of(seen.earlier_files[1]) > 24000
    assert seen.earlier_files[0].content == "Ngắn"


@pytest.mark.asyncio
async def test_a_long_edited_copy_leaves_room_for_the_page_asked_for(world):
    """What counts is the text of the copy, which the model reads, not that of the original."""
    row = world.keep("quet")
    for number in range(1, 21):
        world.save(row, number, "từ " * 1200)
    copied = dict(name="a.docx", content="Bản gốc", file_id=str(uuid4()))
    body = chat("Trang 31 nói gì?", earlier=[copied, sent(row)])
    body.earlier_files[0]._edited = ("a - bản sửa.docx", uuid4())
    body.earlier_files[0]._copy = ("Bản đã sửa\n" * 4000, False)
    world.reply = named((2, 31))
    seen, _ = await world.turn(body)
    text = turn_of(seen)
    assert "quet.pdf trang 31" in text and text.count("Bản đã sửa") > 500
    assert "Bản gốc" not in text and len(text.encode()) < 36000
    assert body.earlier_files[0]._copy[1] is False


@pytest.mark.asyncio
async def test_turns_that_read_no_earlier_file_leave_them(world):
    """A song and a thank-you do not touch the files of earlier messages."""
    row = world.keep("a", saved=[1])
    for text in ("/music nhạc vui", "Cảm ơn bạn"):
        body = chat(text, earlier=[sent(row)])
        assert await world.refresh(body) is body


@pytest.mark.asyncio
async def test_the_edited_copy_wins_over_the_original(world):
    """Neither the refresh nor the reading brings the text from before the edit back."""
    items = [dict(n=1, why="picture", place=None)]
    native = [[1, None, ["Bản gốc"]]]
    row = world.keep("a.docx", total=1, items=items, native=native)
    body = chat("Hình 1 có gì?", earlier=[sent(row)])
    body.earlier_files[0]._edited = ("a - bản sửa.docx", uuid4())
    body.earlier_files[0]._copy = ("Bản đã sửa", False)
    world.reply = named((1, 1))
    assert await world.refresh(body) is body
    seen, told = await world.turn(body)
    assert seen is body and told == [] and world.questions == []
    assert "Bản đã sửa" in turn_of(seen) and "Bản gốc" not in turn_of(seen)
    # A copy that could not be read leaves the original with its note.
    body.earlier_files[0]._copy = None
    seen = await world.refresh(body)
    assert "Bản gốc" in turn_of(seen) and "newer edited copy" in turn_of(seen)


@pytest.mark.asyncio
async def test_a_computed_line_never_pushes_the_new_text_out(world, monkeypatch):
    """Whether it has room is decided on the text the model gets, not on what the client sent."""
    line = "[Aevra tính từ " + "x" * 3000 + "]"
    monkeypatch.setattr(routes, "kept_table_facts", lambda *args: (line, None, []))
    items = [dict(n=1, why="picture", place={"sheet": "Chi"})]
    native = [[1, "Chi", ["A" * 63000]]]
    row = world.keep("a.xlsx", total=1, items=items, native=native)
    world.save(row, 1, "Hóa đơn")
    body = chat(files=[sent(row)])
    (item,) = (await routes.ready_files(world.request, world.owner, body)).attachments
    assert "Hóa đơn" in item.content and not item.cut and item._sums == ""


@pytest.mark.asyncio
async def test_ready_files_refreshes_before_the_tables_are_summed(world):
    """The computed line of a workbook stands above the new text and still fits."""
    items = [dict(n=1, why="picture", place={"sheet": "Chi"})]
    row = world.keep("a.xlsx", total=1, items=items, native=[[1, "Chi", ["A1: 5"]]])
    world.save(row, 1, "Hóa đơn")
    body = chat(files=[sent(row)])
    seen = await routes.ready_files(world.request, world.owner, body)
    assert seen is not body and "Hóa đơn" in seen.attachments[0].content
    seen.attachments[0]._sums = "[Aevra tính từ " + "x" * 3000 + "]"
    world.pages.forget(world.owner, row["sha256"])
    world.pages.open_record(
        world.owner, row["sha256"], "xlsx", 1, 1, items, [[1, "Chi", ["A" * 70000]]]
    )
    seen = await world.refresh(seen)
    assert seen.attachments[0].cut
    assert turn_pages.size_of(seen.attachments[0]) <= routes.ATTACHMENT_BYTES


# --- which pages ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_named_page_is_read_saved_and_put_first(world, caplog):
    """The question holds counts and numbers and nothing of what was read."""
    caplog.set_level(logging.INFO)
    row = world.keep("bí mật", saved=[1, 2])
    world.save(row, 3, SECRET)
    body = await world.refresh(chat("Trang 31 nói gì?", files=[sent(row)]))
    world.reply = named((1, 31), (1, 2))
    seen, told = await world.turn(body)
    assert told == [{"state": "reading_page", "page": 31}, {"state": "read_page"}]
    content = seen.attachments[0].content
    assert content.index("trang 31") < content.index("Đã lưu trang 2")
    assert content.index("Đã lưu trang 2") < content.index("Đã lưu trang 1")
    assert set(world.pages.texts(world.owner, row["sha256"])) == {1, 2, 3, 31}
    assert world.jobs.asked == []
    ((question, schema),) = world.questions
    assert '"pages": 40' in question
    assert SECRET not in question and "Đã lưu" not in question and NOTE not in question
    assert schema["properties"]["pages"]["maxItems"] == 16
    assert "need=named named=1 read=1 left=0" in caplog.text
    for hidden in (SECRET, "bí mật", "Trang 31", row["sha256"]):
        assert hidden not in caplog.text


@pytest.mark.asyncio
async def test_the_asked_page_survives_a_later_cut(world):
    """The composer cuts a file from its end."""
    row = world.keep("a", total=40)
    for number in range(1, 20):
        world.save(row, number, "dài " * 1000)
    world.reply = named((1, 31))
    seen, _ = await world.turn(chat(files=[sent(row)]))
    (raw,) = routes.turn_evidence(seen)
    assert b"trang 31" in shortened_file(raw, raw, 4000)


@pytest.mark.asyncio
async def test_at_most_four_pages_are_read_for_the_whole_turn(world):
    """The rest of the named pages goes to the worker, by file."""
    first, second = world.keep("a", saved=[1]), world.keep("b", saved=[1])
    world.reply = named((1, 9), (2, 8), (1, 7), (2, 6), (1, 5), (2, 4), (2, 3))
    body = chat(files=[sent(first)], earlier=[sent(second)])
    seen, told = await world.turn(body)
    assert [x["page"] for x in told if "page" in x] == [9, 8, 7, 6]
    assert world.jobs.asked == [(first["sha256"], [5]), (second["sha256"], [4, 3])]
    assert "trang 6" in seen.earlier_files[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [RuntimeError(SECRET), named(need="whole")])
async def test_files_with_nothing_read_give_their_first_pages_in_turn(world, reply):
    """Also when the question failed. One scan attached twice is read once and shown twice."""
    first = world.keep("a", total=9)
    again = world.store.put(world.owner, b"a.pdf", name="a (1).pdf", kind="files")
    second, known = world.keep("b", total=1), world.keep("c", saved=[1])
    world.reply = reply
    rows = (first, again, second, known)
    seen, _ = await world.turn(chat(files=map(sent, rows)))
    assert world.read == [("a.pdf", 1), ("b.pdf", 1), ("a.pdf", 2), ("a.pdf", 3)]
    assert all("a.pdf trang 3" in item.content for item in seen.attachments[:2])


@pytest.mark.asyncio
async def test_a_message_about_something_else_does_not_wait_for_earlier_files(world):
    """A new attachment is read all the same."""
    row = world.keep("a", total=1)
    body = chat("1 dặm là bao nhiêu km?", earlier=[sent(row)])
    seen, told = await world.turn(body)
    assert seen is body and told == [] and len(world.questions) == 1
    seen, told = await world.turn(chat("Đây nhé", files=[sent(row)]))
    assert len(told) == 2 and "trang 1" in seen.attachments[0].content


@pytest.mark.asyncio
async def test_a_question_on_the_whole_file_reads_nothing_more(world):
    """Its text says how much is missing."""
    row = world.keep("a", saved=[1])
    world.reply = named(need="whole")
    body = await world.refresh(chat(files=[sent(row)]))
    seen, told = await world.turn(body)
    assert seen is body and told == [] and "2–40" in body.attachments[0].content


@pytest.mark.asyncio
async def test_a_follow_up_names_a_page_of_an_earlier_file(world):
    """Without any attachment on the message."""
    text, row = dict(name="a.txt", content="x"), world.keep("b", saved=[1])
    world.reply = named((2, 40))
    seen, _ = await world.turn(chat("Trang cuối?", earlier=[text, sent(row)]))
    assert world.read == [("b.pdf", 40)]
    assert "trang 40" in seen.earlier_files[1].content
    assert '"1": {"name": "a.txt"}' in world.questions[0][0]


@pytest.mark.asyncio
async def test_pictures_are_named_by_slide_or_number(world):
    """Words of a file do not wait for its pictures; a file of pictures alone does."""
    places = [dict(n=n, why="picture", place={"slide": s}) for n, s in ((1, 2), (2, 5))]
    deck = world.keep(
        "a.pptx", total=2, items=places, native=[[n, "", ["chữ"]] for n in range(1, 6)]
    )
    world.reply = named(need="whole")
    _, told = await world.turn(chat(files=[sent(deck)]))
    assert told == []
    assert '"slides_with_pictures": "2, 5"' in world.questions[0][0]
    world.reply = named((1, 5), unit="slide")
    seen, told = await world.turn(chat(files=[sent(deck)]))
    assert world.read == [("a.pptx", 2)]
    assert told[0] == {"state": "reading_page", "page": 2, "unit": "picture"}
    assert "a.pptx trang 2" in seen.attachments[0].content
    bare = world.keep(
        "b.docx", total=1, items=[dict(n=1, why="picture")], native=[[1, None, [""]]]
    )
    world.reply = named(need="whole")
    seen, _ = await world.turn(chat(files=[sent(bare)]))
    assert "b.docx trang 1" in seen.attachments[0].content


@pytest.mark.asyncio
async def test_pictures_read_at_once_stand_in_their_own_order(world):
    """Not in the one CORE ended them in: a turn that runs again needs the same text."""
    later = asyncio.Event()

    async def reading(name, number):
        if number == 2:
            later.set()
        else:
            await later.wait()

    world.reading = reading
    world.admission.places = 4
    row = world.keep(
        "c.docx",
        total=2,
        items=[dict(n=n, why="picture") for n in (1, 2)],
        native=[[1, None, [""]]],
    )
    world.reply = named(need="whole")
    seen, _ = await world.turn(chat(files=[sent(row)]))
    assert [number for _, number in world.read] == [2, 1]
    text = seen.attachments[0].content
    assert 0 < text.index("c.docx trang 1") < text.index("c.docx trang 2")


def pictures(*places):
    """The items of a record with one picture at each of these places."""
    return [dict(n=n, why="picture", place=at) for n, at in enumerate(places, 1)]


@pytest.mark.asyncio
async def test_a_picture_is_named_by_its_own_number_its_slide_or_its_sheet(world):
    """The question tells the two apart, and an answer means what it says."""
    slides = pictures(*({"slide": slide} for slide in (2, 2, 7, 9)))
    native = [[n, "", [f"Ý {n}"]] for n in range(1, 11)]
    deck = world.keep("a.pptx", total=4, items=slides, native=native)
    sheets = ("Tháng 1", "Tháng 2", "Tháng 3")
    book = world.keep(
        "b.xlsx",
        total=2,
        items=pictures({"sheet": "Tháng 1"}, {"sheet": "Tháng 3"}),
        native=[[n, name, ["A1: 5"]] for n, name in enumerate(sheets, 1)],
    )
    body = chat("Đọc hình 3", files=[sent(deck), sent(book)])
    for unit, page, read in (
        ("picture", (1, 3), [("a.pptx", 3)]),
        ("slide", (1, 2), [("a.pptx", 1), ("a.pptx", 2)]),
        ("sheet", (2, 3), [("b.xlsx", 2)]),
        ("sheet", (2, 2), []),
        ("sheet", (2, 9), []),
        ("picture", (2, 1), [("b.xlsx", 1)]),
    ):
        world.read.clear()
        world.reply = named(page, unit=unit)
        await world.turn(body)
        assert world.read == read, unit
    question, schema = world.questions[0]
    assert '"pictures": 4, "slides": 10, "slides_with_pictures": "2, 7, 9"' in question
    assert '"sheets_with_pictures": {"1": "Tháng 1", "3": "Tháng 3"}' in question
    row = schema["properties"]["pages"]["items"]
    assert row["properties"]["unit"]["enum"] == ["picture", "slide", "sheet"]
    assert (
        row["required"] == ["file", "unit", "first", "last"] and "Ý 1" not in question
    )


@pytest.mark.asyncio
async def test_files_with_one_way_to_count_are_asked_about_without_a_unit(world):
    """Every such turn waits for this question, and its data has a bound."""
    word = world.keep(
        "b.docx", total=1, items=pictures(None), native=[[1, None, ["a"]]]
    )
    await world.turn(chat(files=[sent(world.keep("a")), sent(word)]))
    names = [f"{n} " + "tên " * 50 for n in range(100)]
    book = world.keep(
        "c.xlsx",
        total=100,
        items=pictures(*({"sheet": name} for name in names)),
        native=[[n, name, ["A1: 5"]] for n, name in enumerate(names, 1)],
    )
    await world.turn(chat(files=[sent(book)]))
    (first, schema), (second, _) = world.questions
    assert "unit" not in schema["properties"]["pages"]["items"]["properties"]
    assert "\nunit: " not in first and "\nunit: " in second
    assert len(second) - len(first) < 3000


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["files", "earlier"])
@pytest.mark.parametrize(
    "name,places,unit,page",
    [
        ("a.docx", [None] * 5, {}, 2),
        ("a.pptx", [{"slide": n * 12} for n in range(1, 6)], {"unit": "slide"}, 60),
        (
            "a.xlsx",
            [{"sheet": f"S{n * 12}"} for n in range(1, 6)],
            {"unit": "sheet"},
            60,
        ),
    ],
)
async def test_a_picture_the_user_waited_for_is_in_a_text_that_is_cut(
    world, where, name, places, unit, page
):
    """Also when it was read before: the text of a long file ends before its place."""
    lines = ["Dòng chữ gõ của báo cáo dài. " * 5] * 12
    native = [[n, f"S{n}", lines] for n in range(1, 61)]
    if name == "a.docx":
        native = [[1, None, lines * 60]]
    row = world.keep(name, total=5, items=pictures(*places), native=native)
    picture = 2 if name == "a.docx" else 5
    world.reply = named((1, page), **unit)
    body = chat("Hình đó nói gì?", **{where: [sent(row)]})
    for read in ([(name, picture)], []):
        world.read.clear()
        seen, _ = await world.turn(await world.refresh(body))
        assert world.read == read
        (item,) = seen.attachments or seen.earlier_files
        assert item.cut and f"{name} trang {picture}" in item.content
        checked(seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["files", "earlier"])
async def test_a_page_named_after_all_were_read_still_comes_first(world, where):
    """The finished file must not answer worse than the half-read one."""
    row = world.keep("a")
    for number in range(1, 41):
        world.save(row, number, f"Trang số {number} " + "từ " * 1200)
    world.reply = named((1, 35))
    body = await world.refresh(chat("Trang 35 nói gì?", **{where: [sent(row)]}))
    assert "Trang số 35 " not in turn_of(body)
    seen, told = await world.turn(body)
    text = turn_of(seen)
    assert told == [] and text.index("Trang số 35 ") < text.index("Trang số 1 ")
    assert "unread_" not in world.questions[0][0]
    assert world.note == "" and world.jobs.asked == []


@pytest.mark.asyncio
async def test_a_cut_word_file_without_a_read_picture_is_asked_about_its_text(world):
    """No picture could come first, but the words behind the start can (ADR-256)."""
    row = world.keep(
        "a.docx", total=1, items=pictures(None), native=[[1, None, ["dài " * 20000]]]
    )
    page = dict(n=1, state="unreadable", code="picture_unreadable")
    world.pages.save_page(world.owner, row["sha256"], page)
    body = await world.refresh(chat(files=[sent(row)]))
    assert body.attachments[0].cut
    assert (await world.turn(body))[0] is body
    assert len(world.questions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pages",
    [
        None,
        "31",
        [31, None, {}],
        [{"file": 2, "first": 3, "last": 3}, {"file": 1, "first": 99, "last": 99}],
        [{"file": True, "first": 3, "last": 3}, {"file": 1, "first": "3", "last": 3}],
    ],
)
async def test_an_answer_that_names_nothing_real_reads_nothing(world, pages):
    """The schema is asked for; what comes back is checked."""
    row = world.keep("a", saved=[1])
    world.reply = {"need": "named", "pages": pages}
    _, told = await world.turn(chat(files=[sent(row)]))
    assert told == [] and world.jobs.asked == []


@pytest.mark.asyncio
async def test_turns_that_need_no_page_ask_nothing(world):
    """All read, thanks, and a profile that reads no pictures."""
    done, row = world.keep("a", total=1, saved=[1]), world.keep("b")
    for body in (chat(files=[sent(done)]), chat("Cảm ơn", files=[sent(row)]), chat()):
        seen, told = await world.turn(body)
        assert seen is body and told == []
    world.service.profile = "unrestricted-text"
    await world.turn(chat(files=[sent(row)]))
    world.service.profile = "core"
    world.store.pages = None
    await world.turn(chat(files=[sent(row)]))
    assert world.questions == [] and world.read == []


# --- bounds and faults ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_page_running_at_the_bound_goes_to_the_worker(world, monkeypatch):
    """What was finished before is kept and shown."""
    monkeypatch.setattr(turn_pages, "TURN_SECONDS", 0.3)
    row = world.keep("a", saved=[1])
    world.reply = named((1, 5), (1, 6), (1, 7))

    async def reading(name, number):
        """The second page takes too long."""
        await asyncio.sleep(9 if number == 6 else 0)

    world.reading = reading
    async with asyncio.timeout(5):
        seen, told = await world.turn(chat(files=[sent(row)]))
    assert [x.get("page") for x in told] == [5, None, 6, None]
    assert world.jobs.asked == [(row["sha256"], [6, 7])]
    assert set(world.pages.texts(world.owner, row["sha256"])) == {1, 5}
    assert "trang 5" in seen.attachments[0].content


@pytest.mark.asyncio
async def test_a_busy_extraction_slot_is_waited_for_once(world, monkeypatch):
    """An upload may hold it until this turn gives CORE back, so nothing may hang."""
    monkeypatch.setattr(turn_pages, "RENDER_WAIT_SECONDS", 0.05)
    row = world.keep("a", saved=[1])
    world.reply = named((1, 5), (1, 6))
    body = await world.refresh(chat(files=[sent(row)]))
    loop = asyncio.get_running_loop()
    reading = turn_pages.AskedPages(world.request, world.owner, world.service, body)
    async with world.admission, world.slot:
        started = loop.time()
        frames = [frame async for frame in reading.frames()]
        assert loop.time() - started < 1
    assert len(frames) == 2 and world.read == []
    assert world.jobs.asked == [(row["sha256"], [5, 6])]
    assert "2–40" in reading.body.attachments[0].content


@pytest.mark.asyncio
async def test_pages_are_read_together_while_places_are_free(world):
    world.admission = world.service.admission = PreemptibleAdmission(4)
    row = world.keep("a", saved=[1])
    world.reply = named((1, 9), (1, 6), (1, 7), (1, 8))
    now, most = [], []

    async def reading(name, number):
        """Page 6 takes longest."""
        now.append(number)
        most.append((len(now), world.admission.taken))
        await asyncio.sleep(0.3 if number == 6 else 0.05)
        now.remove(number)

    world.reading = reading
    seen, told = await world.turn(chat(files=[sent(row)]))
    # The turn's own place and two more; the fourth page takes the first that is free.
    assert max(most) == (3, 3) and not world.admission.taken
    assert told[0] == {"state": "reading_page", "page": 6, "pages": [6, 7, 9]}
    assert any(8 in frame.get("pages", [frame.get("page")]) for frame in told[1:])
    assert [frame["state"] for frame in told].index("read_page") == len(told) - 1
    assert set(world.pages.texts(world.owner, row["sha256"])) == {1, 6, 7, 8, 9}
    assert world.jobs.asked == [] and "trang 9" in seen.attachments[0].content


@pytest.mark.asyncio
async def test_a_turn_beside_others_reads_page_after_page(world):
    """One place is left, and that stays open for the next person."""
    world.admission = world.service.admission = PreemptibleAdmission(4)
    for _ in range(2):
        await world.admission.acquire(uuid4())
    row = world.keep("a", saved=[1])
    world.reply = named((1, 5), (1, 6))
    _, told = await world.turn(chat(files=[sent(row)]))
    assert [x.get("page") for x in told] == [5, None, 6, None]
    assert world.admission.taken == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["stop", "time", "fault"])
async def test_every_extra_place_comes_back(world, monkeypatch, end):
    world.admission = world.service.admission = PreemptibleAdmission(4)
    row, begun = world.keep("a", saved=[1]), asyncio.Event()
    world.reply = named((1, 5), (1, 6), (1, 7), (1, 8))

    async def reading(name, number):
        """Only page 5 comes through."""
        if number == 7 and end == "fault":
            raise StoragePolicyError("vision_unavailable", 503)
        if number != 5:
            begun.set()
            await asyncio.sleep(0.2 if end == "fault" else 9)

    world.reading = reading
    if end == "time":
        monkeypatch.setattr(turn_pages, "TURN_SECONDS", 0.5)
    task = asyncio.create_task(world.turn(chat(files=[sent(row)])))
    if end == "stop":
        await begun.wait()
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        async with asyncio.timeout(5):
            await task
    # After a fault of CORE no new page starts, and what runs may end.
    read = {1, 5, 6} if end == "fault" else {1, 5}
    assert set(world.pages.texts(world.owner, row["sha256"])) >= {1, 5}
    if end != "fault":
        assert set(world.pages.texts(world.owner, row["sha256"])) == read
    ((digest, left),) = world.jobs.asked
    assert digest == row["sha256"] and {7} <= set(left) <= {6, 7, 8}
    assert not world.admission.taken and not world.slot.locked()


@pytest.mark.asyncio
async def test_a_stop_loses_only_the_page_in_progress(world):
    """The slot and CORE are free again, and the worker reads the rest."""
    row, begun = world.keep("a", saved=[1]), asyncio.Event()
    world.reply = named((1, 5), (1, 6), (1, 7))

    async def reading(name, number):
        """Stop at the second page."""
        if number == 6:
            begun.set()
            await asyncio.sleep(9)

    world.reading = reading
    task = asyncio.create_task(world.turn(chat(files=[sent(row)])))
    await begun.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not world.slot.locked() and not world.admission.locked()
    assert set(world.pages.texts(world.owner, row["sha256"])) == {1, 5}
    assert world.jobs.asked == [(row["sha256"], [6, 7])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,read",
    [
        (StoragePolicyError("vision_incomplete_result", 502), [6]),
        (StoragePolicyError("vision_unavailable", 503), []),
        (RuntimeError(SECRET), []),
    ],
)
async def test_a_bad_page_is_passed_over_and_core_trouble_ends_the_reading(
    world, caplog, error, read
):
    """Either way the turn goes on to its answer."""
    row = world.keep("a", saved=[1])
    world.reply = named((1, 5), (1, 6))

    async def reading(name, number):
        """Fail on the first page."""
        if number == 5:
            raise error

    world.reading = reading
    seen, _ = await world.turn(chat(files=[sent(row)]))
    assert [number for _, number in world.read] == read
    assert world.jobs.asked == [(row["sha256"], [n for n in (5, 6) if n not in read])]
    assert ("trang 6" in seen.attachments[0].content) == bool(read)
    assert SECRET not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["a.docx", "a.pdf"])
async def test_damaged_typed_text_does_not_cost_the_turn(world, monkeypatch, name):
    """Neither while the pages are chosen nor after one was read."""
    items = [dict(n=1, why="picture" if name == "a.docx" else "typed_over_scan")]
    row = world.keep(name, total=1, items=items, native=[[1, None, ["chữ"]]])
    monkeypatch.setattr(world.pages, "native", lambda owner, sha256: [[1, None, 5]])
    body = chat(files=[sent(row)])
    seen, _ = await world.turn(body)
    assert seen is body
    assert world.pages.texts(world.owner, row["sha256"]) == {}


@pytest.mark.asyncio
async def test_a_page_that_cannot_be_saved_is_still_shown(world):
    """No room for page text is no reason to hide what was just read."""
    row = world.keep("a", saved=[1])
    world.pages.quota = 0
    world.reply = named((1, 5))
    seen, _ = await world.turn(chat(files=[sent(row)]))
    assert "trang 5" in seen.attachments[0].content
    assert 5 not in world.pages.texts(world.owner, row["sha256"])


@pytest.mark.asyncio
async def test_a_picture_without_its_description_is_left_to_the_worker(world):
    """A saved page is never read again, so half of it is not saved."""
    row = world.keep("a", saved=[1])
    world.reply = named((1, 5))

    async def reading(name, number):
        """The words came, the description did not."""
        return vision("Biển hiệu", description=None)

    world.reading = reading
    seen, _ = await world.turn(chat(files=[sent(row)]))
    assert "Biển hiệu" in seen.attachments[0].content
    assert 5 not in world.pages.texts(world.owner, row["sha256"])
    assert world.jobs.asked == [(row["sha256"], [5])]


@pytest.mark.asyncio
async def test_letters_typed_over_a_scan_are_kept_with_its_text(world):
    """As the page worker keeps them."""
    row = world.keep(
        "a",
        total=2,
        items=[dict(n=2, why="typed_over_scan")],
        native=[[1, None, ["Mở đầu"]], [2, None, ["CamScanner"]]],
    )
    world.reply = named((1, 2))
    seen, _ = await world.turn(chat(files=[sent(row)]))
    assert "[Chữ gõ trên trang: CamScanner]" in seen.attachments[0].content
    page = world.pages.texts(world.owner, row["sha256"])[2]
    assert page["typed"] == "CamScanner"


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["question", "reading"])
async def test_a_file_deleted_meanwhile_leaves_nothing_behind(world, step):
    """Its pages are neither saved nor shown, and the turn goes on."""
    row = world.keep("a", saved=[1])
    body = chat(files=[sent(row)])
    world.reply = named((1, 5))

    def delete():
        """The user deletes the file in another tab."""
        world.store.remove(world.owner, UUID(row["id"]), "files")

    if step == "question":
        plan = world.service.inference.plan

        async def asked(*args, **options):
            """Answer after the deletion."""
            delete()
            return await plan(*args, **options)

        world.service.inference.plan = asked
    else:

        async def reading(name, number):
            """Read on from the open raster."""
            delete()

        world.reading = reading
    seen, _ = await world.turn(body)
    assert seen is body and world.pages.record(world.owner, row["sha256"]) is None
    assert (world.read == []) == (step == "question")


@pytest.mark.asyncio
async def test_the_real_worker_gives_way_and_reads_on_after_the_turn(
    world, monkeypatch
):
    """It is interrupted by the turn, reads nothing twice and takes the pages left first."""
    monkeypatch.setattr(page_jobs, "prepare_page", world.render)
    monkeypatch.setattr(turn_pages, "TURN_PAGES", 1)
    row, begun = world.keep("a", total=9), asyncio.Event()

    async def reading(name, number):
        """The worker hangs on its first page until the turn comes."""
        if not begun.is_set():
            begun.set()
            await asyncio.sleep(9)

    world.reading = reading
    jobs = page_jobs.PageJobs(
        world.pages, world.store, world.service, world.slot, quiet_seconds=0
    )
    world.request.app.state.page_jobs = jobs
    jobs.start()
    try:
        async with asyncio.timeout(8):
            await begun.wait()
            world.reply = named((1, 7), (1, 8))
            seen, _ = await world.turn(chat(files=[sent(row)]))
            assert "trang 7" in seen.attachments[0].content
            while jobs.state(world.owner, row["sha256"]) != "done":
                await asyncio.sleep(0.01)
    finally:
        await jobs.close()
    numbers = [number for _, number in world.read]
    assert numbers[:2] == [7, 8] and sorted(numbers) == list(range(1, 10))


# --- the routes -------------------------------------------------------------------------------


@pytest.fixture
def product(tmp_path, monkeypatch, auth_settings):
    """The composed app with scripted steps; the page worker is held back by a measurement."""
    monkeypatch.setattr(
        gpu_broker, "measurement_refusal", lambda root: "measurement_lock_held"
    )
    client, inference = agent_client(tmp_path, monkeypatch, [answer("Đây ạ.")])
    steps, original = [], inference.agent_call

    async def agent_call(messages, **options):
        """Note what the step reads."""
        steps.append(options)
        return await original(messages, **options)

    async def plan(messages, *, schema, **options):
        """Name page 31 of the only file; every other question fails."""
        assert "need" in schema["properties"]
        return json.dumps(named((1, 31))), {}

    inference.agent_call, inference.plan = agent_call, plan
    monkeypatch.setattr(document_tools, "open_verified_source", opened)
    monkeypatch.setattr(turn_pages, "prepare_page", lambda *args: args[2])
    with client:
        yield SimpleNamespace(
            client=client,
            steps=steps,
            inference=inference,
            owner=principal(auth_settings),
            headers=bearer(auth_settings),
        )


def opened(store, owner, kind, row, suffix, reading=False):
    """Open the kept bytes without the verifier's sandbox."""
    return store.open(owner, UUID(row["id"]), kind)[1]


def keep(product, name="quet.pdf"):
    """Keep a scan of 40 pages with its first page read."""
    store = product.client.app.state.artifact_store
    row = store.put(product.owner, name.encode(), name=name, kind="files")
    items = [dict(n=n, why="no_text") for n in range(1, 41)]
    store.pages.open_record(product.owner, row["sha256"], "pdf", 40, 40, items, [])
    page = dict(n=1, state="read", text="Đã lưu trang 1")
    store.pages.save_page(product.owner, row["sha256"], page)
    return row


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_the_answer_reads_the_page_that_was_asked_for(path, product, monkeypatch):
    """The turn holds CORE and the files block stays last; the time of the answer is untouched."""

    async def read_page(service, page, describing):
        """Take longer than the whole answer may."""
        assert service.admission.taken
        await asyncio.sleep(0.6)
        return vision(f"Nội dung trang {page}")

    monkeypatch.setattr(attachments, "read_page", read_page)
    monkeypatch.setattr(routes, "agent_seconds", lambda service: 0.5)
    row = keep(product)
    body = {
        "messages": [{"role": "user", "content": "Trang 31 của bản quét nói gì?"}],
        "attachments": [sent(row)],
        "earlier_files": [{"name": "cu.txt", "content": "bản cũ"}],
    }
    response = product.client.post(PREFIX + path, headers=product.headers, json=body)
    assert response.status_code == 200, response.text
    for evidence in (product.steps[0]["attachments"], product.steps[0]["evidence"]):
        scan, block = evidence
        assert scan.index("Nội dung trang 31".encode()) < scan.index("Đã lưu".encode())
        assert b"cu.txt" in block
    frames = turn_pages.page_frame([31]) + turn_pages.page_frame()
    assert (frames.decode() in response.text) == (path == "/chat/stream")
    assert not product.client.app.state.product_harness.admission.taken


@pytest.mark.parametrize("path", ["/chat", "/chat/stream"])
def test_a_turn_without_scans_is_composed_as_before(path, product, monkeypatch):
    """No question, no frame and the very same evidence, with and without a page store."""

    async def plan(messages, **options):
        """Nothing may be asked."""
        raise AssertionError("asked")

    product.inference.plan = plan
    store = product.client.app.state.artifact_store
    row = store.put(product.owner, b"x", name="a.txt", kind="files")
    body = {
        "messages": [{"role": "user", "content": "Tệp này nói gì?"}],
        "attachments": [sent(row)],
        "earlier_files": [{"name": "cu.txt", "content": "bản cũ"}],
    }
    pages, sentbodies = store.pages, []
    for present in (pages, None):
        store.pages = present
        product.inference.actions = [answer("Đây ạ.")]
        response = product.client.post(
            PREFIX + path, headers=product.headers, json=body
        )
        assert response.status_code == 200 and "read_page" not in response.text
        sentbodies.append(product.steps[-1]["attachments"])
    store.pages = pages
    assert len(product.steps) == 2 and sentbodies[0] == sentbodies[1]


def test_a_tool_turn_reads_no_page(product, monkeypatch):
    """Its result stands first in the evidence, which must not be built again."""

    async def read_page(*args):
        """Nothing may be read."""
        raise AssertionError("read")

    monkeypatch.setattr(attachments, "read_page", read_page)
    row = keep(product)
    response = product.client.post(
        PREFIX + "/chat/stream",
        headers=product.headers,
        json={
            "messages": [{"role": "user", "content": "/calc 2+2"}],
            "attachments": [sent(row)],
        },
    )
    assert response.status_code == 200 and "reading_page" not in response.text


def test_the_context_meter_counts_the_same_text(product, monkeypatch):
    """The draft is measured with the saved pages, as the message will be sent."""
    seen = []

    async def usage(messages, **options):
        """Note the evidence."""
        seen.append(options["evidence"])
        return {"input_tokens": 1, "exact": True}, 1

    product.inference.usage = usage
    row = keep(product)
    response = product.client.post(
        PREFIX + "/context/usage",
        headers=product.headers,
        json={
            "messages": [{"role": "user", "content": "Tóm tắt"}],
            "attachments": [sent(row)],
        },
    )
    assert response.status_code == 200, response.text
    assert "Đã lưu trang 1".encode() in seen[0][0]


@pytest.mark.asyncio
async def test_the_host_says_how_much_of_the_file_an_answer_rests_on(world):
    """Trial 2026-12-31: with 1 of 12 pages read, "Tệp này có những gì?" got that page alone."""
    row = world.keep("a", total=12, saved=[9])
    world.reply = named(need="whole")
    await world.turn(chat("Tệp này có những gì?", earlier=[sent(row)]))
    assert "mới đọc 1/12 trang quét của “a.pdf”" in world.note
    # The first pages are read in the turn and count.
    other = world.keep("b", total=6)
    await world.turn(chat(files=[sent(other)], earlier=[sent(row)]))
    assert "mới đọc 4/6 trang quét của “b.pdf”" in world.note
    assert "a.pdf" not in world.note
    # A question about something else, and a file read to its end, get no line.
    world.reply = named(need="none")
    await world.turn(chat("1 dặm là bao nhiêu km?", earlier=[sent(row)]))
    assert world.note == ""
    done = world.keep("c", total=2, saved=[1, 2])
    world.reply = named(need="whole")
    await world.turn(chat(files=[sent(done)]))
    assert world.note == ""


@pytest.mark.asyncio
async def test_the_host_names_the_asked_pages_it_could_not_read(world):
    row = world.keep("a", total=40, saved=[1])
    world.reply = named(*((1, n) for n in (1, 20, 21, 22, 23, 24, 25)))
    await world.turn(chat(files=[sent(row)]))
    assert "chưa kịp đọc trang 24–25 của “a.pdf”" in world.note
    world.reply = named((1, 20))
    await world.turn(chat(files=[sent(row)]))
    assert world.note == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first,last,order", [(10, 13, [10, 11, 12, 13]), (5, 3, [5]), (2, 900, None)]
)
async def test_a_range_of_pages_is_every_page_in_it(world, first, last, order):
    """Measured 2026-12-31: a list of single pages came back with the two ends of a range."""
    row = world.keep("a", total=40)
    world.reply = {
        "words": "các trang",
        "need": "named",
        "pages": [{"file": 1, "first": first, "last": last}],
    }
    body, _ = await world.turn(chat(files=[sent(row)]))
    order = order or list(range(2, 2 + turn_pages.MAX_NAMED))
    assert [number for _, number in world.read] == order[: turn_pages.TURN_PAGES]
    shown = body.attachments[0].content
    assert f"--- Trang {order[0]} " in shown


@pytest.mark.asyncio
async def test_a_named_page_goes_first_when_read_files_do_not_fit_together(world):
    """Each file fits, but the composer shortens all three from their ends."""
    rows = []
    for name in "abc":
        row = world.keep(name, total=20)
        for number in range(1, 21):
            world.save(row, number, f"{name}{number} " + "chữ " * 500)
        rows.append(row)
    world.reply = named((3, 18))
    files = [sent(row, "x" * 50_000) for row in rows]
    body, told = await world.turn(chat(files=files))
    text = body.attachments[2].content
    assert told == [] and text.index("c18 ") < text.index("c1 ")
    # One of them alone needs no question.
    world.questions.clear()
    await world.turn(chat(files=files[2:]))
    assert world.questions == []


@pytest.mark.asyncio
async def test_damaged_typed_text_is_not_traded_for_one_read_page(world, monkeypatch):
    row = world.keep("a", total=40, items=[dict(n=40, why="no_text")], saved=[40])
    monkeypatch.setattr(world.pages, "native", lambda owner, sha256: None)
    body = chat(files=[sent(row, "39 trang chữ gõ")])
    assert (await world.refresh(body)) is body


@pytest.mark.asyncio
async def test_a_file_the_worker_gave_up_is_not_said_to_be_read_later(world):
    row = world.store.put(world.owner, b"x", name="cu.pdf", kind="files")
    old = "Nội dung.\nTrang quét chưa đọc (vượt giới hạn 4 trang quét mỗi tệp): 5–40.\n\nA"
    body = chat(files=[sent(row, old)])
    changed = await world.refresh(body)
    assert "đang được đọc dần ở nền" in changed.attachments[0].content
    world.jobs.refused.append(row["id"])
    assert (await world.refresh(body)).attachments[0].content == old


@pytest.mark.asyncio
async def test_pages_nobody_named_are_not_read(world):
    """Measured 2026-12-31: a decision number came back as page 1, or as every page."""
    row = world.keep("a", total=40, saved=[1])
    for reply in (
        {**named((1, 2)), "words": " "},
        {**named(), "pages": [{"file": 1, "first": 1, "last": 40}]},
    ):
        world.reply = reply
        await world.turn(chat("quyết định 563 do ai ký?", files=[sent(row)]))
        assert world.read == [] and "mới đọc 1/40" in world.note


@pytest.mark.parametrize(
    "message, numbers",
    [
        ("Công văn số 968/QĐ-UBND gửi ai, hạn nộp ngày nào?", [177]),
        ("cong van 968 / qd-ubnd han nop bao gio", [177]),
        ("Phiếu PN-3688 ai giao hàng?", [121]),
        ("Số tiền 63.500.000 nằm ở đâu", [177]),
        ("Giấy của Bà Nguyễn Bích Ngọc và phiếu PN-3688", [40, 121, 177]),
        # Page 40 has the name alone, page 177 all that is named.
        ("Giấy của Bà Nguyễn Bích Ngọc", [40, 177]),
        ("Công văn 968/QĐ-UBND gửi bà Nguyễn Bích Ngọc nói gì?", [177]),
        ("Bà Lý Thị Mỹ Hạnh nợ bao nhiêu?", [30]),
        # On too many pages, a part of a longer number, on none, or no code at all.
        ("Ông Hồ Gia Huy phụ trách những gì?", []),
        ("Số 500.000 ở đâu?", []),
        ("Phiếu PN-9999 đâu?", []),
        ("Trong 3 tháng tới có hạn nào?", []),
    ],
)
def test_codes_numbers_and_names_lead_to_their_pages(message, numbers):
    texts = {n: f"Liên hệ Hồ Gia Huy, trang {n}." for n in range(1, 200)}
    texts[30] = "Kính gửi: Ông (bà) Lý Thị Mỹ Hạnh"
    texts[40] = "Người lập: Nguyễn Bích Ngọc"
    texts[121] = "PHIẾU NHẬP KHO\nSố: PN-3688\nNgười giao: Vũ Quốc Bảo"
    texts[177] = (
        "Số: 968/QĐ - UBND\nKính gửi: Ông (bà) Nguyễn Bích Ngọc\nNộp 63.500.000 đồng."
    )
    texts = {number: turn_pages.plain(text) for number, text in texts.items()}
    found, _ = turn_pages.pages_with(texts, turn_pages.named_things(message))
    assert sorted(found) == numbers


@pytest.mark.parametrize(
    "message, order, found",
    [
        ("Công văn 968/QĐ-UBND nói gì?", [7], [7]),
        ("Công văn 968/QĐ-UBND gửi bà Lê Thị Hoa nói gì?", [7, 41], [7]),
        # Somebody else's name, a wished length and a code that is not there.
        ("Ông Nguyễn Văn An có ký giấy nào không?", [41], []),
        ("Tóm tắt tệp trong khoảng 500 chữ", [41], []),
        ("Công văn 968/QĐ-UBND hay 999/CV?", [7], []),
        # With and without the sign of money, on either side.
        ("Số tiền 63.500.000 nằm ở đâu?", [7, 41], [7, 41]),
        ("Khoản 63.500.000đ là của ai?", [7, 41], [7, 41]),
        ("Khoản 63.500.000 VNĐ là của ai?", [7, 41], [7, 41]),
    ],
)
def test_only_a_code_is_said_to_be_found(message, order, found):
    """A name may be somebody else's: "Trần Văn An" is not Nguyễn Văn An."""
    texts = {n: "" for n in range(1, 60)}
    texts[7] = "Số: 968/QĐ-UBND, tạm ứng 63.500.000 đồng"
    texts[41] = "Trần Văn An, Lê Thị Hoa trả 63.500.000đ, phạt 500 đồng mỗi ngày"
    texts = {number: turn_pages.plain(text) for number, text in texts.items()}
    things = turn_pages.named_things(message)
    assert turn_pages.pages_with(texts, things) == (order, found)


def test_a_pasted_column_of_codes_costs_little_time():
    """2,000 numbers against 200 pages took 18 seconds, with CORE held."""
    things = turn_pages.named_things(" ".join(map(str, range(1000, 9000))))
    assert len(things) == turn_pages.MAX_THINGS


@pytest.mark.parametrize("where", ["files", "earlier"])
@pytest.mark.asyncio
async def test_the_page_with_the_code_asked_about_comes_first(world, where):
    row = world.keep("a", total=60)
    for number in range(1, 61):
        world.save(row, number, f"Số: {number + 100}/CV\n" + "dài " * 900)
    world.reply = {"words": "", "need": "whole", "pages": []}
    file = sent(row, cut=True) if where == "earlier" else sent(row)
    first = await world.refresh(chat(**{where: [file]}))
    body = chat("Công văn 155/CV nói gì?", **{where: getattr(first, KEYS[where])})
    seen, _ = await world.turn(body)
    (item,) = getattr(seen, KEYS[where])
    assert item.content.index("155/CV") < item.content.index("101/CV")
    assert world.note == ("> Aevra tìm thấy mã hoặc số bạn nêu ở trang 55 của “a.pdf”.")
    assert world.searched == {row["id"]}
    checked(seen)
    # One of two codes is not there: the search of the turn goes on.
    body.messages[-1].content = "Công văn 155/CV hay 999/CV nói về việc này?"
    seen, _ = await world.turn(body)
    assert "155/CV" in getattr(seen, KEYS[where])[0].content
    assert world.note == "" and not world.searched
    # The next message says no code: it goes on with the letter of the one before.
    body.messages[0].content = "Công văn 155/CV nói gì?"
    body.messages[-1].content = "Thế hạn nộp là ngày nào?"
    seen, _ = await world.turn(body)
    assert "155/CV" in getattr(seen, KEYS[where])[0].content
    assert "155/CV" not in getattr(body, KEYS[where])[0].content
    # This message names nothing the host could have found.
    assert world.note == "" and not world.searched
    # A page named by its number comes before the one with the code; both are in the text.
    world.reply = named((1, 30))
    body.messages[-1].content = "Trang 30 có nhắc tới 155/CV không?"
    seen, _ = await world.turn(body)
    text = getattr(seen, KEYS[where])[0].content
    assert text.index("130/CV") < text.index("155/CV") < text.index("101/CV")
    assert world.note == "" and world.searched == {row["id"]}


@pytest.mark.asyncio
async def test_pages_behind_the_limit_are_not_said_to_be_read_later(world, monkeypatch):
    """ "Hãy hỏi lại khi tệp đã đọc xong" stood under a file whose reading was over."""
    monkeypatch.setattr(turn_pages, "PAGE_LIMIT", 3)
    row = world.keep("a", total=5, saved=[1, 2])
    world.reply = {"words": "", "need": "whole", "pages": []}
    body = chat("Tệp này có gì?", files=[sent(row)])
    await world.turn(body)
    assert "mới đọc 2/5" in world.note and "hãy hỏi lại khi" in world.note
    world.save(row, 3, "xong")
    await world.turn(body)
    assert "mới đọc 3/5" in world.note and "hãy hỏi lại khi" not in world.note
    assert "bạn nêu số trang để đọc tiếp" in world.note
    # Another file is still on its way: each gets the advice that is true for it.
    other = world.keep("b", total=3, saved=[1])
    await world.turn(chat("Tóm tắt cả hai", files=[sent(row), sent(other)]))
    assert "hãy hỏi lại khi tệp đã đọc xong. Aevra chỉ tự đọc 3 trang" in world.note
    assert "trang quét đầu của “a.pdf”; bạn nêu" in world.note


@pytest.mark.asyncio
async def test_a_named_page_that_stays_unread_leaves_the_file_to_be_searched(world):
    """Only an answer that has its pages does without the line on the part not shown."""

    async def broken(*page):
        """CORE is gone."""
        raise RuntimeError("down")

    row = world.keep("a", total=60)
    for number in range(1, 60):
        world.save(row, number, "dài " * 900)
    world.reply, world.reading = named((1, 60)), broken
    await world.turn(chat("Trang 60 ghi gì?", files=[sent(row)]))
    assert not world.searched and "trang 60" in world.note


KEYS = {"files": "attachments", "earlier": "earlier_files"}


# --- edited copies ----------------------------------------------------------------------------


def edited(world, monkeypatch, name, native, total, saved=(), computed=False):
    """An earlier file with nothing read, and a copy of it that stands for it."""
    items = pictures(*({"slide": n} for n in range(1, total + 1)))
    if name.endswith(".xlsx"):
        items = pictures(*({"sheet": entry[1]} for entry in native))
    first = world.keep(name, total=total, items=items, native=native)
    stem, suffix = name.rsplit(".", 1)
    copy = world.store.put(
        world.owner,
        b"ban sua",
        name=f"{stem} - bản sửa.{suffix}",
        tool="code.run",
        run_id=uuid4(),
        edited_from=UUID(first["id"]),
    )
    key = copy["sha256"]
    world.pages.open_record(world.owner, key, suffix, total, total, items, native)
    for number in saved:
        world.save(copy, number, f"Bản sửa, hình {number}")
    text = attachments.CopyText(
        copy["name"], "chữ", False, computed, sha256=key, sections=native
    )
    identifier = UUID(copy["id"])
    monkeypatch.setattr(
        attachments, "COPY_TEXTS", {(str(world.owner), identifier): text}
    )

    def ask(said):
        """A later message about the file, its copy read as ``read_edited_copies`` does."""
        body = chat(said, earlier=[sent(first)])
        (item,) = body.earlier_files
        item._edited = (copy["name"], identifier)
        item._copy = text.now(world.store, world.owner)
        return body

    return first, copy, ask


@pytest.mark.asyncio
async def test_a_named_picture_of_an_edited_copy_is_read_in_the_turn(
    world, monkeypatch
):
    """The copy stands for the file, so it is asked about, read, saved and told of as one."""
    native = [[n, "", [f"Ý {n}"]] for n in range(1, 7)]
    first, copy, ask = edited(world, monkeypatch, "a.pptx", native, 6)
    body = ask("Hình ở slide 3 ghi gì?")
    world.reply = named((1, 3), unit="slide")
    seen, told = await world.turn(body)
    assert world.read == [("ban sua", 3)] and len(told) == 2
    assert "Chữ của ban sua trang 3" in turn_of(seen)
    (item,) = seen.earlier_files
    # Only the text of the copy changes, not the one from before the edit.
    assert item.content == NOTE and "trang 3" in item._copy[0]
    assert "trang 3" not in body.earlier_files[0]._copy[0]
    assert world.pages.unread(world.owner, copy["sha256"]) == [1, 2, 4, 5, 6]
    assert len(world.pages.unread(world.owner, first["sha256"])) == 6
    assert world.note == ""
    # The host says what the answer does not rest on, by the name the model reads.
    world.reply = named(need="whole")
    await world.turn(ask("Tóm tắt tệp"))
    assert "mới đọc 1/6 hình của “a - bản sửa.pptx”" in world.note
    # What the turn has no time for goes first in the worker.
    world.reply = named(*((1, n) for n in (1, 2, 4, 5, 6)), unit="picture")
    await world.turn(ask("Đọc hình 1, 2, 4, 5, 6"))
    assert "chưa kịp đọc hình 6 của “a - bản sửa.pptx”" in world.note
    assert world.jobs.asked == [(copy["sha256"], [6])]


@pytest.mark.asyncio
async def test_a_picture_of_a_long_copy_goes_first(world, monkeypatch):
    """Its place is past the end of the text; the results in it stay those of the host."""
    lines = ["Dòng chữ gõ của báo cáo dài. " * 5] * 12
    native = [[n, f"S{n}", lines] for n in range(1, 61)]
    _, _, ask = edited(
        world, monkeypatch, "a.xlsx", native, 60, saved=[55], computed=True
    )
    body = await world.refresh(ask("Hình ở trang tính S55 nói gì?"))
    assert "Bản sửa, hình 55" not in turn_of(body)
    world.reply = named((1, 55), unit="sheet")
    seen, told = await world.turn(body)
    (item,) = seen.earlier_files
    text, cut = item._copy
    assert told == [] and cut and "Bản sửa, hình 55" in text
    assert "giá trị in kèm do Aevra tính" in text
    assert turn_pages.size_of(item) <= routes.EARLIER_FILES_BYTES
    assert "Bản sửa, hình 55" in turn_of(seen)


@pytest.mark.asyncio
async def test_a_copy_that_was_searched_is_told_by_its_own_id(world, monkeypatch):
    """The answer rests on the copy, and by that id the turn knows it."""
    native = [[n, "", ["Dòng chữ gõ. " * 90]] for n in range(1, 61)]
    _, copy, ask = edited(world, monkeypatch, "a.pptx", native, 60, saved=[50])
    world.save(copy, 51, "Phiếu PN-3688")
    world.reply = named(need="whole")
    seen, _ = await world.turn(await world.refresh(ask("Phiếu PN-3688 là gì?")))
    assert "Phiếu PN-3688" in turn_of(seen)
    assert world.searched == {copy["id"]}
