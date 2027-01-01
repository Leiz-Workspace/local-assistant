"""The folder of unfinished answers: private, bounded, and never brought back (ADR-259)."""

import json
import os
import stat
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.infrastructure import turn_store
from src.infrastructure.turn_store import TurnStore, TurnStoreError

HEAD = {"conversation_id": None, "run_id": str(uuid4()), "body": {"messages": []}}


class Clock:
    """A time that only a test moves."""

    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def at():
    return Clock()


@pytest.fixture
def opened(tmp_path, at):
    """Open the store, again and again over the same folder."""
    stores = []

    def open_store(**limits):
        for store in stores:
            store.close()
        limits = {"clock": at, "reserve_bytes": 0, **limits}
        stores.append(TurnStore(tmp_path / "state-turns", **limits))
        return stores[-1]

    yield open_store
    for store in stores:
        store.close()


def refused(code, function, *arguments, **options):
    """Assert one finite code."""
    with pytest.raises(TurnStoreError) as caught:
        function(*arguments, **options)
    assert caught.value.code == code


def begun(store, owner=None, head=HEAD):
    """A new turn whose first attempt may write; (owner, turn id, log)."""
    owner, turn_id = owner or str(uuid4()), str(uuid4())
    log = store.create(owner, turn_id, head)
    log.start(1)
    return owner, turn_id, log


def test_folders_and_files_are_private(opened, tmp_path):
    store = opened()
    owner, turn_id, _ = begun(store)
    root = tmp_path / "state-turns"
    log = root / owner / (turn_id + ".jsonl")
    assert [stat.S_IMODE(os.stat(p).st_mode) for p in (root, root / owner, log)] == [
        0o700,
        0o700,
        0o600,
    ]
    store.finish(owner, turn_id, ["a"])
    done = root / owner / (turn_id + ".done")
    assert stat.S_IMODE(os.stat(done).st_mode) == 0o600
    assert os.listdir(root / owner) == [turn_id + ".done"]


