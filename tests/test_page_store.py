"""Exercise the page store: records, saved pages, owners, damage, quota, removal and the startup sweep."""

import errno
import json
import logging
import os
import re
import threading
from uuid import uuid4

import pytest

from apps.api.services.vision_ocr import PAGE_MAX_TOKENS, PROMPT
from apps.harness.picture_description import QUESTION
from src.application.services.ocr_contract import vision_response_schema
from src.infrastructure import page_store
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.page_store import (
    PageStore,
    PageStoreError,
    check_doc,
    reader_version,
)

READER = "0123456789ab"
OLDER = "ba9876543210"
FILE = "a" * 64
OTHER = "b" * 64


@pytest.fixture
def root(tmp_path):
    """Return the place of the store beside a state directory."""
    return tmp_path / "state-pages"


def open_store(root, reader=READER, **options):
    """Open a store without a free-space reserve unless asked."""
    options.setdefault("reserve_bytes", 0)
    return PageStore(root, reader, **options)


def scans(*numbers):
    """Return items for scanned pages."""
    return [dict(n=number, why="no_text") for number in numbers]


def typed(*numbers):
    """Return typed text for pages."""
    return [[number, f"Trang {number}", [f"dòng {number}"]] for number in numbers]


def add(store, owner, sha256=FILE, pages=4, items=None):
    """Create the record of a fully surveyed PDF whose pages all need reading."""
    items = scans(*range(1, pages + 1)) if items is None else items
    return store.open_record(owner, sha256, "pdf", pages, pages, items, [])


def read(number, text="chữ"):
    """Return one page as the worker hands it over."""
    return dict(n=number, state="read", text=text, tables=1, uncertain=2, typed="T")


def failed(number):
    """Return one page that could not be read."""
    return dict(n=number, state="unreadable")


def code_of(call, *arguments):
    """Return the code a call is refused with."""
    with pytest.raises(PageStoreError) as error:
        call(*arguments)
    return error.value.code


def test_a_page_is_read_once_and_survives_a_restart(root):
    """Record, typed text and pages come back from a new store, in private files."""
    store, owner = open_store(root), uuid4()
    record = store.open_record(owner, FILE, "pdf", 3, 3, scans(1, 3), typed(1, 2, 3))
    assert record["owner_id"] == str(owner) and record["sha256"] == FILE
    saved = store.save_page(owner, FILE, read(3, "Điều 1"))
    assert saved["reader"] == READER and saved["text"] == "Điều 1"
    assert (saved["tables"], saved["uncertain"], saved["typed"]) == (1, 2, "T")
    assert "cut" not in saved
    store.close()
    store = open_store(root)
    assert store.record(owner, FILE) == record
    assert store.records() == [record]
    assert store.native(owner, FILE) == typed(1, 2, 3)
    assert store.texts(owner, FILE) == {3: saved}
    assert store.texts(owner, FILE, [1, 2]) == {}
    assert store.unread(owner, FILE) == [1]
    folder = root / str(owner) / FILE
    assert sorted(os.listdir(folder)) == ["0003.json", "doc.json", "native.json"]
    assert oct(os.stat(folder).st_mode & 0o777) == "0o700"
    assert oct(os.stat(folder / "0003.json").st_mode & 0o777) == "0o600"
    # What was read stays as it is, whatever comes later.
    assert store.save_page(owner, FILE, read(3, "khác")) == saved
    assert store.save_page(owner, FILE, failed(3)) == saved
    assert store.texts(owner, FILE) == {3: saved}
    store.close()


def test_an_existing_record_is_returned_unchanged(root):
    """A second upload of the same file does not reset what is known."""
    store, owner = open_store(root), uuid4()
    first = add(store, owner)
    store.save_page(owner, FILE, read(1))
    assert store.open_record(owner, FILE, "pdf", 9, 0, [], typed(1)) == first
    assert list(store.texts(owner, FILE)) == [1]


def test_two_owners_of_one_file_share_nothing(root):
    """The same digest under two owners has two records, and one can go alone."""
    store, one, two = open_store(root), uuid4(), uuid4()
    add(store, one)
    assert store.record(two, FILE) is None
    assert store.texts(two, FILE) == {} and store.unread(two, FILE) == []
    assert store.progress(two, FILE) is None and store.native(two, FILE) is None
    assert code_of(store.save_page, two, FILE, read(1)) == "page_record_gone"
    add(store, two)
    store.save_page(one, FILE, read(1, "của một"))
    assert store.texts(two, FILE) == {}
    store.forget(one, FILE)
    assert store.record(one, FILE) is None and store.record(two, FILE) is not None


