"""ADR-207 §4: memory store v2 (caps, concurrency, corruption, v1 migration, undo, proposals)."""

import json
import os
import stat
import threading
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.application.services import harness_memory
from src.application.services.harness_memory import (
    MAX_CHANGES,
    MAX_ENTRIES,
    MAX_ENTRIES_BYTES,
    MAX_FILE_BYTES,
    MAX_PROPOSALS,
    MAX_SUMMARY_CHARS,
    HarnessMemoryStore,
    MemoryError,
)
from src.application.services.memory_policy import MAX_ENTRY_CHARS


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 8, 3, 4, 5, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return HarnessMemoryStore(tmp_path, clock=clock)


def path_of(tmp_path, owner):
    return tmp_path / "memory" / str(owner) / "memory.json"


def code_of(function, *arguments, **options):
    with pytest.raises(MemoryError) as raised:
        function(*arguments, **options)
    return raised.value.code, raised.value.status


def test_empty_store_reads_without_writing(store, tmp_path):
    owner = uuid4()
    view = store.view(owner)
    assert view.revision == 0 and view.entries == () and view.proposals == ()
    assert view.settings == {"use_memory": True, "auto_save": True}
    assert view.usage == {"entries": 0, "bytes": 0} and view.stale is False
    assert not path_of(tmp_path, owner).exists()


def test_add_writes_a_private_atomic_document(store, tmp_path, clock):
    owner = uuid4()
    conversation, turn = uuid4(), uuid4()
    entry, change = store.add(
        owner,
        "  Tên là  Leiz.\n",
        "about_user",
        origin="explicit",
        source={"conversation_id": conversation, "turn_id": turn},
    )
    assert entry["text"] == "Tên là Leiz." and entry["rev"] == 1
    assert entry["created_at"] == "2026-12-08T03:04:05Z"
    assert entry["source"] == {
        "conversation_id": str(conversation),
        "turn_id": str(turn),
    }
    assert (entry["scope_id"], entry["origin"], entry["reviewed"]) == (
        "global",
        "explicit",
        False,
    )
    assert change["ops"][0]["op"] == "add" and change["ops"][0]["after"] == entry
    path = path_of(tmp_path, owner)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    document = json.loads(path.read_text())
    assert document["schema_version"] == 2 and document["revision"] == 1
    assert [
        name for name in os.listdir(path.parent) if name.startswith(".memory-")
    ] == []


def test_stable_order_and_owner_isolation(store, clock):
    owner, other = uuid4(), uuid4()
    store.add(owner, "Ghi chú một", "fact", origin="owner_edit")
    clock.now += timedelta(seconds=1)
    store.add(owner, "Thích jazz", "preference", origin="auto")
    clock.now += timedelta(seconds=1)
    store.add(owner, "Tên là Leiz", "about_user", origin="auto")
    clock.now += timedelta(seconds=1)
    store.add(owner, "Thích trà", "preference", origin="auto")
    texts = [entry["text"] for entry in store.view(owner).entries]
    assert texts == ["Tên là Leiz", "Thích jazz", "Thích trà", "Ghi chú một"]
    assert store.view(other).entries == ()


@pytest.mark.parametrize(
    "text, kind, options, expected",
    [
        ("", "fact", {}, ("memory_input_invalid", 422)),
        ("x" * (MAX_ENTRY_CHARS + 1), "fact", {}, ("memory_entry_too_long", 422)),
        ("Mật khẩu là hunter22", "fact", {}, ("memory_secret_refused", 422)),
        ("ok", "nonsense", {}, ("memory_input_invalid", 422)),
        ("ok", "fact", {"origin": "proposal"}, ("memory_input_invalid", 422)),
        (
            "ok",
            "fact",
            {"scope_id": "project:" + "0" * 36},
            ("memory_scope_unsupported", 422),
        ),
    ],
)
def test_add_refusals_are_finite(store, text, kind, options, expected):
    owner = uuid4()
    options = {"origin": "owner_edit", **options}
    assert code_of(store.add, owner, text, kind, **options) == expected
    assert store.view(owner).entries == ()


def test_duplicate_by_match_key_is_refused(store):
    owner = uuid4()
    store.add(owner, "Tên là Leiz.", "about_user", origin="owner_edit")
    assert code_of(store.add, owner, "ten la LEIZ", "fact", origin="auto") == (
        "memory_entry_duplicate",
        409,
    )


