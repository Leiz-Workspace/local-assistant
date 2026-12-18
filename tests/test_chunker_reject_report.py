"""The read-only chunker refusal report (scripts/chunker_reject_report.py, ADR-221 PR 5b)."""

import importlib.util
import os
from pathlib import Path
from uuid import UUID

from src.infrastructure.artifact_store import ArtifactStore
from tests.test_harness_index_chunk_ladder import SELECTION

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "chunker_reject_report", ROOT / "scripts/chunker_reject_report.py"
)
report_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(report_module)
OWNER = UUID(int=7)


def snapshot(root):
    return sorted(
        (str(path.relative_to(root)), path.stat().st_mtime_ns, path.stat().st_size)
        for path in Path(root).rglob("*")
    )


def test_the_report_counts_ladder_outcomes_without_writing_the_library(tmp_path):
    state = tmp_path / "state"
    store = ArtifactStore(state)
    note = ("# Ghi chú\n" + "Một câu ngắn về sao lưu dữ liệu. " * 80).encode()
    store.put(OWNER, note, name="ghi-chu.md", kind="files", source="upload")
    # One line longer than every ladder size: chunks fit, so tokens decide (no preflight).
    store.put(OWNER, b"x" * 5000, name="dai.txt", kind="files", source="upload")
    store.put(OWNER, b"\x89PNG", name="anh.png", kind="files", source="upload")
    before = snapshot(state)
    # The live store keeps its lock; the report never needs it.
    result = report_module.report(state, selection=SELECTION)
    store.close()
    assert snapshot(state) == before
    assert result["files"] == 2 and result["suffixes"] == {"md": 1, "txt": 1}
    for chunker in ("structured-chunks-v1", "structured-chunks-v2"):
        entry = result["chunkers"][chunker]
        assert entry["ladder"] == {"accepted_2048": 2}
        assert entry["per_size"]["2048"] == {"ok": 2}
    v1 = result["chunkers"]["structured-chunks-v1"]["chunks_when_ok"]
    v2 = result["chunkers"]["structured-chunks-v2"]["chunks_when_ok"]
    assert v2["512"] >= v1["512"] > 0
    assert "ghi-chu" not in str(result) and str(OWNER) not in str(result)


def test_the_ladder_replay_matches_the_index_service():
    sizes = report_module.CHUNK_BYTES_LADDER
    over = {size: ("token_over", None) for size in sizes}
    assert report_module.ladder_outcome(over) == "index_token_limit"
    first = {**over, sizes[0]: ("chunk_limits_exceeded", None)}
    assert report_module.ladder_outcome(first) == "chunk_limits_exceeded"
    later = {**over, sizes[2]: ("chunk_limits_exceeded", None)}
    assert report_module.ladder_outcome(later) == "index_chunk_limit"
    fits = {**over, sizes[1]: ("ok", 3)}
    assert report_module.ladder_outcome(fits) == f"accepted_{sizes[1]}"


def test_a_tampered_file_is_refused(tmp_path):
    state = tmp_path / "state"
    store = ArtifactStore(state)
    row = store.put(OWNER, b"noi dung", name="a.txt", kind="files", source="upload")
    store.close()
    path = state / "files" / str(OWNER) / row["id"]
    os.chmod(path, 0o600)
    path.write_bytes(b"NOI DUNG")
    library = report_module.ReadOnlyFiles(state)
    try:
        library.open(OWNER, UUID(row["id"]), "files")
    except ValueError as error:
        assert str(error) == "content_mismatch"
    else:
        raise AssertionError("tampered content was read")


