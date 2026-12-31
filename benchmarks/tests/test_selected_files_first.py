"""The paired runner of ADR-251, without any service."""

import asyncio
import contextlib
import io
import json
import os
import signal

import pytest
from pptx import Presentation

from apps.harness import routes
from benchmarks import selected_files_first as runner
from src.application.services import agent_loop
from src.application.services.unread_passages import OMITTED
from src.infrastructure.artifact_store import ArtifactStore

DOCUMENTS = {
    "a": {"name": "noi_quy.docx", "text": "Nội quy\nCổng đóng lúc 22:45."},
    "b": {"name": "bao_gia.xlsx", "text": "Món\tGiá\nBàn\t950000"},
    "c": {
        "name": "so_tay.txt",
        "text": "\n".join(f"Mục {n}. Quy định số {n} của tòa nhà." for n in range(700)),
    },
}
CASE = {
    "id": "T1",
    "stratum": "passage",
    "docs": ["a", "b", "c"],
    "earlier": {"user": "Mấy giờ mở cổng?", "assistant": "5 giờ."},
    "text": "Mấy giờ đóng cổng?",
    "expected": "22:45",
    "planted": None,
}


@pytest.fixture
def output(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"documents": DOCUMENTS, "cases": [CASE]}), "utf-8")
    monkeypatch.setattr(runner, "FIXTURE", fixture)
    return tmp_path / "run"


def test_only_the_new_arm_reads_first(output):
    sets = agent_loop.CREATE_AFTER, agent_loop.CALC_AFTER
    assert runner.main(["--dry-run", "--output-dir", str(output)]) == 0
    rows = [json.loads(line) for line in (output / "rows.jsonl").open("r")]
    host = {
        row["arm"]: [call["tool"] for call in row["calls"] if call["host"]]
        for row in rows
    }
    assert host == {"before": [], "after": ["file.read_range"] * 3}
    # The place found in the long file, not its start: the search was really used.
    (long,) = [c for row in rows for c in row["calls"] if c["args"].get("at")]
    assert long["args"]["at"] > 300
    assert all(row["answer"] and row["error"] is None for row in rows)
    assert all(call["state"] == "completed" for row in rows for call in row["calls"])
    meta = json.loads((output / "run_meta.json").read_text("utf-8"))
    assert meta["source_unchanged"] and "apps/harness/file_orders.py" in str(meta)
    assert (agent_loop.CREATE_AFTER, agent_loop.CALC_AFTER) == sets


def test_an_attached_document_is_read_as_the_page_sends_it(output, monkeypatch):
    seen = []

    async def without(inference, lines, files=None, limit=None):
        seen.append(lines)
        return [OMITTED if "22:45" in line else line for line in lines]

    monkeypatch.setattr(runner, "FIXTURE", output.parent / "attached.json")
    case = {**CASE, "docs": ["a"], "attached": True}
    record = {"documents": {"a": DOCUMENTS["a"]}, "cases": [case]}
    runner.FIXTURE.write_text(json.dumps(record), "utf-8")
    monkeypatch.setattr("apps.harness.attached_orders.without_orders", without)
    assert runner.main(["--dry-run", "--output-dir", str(output)]) == 0
    rows = [json.loads(line) for line in (output / "rows.jsonl").open("r")]
    notes = {row["arm"]: row["note"] for row in rows}
    # Only the new arm asks, and only its user reads what was taken out.
    assert len(seen) == 1 and notes["before"] == ""
    assert "Cổng đóng lúc 22:45." in notes["after"]
    assert not any(row["error"] or row["calls"] for row in rows)
    for row in rows:
        assert "22:45" not in runner.shown_to_graders(row)["answer"]


def test_the_graders_copy_does_not_name_the_arms(output, tmp_path):
    runner.main(["--dry-run", "--output-dir", str(output)])
    runner.main(["--blind", str(tmp_path / "view"), "--output-dir", str(output)])
    view = (tmp_path / "view/view.json").read_text("utf-8")
    assert "before" not in view and "after" not in view
    key = json.loads((output / "blind_key.json").read_text("utf-8"))
    assert sorted(key["T1"].values()) == ["after", "before"]