def test_entry_count_cap_at_the_limit_and_one_over(store):
    owner = uuid4()
    for index in range(MAX_ENTRIES):
        store.add(owner, f"ghi chú số {index}", "fact", origin="owner_edit")
    assert store.view(owner).usage["entries"] == MAX_ENTRIES
    assert code_of(store.add, owner, "một nữa", "fact", origin="owner_edit") == (
        "memory_capacity",
        409,
    )


def test_byte_cap_at_the_limit_and_one_over(store, monkeypatch):
    owner = uuid4()
    monkeypatch.setattr(harness_memory, "MAX_ENTRIES_BYTES", 1000)
    store.add(owner, "a" * 500, "fact", origin="owner_edit")
    store.add(owner, "b" * 499, "fact", origin="owner_edit")
    assert code_of(store.add, owner, "cc", "fact", origin="owner_edit") == (
        "memory_capacity",
        409,
    )
    store.add(owner, "c", "fact", origin="owner_edit")
    assert store.view(owner).usage["bytes"] == 1000
    assert MAX_ENTRIES_BYTES == 65536


def test_update_requires_the_current_rev_and_marks_owner_edits(store):
    owner = uuid4()
    entry, _ = store.add(owner, "Thích trà", "preference", origin="auto")
    assert code_of(store.update, owner, uuid4(), text="x", rev=1) == (
        "memory_entry_not_found",
        404,
    )
    assert code_of(store.update, owner, entry["id"], text="Thích cà phê", rev=2) == (
        "memory_entry_changed",
        409,
    )
    kind_only, _ = store.update(owner, entry["id"], kind="fact", rev=1)
    assert (kind_only["kind"], kind_only["origin"], kind_only["rev"]) == (
        "fact",
        "auto",
        2,
    )
    edited, change = store.update(owner, entry["id"], text="Thích cà phê", rev=2)
    assert (edited["origin"], edited["rev"]) == ("owner_edit", 3)
    assert change["ops"][0]["before"]["text"] == "Thích trà"
    unchanged, none = store.update(owner, entry["id"], text="Thích cà phê", rev=3)
    assert none is None and unchanged["rev"] == 3
    assert code_of(store.update, owner, entry["id"], rev=3) == (
        "memory_input_invalid",
        422,
    )


def test_delete_and_reset_keep_settings(store):
    owner = uuid4()
    entry, _ = store.add(owner, "Một", "fact", origin="owner_edit")
    store.add(owner, "Hai", "fact", origin="owner_edit")
    store.set_settings(owner, auto_save=False)
    change = store.delete(owner, entry["id"])
    assert change["ops"][0]["before"]["id"] == entry["id"]
    assert code_of(store.delete, owner, entry["id"]) == ("memory_entry_not_found", 404)
    assert store.reset(owner) == 1
    view = store.view(owner)
    assert view.entries == () and view.settings["auto_save"] is False
    assert json.loads(path_of(store.root, owner).read_text())["changes"] == []


def test_apply_drops_invalid_ops_and_protects_owner_edits(store):
    owner = uuid4()
    mine, _ = store.add(owner, "Tên là Leiz", "about_user", origin="owner_edit")
    auto, _ = store.add(owner, "Thích trà", "preference", origin="auto")
    change = store.apply(
        owner,
        [
            {"op": "add", "kind": "project", "text": "Đang làm Aevra"},
            {"op": "add", "kind": "fact", "text": "Mật khẩu là hunter22"},
            {"op": "add", "kind": "fact", "text": "ten la leiz"},
            {
                "op": "update",
                "entry_id": mine["id"],
                "text": "Tên là X",
                "kind": "fact",
            },
            {"op": "delete", "entry_id": mine["id"]},
            {
                "op": "update",
                "entry_id": auto["id"],
                "text": "Thích cà phê",
                "kind": "preference",
            },
            {"op": "bogus"},
            "not a dict",
        ],
        origin="auto",
    )
    assert [op["op"] for op in change["ops"]] == ["add", "update"]
    texts = {entry["text"]: entry["origin"] for entry in store.view(owner).entries}
    assert texts == {
        "Tên là Leiz": "owner_edit",
        "Đang làm Aevra": "auto",
        "Thích cà phê": "auto",
    }
    assert (
        store.apply(owner, [{"op": "delete", "entry_id": mine["id"]}], origin="auto")
        is None
    )
    assert code_of(store.apply, owner, [], origin="owner_edit") == (
        "memory_input_invalid",
        422,
    )


