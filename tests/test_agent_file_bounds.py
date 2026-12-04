"""File tool results fit the agent loop's compaction whole, and their cuts are never silent."""

import io
import zipfile
from uuid import uuid4

import pytest

import apps.harness.attachments as attachments
from apps.harness import chat_tools, office_text
from src.application.services.agent_loop import (
    COMPACT_EVIDENCE_BYTES,
    AgentLoop,
    compact_tool_result,
)
from src.application.services.harness_file_tools import HarnessFileTools
from src.application.services.tool_registry import ToolRegistry
from src.infrastructure.pptx_content import read_presentation
from tests.office_builders import pptx_bytes


class Store:
    def __init__(self, name, body):
        self.row = {"id": str(uuid4()), "name": name, "sha256": "a" * 64}
        self.body = body

    def get(self, owner, identifier, kind):
        if kind != "files" or str(identifier) != self.row["id"]:
            raise LookupError()
        return self.row

    def list(self, owner, kind):
        return [self.row] if kind == "files" else []

    def open(self, owner, identifier, kind):
        return None, io.BytesIO(self.body)


@pytest.fixture(autouse=True)
def in_process_readers(monkeypatch):
    # The bubblewrap verifier and worker are replaced by the same in-process view.
    monkeypatch.setattr(
        "src.infrastructure.file_verifier.verify_file", lambda *args, **kwargs: None
    )
    monkeypatch.setitem(
        attachments.OFFICE_READERS,
        "pptx",
        (
            lambda stream: read_presentation(zipfile.ZipFile(stream)),
            office_text.pptx_sections,
        ),
    )


ROWS = [
    f"2026-11-{(i % 28) + 1:02d} expense row {i:03d} amount {1000 + i} VND note {'x' * 30}"
    for i in range(1, 201)
]


class ReadAll:
    async def action(self, messages, *, catalog, observations, action_history, **_):
        if not action_history:
            args = {"file_id": self.file_id, "unit": "line", "start": 1, "end": 200}
            return {"action": {"call": {"tool": "file.read_range", "args": args}}}
        return {"action": {"answer": {"text": "ok"}}}


@pytest.mark.asyncio
async def test_a_long_read_range_reaches_the_model_contiguous_with_an_exact_hint():
    store = Store("expenses.txt", ("\n".join(ROWS) + "\n").encode())
    registry = ToolRegistry(object(), uuid4(), store=store)
    model = ReadAll()
    model.file_id = store.row["id"]
    result = await AgentLoop(model, registry, decision_only=True).run(
        [{"role": "user", "content": "Tính tổng chi phí"}]
    )
    observation = result.observations[-1]
    assert len(observation.text.encode()) <= COMPACT_EVIDENCE_BYTES
    assert "[tool result compacted" not in observation.text
    shown = [i for i in range(1, 201) if f"row {i:03d} " in observation.text]
    # Every row up to the cut is present, and the hint resumes right after it.
    assert shown == list(range(1, len(shown) + 1)) and 50 < len(shown) < 200
    assert f"start={len(shown) + 1}, end=200" in observation.text
    assert observation.truncated is True


def test_a_citation_flood_cannot_push_out_the_content():
    content = "".join(
        f"Item {n} costs {n * 7}. See https://example.org/docs/section-{n:04d}/details.html\n"
        for n in range(1, 400)
    )
    text, compacted = compact_tool_result(content)
    assert compacted and len(text.encode()) <= COMPACT_EVIDENCE_BYTES
    citations = text.split("\nCitations: ", 1)[1].split("\n", 1)[0]
    assert len(citations.encode()) <= COMPACT_EVIDENCE_BYTES // 8 + 8
    assert citations.endswith("…")
    assert "Item 1 costs 7." in text and "Item 399 costs 2793." in text


def test_a_trailing_slide_without_text_is_not_reported_as_more():
    store = Store("deck.pptx", pptx_bytes([["Doanh thu 2026", "Tang 15%"], []]))
    tools = HarnessFileTools(store, uuid4())
    whole = tools.read_range(store.row["id"])
    assert (whole.truncated, whole.continuation) == (False, None)
    assert "Còn tiếp" not in whole.text
    empty = tools.read_range(store.row["id"], start=2, end=2)
    assert "[Không có chữ trong slide 2-2.]" in empty.text


