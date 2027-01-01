"""Exercise the disk artifact store: manifests, owner isolation, quota, LRU, run limit and recovery (ADR-202)."""

import hashlib
import json
import logging
import os
from itertools import count
from uuid import UUID, uuid4

import pytest

from src.infrastructure import artifact_store
from src.infrastructure.artifact_store import ArtifactStore, ArtifactStoreError
from src.infrastructure.harness_history import HarnessHistoryStore, HistoryError
from src.infrastructure.page_store import PageStore

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def ticking():
    """Return a clock whose timestamps strictly increase, so LRU order is deterministic."""
    numbers = count()
    return lambda: f"2026-11-30T00:00:00.{next(numbers):06d}+00:00"


@pytest.fixture
def state(tmp_path):
    """Return a private state directory like the harness uses."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    return root


def open_store(state, **options):
    """Open a store with a deterministic clock and no free-space reserve unless asked."""
    options.setdefault("clock", ticking())
    options.setdefault("free_reserve_bytes", 0)
    return ArtifactStore(state, **options)


def test_put_list_get_open_and_remove_round_trip(state):
    """An artifact is visible with its manifest, downloads byte for byte and can be removed."""
    store = open_store(state)
    owner, run = uuid4(), uuid4()
    row = store.put(
        owner, b"hello", name="Báo cáo.md", tool="doc.create_text", run_id=run
    )
    identifier = UUID(row["id"])
    assert row["media_type"] == "text/markdown"
    assert row["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert row["size"] == 5 and row["kind"] == "artifact" and row["source"] == "tool"
    assert row["run_id"] == str(run) and "owner_id" not in row
    assert store.list(owner) == [row]
    assert store.get(owner, identifier) == row
    manifest, stream = store.open(owner, identifier)
    with stream:
        assert stream.read() == b"hello"
    assert manifest["last_used_at"] > row["last_used_at"]
    on_disk = state / "artifacts" / str(owner)
    assert sorted(os.listdir(on_disk)) == sorted([row["id"], row["id"] + ".json"])
    assert oct(os.stat(on_disk).st_mode & 0o777) == "0o700"
    assert oct(os.stat(on_disk / row["id"]).st_mode & 0o777) == "0o600"
    assert json.loads((on_disk / (row["id"] + ".json")).read_text())["owner_id"] == str(
        owner
    )
    assert store.remove(owner, identifier) == {"removed": True}
    assert store.list(owner) == []
    assert os.listdir(on_disk) == []
    with pytest.raises(ArtifactStoreError) as error:
        store.get(owner, identifier)
    assert (error.value.code, error.value.status) == ("artifact_not_found", 404)
    store.close()


def test_other_owners_and_other_kinds_look_absent(state):
    """Another owner's identifier and an uploaded file are both not found as artifacts."""
    store = open_store(state)
    owner, other = uuid4(), uuid4()
    row = store.put(owner, b"x", name="a.txt")
    upload = store.put(owner, b"y", name="b.csv", kind="files", source="upload")
    for caller, identifier in ((other, row["id"]), (owner, upload["id"])):
        for operation in (store.get, store.open, store.remove):
            with pytest.raises(ArtifactStoreError) as error:
                operation(caller, UUID(identifier))
            assert error.value.code == "artifact_not_found"
    assert store.list(other) == []
    assert [item["id"] for item in store.list(owner, "files")] == [upload["id"]]
    assert store.get(owner, UUID(upload["id"]), "files")["kind"] == "file"
    store.close()


@pytest.mark.parametrize(
    "name,code",
    [
        ("../escape.md", "invalid_artifact_name"),
        ("a/b.md", "invalid_artifact_name"),
        ("a\\b.md", "invalid_artifact_name"),
        (".hidden.md", "invalid_artifact_name"),
        ("trailing.md.", "invalid_artifact_name"),
        (" padded.md", "invalid_artifact_name"),
        ("line\nbreak.md", "invalid_artifact_name"),
        ("CON.md", "invalid_artifact_name"),
        ("noext", "invalid_artifact_name"),
        ("x" * 253 + ".md", "invalid_artifact_name"),
        ("tool.exe", "artifact_type_unsupported"),
        ("macro.docm", "artifact_type_unsupported"),
        ("é.md", "invalid_artifact_name"),
    ],
)
def test_unsafe_names_are_refused_before_any_write(state, name, code):
    """Path syntax, control characters, reserved and non-NFC names never reach the disk."""
    store = open_store(state)
    owner = uuid4()
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"x", name=name)
    assert error.value.code == code
    assert not (state / "artifacts" / str(owner)).exists()
    store.close()