def test_bad_entries_are_counted_never_crash_or_named(tmp_path, capsys, monkeypatch):
    import json

    state = tmp_path / "state"
    store = ArtifactStore(state)
    rows = [
        store.put(OWNER, f"tệp {n} nội dung".encode(), name=f"t{n}.txt", kind="files")
        for n in range(5)
    ]
    store.close()
    folder = state / "files" / str(OWNER)
    # A bad name and an unhashable source: the live store skips both manifests.
    for row, field, value in ((rows[0], "name", "x/y.txt"), (rows[1], "source", ["a"])):
        path = folder / f"{row['id']}.json"
        os.chmod(path, 0o600)
        path.write_text(json.dumps({**row, "owner_id": str(OWNER), field: value}))
    # A second hard link: ArtifactStore.load_manifest refuses it.
    os.link(folder / rows[2]["id"], tmp_path / "link")
    library = report_module.ReadOnlyFiles(state)
    assert library.skipped == 3 and len(library.items) == 2
    # Content that vanishes after the manifests were read.
    real_open = report_module.ReadOnlyFiles.open

    def vanishing(self, owner, file_id, kind):
        if str(file_id) == rows[3]["id"]:
            (folder / rows[3]["id"]).unlink(missing_ok=True)
        return real_open(self, owner, file_id, kind)

    monkeypatch.setattr(report_module.ReadOnlyFiles, "open", vanishing)
    result = report_module.report(state, selection=SELECTION)
    assert result["manifests_skipped"] == 3
    assert result["files"] == 2 and result["files_unreadable"] == 1
    entry = result["chunkers"]["structured-chunks-v1"]
    assert entry["ladder"] == {"accepted_2048": 1, "unreadable": 1}
    text = json.dumps(result) + capsys.readouterr().err
    assert str(OWNER) not in text and rows[3]["id"] not in text


def test_preflight_faults_map_like_the_index_service(tmp_path):
    from src.application.services.file_storage_policy import StoragePolicyError

    state = tmp_path / "state"
    store = ArtifactStore(state)
    store.put(OWNER, b"noi dung ngan", name="a.txt", kind="files", source="upload")
    store.close()
    cases = {
        "ingestion_token_busy": "index_busy",
        "ingestion_token_preflight_failed": "index_token_preflight_failed",
        "ingestion_token_runtime_unavailable": "index_token_preflight_failed",
    }
    for code, expected in cases.items():

        def failing(plan, code=code):
            raise StoragePolicyError(code, 503)

        result = report_module.report(state, selection=SELECTION, preflight=failing)
        assert result["chunkers"]["structured-chunks-v2"]["ladder"] == {expected: 1}

    def crashing(plan):
        raise RuntimeError("worker died")

    result = report_module.report(state, selection=SELECTION, preflight=crashing)
    assert result["chunkers"]["structured-chunks-v1"]["ladder"] == {
        "index_token_preflight_failed": 1
    }


def test_main_keeps_library_logs_out_of_stderr(tmp_path, monkeypatch, capsys):
    import logging

    state = tmp_path / "state"
    store = ArtifactStore(state)
    store.put(OWNER, b"noi dung ngan", name="a.txt", kind="files", source="upload")
    store.close()

    def noisy(state_dir, *, selection, preflight=None):
        logging.getLogger("src.infrastructure.qwen_token_preflight").warning(
            "ingestion_token_worker_failed job_id=%s", OWNER
        )
        return {"files": 1}

    monkeypatch.setattr(report_module, "report", noisy)
    monkeypatch.setattr(logging.root, "handlers", [])
    library = logging.getLogger("src")
    level = library.level
    try:
        assert report_module.main(["--state-dir", str(state)]) == 0
    finally:
        # main() quiets the "src" loggers for the process; later tests assert on them.
        library.setLevel(level)
    captured = capsys.readouterr()
    assert str(OWNER) not in captured.err + captured.out


def test_an_unlistable_owner_directory_is_counted(tmp_path):
    state = tmp_path / "state"
    store = ArtifactStore(state)
    store.put(OWNER, b"noi dung", name="a.txt", kind="files", source="upload")
    store.close()
    folder = state / "files" / str(OWNER)
    os.chmod(folder, 0)
    try:
        if os.access(folder, os.R_OK):
            return  # running as root: permissions do not apply
        result = report_module.report(state, selection=SELECTION)
    finally:
        os.chmod(folder, 0o700)
    assert result["owners_unreadable"] == 1 and result["files"] == 0