@pytest.mark.parametrize(
    "owner,sha256",
    [
        ("..", FILE),
        ("not-a-uuid", FILE),
        ("86164F85-6A07-4E82-A5E6-18A4479F795CA", FILE),
        (uuid4(), "../" + "a" * 61),
        (uuid4(), "A" * 64),
        (uuid4(), "a" * 63),
        (uuid4(), "a" * 64 + "\n"),
        (uuid4(), b"a" * 64),
    ],
)
def test_names_that_could_leave_the_store_are_refused(root, owner, sha256):
    """Only a canonical owner and a plain digest ever become a path."""
    store = open_store(root)
    assert code_of(add, store, owner, sha256) == "invalid_page_request"
    assert code_of(store.record, owner, sha256) == "invalid_page_request"
    assert code_of(store.forget, owner, sha256) == "invalid_page_request"
    assert os.listdir(root) == []


@pytest.mark.parametrize(
    "kind,total,surveyed,items,native",
    [
        ("png", 2, 2, [], []),
        ("pdf", 2, 3, [], []),
        ("pdf", 2, 1, scans(2), []),
        ("pdf", 3, 3, scans(2, 1), []),
        ("pdf", 3, 3, scans(1, 1), []),
        ("pdf", 3, 3, scans(0), []),
        ("pdf", 3, 3, [dict(n=1)], []),
        ("docx", 3, 3, [dict(n=1, why="picture", place="slide 1")], []),
        ("docx", 3, 3, [dict(n=1, why="picture", hidden="no")], []),
        ("pdf", True, 0, [], []),
        ("pdf", 3, 3, scans(1), [["1", "", []]]),
    ],
)
def test_a_record_that_makes_no_sense_is_refused(
    root, kind, total, surveyed, items, native
):
    """Nothing is stored for wrong counts, numbers out of order or an unknown kind."""
    store, owner = open_store(root), uuid4()
    call = (store.open_record, owner, FILE, kind, total, surveyed, items, native)
    assert code_of(*call) == "invalid_page_request"
    assert store.records() == []


def test_pictures_of_an_office_file_keep_their_place(root):
    """An Office record tells where a picture is, and one without pictures is still a record."""
    store, owner = open_store(root), uuid4()
    items = [
        dict(n=1, why="picture", place={"slide": 5}),
        dict(n=4, why="picture", place={"slide": 9}, hidden=True),
    ]
    store.open_record(owner, FILE, "pptx", 4, 4, items, [])
    assert store.record(owner, FILE)["items"] == items
    # Word does not tell where a picture is.
    unplaced = [dict(n=1, why="picture", place=None)]
    store.open_record(owner, "c" * 64, "docx", 1, 1, unplaced, [])
    assert store.record(owner, "c" * 64)["items"] == unplaced
    store.open_record(owner, OTHER, "docx", 0, 0, [], [])
    assert store.record(owner, OTHER)["items"] == []
    assert store.progress(owner, OTHER)["scanned"] == 0


def test_the_rest_of_a_file_is_added_slice_by_slice(root):
    """A slice adds items and typed text once; repeating it or going back changes nothing."""
    store, owner = open_store(root), uuid4()
    store.open_record(owner, FILE, "pdf", 6, 2, scans(2), typed(1, 2))
    record = store.extend(owner, FILE, 4, scans(3), typed(3, 4))
    assert record["surveyed"] == 4 and record["items"] == scans(2, 3)
    assert store.extend(owner, FILE, 4, scans(3), typed(3, 4)) == record
    assert store.extend(owner, FILE, 2, scans(2), typed(1, 2)) == record
    assert store.native(owner, FILE) == typed(1, 2, 3, 4)
    refused = (store.extend, owner, FILE, 7, [], [])
    assert code_of(*refused) == "invalid_page_request"
    assert store.record(owner, FILE) == record
    assert code_of(store.extend, owner, OTHER, 4, [], []) == "page_record_gone"


def test_typed_text_is_kept_only_while_something_may_need_it(root):
    """A file fully surveyed with nothing to read keeps its record without its text."""
    store, owner = open_store(root), uuid4()
    store.open_record(owner, FILE, "pdf", 2, 2, [], typed(1, 2))
    assert store.record(owner, FILE)["items"] == []
    assert store.native(owner, FILE) is None
    # Later pages may be scans, so the first ones are kept until that is known.
    store.open_record(owner, OTHER, "pdf", 4, 2, [], typed(1, 2))
    assert store.native(owner, OTHER) == typed(1, 2)
    before = store.usage(owner)
    store.extend(owner, OTHER, 4, [], typed(3, 4))
    assert store.native(owner, OTHER) is None
    assert store.usage(owner) < before


