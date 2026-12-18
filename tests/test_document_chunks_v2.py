"""structured-chunks-v2: overlap, structure-aware cuts and section metadata (ADR-221 §4.6)."""

import random
from uuid import UUID

import pytest

from src.application.services import document_chunks_v2 as module
from src.application.services.document_chunks import (
    CHUNK_VERSION,
    ChunkSource,
    build_chunks,
    text_unit,
)
from src.application.services.document_chunks_v2 import (
    CHUNKER_V2,
    OVERLAP_RATIO,
    build_chunks_v2,
    overlap_bytes,
)
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.harness_index import passage_edges

OWNER = UUID(int=1)
FILE = UUID(int=2)


def source(processor="harness-text-v1"):
    return ChunkSource(OWNER, OWNER, FILE, "a" * 64, processor)


def spans(chunks):
    return [(chunk["spans"][0]["start"], chunk["spans"][0]["end"]) for chunk in chunks]


def check_invariants(text, chunks, max_bytes, strong=()):
    """Every chunk is one exact span within budget; chunks cover the text in order."""
    ranges = spans(chunks)
    for chunk, (start, end) in zip(chunks, ranges):
        assert chunk["text"] == text[start:end]
        assert chunk["text"].strip()
        assert len(chunk["text"].encode()) <= max_bytes
        assert chunk["kind"] == "text" and chunk["locator"] == f"file:{FILE}#text"
    for (start, end), (following, _) in zip(ranges, ranges[1:]):
        assert start < following
        if following > end:
            # Only a whitespace run (never a chunk) separates two chunks.
            assert not text[end:following].strip()
            continue
        # The overlap stays within its budget and never crosses a section start.
        assert len(text[following:end].encode()) <= overlap_bytes(max_bytes)
        assert not any(following < mark < end for mark in strong)
    # Nothing but whitespace is left out.
    covered = set()
    for start, end in ranges:
        covered.update(range(start, end))
    assert all(text[i].isspace() for i in range(len(text)) if i not in covered)


def prose(count, word="chủ đề"):
    return " ".join(f"Câu số {i} nói về {word} quan trọng." for i in range(count))


def test_chunks_overlap_by_at_most_fifteen_percent_and_cover_the_text():
    text = prose(400)
    payload, meta = build_chunks_v2(source(), text, "txt", 1024)
    chunks = payload["chunks"]
    assert payload["chunker"] == CHUNKER_V2 and OVERLAP_RATIO == 0.15
    assert len(chunks) > 10 and meta == [{}] * len(chunks)
    check_invariants(text, chunks, 1024)
    ranges = spans(chunks)
    assert all(following < end for (_, end), (following, _) in zip(ranges, ranges[1:]))


def test_cuts_prefer_sentence_ends_and_never_split_words():
    text = prose(300)
    chunks = build_chunks_v2(source(), text, "txt", 512)[0]["chunks"]
    for chunk in chunks[:-1]:
        assert chunk["text"].rstrip().endswith("."), chunk["text"][-30:]
    for chunk in chunks[1:]:
        assert chunk["text"].startswith("Câu"), chunk["text"][:30]


def test_cuts_prefer_a_blank_line_over_a_line_over_a_sentence():
    head = "x" * 1000
    text = f"{head}\n\n{prose(2)}\n{prose(2)} {prose(10)}"
    chunks = build_chunks_v2(source(), text, "txt", 1400)[0]["chunks"]
    assert spans(chunks)[0][1] == 1002
    text = f"{head}\n{prose(2)} {prose(10)}"
    chunks = build_chunks_v2(source(), text, "txt", 1400)[0]["chunks"]
    assert spans(chunks)[0][1] == 1001
    text = f"{head} {prose(10)}"
    chunks = build_chunks_v2(source(), text, "txt", 1400)[0]["chunks"]
    assert chunks[0]["text"].endswith(". ")


def test_a_long_word_is_cut_at_a_character_boundary():
    text = "ữ" * 3000
    chunks = build_chunks_v2(source(), text, "txt", 512)[0]["chunks"]
    check_invariants(text, chunks, 512)
    assert all(len(chunk["text"].encode()) % 3 == 0 for chunk in chunks)


def test_pdf_pages_are_recorded_and_overlap_never_crosses_a_page():
    pages = [f"Trang {n}\n{prose(40, f'trang {n}')}" for n in range(1, 9)]
    text = "\n\n".join(pages)
    payload, meta = build_chunks_v2(source("harness-pdf-v1"), text, "pdf", 1024)
    starts = [text.index(f"Trang {n}\n") for n in range(1, 9)]
    check_invariants(text, payload["chunks"], 1024, strong=starts)
    for chunk, info, (start, end) in zip(
        payload["chunks"], meta, spans(payload["chunks"])
    ):
        first = max(n for n, mark in enumerate(starts, 1) if mark <= start)
        last = max(n for n, mark in enumerate(starts, 1) if mark < end)
        assert chunk["structure"] == {
            "section": {"kind": "page", "first": first, "last": last}
        }
        assert info["page"] == (first if first == last else f"{first}-{last}")
    # Every page start begins a chunk.
    assert set(starts) <= {start for start, _ in spans(payload["chunks"])}