def test_apply_is_all_or_nothing_on_a_write_failure(store, monkeypatch):
    owner = uuid4()
    store.add(owner, "Một", "fact", origin="owner_edit")

    def broken(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(harness_memory.os, "replace", broken)
    assert code_of(
        store.apply,
        owner,
        [
            {"op": "add", "kind": "fact", "text": "Hai"},
            {"op": "add", "kind": "fact", "text": "Ba"},
        ],
        origin="auto",
    ) == ("memory_unavailable", 503)
    monkeypatch.undo()
    assert [entry["text"] for entry in store.view(owner).entries] == ["Một"]


def test_undo_reverts_in_reverse_order_once(store):
    owner = uuid4()
    auto, _ = store.add(owner, "Thích trà", "preference", origin="auto")
    change = store.apply(
        owner,
        [
            {"op": "add", "kind": "fact", "text": "Ở Huế"},
            {
                "op": "update",
                "entry_id": auto["id"],
                "text": "Thích cà phê",
                "kind": "preference",
            },
        ],
        origin="auto",
    )
    record = store.undo(owner, change["id"])
    assert record["origin"] == "undo"
    assert [op["op"] for op in record["ops"]] == ["update", "delete"]
    (entry,) = store.view(owner).entries
    assert entry["text"] == "Thích trà" and entry["rev"] == 3
    assert code_of(store.undo, owner, change["id"]) == (
        "memory_change_not_undoable",
        409,
    )
    assert code_of(store.undo, owner, record["id"]) == (
        "memory_change_not_undoable",
        409,
    )
    assert code_of(store.undo, owner, uuid4()) == ("memory_change_not_found", 404)


def test_undo_conflicts_with_a_later_owner_change(store):
    owner = uuid4()
    change = store.apply(
        owner, [{"op": "add", "kind": "fact", "text": "Ở Huế"}], origin="auto"
    )
    entry_id = change["ops"][0]["entry_id"]
    store.update(owner, entry_id, text="Ở Đà Nẵng", rev=1)
    assert code_of(store.undo, owner, change["id"]) == ("memory_entry_changed", 409)
    store.delete(owner, entry_id)
    assert code_of(store.undo, owner, change["id"]) == ("memory_entry_changed", 409)
    store.add(owner, "Bạn thêm", "fact", origin="owner_edit")
    journal = json.loads(path_of(store.root, owner).read_text())["changes"]
    edit = next(item for item in journal if item["origin"] == "owner_edit")
    assert code_of(store.undo, owner, edit["id"]) == ("memory_change_not_undoable", 409)


def test_undo_of_a_delete_restores_the_entry(store):
    owner = uuid4()
    auto, _ = store.add(owner, "Thích trà", "preference", origin="auto")
    change = store.apply(
        owner, [{"op": "delete", "entry_id": auto["id"]}], origin="explicit"
    )
    store.undo(owner, change["id"])
    (entry,) = store.view(owner).entries
    assert entry["id"] == auto["id"] and entry["rev"] == 2
    # A deleted entry whose text was added again cannot come back as a duplicate.
    again = store.apply(
        owner, [{"op": "delete", "entry_id": auto["id"]}], origin="auto"
    )
    store.add(owner, "Thích trà", "preference", origin="owner_edit")
    assert code_of(store.undo, owner, again["id"]) == ("memory_entry_changed", 409)


def test_journal_is_bounded(store):
    owner = uuid4()
    for index in range(MAX_CHANGES + 5):
        store.add(owner, f"ghi chú {index}", "fact", origin="auto")
    journal = json.loads(path_of(store.root, owner).read_text())["changes"]
    assert len(journal) == MAX_CHANGES
    assert journal[-1]["ops"][0]["after"]["text"] == f"ghi chú {MAX_CHANGES + 4}"


def test_proposals_accept_reject_expire_and_cap(store, clock):
    owner, other = uuid4(), uuid4()
    turn = uuid4()
    proposal = store.propose(
        owner,
        [
            {"op": "add", "kind": "fact", "text": "Thích jazz"},
            {"op": "add", "kind": "fact", "text": "Mật khẩu là hunter22"},
        ],
        origin="auto",
        reason="external_content",
        source={"conversation_id": None, "turn_id": turn},
    )
    assert proposal["ops"] == [{"op": "add", "kind": "fact", "text": "Thích jazz"}]
    assert proposal["turn_id"] == str(turn)
    assert proposal["expires_at"] == "2026-12-15T03:04:05Z"
    assert store.view(owner).entries == ()
    assert code_of(store.accept, other, proposal["id"]) == (
        "memory_proposal_not_found",
        404,
    )
    change = store.accept(owner, proposal["id"])
    assert change["origin"] == "proposal"
    (entry,) = store.view(owner).entries
    assert entry["reviewed"] is True and entry["origin"] == "auto"
    assert store.view(owner).proposals == ()
    # The accepted change is undoable like an auto-save.
    store.undo(owner, change["id"])
    assert store.view(owner).entries == ()
    second = store.propose(
        owner,
        [{"op": "add", "kind": "fact", "text": "Ở Huế"}],
        origin="explicit",
        reason="propose_mode",
    )
    store.reject(owner, second["id"])
    assert code_of(store.reject, owner, second["id"]) == (
        "memory_proposal_not_found",
        404,
    )
    late = store.propose(
        owner,
        [{"op": "add", "kind": "fact", "text": "Ở Hà Nội"}],
        origin="auto",
        reason="external_content",
    )
    clock.now += timedelta(days=7)
    assert code_of(store.accept, owner, late["id"]) == ("memory_proposal_expired", 409)
    assert store.view(owner).proposals == ()
    assert code_of(
        store.propose,
        owner,
        [{"op": "add", "kind": "fact", "text": ""}],
        origin="auto",
        reason="external_content",
    ) == ("memory_proposal_empty", 409)
    assert code_of(store.propose, owner, [], origin="auto", reason="nope") == (
        "memory_input_invalid",
        422,
    )
    for index in range(MAX_PROPOSALS + 2):
        store.propose(
            owner,
            [{"op": "add", "kind": "fact", "text": f"đề xuất {index}"}],
            origin="auto",
            reason="external_content",
        )
    proposals = store.view(owner).proposals
    assert len(proposals) == MAX_PROPOSALS
    assert proposals[0]["ops"][0]["text"] == "đề xuất 2"


def test_accept_of_a_proposal_that_became_a_duplicate_is_empty(store):
    owner = uuid4()
    proposal = store.propose(
        owner,
        [{"op": "add", "kind": "fact", "text": "Thích jazz"}],
        origin="auto",
        reason="external_content",
    )
    store.add(owner, "thích JAZZ", "preference", origin="owner_edit")
    assert code_of(store.accept, owner, proposal["id"]) == (
        "memory_proposal_empty",
        409,
    )
    assert store.view(owner).proposals == ()


def test_accept_at_capacity_keeps_the_proposal(store, monkeypatch):
    owner = uuid4()
    monkeypatch.setattr(harness_memory, "MAX_ENTRIES", 1)
    store.add(owner, "Một", "fact", origin="owner_edit")
    proposal = store.propose(
        owner,
        [{"op": "add", "kind": "fact", "text": "Hai"}],
        origin="auto",
        reason="external_content",
    )
    assert code_of(store.accept, owner, proposal["id"]) == ("memory_capacity", 409)
    assert len(store.view(owner).proposals) == 1


def test_settings_summary_and_staleness(store):
    owner = uuid4()
    for text in ("Một", "Hai", "Ba"):
        store.add(owner, text, "fact", origin="owner_edit")
    view = store.view(owner)
    assert view.stale is True
    store.set_summary(owner, "Tóm tắt.", built_from_revision=view.revision)
    view = store.view(owner)
    assert view.summary["text"] == "Tóm tắt." and view.stale is False
    # Settings and proposals do not make the summary stale; entry changes do.
    store.set_settings(owner, use_memory=False)
    store.propose(
        owner,
        [{"op": "add", "kind": "fact", "text": "Bốn"}],
        origin="auto",
        reason="external_content",
    )
    assert store.view(owner).stale is False
    store.add(owner, "Năm", "fact", origin="owner_edit")
    assert store.view(owner).stale is True
    assert code_of(
        store.set_summary, owner, "x" * (MAX_SUMMARY_CHARS + 1), built_from_revision=1
    ) == (
        "memory_input_invalid",
        422,
    )
    assert code_of(
        store.set_summary, owner, "token: ghp_" + "a" * 30, built_from_revision=1
    ) == (
        "memory_secret_refused",
        422,
    )
    assert code_of(store.set_settings, owner, use_memory="yes") == (
        "memory_input_invalid",
        422,
    )


def test_on_change_fires_after_entry_commits_only(tmp_path, clock):
    calls = []
    store = HarnessMemoryStore(
        tmp_path, clock=clock, on_change=lambda *a: calls.append(a)
    )
    owner = uuid4()
    store.add(owner, "Một", "fact", origin="owner_edit")
    store.set_settings(owner, auto_save=False)
    store.view(owner)
    assert calls == [(owner, 1)]

    def broken(*args):
        raise RuntimeError("callback")

    store.on_change = broken
    store.add(owner, "Hai", "fact", origin="owner_edit")
    assert len(store.view(owner).entries) == 2


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"[]",
        b'{"schema_version": 2}',
        json.dumps({"schema_version": 3}).encode(),
    ],
)
def test_a_corrupt_document_is_never_overwritten(store, tmp_path, content):
    owner = uuid4()
    path = path_of(tmp_path, owner)
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    assert code_of(store.view, owner) == ("memory_corrupt", 503)
    assert code_of(store.add, owner, "Một", "fact", origin="owner_edit") == (
        "memory_corrupt",
        503,
    )
    assert code_of(store.reset, owner) == ("memory_corrupt", 503)
    assert path.read_bytes() == content