def test_a_crash_between_typed_text_and_record_does_not_double_the_text(
    root, monkeypatch
):
    """The slice is added again after a restart and its typed text is there once."""
    store, owner = open_store(root), uuid4()
    store.open_record(owner, FILE, "pdf", 4, 2, scans(1), typed(1, 2))
    publish = ArtifactStore.publish

    def stop(dirfd, name, data):
        """Fail when the record itself is written."""
        if name == "doc.json":
            raise OSError("disk")
        publish(dirfd, name, data)

    monkeypatch.setattr(ArtifactStore, "publish", staticmethod(stop))
    call = (store.extend, owner, FILE, 4, scans(3), typed(3, 4))
    assert code_of(*call) == "page_store_unavailable"
    monkeypatch.undo()
    assert store.record(owner, FILE)["surveyed"] == 2
    folder = root / str(owner) / FILE
    assert store.usage(owner) == sum(p.stat().st_size for p in folder.iterdir())
    store.extend(owner, FILE, 4, scans(3), typed(3, 4))
    assert store.native(owner, FILE) == typed(1, 2, 3, 4)


def test_typed_text_past_its_limit_is_left_out_page_by_page(root, monkeypatch):
    """Whole pages stay until the limit; the others are absent, not empty."""
    entry = len(page_store.encode(typed(1)[0])) + 1
    monkeypatch.setattr(page_store, "MAX_NATIVE_BYTES", 2 + 2 * entry)
    store, owner = open_store(root), uuid4()
    store.open_record(owner, FILE, "pdf", 3, 3, scans(3), typed(1, 2, 3))
    assert store.native(owner, FILE) == typed(1, 2)
    assert (root / str(owner) / FILE / "native.json").stat().st_size <= 2 + 2 * entry


def test_a_sheet_past_the_limit_keeps_its_first_lines(root, monkeypatch):
    """One long sheet must not leave the chat without any text; what follows it is absent."""
    monkeypatch.setattr(page_store, "MAX_NATIVE_BYTES", 200)
    store, owner = open_store(root), uuid4()
    items = [dict(n=1, why="picture", place={"sheet": "Bìa"})]
    lines = [f"dòng {number}" for number in range(100)]
    sheets = [[1, "Bìa", ["a"]], [2, "Dữ liệu", lines], [3, "Cuối", ["b"]]]
    store.open_record(owner, FILE, "xlsx", 1, 1, items, sheets)
    first, second = store.native(owner, FILE)
    assert first == sheets[0] and second[:2] == [2, "Dữ liệu"]
    assert second[2] == lines[: len(second[2])] and len(second[2]) > 5
    size = (root / str(owner) / FILE / "native.json").stat().st_size
    assert 200 - len(page_store.encode(lines[0])) - 3 <= size <= 200
    # A single line longer than the limit leaves nothing, not an empty document.
    store.open_record(owner, OTHER, "docx", 1, 1, items, [[1, None, ["x" * 300]]])
    assert store.native(owner, OTHER) == []


def test_long_text_is_cut_at_a_whole_letter_and_marked(root, monkeypatch):
    """The limit counts bytes, and exactly the limit is not a cut."""
    monkeypatch.setattr(page_store, "MAX_TEXT_BYTES", 10)
    store, owner = open_store(root), uuid4()
    add(store, owner)
    assert "cut" not in store.save_page(owner, FILE, read(1, "a" * 10))
    row = store.save_page(owner, FILE, read(2, "ế" * 4))
    assert row["text"] == "ế" * 3 and row["cut"] is True
    assert store.texts(owner, FILE, [2]) == {2: row}


def test_the_longest_text_full_of_escapes_can_be_read_back(root):
    """JSON makes control characters six times longer; the page still fits its file."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    text = "\x01" * page_store.MAX_TEXT_BYTES
    store.save_page(owner, FILE, dict(read(1, text), typed=text))
    assert store.texts(owner, FILE)[1]["text"] == text


def test_half_a_surrogate_pair_does_not_lose_the_page(root):
    """A letter UTF-8 cannot hold is replaced instead of failing the save for ever."""
    store, owner = open_store(root), uuid4()
    store.open_record(owner, FILE, "pdf", 1, 1, scans(1), [[1, "", ["c\ud800"]]])
    assert store.native(owner, FILE) == [[1, "", ["c?"]]]
    store.save_page(owner, FILE, read(1, "a\ud800b"))
    assert store.texts(owner, FILE)[1]["text"] == "a?b"


@pytest.mark.parametrize(
    "page", [read(9), dict(n=1, state="blank"), dict(n=1, state="read", text="", n2=0)]
)
def test_only_a_listed_page_with_a_known_state_is_saved(root, page):
    """A page outside the record or in another state is refused; an empty page is not."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    if page["state"] == "read" and page["n"] == 1:
        assert store.save_page(owner, FILE, page)["text"] == ""
        assert "n2" not in store.texts(owner, FILE)[1]
        return
    assert code_of(store.save_page, owner, FILE, page) == "invalid_page_request"
    assert store.texts(owner, FILE) == {}