@pytest.mark.parametrize(
    "options,code",
    [
        (dict(source="network"), "invalid_artifact_request"),
        (dict(tool="Bad Tool"), "invalid_artifact_request"),
        (dict(run_id="not-a-uuid"), "invalid_artifact_request"),
        (dict(edited_from="not-a-uuid"), "invalid_artifact_request"),
        (dict(kind="other"), "invalid_artifact_request"),
    ],
)
def test_invalid_provenance_is_refused(state, options, code):
    """Only the closed source set, a bounded tool name and a UUID run are recorded."""
    store = open_store(state)
    with pytest.raises(ArtifactStoreError) as error:
        store.put(uuid4(), b"x", name="a.txt", **options)
    assert error.value.code == code
    store.close()


def test_empty_and_oversized_content_is_refused(state, monkeypatch):
    """Zero bytes and anything above the per-item limit are refused with finite codes."""
    monkeypatch.setattr(artifact_store, "MAX_ITEM_BYTES", 8)
    store = open_store(state)
    owner = uuid4()
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"", name="a.txt")
    assert (error.value.code, error.value.status) == ("artifact_empty", 422)
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"123456789", name="a.txt")
    assert (error.value.code, error.value.status) == ("artifact_too_large", 413)
    assert store.put(owner, b"12345678", name="a.txt")["size"] == 8
    store.close()


def test_one_run_keeps_at_most_four_artifacts(state):
    """The fifth artifact of the same run is refused; another run is not affected."""
    store = open_store(state)
    owner, run = uuid4(), uuid4()
    for number in range(4):
        store.put(owner, b"x", name=f"a{number}.txt", run_id=run)
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"x", name="a5.txt", run_id=run)
    assert (error.value.code, error.value.status) == ("artifact_run_limit", 429)
    store.put(owner, b"x", name="other.txt", run_id=uuid4())
    store.put(owner, b"x", name="no-run.txt")
    assert len(store.list(owner)) == 6
    store.close()


def test_quota_evicts_least_recently_used_items_of_that_owner_only(state, caplog):
    """A new item that would exceed the quota removes the owner's oldest-used items first."""
    caplog.set_level(logging.INFO)
    store = open_store(state, quota_bytes=10)
    owner, other = uuid4(), uuid4()
    first = store.put(owner, b"1234", name="first.txt")
    second = store.put(owner, b"1234", name="second.txt")
    foreign = store.put(other, b"123456789", name="foreign.txt")
    _, stream = store.open(owner, UUID(first["id"]))
    stream.close()
    third = store.put(owner, b"1234", name="third.txt")
    remaining = {row["id"] for row in store.list(owner)}
    assert remaining == {first["id"], third["id"]}
    assert second["id"] not in remaining
    assert store.get(other, UUID(foreign["id"]))["size"] == 9
    assert store.summary(owner) == dict(used_bytes=8, quota_bytes=10)
    assert "artifact_store_evicted" in caplog.text
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"12345678901", name="huge.txt")
    assert error.value.code == "artifact_too_large"
    store.close()


def test_free_space_reserve_refuses_without_writing(state):
    """A filesystem that would drop below the reserve answers 507 and keeps nothing."""
    store = open_store(state, free_reserve_bytes=2**62)
    owner = uuid4()
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"x", name="a.txt")
    assert (error.value.code, error.value.status) == ("artifact_store_full", 507)
    assert store.list(owner) == []
    store.close()


def test_restart_reindexes_and_cleans_crash_leftovers(state, caplog):
    """Valid items survive; temporaries and content without a manifest are removed at open."""
    caplog.set_level(logging.INFO)
    store = open_store(state)
    owner = uuid4()
    kept = store.put(owner, b"kept", name="kept.txt")
    store.close()
    directory = state / "artifacts" / str(owner)
    orphan = str(uuid4())
    (directory / orphan).write_bytes(b"orphan")
    (directory / "pending-abc").write_bytes(b"temp")
    reopened = open_store(state)
    assert [row["id"] for row in reopened.list(owner)] == [kept["id"]]
    assert sorted(os.listdir(directory)) == sorted([kept["id"], kept["id"] + ".json"])
    assert "artifact_store_orphan_removed" in caplog.text
    reopened.close()