def test_links_are_not_followed(opened, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (outside / "secret").write_text("kept")
    store = opened()
    owner, turn_id, log = begun(store)
    linked = str(uuid4())
    os.symlink(outside, tmp_path / "state-turns" / linked)
    refused("turn_store_unavailable", store.create, linked, str(uuid4()), HEAD)
    path = tmp_path / "state-turns" / owner / (turn_id + ".jsonl")
    path.unlink()
    os.symlink(outside / "secret", path)
    refused("turn_store_unavailable", store.read, owner, turn_id)
    refused("turn_store_unavailable", log.append, 1, {"r": "once"})
    assert (outside / "secret").read_text() == "kept"
    assert os.listdir(outside) == ["secret"]
    assert [row.owner for row in opened().turns()] == []


def test_names_that_are_no_ids_are_refused(opened):
    store = opened()
    for owner, turn in [("../x", str(uuid4())), (str(uuid4()), "../../x")]:
        refused("invalid_turn_request", store.create, owner, turn, HEAD)
        refused("invalid_turn_request", store.read, owner, turn)


def test_the_folder_is_held_by_one_app(opened, tmp_path):
    opened()
    refused("turn_store_unavailable", TurnStore, tmp_path / "state-turns")


@pytest.mark.parametrize("torn", [b'{"r":"model","k":"a', b'{"r":"mo\n', b"\xff"])
def test_a_torn_last_line_is_cut_off_and_writing_goes_on(opened, tmp_path, torn):
    store = opened()
    owner, turn_id, log = begun(store)
    log.append(1, {"r": "once", "k": "x", "v": "ế"}, True)
    path = tmp_path / "state-turns" / owner / (turn_id + ".jsonl")
    with open(path, "ab") as stream:
        stream.write(torn)
    store = opened()
    rows = store.read(owner, turn_id)
    assert [row["r"] for row in rows] == ["head", "run", "once"]
    assert rows[-1]["v"] == "ế"
    log = store.log(owner, turn_id)
    log.start(2)
    assert [row["r"] for row in store.read(owner, turn_id)][-1] == "run"
    assert store.total() == path.stat().st_size


def test_a_line_broken_in_the_middle_is_not_replayed(opened, tmp_path):
    store = opened()
    owner, turn_id, log = begun(store)
    path = tmp_path / "state-turns" / owner / (turn_id + ".jsonl")
    with open(path, "ab") as stream:
        stream.write(b"broken\n")
    log.append(1, {"r": "once"})
    refused("turn_damaged", store.read, owner, turn_id)


def test_another_format_is_not_replayed(opened, monkeypatch):
    store = opened()
    owner, turn_id, _ = begun(store)
    monkeypatch.setattr(turn_store, "FORMAT", 2)
    refused("turn_format", store.read, owner, turn_id)


def test_only_the_current_attempt_writes(opened):
    store = opened()
    owner, turn_id, log = begun(store)
    log.close_attempt()
    refused("turn_closed", log.append, 1, {"r": "once"})
    again = store.log(owner, turn_id)
    again.start(2)
    refused("turn_closed", log.append, 1, {"r": "once"})
    again.append(2, {"r": "once"})
    again.yielded(2, "parked")
    refused("turn_closed", again.append, 2, {"r": "once"})
    again.start(3)
    again.stop()
    refused("turn_closed", again.append, 3, {"r": "once"})
    refused("turn_closed", again.start, 4)
    kinds = [(row["r"], row.get("a")) for row in store.read(owner, turn_id)]
    assert kinds == [
        ("head", None),
        ("run", 1),
        ("run", 2),
        ("once", 2),
        ("yielded", 2),
        ("run", 3),
    ]


def test_a_deleted_turn_does_not_come_back(opened, tmp_path):
    store = opened()
    owner, turn_id, log = begun(store)
    assert store.delete(owner, turn_id) is True
    assert store.delete(owner, turn_id) is False
    refused("turn_closed", log.append, 1, {"r": "once"})
    refused("turn_not_found", store.append, owner, turn_id, {"r": "once"})
    refused("turn_not_found", store.finish, owner, turn_id, [])
    refused("turn_not_found", store.read, owner, turn_id)
    assert os.listdir(tmp_path / "state-turns" / owner) == []


def test_one_id_is_used_once(opened):
    store = opened()
    owner, turn_id, _ = begun(store)
    refused("turn_exists", store.create, owner, turn_id, HEAD)
    store.finish(owner, turn_id, [])
    refused("turn_exists", store.create, owner, turn_id, HEAD)
    assert store.create(str(uuid4()), turn_id, HEAD)


def test_finished_frames_survive_a_restart_and_a_stale_record_goes(opened, tmp_path):
    store = opened()
    owner, turn_id, _ = begun(store)
    chat = str(uuid4())
    folder = tmp_path / "state-turns" / owner
    record = (folder / (turn_id + ".jsonl")).read_bytes()
    store.finish(owner, turn_id, ["event: a\n\n", "nửa \ud83d"], chat)
    # As if the power went between the rename and the removal, and during another rename.
    (folder / (turn_id + ".jsonl")).write_bytes(record)
    (folder / ("pending-" + turn_id)).write_bytes(b"half")
    store = opened()
    assert os.listdir(folder) == [turn_id + ".done"]
    assert store.finished(owner, turn_id) == {
        "conversation_id": chat,
        "frames": ["event: a\n\n", "nửa \ud83d"],
    }
    (row,) = store.turns(owner)
    assert row.finished and row.turn_id == turn_id


def test_a_turn_over_its_size_is_refused(opened):
    store = opened(turn_bytes=1000)
    _, _, log = begun(store)
    refused("turn_too_large", log.append, 1, {"r": "model", "v": "x" * 1000})
    log.append(1, {"r": "model", "v": "x"})


def test_an_account_keeps_so_many_turns_and_finished_ones_make_room(opened, at):
    store = opened(owner_turns=3)
    owner = str(uuid4())
    first, second = begun(store, owner)[1], begun(store, owner)[1]
    store.finish(owner, first, ["a"])
    begun(store, owner)
    at.now += 1
    fourth = begun(store, owner)[1]
    kept = {row.turn_id for row in store.turns(owner)}
    assert first not in kept and {second, fourth} <= kept
    refused("turn_store_full", store.create, owner, str(uuid4()), HEAD)
    begun(store)


def test_all_accounts_together_have_a_limit(opened):
    store = opened(total_bytes=3000)
    owner, turn_id, _ = begun(store)
    store.finish(owner, turn_id, ["x" * 2000])
    _, _, log = begun(store)
    log.append(1, {"r": "model", "v": "x" * 1500})
    assert store.turns(owner) == []
    refused("turn_store_full", log.append, 1, {"r": "model", "v": "x" * 1500})


def test_an_account_has_a_limit_of_bytes(opened):
    store = opened(owner_bytes=2000)
    owner, _, log = begun(store)
    log.append(1, {"r": "model", "v": "x" * 1200})
    _, _, other = begun(store, owner)
    refused("turn_store_full", other.append, 1, {"r": "model", "v": "x" * 900})


def test_the_disk_keeps_a_reserve(opened, monkeypatch):
    store = opened(reserve_bytes=1000)
    _, _, log = begun(store)
    monkeypatch.setattr(
        turn_store.os,
        "fstatvfs",
        lambda descriptor: SimpleNamespace(f_bavail=1, f_frsize=1000),
    )
    refused("turn_store_full", log.append, 1, {"r": "once"})


def test_a_line_written_in_part_is_taken_back(opened, monkeypatch, tmp_path):
    store = opened()
    owner, turn_id, log = begun(store)
    path = tmp_path / "state-turns" / owner / (turn_id + ".jsonl")
    before, write = path.read_bytes(), os.write
    monkeypatch.setattr(turn_store.os, "write", lambda fd, raw: write(fd, raw[:5]))
    refused("turn_store_full", log.append, 1, {"r": "once", "k": "x"})
    assert path.read_bytes() == before


def test_old_turns_go_and_what_is_running_stays(opened, at):
    store = opened()
    owner, old, _ = begun(store)
    _, finished, _ = begun(store, owner)
    store.finish(owner, finished, ["a"])
    _, running, _ = begun(store, owner)
    at.now += turn_store.FINISHED_SECONDS
    assert [row.turn_id for row in store.sweep()] == [finished]
    at.now += turn_store.UNFINISHED_SECONDS
    gone = store.sweep(skip={(owner, running)})
    assert [row.turn_id for row in gone] == [old]
    assert [row.turn_id for row in store.turns()] == [running]


def test_a_received_answer_stays_five_minutes_also_after_a_restart(opened, at):
    store = opened()
    owner, turn_id, _ = begun(store)
    refused("turn_not_found", store.received, owner, turn_id)
    store.finish(owner, turn_id, ["a"])
    store.received(owner, turn_id)
    at.now += 200
    # A second tab that says it again does not keep it longer.
    store.received(owner, turn_id)
    store = opened()
    assert store.sweep() == []
    at.now += 100
    assert [row.turn_id for row in store.sweep()] == [turn_id]


def test_the_lines_are_json_and_hold_the_request_as_it_was_sent(opened, tmp_path):
    store = opened()
    body = {"messages": [{"role": "user", "content": "Chào"}], "turn": 1}
    owner, turn_id, _ = begun(store, head={**HEAD, "body": body})
    path = tmp_path / "state-turns" / owner / (turn_id + ".jsonl")
    assert json.loads(path.read_text().splitlines()[0])["body"] == body