def test_markers_must_follow_a_blank_line_and_grow():
    text = (
        f"Trang 1\n{prose(5)}\nTrang 7\n{prose(5)}\n\nTrang 2\n{prose(5)}"
        f"\n\nTrang 1\n{prose(5)}"
    )
    payload, meta = build_chunks_v2(source("harness-pdf-v1"), text, "pdf", 8192)
    assert meta == [{"page": "1-2"}]
    assert payload["chunks"][0]["structure"]["section"] == {
        "kind": "page",
        "first": 1,
        "last": 2,
    }


def test_slides_and_sheets_carry_numbers_and_the_sheet_name_stays_host_side():
    slides = "\n\n".join(f"--- Slide {n} ---\n{prose(20)}" for n in (1, 2, 3))
    _, meta = build_chunks_v2(source("harness-pptx-v1"), slides, "pptx", 1024)
    assert {info["slide"] for info in meta} == {1, 2, 3}
    sheets = "\n\n".join(
        f"--- Trang tính {n}: Bảng {n} ---\n"
        + "\n".join(f"A{r}: {r} | B{r}: giá trị {r}" for r in range(1, 60))
        for n in (1, 2)
    )
    payload, meta = build_chunks_v2(source("harness-xlsx-v1"), sheets, "xlsx", 512)
    assert {(info["sheet"], info["sheet_name"]) for info in meta} == {
        (1, "Bảng 1"),
        (2, "Bảng 2"),
    }
    for chunk in payload["chunks"]:
        # Whole rows: a chunk ends at a line end (or the text end).
        assert chunk["text"].endswith("\n") or chunk is payload["chunks"][-1]
        assert "Bảng" not in str(chunk["structure"])


def test_headings_give_the_ancestry_as_offset_locators():
    text = (
        f"# Tổng quan\n{prose(5)}\n\n## Cài đặt\n{prose(30)}\n\n"
        f"### Bước 1\n{prose(30)}\n\n# Phụ lục\n{prose(30)}"
    )
    payload, meta = build_chunks_v2(source(), text, "md", 1024)
    headings = [
        (text.index(title), title.count("#"), title.lstrip("# "))
        for title in ("# Tổng quan", "## Cài đặt", "### Bước 1", "# Phụ lục")
    ]
    check_invariants(text, payload["chunks"], 1024, strong=[h[0] for h in headings])
    for chunk, info in zip(payload["chunks"], meta):
        start, end = chunk["spans"][0]["start"], chunk["spans"][0]["end"]
        # The section holding most of the chunk names it.
        bounds = [start, *(h[0] for h in headings if start < h[0] < end), end]
        widest = max(
            range(len(bounds) - 1), key=lambda i: (bounds[i + 1] - bounds[i], i)
        )
        stack = []
        for offset, level, title in headings:
            if offset <= bounds[widest]:
                stack = [item for item in stack if item[1] < level]
                stack.append((offset, level, title))
        assert info["heading"] == stack[-1][2]
        assert chunk["section_path"] == [
            {"level": level, "locator": f"file:{FILE}#text&char={offset}"}
            for offset, level, _ in stack
        ]
        assert "Cài đặt" not in str(chunk["section_path"])
    assert [len(chunk["section_path"]) for chunk in payload["chunks"]].count(3)
    # A heading inside the cut window starts the next chunk.
    starts = {chunk["spans"][0]["start"] for chunk in payload["chunks"]}
    assert text.index("# Phụ lục") in starts


def test_headings_are_ignored_for_plain_text_types():
    text = f"# not a heading\n{prose(5)}"
    payload, meta = build_chunks_v2(source(), text, "txt", 1024)
    assert meta == [{}] and payload["chunks"][0]["section_path"] == []


def test_ids_are_deterministic_and_differ_from_v1_and_by_size():
    text = prose(100)
    first = build_chunks_v2(source(), text, "txt", 1024)[0]
    again = build_chunks_v2(source(), text, "txt", 1024)[0]
    assert first == again
    other = build_chunks_v2(source(), text, "txt", 768)[0]
    v1 = build_chunks(source(), [text_unit(f"file:{FILE}#text", text)], 1024)
    ids = {chunk["id"] for chunk in first["chunks"]}
    assert ids.isdisjoint(chunk["id"] for chunk in other["chunks"])
    assert ids.isdisjoint(chunk["id"] for chunk in v1["chunks"])
    assert v1["chunker"] == CHUNK_VERSION