def test_invalid_manifests_are_hidden_but_still_count(state, caplog):
    """A tampered manifest is never served, and its bytes still count against the quota."""
    store = open_store(state, quota_bytes=100)
    owner = uuid4()
    row = store.put(owner, b"0123456789", name="a.txt")
    store.close()
    path = state / "artifacts" / str(owner) / (row["id"] + ".json")
    manifest = json.loads(path.read_text())
    manifest["owner_id"] = str(uuid4())
    path.write_text(json.dumps(manifest))
    reopened = open_store(state, quota_bytes=100)
    assert reopened.list(owner) == []
    assert reopened.summary(owner)["used_bytes"] >= 10 + path.stat().st_size
    assert "artifact_store_invalid_entries count=1" in caplog.text
    reopened.close()


def test_changed_content_is_refused_on_download(state):
    """Bytes that no longer match the manifest digest are never returned."""
    store = open_store(state)
    owner = uuid4()
    row = store.put(owner, b"original", name="a.txt")
    (state / "artifacts" / str(owner) / row["id"]).write_bytes(b"tampered")
    with pytest.raises(ArtifactStoreError) as error:
        store.open(owner, UUID(row["id"]))
    assert (error.value.code, error.value.status) == ("artifact_unavailable", 503)
    store.close()


def test_symlinked_owner_directory_is_refused(state, tmp_path):
    """A link planted in place of an owner directory makes the store refuse to open."""
    store = open_store(state)
    store.close()
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    os.symlink(target, state / "artifacts" / str(uuid4()))
    with pytest.raises(ArtifactStoreError) as error:
        open_store(state)
    assert error.value.code == "artifact_store_unavailable"


def test_shared_or_foreign_directory_is_refused(state):
    """A group- or world-accessible store directory is not trusted."""
    (state / "artifacts").mkdir(mode=0o700)
    os.chmod(state / "artifacts", 0o750)
    with pytest.raises(ArtifactStoreError) as error:
        open_store(state)
    assert error.value.code == "artifact_store_unavailable"


def test_second_process_cannot_open_the_same_store(state):
    """The exclusive lock keeps two processes from evicting under each other."""
    store = open_store(state)
    with pytest.raises(ArtifactStoreError):
        open_store(state)
    store.close()
    open_store(state).close()


def test_write_failure_leaves_nothing_visible(state, monkeypatch):
    """A failed manifest write removes the content and reports a finite error."""
    store = open_store(state)
    owner = uuid4()
    original = ArtifactStore.publish
    calls = []

    def failing(dirfd, name, data):
        """Write the content, then fail the manifest publication."""
        calls.append(name)
        if name.endswith(".json"):
            raise OSError("disk")
        return original(dirfd, name, data)

    monkeypatch.setattr(ArtifactStore, "publish", staticmethod(failing))
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"x", name="a.txt")
    assert error.value.code == "artifact_store_unavailable"
    assert store.list(owner) == []
    assert os.listdir(state / "artifacts" / str(owner)) == []
    store.close()


def test_audit_logs_carry_no_names_or_content(state, caplog):
    """Store logs hold identifiers, sizes and media types, never names or bytes."""
    caplog.set_level(logging.INFO)
    store = open_store(state)
    owner = uuid4()
    row = store.put(owner, b"Secret ledger", name="Bi-mat.txt")
    _, stream = store.open(owner, UUID(row["id"]))
    stream.close()
    store.remove(owner, UUID(row["id"]))
    assert "artifact_stored" in caplog.text and "artifact_removed" in caplog.text
    for secret in ("Secret ledger", "Bi-mat", row["sha256"]):
        assert secret not in caplog.text
    store.close()


def test_history_store_accepts_the_store_directories(state):
    """Run history ignores the artifact and skill directories but still refuses unknown entries."""
    history = HarnessHistoryStore(state)
    store = open_store(state)
    (state / "skills").mkdir(mode=0o700)
    assert history.load() == []
    history.close()
    HarnessHistoryStore(state).close()
    store.close()
    (state / "skills").rmdir()
    (state / "skills").write_text("not a directory")
    with pytest.raises(HistoryError):
        HarnessHistoryStore(state)