def test_text_of_an_older_reader_stays_and_its_failures_are_tried_again(root):
    """A new prompt costs no new reading of what was read, only another try at the rest."""
    store, owner = open_store(root, OLDER), uuid4()
    add(store, owner, pages=3)
    store.save_page(owner, FILE, read(1, "bản cũ"))
    store.save_page(owner, FILE, failed(2))
    assert store.unread(owner, FILE) == [3]
    assert store.progress(owner, FILE)["unreadable"] == 1
    store.close()
    store = open_store(root)
    assert store.texts(owner, FILE)[1]["reader"] == OLDER
    assert list(store.texts(owner, FILE)) == [1]
    assert store.unread(owner, FILE) == [2, 3]
    assert store.progress(owner, FILE)["unreadable"] == 0
    store.save_page(owner, FILE, failed(2))
    assert store.unread(owner, FILE) == [3]
    store.save_page(owner, FILE, read(2, "đọc được"))
    assert store.texts(owner, FILE)[2]["text"] == "đọc được"


def test_progress_counts_the_first_200_and_tells_what_is_beyond(root):
    """Page 201 can be read when asked, but only the first 200 are counted and offered."""
    store, owner = open_store(root), uuid4()
    add(store, owner, pages=200)
    assert store.progress(owner, FILE)["over_limit"] == 0
    add(store, owner, OTHER, pages=202)
    store.save_page(owner, OTHER, read(1))
    store.save_page(owner, OTHER, failed(2))
    store.save_page(owner, OTHER, read(201))
    assert store.progress(owner, OTHER) == dict(
        total=202, scanned=200, read=1, unreadable=1, over_limit=2
    )
    assert store.unread(owner, OTHER) == list(range(3, 201))
    assert store.unread(owner, OTHER, None) == [*range(3, 201), 202]


@pytest.mark.parametrize(
    "content", [b"", b"{", b"[]", b"\xff", b"[" * 100_000, b'{"schema":2}']
)
def test_a_damaged_page_is_read_again(root, content, caplog):
    """A broken page file is no page, and the next reading replaces it."""
    store, owner = open_store(root), uuid4()
    add(store, owner, pages=2)
    for number in (1, 2):
        store.save_page(owner, FILE, read(number))
    (root / str(owner) / FILE / "0001.json").write_bytes(content)
    assert list(store.texts(owner, FILE)) == [2]
    assert store.unread(owner, FILE) == [1]
    assert "page_store_damaged" in caplog.text
    store.save_page(owner, FILE, read(1, "lại"))
    assert store.texts(owner, FILE)[1]["text"] == "lại"


def test_a_page_copied_to_another_number_is_not_that_page(root):
    """The number inside the file must match its name."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    store.save_page(owner, FILE, read(1))
    folder = root / str(owner) / FILE
    (folder / "0002.json").write_bytes((folder / "0001.json").read_bytes())
    assert list(store.texts(owner, FILE)) == [1]


def test_a_damaged_record_hides_only_its_own_file(root):
    """The other files stay listed, and opening the file again keeps the pages already read."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    add(store, owner, OTHER)
    store.save_page(owner, FILE, read(1))
    (root / str(owner) / FILE / "doc.json").write_bytes(b"{")
    assert [row["sha256"] for row in store.records()] == [OTHER]
    assert store.record(owner, FILE) is None and store.texts(owner, FILE) == {}
    assert code_of(store.save_page, owner, FILE, read(2)) == "page_record_gone"
    assert store.sweep([(owner, FILE), (owner, OTHER)]) == 0
    add(store, owner)
    assert list(store.texts(owner, FILE)) == [1]


