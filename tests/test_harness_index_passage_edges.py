"""ADR-217 §3.1: passage_edges and HarnessRetrievalService.operation(context=...)."""

import copy
from uuid import UUID

import pytest

from src.application.services.document_chunks import (
    ChunkSource,
    build_chunks,
    text_unit,
)
from src.application.services.harness_index import (
    REPAIR_BYTES,
    HarnessRetrievalService,
    passage_edges,
)
from tests import test_harness_index_chunk_ladder as ladder

OWNER = UUID(int=1)


def chunks_of(text, size=512, locator="file:x#text"):
    source = ChunkSource(OWNER, OWNER, UUID(int=2), "0" * 64, "harness-text-v1")
    return build_chunks(source, [text_unit(locator, text)], size)["chunks"]


def test_first_chunk_and_line_start_have_an_empty_lead():
    text = "a" * 511 + "\n" + "b" * 300
    chunks = chunks_of(text)
    assert passage_edges(chunks, 0)[0] == ""
    # The second chunk starts right after the line break.
    assert chunks[0]["text"].endswith("\n")
    assert passage_edges(chunks, 1)[0] == ""
    # A chunk that ends with the line break has an empty tail, though it is not the last.
    assert len(chunks) > 1 and passage_edges(chunks, 0)[1] == ""
    starts = chunks_of("c" * 512 + "\n" + "d" * 100)
    assert starts[1]["text"].startswith("\n")
    assert passage_edges(starts, 1)[0] == ""
    assert passage_edges(starts, 0)[1] == ""


def test_short_edges_are_repaired_from_the_adjacent_chunk():
    line = "Phòng đôi hướng hồ giá 850.000đ mỗi đêm."
    text = "x" * 480 + "\n" + line + "\n" + "y" * 600 + "\nz"
    chunks = chunks_of(text)
    lead, _ = passage_edges(chunks, 1)
    _, tail = passage_edges(chunks, 0)
    assert lead and len(lead.encode()) <= REPAIR_BYTES
    assert (lead + chunks[1]["text"]).split("\n", 1)[0] == line
    assert (chunks[0]["text"] + tail).split("\n")[-1] == line
    assert tail == chunks[1]["text"].split("\n", 1)[0]


def test_an_edge_longer_than_repair_bytes_is_none():
    text = "x" * 100 + "\n" + "y" * 1200 + "\nz"
    chunks = chunks_of(text)
    assert passage_edges(chunks, 1) == (None, None)
    assert passage_edges(chunks, 0)[1] is None


def test_the_last_chunk_has_an_empty_tail():
    chunks = chunks_of("x" * 700 + "\nkết thúc")
    assert passage_edges(chunks, len(chunks) - 1)[1] == ""
    # A short final chunk without a line break completes the previous chunk's last line.
    short = chunks_of("x" * 300 + "\n" + "y" * 300)
    assert short[-1]["text"] == "y" * 89
    assert passage_edges(short, 0)[1] == "y" * 89


def test_chunks_that_are_not_adjacent_give_none():
    chunks = chunks_of("x" * 300 + "\n" + "y" * 300 + "\n" + "z" * 300)
    gap = copy.deepcopy(chunks)
    gap[1]["spans"][0]["start"] += 1
    assert passage_edges(gap, 1)[0] is None
    assert passage_edges(gap, 0)[1] is None
    other = copy.deepcopy(chunks)
    other[1]["locator"] = "file:y#text"
    assert passage_edges(other, 1)[0] is None
    assert passage_edges(other, 0)[1] == ""
    rows = copy.deepcopy(chunks)
    rows[0]["kind"] = "rows"
    assert passage_edges(rows, 1)[0] is None


def test_passage_edges_is_pure():
    chunks = chunks_of("x" * 300 + "\n" + "y" * 300 + "\n" + "z" * 300)
    before = copy.deepcopy(chunks)
    for index in range(len(chunks)):
        passage_edges(chunks, index)
    assert chunks == before


async def ladder_hits(tmp_path, data, *, rows=False, **options):
    service, encoder, _ = ladder.service_for(
        tmp_path, data, ladder.Preflight(limit=1600)
    )
    row = await service.index(ladder.OWNER, ladder.FILE)
    if rows:
        # Every chunk of the view reads as a non-text kind (a table "rows" chunk).
        view_of = service._view

        async def rows_view(*args, **kwargs):
            view = await view_of(*args, **kwargs)
            chunks = [{**chunk, "kind": "rows"} for chunk in view["chunks"]]
            return {**view, "chunks": chunks}

        service._view = rows_view
    [plan] = encoder.plans
    retrieval = ladder.retrieval_for(
        service, [ladder.hit(plan, i) for i in range(len(plan.points))]
    )
    try:
        async with retrieval.operation(ladder.OWNER, "sao lưu", **options) as (
            result,
            _,
        ):
            view = await service._view(
                ladder.OWNER,
                service._source(ladder.OWNER, ladder.FILE),
                None,
                max_bytes=row["chunk_max_bytes"],
            )
            return result["hits"], view["chunks"]
    finally:
        await service.close()