def test_full_disk_refusal_keeps_the_owners_items(state):
    """An owner at quota on a disk below the reserve loses nothing when the write is refused."""
    store = open_store(state, quota_bytes=8)
    owner = uuid4()
    rows = [store.put(owner, b"1234", name=f"{n}.txt") for n in range(2)]
    store.reserve = 2**62
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"1234", name="new.txt")
    assert (error.value.code, error.value.status) == ("artifact_store_full", 507)
    assert {row["id"] for row in store.list(owner)} == {row["id"] for row in rows}
    directory = state / "artifacts" / str(owner)
    assert not [name for name in os.listdir(directory) if name.startswith("pending-")]
    store.close()


def test_infeasible_quota_refuses_before_evicting(state):
    """Unindexed bytes that leave no room even after eviction delete nothing."""
    store = open_store(state, quota_bytes=10)
    owner = uuid4()
    row = store.put(owner, b"1234", name="a.txt")
    store.unindexed[str(owner)] = 8
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"1234", name="b.txt")
    assert (error.value.code, error.value.status) == ("artifact_quota_exceeded", 413)
    assert [item["id"] for item in store.list(owner)] == [row["id"]]
    store.close()


def test_eviction_counts_freed_bytes_toward_the_reserve(state, monkeypatch):
    """Eviction that frees enough disk lets the write proceed, as before the reorder."""
    store = open_store(state, quota_bytes=8, free_reserve_bytes=100)
    owner = uuid4()
    old = store.put(owner, b"12345678", name="old.txt")
    monkeypatch.setattr(store, "free_bytes", lambda: 100)
    new = store.put(owner, b"12345678", name="new.txt")
    assert [row["id"] for row in store.list(owner)] == [new["id"]]
    assert old["id"] != new["id"]
    store.close()


def blocking_digest(entered, release):
    """Return a sha256 stand-in that pauses on its first update until released."""
    real = hashlib.sha256

    class Digest:
        def __init__(self, data=b""):
            self.inner = real(data)
            self.paused = False

        def update(self, data):
            if not self.paused:
                self.paused = True
                entered.set()
                assert release.wait(5)
            self.inner.update(data)

        def hexdigest(self):
            return self.inner.hexdigest()

    return Digest


def test_open_hashes_without_holding_the_lock(state, monkeypatch):
    """Listings answer while a large download is being hashed."""
    import threading

    store = open_store(state)
    owner = uuid4()
    row = store.put(owner, b"content", name="a.txt")
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(
        artifact_store.hashlib, "sha256", blocking_digest(entered, release)
    )
    result = {}

    def opener():
        result["opened"] = store.open(owner, UUID(row["id"]))

    worker = threading.Thread(target=opener)
    worker.start()
    assert entered.wait(5)
    listed = []
    lister = threading.Thread(target=lambda: listed.append(store.list(owner)))
    lister.start()
    lister.join(2)
    release.set()
    worker.join(5)
    assert listed and listed[0][0]["id"] == row["id"]
    result["opened"][1].close()
    store.close()


def test_item_removed_while_hashing_is_not_found(state, monkeypatch):
    """A download racing a delete answers 404 and never recreates the manifest."""
    import threading

    store = open_store(state)
    owner = uuid4()
    row = store.put(owner, b"content", name="a.txt")
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(
        artifact_store.hashlib, "sha256", blocking_digest(entered, release)
    )
    errors = []

    def opener():
        try:
            store.open(owner, UUID(row["id"]))
        except ArtifactStoreError as error:
            errors.append(error)

    worker = threading.Thread(target=opener)
    worker.start()
    assert entered.wait(5)
    store.remove(owner, UUID(row["id"]))
    release.set()
    worker.join(5)
    assert [(error.code, error.status) for error in errors] == [
        ("artifact_not_found", 404)
    ]
    assert os.listdir(state / "artifacts" / str(owner)) == []
    store.close()


def test_put_writes_content_without_holding_the_lock(state, monkeypatch):
    """Listings answer while a new item's bytes are written and synced."""
    import threading

    store = open_store(state)
    owner = uuid4()
    entered, release = threading.Event(), threading.Event()
    original = ArtifactStore.stage

    def slow_stage(dirfd, data):
        entered.set()
        assert release.wait(5)
        return original(dirfd, data)

    monkeypatch.setattr(ArtifactStore, "stage", staticmethod(slow_stage))
    worker = threading.Thread(target=lambda: store.put(owner, b"x", name="a.txt"))
    worker.start()
    assert entered.wait(5)
    listed = []
    lister = threading.Thread(target=lambda: listed.append(store.list(owner)))
    lister.start()
    lister.join(2)
    release.set()
    worker.join(5)
    assert listed == [[]]
    assert len(store.list(owner)) == 1
    store.close()