def test_links_are_never_followed(root, tmp_path):
    """A link in place of the store, an owner, a file or a page is not read or written through."""
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    linked = tmp_path / "linked"
    linked.symlink_to(target)
    assert code_of(open_store, linked) == "page_store_unavailable"
    store, owner, stranger = open_store(root), uuid4(), uuid4()
    add(store, owner)
    page = target / "page.json"
    page.write_text(json.dumps(dict(read(1), schema=1, reader=READER)))
    (root / str(owner) / FILE / "0001.json").symlink_to(page)
    assert store.texts(owner, FILE) == {}
    (root / str(owner) / OTHER).symlink_to(target)
    assert code_of(add, store, owner, OTHER) == "page_store_unavailable"
    (root / str(stranger)).symlink_to(target)
    assert code_of(add, store, stranger) == "page_store_unavailable"
    assert [row["sha256"] for row in store.records()] == [FILE]
    store.sweep([])
    assert os.listdir(target) == ["page.json"]


def test_a_directory_others_can_open_is_refused(root):
    """Page text is only written where nobody else can read it."""
    root.mkdir()
    os.chmod(root, 0o750)
    assert code_of(open_store, root) == "page_store_unavailable"


def test_a_failed_write_leaves_no_page_and_can_be_repeated(root, monkeypatch):
    """A crash between write and rename shows nothing, and the count of bytes stays right."""
    store, owner = open_store(root), uuid4()
    add(store, owner)

    def broken(*arguments, **options):
        """Fail like a disk that went away."""
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", broken)
    call = (store.save_page, owner, FILE, read(1))
    assert code_of(*call) == "page_store_unavailable"
    monkeypatch.undo()
    folder = root / str(owner) / FILE
    assert sorted(os.listdir(folder)) == ["doc.json", "native.json"]
    assert store.unread(owner, FILE) == [1, 2, 3, 4]
    store.save_page(owner, FILE, read(1))
    size = sum(path.stat().st_size for path in folder.iterdir())
    assert store.usage(owner) == size


def test_a_full_quota_stops_the_saving_and_removes_nothing(root, caplog):
    """The limit is per owner, counts across restarts and is lifted by forgetting a file."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    add(store, owner, OTHER)
    store.save_page(owner, OTHER, read(1, "x" * 1000))
    used = store.usage(owner)
    store.close()
    store = open_store(root, quota_bytes=used + 100)
    call = (store.save_page, owner, FILE, read(1, "y" * 200))
    assert code_of(*call) == "storage_full"
    assert "page_store_full" in caplog.text
    assert store.usage(owner) == used
    assert list(store.texts(owner, OTHER)) == [1]
    add(store, uuid4())
    store.forget(owner, OTHER)
    store.save_page(owner, FILE, read(1, "y" * 200))
    assert list(store.texts(owner, FILE)) == [1]


def test_the_quota_can_be_filled_to_the_last_byte(root, monkeypatch):
    """Replacing a page counts the difference, not the whole page."""
    monkeypatch.setattr(page_store, "now_text", lambda: "2026-12-31T00:00:00+00:00")
    store, owner = open_store(root), uuid4()
    add(store, owner)
    store.save_page(owner, FILE, failed(1))
    store.quota = store.usage(owner)
    store.save_page(owner, FILE, failed(1))
    assert store.usage(owner) == store.quota
    assert code_of(store.save_page, owner, FILE, failed(2)) == "storage_full"


def test_free_space_is_left_on_the_disk(root):
    """The store stops before the disk is full, for records and pages alike."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    store.reserve = 2**62
    assert code_of(store.save_page, owner, FILE, read(1)) == "storage_full"
    assert code_of(add, store, owner, OTHER) == "storage_full"
    assert store.record(owner, OTHER) is None


def test_a_disk_that_fills_up_while_writing_is_storage_full(root, monkeypatch):
    """The worker waits and tries again, as with a full quota."""
    store, owner = open_store(root), uuid4()
    add(store, owner)

    def full(*arguments):
        """Fail like a full disk."""
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(ArtifactStore, "publish", staticmethod(full))
    assert code_of(store.save_page, owner, FILE, read(1)) == "storage_full"