def test_a_symlinked_or_oversized_document_is_refused(store, tmp_path):
    owner, other = uuid4(), uuid4()
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(harness_memory.empty_document()))
    path = path_of(tmp_path, owner)
    path.parent.mkdir(parents=True)
    path.symlink_to(target)
    assert code_of(store.view, owner) == ("memory_corrupt", 503)
    big = path_of(tmp_path, other)
    big.parent.mkdir(parents=True)
    big.write_bytes(b" " * (MAX_FILE_BYTES + 1))
    assert code_of(store.view, other) == ("memory_too_large", 413)


def test_unavailable_store(tmp_path):
    assert code_of(HarnessMemoryStore(None).view, uuid4()) == (
        "memory_unavailable",
        503,
    )
    assert code_of(HarnessMemoryStore(tmp_path).view, "not-a-uuid") == (
        "memory_unavailable",
        503,
    )


def test_v1_file_is_migrated_once_and_kept(store, tmp_path):
    owner = uuid4()
    legacy = tmp_path / "memory" / f"{owner}.md"
    legacy.parent.mkdir(parents=True)
    long_line = " ".join(["từ"] * 300)
    legacy.write_text(
        "- Tên là Leiz\n\n* Thích trà\n• Ở Huế\nMật khẩu là hunter22\n- tên LÀ leiz\n"
        + long_line
        + "\n"
    )
    view = store.view(owner)
    texts = [entry["text"] for entry in view.entries]
    short = {text for text in texts if "từ" not in text}
    # The secret line and the duplicate are dropped; entries share one timestamp.
    assert short == {"Tên là Leiz", "Thích trà", "Ở Huế"}
    assert all(len(text) <= MAX_ENTRY_CHARS for text in texts)
    assert sum(text.count("từ") for text in texts) == 300 and len(texts) == 5
    assert {entry["origin"] for entry in view.entries} == {"owner_edit"}
    assert {entry["kind"] for entry in view.entries} == {"fact"}
    assert not legacy.exists()
    assert (tmp_path / "memory" / f"{owner}.md.v1-migrated").exists()
    journal = json.loads(path_of(tmp_path, owner).read_text())["changes"]
    assert [item["origin"] for item in journal] == ["migration"]
    assert code_of(store.undo, owner, journal[0]["id"]) == (
        "memory_change_not_undoable",
        409,
    )
    # A second store instance reads the migrated document, not the renamed file.
    assert len(HarnessMemoryStore(tmp_path).view(owner).entries) == len(texts)


def test_an_empty_v1_file_gives_an_empty_document(store, tmp_path):
    owner = uuid4()
    legacy = tmp_path / "memory" / f"{owner}.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"")
    view = store.view(owner)
    assert view.entries == ()
    assert path_of(tmp_path, owner).exists()
    assert (tmp_path / "memory" / f"{owner}.md.v1-migrated").exists()


def test_concurrent_threads_and_two_instances_lose_no_write(tmp_path):
    owner = uuid4()
    stores = [HarnessMemoryStore(tmp_path), HarnessMemoryStore(tmp_path)]
    errors = []

    def worker(index):
        try:
            for step in range(10):
                stores[index % 2].add(
                    owner, f"luồng {index} bước {step}", "fact", origin="auto"
                )
        except Exception as error:  # pragma: no cover - reported below
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    view = stores[0].view(owner)
    assert view.usage["entries"] == 80 and view.revision == 80


def test_the_pre_v2_remember_shim_is_gone(store):
    """ADR-207: memory.remember saves through add/propose; the whole-file shim was removed."""
    assert not hasattr(store, "remember")