@pytest.mark.skipif(not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap")
def test_sandboxed_reader_cannot_write_back_to_stored_content(state, tmp_path):
    """A compromised parser given the opened stream cannot reopen any descriptor to change it."""
    import subprocess

    from src.infrastructure.file_verifier import sandbox_command
    from src.infrastructure.sandbox_process import run_sandbox

    store = open_store(state)
    owner = uuid4()
    row = store.put(owner, b"ORIGINAL", name="a.pdf")
    script = (
        "import os\n"
        "hits = 0\n"
        "for pid in [p for p in os.listdir('/proc') if p.isdigit()]:\n"
        "    for fd in ('0', '3', '4', '5'):\n"
        "        try:\n"
        "            out = os.open(f'/proc/{pid}/fd/{fd}', os.O_WRONLY)\n"
        "        except OSError:\n"
        "            continue\n"
        "        try:\n"
        "            os.write(out, b'TAMPERED')\n"
        "        except OSError:\n"
        "            pass\n"
        "        os.close(out)\n"
    )
    _, stream = store.open(owner, UUID(row["id"]))
    with stream, (tmp_path / "out").open("wb") as output:
        result = run_sandbox(
            sandbox_command(["/venv/bin/python", "-c", script]),
            stdin=stream,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=30,
            env={},
            close_fds=True,
            start_new_session=True,
        )
    assert result.returncode == 0
    path = state / "artifacts" / str(owner) / row["id"]
    assert path.read_bytes() == b"ORIGINAL"
    _, reopened = store.open(owner, UUID(row["id"]))
    with reopened:
        assert reopened.read() == b"ORIGINAL"
    store.close()


def test_reuse_returns_the_same_kept_file_and_marks_it_used(state, caplog):
    """Re-keeping identical bytes under the same name reuses the item instead of filling the quota."""
    caplog.set_level(logging.INFO)
    store = open_store(state, quota_bytes=12)
    owner = uuid4()
    first = store.put(owner, b"same", name="a.pdf", kind="files", source="upload")
    other = store.put(owner, b"else", name="b.pdf", kind="files", source="upload")
    again = store.put(
        owner, b"same", name="a.pdf", kind="files", source="upload", reuse=True
    )
    assert again["id"] == first["id"] and again["last_used_at"] > first["last_used_at"]
    assert store.summary(owner)["used_bytes"] == 8
    assert "artifact_reused" in caplog.text
    # A different name or different bytes is a new item; the reused one is now the newest used.
    renamed = store.put(
        owner, b"same", name="c.pdf", kind="files", source="upload", reuse=True
    )
    assert renamed["id"] != first["id"]
    assert {row["id"] for row in store.list(owner, "files")} == {
        first["id"],
        renamed["id"],
        other["id"],
    }
    store.put(owner, b"more", name="d.pdf", kind="files", source="upload", reuse=True)
    assert other["id"] not in {row["id"] for row in store.list(owner, "files")}
    # Reuse never crosses owners or kinds.
    stranger = store.put(
        uuid4(), b"same", name="a.pdf", kind="files", source="upload", reuse=True
    )
    assert stranger["id"] != first["id"]
    store.close()


def test_an_edited_copy_keeps_the_file_it_was_made_from(state):
    """A copy of a copy names the first file, across a restart; other items name none."""
    store = open_store(state)
    owner = uuid4()
    first = store.put(owner, b"1", name="a.txt", kind="files", source="upload")
    copy = store.put(owner, b"2", name="b.txt", edited_from=UUID(first["id"]))
    second = store.put(owner, b"3", name="c.txt", edited_from=UUID(copy["id"]))
    # What another owner's item says of its own source is never read.
    foreign = store.put(uuid4(), b"4", name="d.txt", edited_from=UUID(copy["id"]))
    assert "edited_from" not in first and foreign["edited_from"] == copy["id"]
    store.close()
    store = open_store(state)
    rows = {row["name"]: row.get("edited_from") for row in store.list(owner)}
    assert rows == {"b.txt": first["id"], "c.txt": first["id"]}
    path = state / "artifacts" / str(owner) / f"{second['id']}.json"
    path.write_text(path.read_text().replace(first["id"], "x"))
    store.close()
    store = open_store(state)
    assert [row["name"] for row in store.list(owner)] == ["b.txt"]
    store.close()


def test_tool_write_never_evicts_the_owners_uploads(state):
    """A tool artifact over quota evicts only older tool artifacts, never kept uploads."""
    store = open_store(state, quota_bytes=10)
    owner = uuid4()
    upload = store.put(owner, b"1234", name="kept.pdf", kind="files", source="upload")
    old_tool = store.put(owner, b"1234", name="old.png", tool="image.generate")
    new_tool = store.put(owner, b"1234", name="new.png", tool="image.generate")
    assert [row["id"] for row in store.list(owner, "files")] == [upload["id"]]
    assert [row["id"] for row in store.list(owner)] == [new_tool["id"]]
    assert old_tool["id"] not in {row["id"] for row in store.list(owner)}
    store.close()


def test_tool_write_is_refused_when_only_uploads_could_make_room(state):
    """With no tool artifact left to evict, the tool write is refused and uploads stay."""
    store = open_store(state, quota_bytes=10)
    owner = uuid4()
    uploads = [
        store.put(owner, b"1234", name=f"{n}.pdf", kind="files", source="upload")
        for n in range(2)
    ]
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"1234", name="new.png", tool="image.generate")
    assert (error.value.code, error.value.status) == ("artifact_quota_exceeded", 413)
    assert {row["id"] for row in store.list(owner, "files")} == {
        row["id"] for row in uploads
    }
    assert store.list(owner) == []
    directory = state / "artifacts" / str(owner)
    assert not directory.exists() or not [
        name for name in os.listdir(directory) if name.startswith("pending-")
    ]
    store.close()