def test_a_deletion_waits_for_the_page_being_saved(root, monkeypatch):
    """A page already on its way to the disk is removed with its file, not left behind."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    saving, publish = threading.Event(), ArtifactStore.publish

    def slow(*arguments):
        """Give the deletion every chance to run before the page is in place."""
        saving.set()
        remover.join(0.2)
        publish(*arguments)

    def remove():
        """Delete the file once the save is under way."""
        saving.wait(5)
        store.forget(owner, FILE)

    monkeypatch.setattr(ArtifactStore, "publish", staticmethod(slow))
    remover = threading.Thread(target=remove)
    remover.start()
    store.save_page(owner, FILE, read(1))
    remover.join(5)
    assert os.listdir(root / str(owner)) == []


def test_a_page_that_ends_after_the_deletion_brings_nothing_back(root):
    """After forget the page and the next slice are refused and nothing is left on disk."""
    store, owner = open_store(root), uuid4()
    store.open_record(owner, FILE, "pdf", 4, 2, scans(1), typed(1, 2))
    store.save_page(owner, FILE, read(1))
    store.forget(owner, FILE)
    store.forget(owner, FILE)
    assert code_of(store.save_page, owner, FILE, read(1)) == "page_record_gone"
    assert code_of(store.extend, owner, FILE, 4, [], []) == "page_record_gone"
    assert os.listdir(root / str(owner)) == []
    assert store.usage(owner) == 0
    add(store, owner)
    assert store.texts(owner, FILE) == {}


def test_an_interrupted_removal_is_finished_by_the_sweep(root, monkeypatch):
    """The record goes first, so what is left has no record and is taken at the next start."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    store.save_page(owner, FILE, read(1))
    unlink = os.unlink

    def interrupted(name, **options):
        """Remove the record and fail on the pages."""
        if name != "doc.json":
            raise OSError("stopped")
        unlink(name, **options)

    monkeypatch.setattr(os, "unlink", interrupted)
    assert code_of(store.forget, owner, FILE) == "page_store_unavailable"
    monkeypatch.undo()
    assert store.record(owner, FILE) is None
    assert "0001.json" in os.listdir(root / str(owner) / FILE)
    assert store.sweep([(owner, FILE)]) == 1
    assert os.listdir(root / str(owner)) == []


def test_the_sweep_removes_leftovers_and_keeps_the_pages_of_kept_files(root):
    """Temporaries and files no longer kept go; foreign names stay where they are."""
    store, owner, gone = open_store(root), uuid4(), uuid4()
    for who, sha256 in ((owner, FILE), (owner, OTHER), (gone, FILE)):
        add(store, who, sha256)
        store.save_page(who, sha256, read(1))
    (root / str(owner) / FILE / "pending-abc").write_bytes(b"x")
    (root / "notes").mkdir()
    (root / str(owner) / "notes").mkdir()
    # Something in the way of one removal must not stop the others or the start.
    (root / str(owner) / OTHER / "stuck").mkdir()
    assert store.sweep([(str(owner), FILE)]) == 1
    folder = root / str(owner) / FILE
    assert sorted(os.listdir(folder)) == ["0001.json", "doc.json", "native.json"]
    assert [row["owner_id"] for row in store.records()] == [str(owner)]
    assert os.listdir(root / str(gone)) == []
    assert (root / "notes").exists() and (root / str(owner) / "notes").exists()


def test_a_closed_store_refuses_every_call(root):
    """After close no call may touch the disk, least of all the working directory."""
    store, owner = open_store(root), uuid4()
    store.close()
    store.close()
    assert code_of(add, store, owner) == "page_store_unavailable"
    assert code_of(store.record, owner, FILE) == "page_store_unavailable"
    assert code_of(store.records) == "page_store_unavailable"
    assert code_of(store.sweep, []) == "page_store_unavailable"


def test_audit_logs_carry_no_text_and_no_whole_digest(root, caplog):
    """Logs name the owner, twelve digits of the file, numbers and codes."""
    caplog.set_level(logging.INFO)
    store, owner = open_store(root), uuid4()
    store.open_record(
        owner, FILE, "pdf", 2, 2, scans(1), [[1, "Sổ riêng", ["Dòng riêng"]]]
    )
    store.save_page(owner, FILE, dict(read(1, "Chữ riêng"), typed="Gõ riêng"))
    store.forget(owner, FILE)
    for event in ("page_record_saved", "page_saved", "page_record_forgotten"):
        assert event in caplog.text
    assert "riêng" not in caplog.text and FILE not in caplog.text


def test_the_reader_version_changes_with_every_part():
    """Any other prompt, limit or rule gives another version; the same parts give the same."""
    first = reader_version("prompt", {"b": 1, "a": 2}, 4096)
    assert re.fullmatch(r"[0-9a-f]{12}", first)
    assert first == reader_version("prompt", {"a": 2, "b": 1}, 4096)
    assert first != reader_version("prompt.", {"b": 1, "a": 2}, 4096)
    assert first != reader_version("prompt", {"b": 1, "a": 2}, 4095)


def test_the_reader_rule_is_part_of_the_version(monkeypatch):
    """Raising the rule by hand gives another version."""
    first = reader_version("prompt")
    monkeypatch.setattr(page_store, "READER_RULE", page_store.READER_RULE + 1)
    assert reader_version("prompt") != first