def test_slash_read_ignores_a_trailing_slide_without_text():
    body = pptx_bytes([["A"], ["B"], []])
    stream = io.BytesIO(body)
    document = chat_tools.read_office(stream, "pptx", 1, None, 4096)
    assert document["included"] == [1, 2]
    assert (document["total"], document["last_content"]) == (3, 2)


def test_outline_says_where_a_long_text_listing_stops():
    body = "".join(f"Line {n} " + "x" * 80 + "\n" for n in range(1, 2001)).encode()
    store = Store("notes.txt", body)
    result = HarnessFileTools(store, uuid4()).outline(store.row["id"])
    assert result.truncated is True
    assert "trên tổng 2000; đọc phần sau bằng file.read_range.]" in result.text


def test_outline_says_where_a_long_deck_listing_stops():
    store = Store("big.pptx", pptx_bytes([[f"Slide {n}"] for n in range(1, 251)]))
    result = HarnessFileTools(store, uuid4()).outline(store.row["id"])
    assert result.truncated is True
    assert result.text.splitlines()[-1] == (
        "[Danh sách chỉ đến mục 200 trên tổng 250; đọc phần sau bằng file.read_range.]"
    )
    assert len(result.text.encode()) <= COMPACT_EVIDENCE_BYTES


def test_a_short_outline_is_complete():
    store = Store("deck.pptx", pptx_bytes([["A"], ["B"]]))
    result = HarnessFileTools(store, uuid4()).outline(store.row["id"])
    assert result.truncated is False and "Danh sách chỉ đến" not in result.text


def test_outline_note_names_the_last_entry_kept_after_the_byte_cut():
    store = Store("notes.txt", b"a\n" * 5000)
    result = HarnessFileTools(store, uuid4()).outline(store.row["id"])
    lines = result.text.splitlines()
    last = lines[-2]
    assert last.startswith("line:")
    assert lines[-1] == (
        f"[Danh sách chỉ đến line {last[5:]} trên tổng 5000; đọc phần sau bằng file.read_range.]"
    )
    assert len(result.text.encode()) <= COMPACT_EVIDENCE_BYTES


def middle_gap_deck():
    return pptx_bytes([[f"Slide {n}"] for n in range(1, 6)] + [[], [], [], ["Slide 9"]])


def test_a_range_ending_in_slides_without_text_is_complete():
    store = Store("deck.pptx", middle_gap_deck())
    result = HarnessFileTools(store, uuid4()).read_range(
        store.row["id"], start=1, end=7
    )
    assert (result.truncated, result.continuation) == (False, None)
    whole = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=1, end=9)
    assert "Slide 9" in whole.text and whole.continuation is None


def test_slash_read_of_a_range_ending_in_slides_without_text_is_complete():
    document = chat_tools.read_office(io.BytesIO(middle_gap_deck()), "pptx", 1, 7, 4096)
    assert document["included"] == [1, 2, 3, 4, 5]
    assert document["last_content"] == 5


def test_a_first_paragraph_led_by_long_whitespace_still_shows_its_text():
    deck = pptx_bytes(
        [[" " * 9000 + "Revenue 2026 grew 15%"], ["Slide two"], ["Slide three"]]
    )
    store = Store("deck.pptx", deck)
    result = HarnessFileTools(store, uuid4()).read_range(
        store.row["id"], start=1, end=3
    )
    assert "Revenue 2026 grew 15%" in result.text
    assert result.continuation == "slide:2-3"


def test_the_citation_of_an_open_range_without_text_names_the_whole_range():
    deck = pptx_bytes([["A"], [], []])
    store = Store("deck.pptx", deck)
    result = HarnessFileTools(store, uuid4()).read_range(store.row["id"], start=2)
    assert "[Không có chữ trong slide 2-3.]" in result.text
    assert result.citations[0].locator == "slide:2-3"