@pytest.mark.parametrize("size", [255, 8193, 1024.0, True])
def test_invalid_sizes_are_refused(size):
    with pytest.raises(StoragePolicyError) as error:
        build_chunks_v2(source(), "x", "txt", size)
    assert error.value.code == "chunk_size_invalid"


def test_limits_are_kept(monkeypatch):
    with pytest.raises(StoragePolicyError) as error:
        build_chunks_v2(source(), "x" * (module.MAX_SOURCE_BYTES + 1), "txt", 1024)
    assert error.value.code == "chunk_limits_exceeded"
    monkeypatch.setattr(module, "MAX_CHUNKS", 3)
    with pytest.raises(StoragePolicyError) as error:
        build_chunks_v2(source(), prose(200), "txt", 512)
    assert error.value.code == "chunk_limits_exceeded"


def test_whitespace_only_text_is_an_empty_source():
    payload, meta = build_chunks_v2(source(), " \n\n \t", "txt", 512)
    assert payload["chunks"] == [] and meta == []
    assert payload["empty_sources"][0]["status"] == "empty_extracted_field"


def test_whitespace_runs_never_make_a_chunk():
    text = prose(20) + " " * 3000 + prose(20)
    chunks = build_chunks_v2(source(), text, "txt", 512)[0]["chunks"]
    check_invariants(text, chunks, 512)


@pytest.mark.parametrize("seed", range(40))
def test_random_texts_keep_the_invariants(seed):
    rng = random.Random(seed)
    alphabet = ["a", "b", " ", "\n", ".", "ữ", "中", "😀", "\n\n", "Trang ", "# "]
    text = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 6000)))
    suffix = rng.choice(["txt", "md", "pdf", "docx"])
    size = rng.choice([256, 512, 768, 1024, 2048])
    try:
        payload, meta = build_chunks_v2(source(), text, suffix, size)
    except StoragePolicyError as error:
        assert error.code == "chunk_limits_exceeded"
        return
    assert len(meta) == len(payload["chunks"])
    check_invariants(text, payload["chunks"], size)


def expected_lead(text, start):
    """The rest of the chunk's first line before it ("" when that line is complete)."""
    if start == 0 or text[start - 1] == "\n" or text[start] == "\n":
        return ""
    return text[text.rfind("\n", 0, start) + 1 : start]


def expected_tail(text, end):
    """The rest of the chunk's last line after it ("" when that line is complete)."""
    if end == len(text) or text[end - 1] == "\n" or text[end] == "\n":
        return ""
    stop = text.find("\n", end)
    return text[end : stop if stop != -1 else len(text)]


def test_passage_edges_complete_lines_across_overlapping_chunks():
    lines = [f"Dòng {n}: " + "nội dung dài " * 6 for n in range(60)]
    text = "".join(line + "\n" for line in lines)
    chunks = build_chunks_v2(source(), text, "txt", 256)[0]["chunks"]
    assert any(
        following["spans"][0]["start"] < chunk["spans"][0]["end"]
        for chunk, following in zip(chunks, chunks[1:])
    )
    for index, chunk in enumerate(chunks):
        lead, tail = passage_edges(chunks, index)
        start, end = chunk["spans"][0]["start"], chunk["spans"][0]["end"]
        if lead is not None:
            assert lead == expected_lead(text, start)
        if tail is not None:
            assert tail == expected_tail(text, end)


def test_v1_passage_edges_are_unchanged_for_meeting_chunks():
    text = "".join(f"dòng {n} " * 20 + "\n" for n in range(30))
    chunks = build_chunks(source(), [text_unit(f"file:{FILE}#text", text)], 512)[
        "chunks"
    ]
    for index, chunk in enumerate(chunks):
        lead, tail = passage_edges(chunks, index)
        start, end = chunk["spans"][0]["start"], chunk["spans"][0]["end"]
        if lead is not None:
            assert lead == expected_lead(text, start)
        if tail is not None:
            assert tail == expected_tail(text, end)


def test_comment_lines_in_code_fences_are_not_headings():
    text = (
        "# Hướng dẫn\n\n## Cài đặt\n\n```bash\n# cài thư viện\nuv sync\n```\n\n"
        "~~~\n# một chú thích\n~~~\n\n" + prose(80) + "\n\n```\n# chưa đóng\n"
    )
    payload, meta = build_chunks_v2(source(), text, "md", 1024)
    assert {info["heading"] for info in meta} == {"Cài đặt"}
    for chunk in payload["chunks"]:
        assert [item["level"] for item in chunk["section_path"]] == [1, 2]