def test_the_reader_of_today_is_pinned():
    """A changed prompt, schema or limit is noticed: pages that failed before are then tried again."""
    parts = (PROMPT, vision_response_schema(), PAGE_MAX_TOKENS, QUESTION)
    assert reader_version(*parts, "150dpi-2000px", "model") == "473e525fd2bd"


# --- notes beside the pages -------------------------------------------------------------------


def notes(way="list", cells=("45/UBND", "20/12/2026")):
    """The notes of one reading, as the turn hands them over."""
    note = dict(at=3, cells=list(cells), unsure=[1])
    if way == "overview":
        note = dict(at=3, text="Hạn là 20/12", quote="20/12/2026")
    part = dict(first=1, last=14, gist="", notes=[note])
    columns = [["Số", "text"], ["Hạn", "date"]] if way == "list" else []
    return dict(way=way, row="công văn", columns=columns, parts={"f" * 64: part})


def key(number):
    """The key of a reading."""
    return f"{number:012x}"


def test_notes_survive_a_restart_and_go_with_the_file(root):
    store, owner, other = open_store(root), uuid4(), uuid4()
    assert code_of(store.save_notes, owner, FILE, key(1), notes()) == (
        "page_record_gone"
    )
    record = add(store, owner)
    saved = store.save_notes(owner, FILE, key(1), notes())
    store.save_notes(owner, FILE, key(2), notes("overview"))
    used = store.usage(owner)
    store.close()
    store = open_store(root)
    assert store.notes(owner, FILE) == {
        key(1): saved,
        key(2): store.notes(owner, FILE)[key(2)],
    }
    assert saved["parts"] == notes()["parts"]
    # They count in the quota, and whoever reads the pages does not see them.
    assert store.usage(owner) == used
    assert store.record(owner, FILE) == record and store.texts(owner, FILE) == {}
    assert store.notes(other, FILE) == {} and store.sweep([(owner, FILE)]) == 0
    store.forget(owner, FILE)
    assert store.notes(owner, FILE) == {} and store.usage(owner) == 0
    assert store.directories() == []


def test_the_ninth_reading_removes_the_oldest_list(root):
    store, owner = open_store(root), uuid4()
    add(store, owner)
    store.save_notes(owner, FILE, key(0), notes("overview"))
    for number in range(1, 8):
        store.save_notes(owner, FILE, key(number), notes())
    # Read further since: no longer the oldest.
    store.save_notes(owner, FILE, key(1), notes())
    store.save_notes(owner, FILE, key(8), notes())
    assert sorted(store.notes(owner, FILE)) == [
        key(n) for n in (0, 1, 3, 4, 5, 6, 7, 8)
    ]
    folder = root / str(owner) / FILE
    assert store.usage(owner) == sum(
        os.stat(folder / name).st_size for name in os.listdir(folder)
    )


def test_parts_of_two_turns_stand_together_until_one_cleans_up(root):
    """Each turn hands over all the parts it knows, not those the other read meanwhile."""
    store, owner = open_store(root), uuid4()
    add(store, owner)
    (part,) = notes()["parts"].values()
    old, new = dict(notes(), parts={"a": part}), dict(notes(), parts={"b": part})
    store.save_notes(owner, FILE, key(1), old)
    store.save_notes(owner, FILE, key(1), new, add=True)
    newer = dict(notes(), parts={"b": {**part, "last": 15}})
    saved = store.save_notes(owner, FILE, key(1), newer, add=True)
    assert store.notes(owner, FILE)[key(1)] == saved
    assert list(saved["parts"]) == ["a", "b"] and saved["parts"]["b"]["last"] == 15
    # Without that, or for other columns, they take the place of what was there.
    other = dict(new, columns=[["Số", "text"], ["Ngày", "date"]])
    assert list(store.save_notes(owner, FILE, key(1), other, add=True)["parts"]) == [
        "b"
    ]
    assert list(store.save_notes(owner, FILE, key(1), old)["parts"]) == ["a"]


def test_notes_that_make_no_sense_are_neither_kept_nor_shown(root, caplog):
    store, owner = open_store(root), uuid4()
    add(store, owner)
    refused = "invalid_page_request"
    save = store.save_notes
    assert code_of(save, owner, FILE, "../../x", notes()) == refused
    assert code_of(save, owner, FILE, key(1), notes(cells=["một"])) == refused
    assert code_of(save, owner, FILE, key(1), dict(notes(), way="place")) == refused
    huge = notes(cells=["x" * page_store.MAX_FILE_BYTES, ""])
    assert code_of(save, owner, FILE, key(1), huge) == refused
    save(owner, FILE, key(1), notes())
    save(owner, FILE, key(2), notes())
    path = root / str(owner) / FILE / f"notes-{key(1)}.json"
    path.write_text(path.read_text().replace('"list"', '"lost"'))
    assert list(store.notes(owner, FILE)) == [key(2)]
    assert "page_store_damaged" in caplog.text