def test_tool_write_at_quota_keeps_uploads_even_if_tool_items_are_too_small(state):
    """Evicting every tool artifact is still not enough: refused, nothing deleted."""
    store = open_store(state, quota_bytes=10)
    owner = uuid4()
    upload = store.put(
        owner, b"12345678", name="big.pdf", kind="files", source="upload"
    )
    tool = store.put(owner, b"12", name="small.png", tool="image.generate")
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"123", name="new.png", tool="image.generate")
    assert error.value.code == "artifact_quota_exceeded"
    assert [row["id"] for row in store.list(owner, "files")] == [upload["id"]]
    assert [row["id"] for row in store.list(owner)] == [tool["id"]]
    store.close()


def test_upload_write_keeps_evicting_any_least_recently_used_item(state):
    """Uploads keep the earlier behaviour: the owner's oldest-used item goes, whatever made it."""
    store = open_store(state, quota_bytes=8)
    owner = uuid4()
    store.put(owner, b"1234", name="b.png", tool="image.generate")
    first = store.put(owner, b"1234", name="a.pdf", kind="files", source="upload")
    store.put(owner, b"1234", name="c.pdf", kind="files", source="upload")
    assert store.list(owner) == []
    assert first["id"] in {row["id"] for row in store.list(owner, "files")}
    store.put(owner, b"1234", name="d.pdf", kind="files", source="upload")
    assert first["id"] not in {row["id"] for row in store.list(owner, "files")}
    store.close()


def test_tool_write_at_the_item_limit_evicts_only_tool_artifacts(state, monkeypatch):
    """At the per-owner item count, a tool write evicts a tool artifact or is refused."""
    monkeypatch.setattr(artifact_store, "MAX_OWNER_ITEMS", 3)
    store = open_store(state)
    owner = uuid4()
    uploads = [
        store.put(owner, b"u", name=f"{n}.pdf", kind="files", source="upload")
        for n in range(2)
    ]
    old_tool = store.put(owner, b"t", name="old.png", tool="image.generate")
    new_tool = store.put(owner, b"t", name="new.png", tool="image.generate")
    assert [row["id"] for row in store.list(owner)] == [new_tool["id"]]
    assert old_tool["id"] != new_tool["id"]
    assert {row["id"] for row in store.list(owner, "files")} == {
        row["id"] for row in uploads
    }
    store.remove(owner, UUID(new_tool["id"]))
    store.put(owner, b"u", name="third.pdf", kind="files", source="upload")
    with pytest.raises(ArtifactStoreError) as error:
        store.put(owner, b"t", name="refused.png", tool="image.generate")
    assert (error.value.code, error.value.status) == ("artifact_quota_exceeded", 413)
    assert len(store.list(owner, "files")) == 3 and store.list(owner) == []
    # An upload at the same limit still evicts the oldest-used item as before.
    store.put(owner, b"u", name="fourth.pdf", kind="files", source="upload")
    assert uploads[0]["id"] not in {row["id"] for row in store.list(owner, "files")}
    store.close()