def test_retrieval_declares_passage_context():
    assert HarnessRetrievalService.passage_context is True


@pytest.mark.asyncio
async def test_operation_without_context_returns_the_old_keys(tmp_path):
    plain, _ = await ladder_hits(tmp_path / "a", ladder.FITTING)
    off, _ = await ladder_hits(tmp_path / "b", ladder.FITTING, context=False)
    assert plain == off
    # Only True adds the edges; another truthy value is no context.
    one, _ = await ladder_hits(tmp_path / "c", ladder.FITTING, context=1)
    assert plain == one
    assert all(set(hit) == {"file_id", "chunk_id", "score", "text"} for hit in plain)


@pytest.mark.asyncio
async def test_operation_with_context_adds_the_edges(tmp_path):
    plain, _ = await ladder_hits(tmp_path / "a", ladder.FITTING)
    hits, chunks = await ladder_hits(tmp_path / "b", ladder.FITTING, context=True)
    assert len(hits) == len(chunks) >= 2
    for index, (hit, old) in enumerate(zip(hits, plain)):
        assert {k: v for k, v in hit.items() if k not in ("lead", "tail")} == old
        assert (hit["lead"], hit["tail"]) == passage_edges(chunks, index)
    assert hits[0]["lead"] == "" and hits[-1]["tail"] == ""
    # A repaired edge completes the line the chunk boundary cut.
    joined = hits[1]["lead"] + hits[1]["text"]
    assert joined.split("\n", 1)[0] in ladder.FITTING.decode().split("\n")


def synthetic(*texts):
    """Adjacent text chunks of one field with the given texts (spans in characters)."""
    chunks, start = [], 0
    for text in texts:
        span = {"start": start, "end": start + len(text)}
        chunks.append(
            {"kind": "text", "locator": "file:x#text", "spans": [span], "text": text}
        )
        start += len(text)
    return chunks


@pytest.mark.parametrize(
    ("edge", "kept"),
    [
        ("a" * REPAIR_BYTES, True),
        ("a" * (REPAIR_BYTES + 1), False),
        # REPAIR_BYTES counts UTF-8 bytes, not characters.
        ("ê" * (REPAIR_BYTES // 2), True),
        ("ê" * (REPAIR_BYTES // 2 + 1), False),
    ],
)
def test_repair_bytes_is_an_inclusive_utf8_byte_limit(edge, kept):
    chunks = synthetic("đầu\n" + edge, "giữa\ncuối")
    assert passage_edges(chunks, 1)[0] == (edge if kept else None)
    chunks = synthetic("đầu\nmở", edge + "\nsau", "hết\n")
    assert passage_edges(chunks, 0)[1] == (edge if kept else None)


@pytest.mark.asyncio
async def test_operation_with_context_adds_no_edges_to_other_kinds(tmp_path):
    plain, _ = await ladder_hits(tmp_path / "a", ladder.FITTING, rows=True)
    hits, _ = await ladder_hits(tmp_path / "b", ladder.FITTING, rows=True, context=True)
    assert hits == plain and len(hits) >= 2
    assert all(set(hit) == {"file_id", "chunk_id", "score", "text"} for hit in hits)


def test_a_whole_adjacent_chunk_is_an_edge_only_at_a_line_start_or_end():
    # The previous chunk starts the field and has no line break: all of it is the lead.
    chunks = synthetic("Đầu dòng", " giữa dòng\nhết\n")
    assert passage_edges(chunks, 1)[0] == "Đầu dòng"
    # A mid-line chunk without a line break is never joined as a line start or end.
    chunks = synthetic("x\nab", "cd", "ef\ngh\n")
    assert passage_edges(chunks, 2)[0] is None
    assert passage_edges(chunks, 0)[1] is None
    assert passage_edges(chunks, 1) == ("ab", "ef")
    # The following chunk ends the field and has no line break: all of it is the tail.
    chunks = synthetic("ab\ncd", "ef")
    assert passage_edges(chunks, 0)[1] == "ef"
    assert passage_edges(chunks, 1) == ("cd", "")
    # A chunk of another field after it also ends the field: still all of it is the tail.
    other = {
        "kind": "text",
        "locator": "file:y#text",
        "spans": [{"start": 0, "end": 6}],
        "text": "other\n",
    }
    chunks = synthetic("ab\ncd", "ef") + [other]
    assert passage_edges(chunks, 0)[1] == "ef"
    assert passage_edges(chunks, 1) == ("cd", "")