# --- recordings -------------------------------------------------------------------------------


def speech(number, first, last, *pieces):
    """The item of one stretch of a recording."""
    place = {"from": first, "to": last, "pieces": [list(piece) for piece in pieces]}
    return dict(n=number, why="speech", place=place)


def test_a_recording_gets_its_items_once_it_is_prepared(root):
    store, owner = open_store(root), uuid4()
    kind = ("video", 2, 0, [], [], 300.5)
    record = store.open_record(owner, FILE, *kind)
    assert record["seconds"] == 300.5 and store.progress(owner, FILE)["scanned"] == 0
    items = [
        speech(1, 0.0, 181.5, (2.0, 20.0), (170.0, 181.5)),
        speech(2, 180.0, 300.5),
        # Numbered after the speech: more items than the total counts.
        dict(n=3, why="frame", place=dict(at=125.0)),
    ]
    store.extend(owner, FILE, 2, items, [])
    record = store.record(owner, FILE)
    assert (record["items"], record["seconds"]) == (items, 300.5)
    assert store.unread(owner, FILE) == [1, 2, 3]


@pytest.mark.parametrize(
    "seconds,items",
    [
        (None, []),
        (float("inf"), []),
        (60, [dict(n=1, why="no_text")]),
        (60, [dict(n=1, why="frame", place={"at": "0"})]),
        (60, [speech(1, 0, 60, (1, 2, 3))]),
        (60, [speech(1, 0, 60, *[(1, 2)] * 401)]),
    ],
)
def test_a_recording_without_its_times_is_refused(root, seconds, items):
    store = open_store(root)
    values = uuid4(), FILE, "audio", 1, 1, items, [], seconds
    assert code_of(store.open_record, *values) == "invalid_page_request"


def test_what_could_not_be_heard_stays_settled_for_another_reader(root):
    """What it was heard from is gone, so a new model could never finish the recording."""
    store, owner = open_store(root, OLDER), uuid4()
    store.open_record(owner, FILE, "audio", 1, 1, [speech(1, 0, 60)], [], 60)
    store.save_page(owner, FILE, failed(1))
    add(store, owner, OTHER, pages=1)
    store.save_page(owner, OTHER, failed(1))
    store.close()
    store = open_store(root)
    assert store.unread(owner, FILE) == [] and store.unread(owner, OTHER) == [1]
    assert store.progress(owner, FILE)["unreadable"] == 1


def test_a_record_keeps_what_the_host_says_of_the_file(root):
    """And one with something else in its place is damaged."""
    items = [dict(n=1, why="picture", place=None)]
    options = dict(note="Aevra mới đọc phần đầu.", part=True)
    store, owner = open_store(root), uuid4()
    store.open_record(owner, FILE, "docx", 1, 1, items, typed(1), **options)
    record = store.record(owner, FILE)
    assert (record["note"], record["part"]) == ("Aevra mới đọc phần đầu.", True)
    store.open_record(owner, OTHER, "docx", 1, 1, items, typed(1))
    assert not {"note", "part"} & set(store.record(owner, OTHER))
    for bad in (dict(note=5), dict(part="yes")):
        with pytest.raises(ValueError):
            check_doc({**record, **bad})


def test_blank_pages_are_known_as_far_as_the_file_was_looked_at(root):
    """A page without letters and without a picture is no scan: the record says so for good."""
    store, owner = open_store(root), uuid4()
    empty = [[number, None, ["  "]] for number in (2, 3, 5, 6)]
    # Nobody has looked at page 5 yet, and page 3 is a scan.
    store.open_record(
        owner, FILE, "pdf", 6, 4, scans(3), [*typed(1), *empty, *typed(4)]
    )
    assert store.record(owner, FILE)["blank"] == [2]
    store.extend(owner, FILE, 6, scans(6), empty[2:])
    assert store.record(owner, FILE)["blank"] == [2, 5]
    assert open_store(root).record(owner, FILE)["blank"] == [2, 5]


def test_a_picture_without_text_in_an_office_file_is_no_blank_page(root):
    store, owner = open_store(root), uuid4()
    items = [dict(n=1, why="picture", place=None)]
    store.open_record(owner, FILE, "docx", 1, 1, items, [])
    assert "blank" not in store.record(owner, FILE)