def test_a_bom_before_the_first_heading_keeps_it():
    text = "\ufeff# Hướng dẫn\n\n" + prose(10)
    payload, meta = build_chunks_v2(source(), text, "md", 2048)
    assert meta == [{"heading": "Hướng dẫn"}]
    assert payload["chunks"][0]["section_path"] == [
        {"level": 1, "locator": f"file:{FILE}#text&char=0"}
    ]


def test_a_chunk_crossing_into_a_section_is_named_by_the_larger_part():
    text = "# A\n" + "alpha " * 360 + "\n# B\n" + "beta " * 400
    payload, meta = build_chunks_v2(source(), text, "md", 2048)
    for chunk, info in zip(payload["chunks"], meta):
        body = chunk["text"]
        assert info["heading"] == (
            "A" if body.count("alpha") > body.count("beta") else "B"
        )
    text = "# Report\n\n## Findings\n\n" + "finding " * 250
    _, meta = build_chunks_v2(source(), text, "md", 2048)
    assert meta[0]["heading"] == "Findings"


def test_a_page_footer_line_is_not_a_page_marker():
    pages = [
        f"Trang {k}\n{prose(10, f'trang {k}')}\n\nTrang {k + 2}" for k in range(1, 7)
    ]
    text = "\n\n".join(pages)
    _, meta = build_chunks_v2(source("harness-pdf-v1"), text, "pdf", 8192)
    assert meta == [{"page": "1-6"}]


def test_a_slide_starting_with_a_line_break_keeps_its_marker():
    from apps.harness.office_text import fit_sections_detail

    sections = [(n, None, [("\n" if n == 2 else "") + prose(12)]) for n in (1, 2, 3)]
    text = fit_sections_detail("pptx", sections, 1 << 20)[0]
    assert "--- Slide 2 ---\n\n" in text
    payload, meta = build_chunks_v2(source("harness-pptx-v1"), text, "pptx", 1024)
    starts = {chunk["spans"][0]["start"] for chunk in payload["chunks"]}
    assert text.index("--- Slide 2 ---") in starts
    for chunk, info in zip(payload["chunks"], meta):
        if chunk["text"].startswith("--- Slide 2 ---"):
            assert info["slide"] in (2, "2-2")


def test_a_marker_like_body_line_never_hides_the_real_markers():
    bodies = {2: "Mục lục\n\nTrang 40\nPhụ lục A", 1: "Chương 5\n\nTrang 120\nmở đầu"}
    pages = [
        f"Trang {n}\n{bodies.get(n, prose(30, f'trang {n}'))}" for n in range(1, 6)
    ]
    text = "\n\n".join(pages)
    _, meta = build_chunks_v2(source("harness-pdf-v1"), text, "pdf", 1024)
    seen = set()
    for info in meta:
        first, _, last = str(info["page"]).partition("-")
        seen.update(range(int(first), int(last or first) + 1))
    assert seen <= {1, 2, 3, 4, 5} and {3, 4, 5} <= seen


@pytest.mark.parametrize(
    "text, suffix",
    [
        ("# One\n```x``` is inline code\n\n# Two\nbody\n", "md"),
        ("# One\n- ```bash\n  pip install x\n  ```\n\n# Two\nbody\n", "md"),
        ("# One\n``` is how Markdown marks code\n# Two\nbody", "docx"),
    ],
)
def test_only_real_markdown_fences_hide_headings(text, suffix):
    titles = [title for _, _, title in module._headings(text, suffix)]
    assert titles == ["One", "Two"]


def test_a_list_fence_hides_its_comment_lines():
    text = "# One\n- ```bash\n  # comment\n  ```\n\n# Two\nbody\n"
    titles = [title for _, _, title in module._headings(text, "md")]
    assert titles == ["One", "Two"]


@pytest.mark.parametrize(
    "text, titles",
    [
        (
            "# Quy ước\n\n- ``` mở một khối mã, ~~~ cũng được\nchữ\n\n# Cài đặt\nx\n",
            ["Quy ước", "Cài đặt"],
        ),
        ("# Một\n\n1. ```bash\n   uv sync\n\n# Hai\nx\n", ["Một", "Hai"]),
        (
            "# Một\n\n```md\n# ví dụ\n- ```\n# vẫn là mã\n```\n\n# Hai\n",
            ["Một", "Hai"],
        ),
    ],
)
def test_list_item_fences_end_with_their_item(text, titles):
    assert [title for _, _, title in module._headings(text, "md")] == titles


def test_a_running_header_with_the_page_number_keeps_the_block_start():
    pages = [f"Trang {p}\nTiêu đề\n\nTrang {p}\n{prose(20)}" for p in range(1, 6)]
    text = "\n\n".join(pages)
    starts = [text.index(page) for page in pages]
    assert [item[0] for item in module._markers(text, "pdf")] == starts