def test_a_song_is_kept_as_an_mp3(state):
    """ADR-234: music.generate keeps audio/mpeg under its own suffix."""
    store = open_store(state)
    row = store.put(uuid4(), b"ID3", name="nhac-mua-he.mp3", tool="music.generate")
    assert row["media_type"] == "audio/mpeg" and row["name"] == "nhac-mua-he.mp3"
    store.close()


class Pages:
    """Stand in for the page store and note what is forgotten while the item is already gone."""

    def __init__(self, store):
        """Watch one artifact store."""
        self.store, self.calls = store, []

    def forget(self, owner, sha256):
        """Record the call; the item must be out of the index and the lock still held."""
        assert self.store.lock._is_owned()
        assert all(
            (row["owner_id"], row["sha256"]) != (owner, sha256)
            for row in self.store.items.values()
        )
        self.calls.append((owner, sha256))


def test_deleting_and_evicting_a_file_forget_its_pages(state):
    """Both ways out of the store drop the page text of exactly that file."""
    store = open_store(state, quota_bytes=10)
    store.pages = pages = Pages(store)
    owner = uuid4()
    first, second = (
        store.put(owner, content, name="a.pdf", kind="files", source="upload")
        for content in (b"11111", b"22222")
    )
    store.remove(owner, UUID(first["id"]), "files")
    assert pages.calls == [(str(owner), first["sha256"])]
    store.put(owner, b"3333333333", name="b.pdf", kind="files", source="upload")
    assert pages.calls[1:] == [(str(owner), second["sha256"])]
    store.close()


def test_pages_stay_while_the_owner_keeps_the_same_bytes(state):
    """The last copy of one owner takes the pages along; another owner's copy does not count."""
    store = open_store(state)
    store.pages = pages = Pages(store)
    owner, other = uuid4(), uuid4()
    one = store.put(owner, b"same", name="a.pdf", kind="files", source="upload")
    two = store.put(owner, b"same", name="b.pdf", kind="files", source="upload")
    store.put(other, b"same", name="a.pdf", kind="files", source="upload")
    store.remove(owner, UUID(one["id"]), "files")
    assert pages.calls == []
    store.remove(owner, UUID(two["id"]), "files")
    assert pages.calls == [(str(owner), one["sha256"])]
    store.close()


def test_pages_that_cannot_be_forgotten_do_not_stop_the_deletion(state, caplog):
    """The file goes, and the log has a type name but no message, name or whole digest."""

    class Broken:
        """Fail every removal."""

        def forget(self, owner, sha256):
            """Raise with a message that must not be logged."""
            raise RuntimeError("private detail")

    store = open_store(state)
    store.pages = Broken()
    owner = uuid4()
    row = store.put(owner, b"x", name="Bi-mat.pdf", kind="files", source="upload")
    assert store.remove(owner, UUID(row["id"]), "files") == {"removed": True}
    assert store.list(owner, "files") == []
    assert "artifact_pages_forget_failed" in caplog.text
    assert "error=RuntimeError" in caplog.text
    for secret in ("private detail", "Bi-mat", row["sha256"]):
        assert secret not in caplog.text
    store.close()


def test_real_pages_go_with_the_file_and_sweep_needs_a_clean_scan(state, tmp_path):
    """Deletion empties the page store, and a damaged manifest is visible to the caller of sweep."""
    store, owner = open_store(state), uuid4()
    store.pages = pages = PageStore(tmp_path / "pages", "reader", reserve_bytes=0)
    row = store.put(owner, b"scan", name="a.pdf", kind="files", source="upload")
    kept = store.put(owner, b"kept", name="b.pdf", kind="files", source="upload")
    for item in (row, kept):
        pages.open_record(owner, item["sha256"], "pdf", 1, 1, [], [])
    store.remove(owner, UUID(row["id"]), "files")
    assert [record["sha256"] for record in pages.records()] == [kept["sha256"]]
    assert store.invalid == 0
    store.close()
    (state / "files" / str(owner) / (kept["id"] + ".json")).write_bytes(b"{")
    reopened = open_store(state)
    assert reopened.invalid == 1
    reopened.close()
    pages.close()