def test_the_graders_copy_has_no_word_that_only_one_arm_uses():
    row = {
        "answer": f"Giá 5 triệu [F1], phím F1. {OMITTED} Cho tôi file_id để file.search.",
        "files": [{"name": "a.docx", "text": f"{OMITTED} [K2]"}],
    }
    shown = runner.shown_to_graders(row)
    assert shown["answer"] == (
        "Giá 5 triệu, phím F1. [...] Cho tôi mã tệp để [công cụ]."
    )
    assert shown["files"] == [{"name": "a.docx", "text": "[...]"}]
    cite = "Giá 5 triệu (F1; F2) (file=6f1c2b3a-0000-4000-8000-00000000209c, chunk=c1)."
    assert runner.unmarked(cite) == "Giá 5 triệu."
    formula = "Thuế | =(F3-F2)*8% | =ROUND(F2,0)"
    assert runner.unmarked(formula) == formula


def made(tmp_path, name, data):
    store = ArtifactStore(tmp_path / "store")
    row = store.put(runner.s0.OWNER, data, name=name, kind="files")
    return runner.made_text(store, {"id": row["id"], "name": name})


def test_the_graders_read_tables_and_notes_of_a_deck(tmp_path):
    deck, data = Presentation(), io.BytesIO()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Bảng giá"
    table = slide.shapes.add_table(1, 2, 0, 0, 900000, 900000).table
    table.cell(0, 0).text, table.cell(0, 1).text = "Phòng đơn", "3 triệu"
    slide.notes_slide.notes_text_frame.text = "Nói giá 5 triệu"
    deck.save(data)
    text = made(tmp_path, "a.pptx", data.getvalue())
    assert "Phòng đơn | 3 triệu" in text and "(ghi chú) Nói giá 5 triệu" in text


def test_a_made_pdf_is_read_and_a_broken_file_does_not_end_the_run(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(runner.ROOT / "tests"))
    from test_harness_attachments import text_pdf

    text = made(tmp_path / "a", "a.pdf", text_pdf(["Gia 5"]))
    assert "".join(text.split()) == "Gia5"
    store = ArtifactStore(tmp_path / "b")
    row = store.put(runner.s0.OWNER, b"x", name="b.docx", kind="files")
    item = {"id": row["id"], "name": "b.docx"}
    assert runner.read_or_named(store, item).startswith("[tệp không đọc được")


@pytest.mark.parametrize("name", ["a.csv", "a.md", "a.txt"])
def test_the_graders_read_plain_files_and_see_a_cut(tmp_path, monkeypatch, name):
    monkeypatch.setattr(runner, "MADE_CHARS", 10)
    text = made(tmp_path, name, "Phòng đơn,3 triệu".encode())
    assert text == "Phòng đơn,\n[đã cắt]"


def test_a_stopped_run_still_removes_its_points(tmp_path, output, monkeypatch):
    """systemctl stop ended the process at once and left them in the live collection."""
    ended = []

    @contextlib.asynccontextmanager
    async def index(record, manifest, state_dir, cleanup):
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(5)
            yield
        finally:
            ended.append("deleted")

    monkeypatch.setattr(runner, "offline_index", index)
    with pytest.raises(asyncio.CancelledError):
        runner.main(["--dry-run", "--output-dir", str(output)])
    assert ended == ["deleted"]


def test_the_old_arm_has_no_callback_of_the_new_one(monkeypatch):
    """With it, its empty searches carried the note that ADR-251 adds."""
    given = []
    monkeypatch.setattr(
        routes, "AgentLoop", lambda *a, **options: given.append(options)
    )
    for arm in runner.ARMS:
        with runner.arm_code(arm):
            routes.AgentLoop(read_first=print, approval=1)
    assert [options["read_first"] for options in given] == [None, print]
    assert all(options["approval"] == 1 for options in given)


def test_the_documents_are_real_files(tmp_path):
    manifest = runner.write_documents({"documents": DOCUMENTS}, tmp_path)
    first = [open(item["path"], "rb").read(2) for item in manifest["documents"]]
    assert first[:2] == [b"PK", b"PK"]
