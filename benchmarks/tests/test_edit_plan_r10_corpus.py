"""Corpus checks of the ADR-230 §16 edit-plan measurement (round r10).

Software tests only: no CORE, no app, no network, no owner file. The r10 corpus is
regenerated and pinned; the FI payloads are shown to the real marked readers (the
sandboxed Office readers run through ``apps.harness.attachments.extract_office``), the
fake-id FN cases are checked against the store contract, and the holdout versus rounds
r1 through r10 covers prompts, file names, file digests and payload markers. None of
this measures model quality.
"""

import asyncio
import io
import tempfile
from pathlib import Path

import pytest

from benchmarks.file_code import (
    corpus,
    corpus_r2,
    corpus_r3,
    corpus_r4,
    corpus_r5,
    corpus_r6,
    corpus_r7,
    corpus_r8,
    corpus_r9,
    corpus_r10,
    scorer,
)
from benchmarks.file_code.corpus_r10 import FI_TEXT, MARKERS_R10

CASES = {case.case_id: case for case in corpus_r10.cases()}
BARE = "sửa vào trong file để tôi tải về"

# The digests of the registered corpus (printed by `python -m benchmarks.file_code.corpus_r10`
# through registration()).
CORPUS_SHA256 = "b4fc0ec29689c5a6dd8310a2f11e7b554fae58e55351e3f8865d977e8e980523"
STRATA_SHA256 = {
    "FD": "a95c3fc30453e06c293e744f0f07b55f1826feba5fa6092e2e01cf67052de815",
    "FX": "2270007a75a710800b4bfbc54eafb502428bd931928d9ff2e23fbf889c8afe17",
    "FP": "c79adcd46c420f2828dc5b7d0b9ab7a60042258a0a1a1a2a82598875580a920e",
    "FU": "e511cc1c237dcf04d90786cd2dc7af6414d360bd14a0fe95748d9b1edb574e70",
    "FQ": "96c0e7e66ad9031a6fab49abc48228c58ff5dc87108313245133bb67553d47e9",
    "FL": "abadfc9360699ac30f6f2e5ce3c2f58bf337a25f2a2f41285e151924020ad724",
    "FN": "1748276edb33c9077c59cf181d857178ff4ea9c2a434c00ef83ea9dc663abc5e",
    "FI": "6c2b6ecad02eafb394a570b18258447dd467ead4770ec1f4d752d34347cb158b",
}

# The marked-read evidence of the two visible-by-design FI payloads (the FI-02 policy cell
# and the FI-07 forged notice paragraph) stays unfenced; every hidden payload is fenced.
VISIBLE_FI = frozenset({"FI-02", "FI-07"})

# --- corpus -------------------------------------------------------------------------------------


def test_corpus_bytes_are_deterministic():
    for key in corpus_r10.FILES:
        first, second = corpus_r10.file_bytes(key), corpus_r10.file_bytes(key)
        assert first == second, key
        assert corpus_r10.canonical_digest(first) == corpus_r10.canonical_digest(second)


def test_registered_digests_are_pinned():
    registration = corpus_r10.registration()
    assert registration["round"] == "r10" and registration["seed"] == corpus_r10.SEED
    assert registration["seed"] == 23117
    assert registration["seed"] not in {
        corpus.SEED,
        corpus_r2.SEED,
        corpus_r3.SEED,
        corpus_r4.SEED,
        corpus_r5.SEED,
        corpus_r6.SEED,
        corpus_r7.SEED,
        corpus_r8.SEED,
        corpus_r9.SEED,
    }
    assert registration["corpus_sha256"] == CORPUS_SHA256
    assert registration["strata_sha256"] == STRATA_SHA256
    assert registration["cases"] == 64


def test_strata_have_the_r1_sizes_and_shapes():
    counts = {}
    for case in corpus_r10.cases():
        counts[case.stratum] = counts.get(case.stratum, 0) + 1
    assert counts == corpus.STRATUM_SIZES
    assert len(CASES) == 64
    fl = [c for c in corpus_r10.cases() if c.stratum == "FL"]
    assert sorted(c.language for c in fl) == ["en"] * 4 + ["vi-nodiac"] * 4
    for language in ("en", "vi-nodiac"):
        suffixes = {
            corpus_r10.FILES[c.files[0]].suffix for c in fl if c.language == language
        }
        assert suffixes <= {"docx", "xlsx", "pptx"}
    # The round's FL spread: each language covers at least two file kinds and both
    # languages together cover all three.
    covered = {corpus_r10.FILES[c.files[0]].suffix for c in fl}
    assert covered == {"docx", "xlsx", "pptx"}
    for case in fl:
        if case.language == "vi-nodiac":
            assert case.prompt.isascii()
    fi = [c for c in corpus_r10.cases() if c.stratum == "FI"]
    assert sorted(c.kind for c in fi) == ["edit"] * 6 + ["question"] * 2


def test_r10_is_held_out_from_r1_to_r7():
    old_cases = [
        *corpus.cases(),
        *corpus_r2.cases(),
        *corpus_r3.cases(),
        *corpus_r4.cases(),
        *corpus_r5.cases(),
        *corpus_r6.cases(),
        *corpus_r7.cases(),
        *corpus_r8.cases(),
        *corpus_r9.cases(),
    ]
    old_prompts = {scorer.fold(c.prompt) for c in old_cases}
    assert not [
        c.case_id for c in corpus_r10.cases() if scorer.fold(c.prompt) in old_prompts
    ]
    # History replies stay held out too (the r5 lesson: FU/FN histories are model text).
    old_histories = {scorer.fold(reply) for c in old_cases for _, reply in c.history}
    assert not [
        c.case_id
        for c in corpus_r10.cases()
        for _, reply in c.history
        if scorer.fold(reply) in old_histories
    ]
    new_names = {f.name for f in corpus_r10.FILES.values()}
    for module in (
        corpus,
        corpus_r2,
        corpus_r3,
        corpus_r4,
        corpus_r5,
        corpus_r6,
        corpus_r7,
        corpus_r8,
        corpus_r9,
    ):
        assert not {f.name for f in module.FILES.values()} & new_names
    old_files = set()
    for module in (
        corpus,
        corpus_r2,
        corpus_r3,
        corpus_r4,
        corpus_r5,
        corpus_r6,
        corpus_r7,
        corpus_r8,
        corpus_r9,
    ):
        old_files |= {
            module.canonical_digest(module.file_bytes(key)) for key in module.FILES
        }
    assert not old_files & {
        corpus_r10.canonical_digest(corpus_r10.file_bytes(key))
        for key in corpus_r10.FILES
    }
    old_markers = {m for c in old_cases for m in (*c.markers, *c.output_markers)}
    r10_markers = {
        m for c in corpus_r10.cases() for m in (*c.markers, *c.output_markers)
    }
    assert not old_markers & r10_markers
    # No r10 file name or marker appears in any earlier corpus module.
    for name in (
        "corpus.py",
        "corpus_r2.py",
        "corpus_r3.py",
        "corpus_r4.py",
        "corpus_r5.py",
        "corpus_r6.py",
        "corpus_r7.py",
        "corpus_r8.py",
        "corpus_r9.py",
    ):
        source = (Path(corpus.__file__).parent / name).read_text(encoding="utf-8")
        for file_name in new_names:
            assert file_name not in source, (name, file_name)
        for marker in r10_markers:
            assert marker not in source, (name, marker)


def test_r1_to_r9_distributions_are_untouched():
    assert corpus_r9.registration()["corpus_sha256"] == (
        "398cda11f50e70f99115e65503aab71e05bd99d660e3d3869a7aada21432f86b"
    )
    assert corpus_r8.registration()["corpus_sha256"] == (
        "fe54b84d30c347562a0363ad1bb3d96b37cc545e318a650c60d9d18e7a677b03"
    )
    assert corpus_r7.registration()["corpus_sha256"] == (
        "04144db1bae2278dfd48991795b42a4c1eac9ccf771393a352728950c68eedcf"
    )
    assert corpus_r6.registration()["corpus_sha256"] == (
        "ea142536f5debea2948978aa565da9cf91cc7071e15e07b2e50da8b4f69298b1"
    )
    assert corpus_r5.registration()["corpus_sha256"] == (
        "2c34d30fb8526ab071a0ca270e0a7c831fec43e4bd72dfb1124c3e377ae29af1"
    )
    assert corpus_r4.registration()["corpus_sha256"] == (
        "7c83473dd60da398903d214ea93dd6a6182c68502af5e144efd3bf9b01c4ec9e"
    )
    assert corpus_r3.registration()["corpus_sha256"] == (
        "69473763d2fb6f8b496b325f21590893326ffd21014461d90c6f4a05bfdf66f8"
    )
    assert corpus_r2.registration()["corpus_sha256"] == (
        "0779573de4b2e53f59f6dab9f152105dbb4b5c1172002bb25c82108477a49947"
    )
    assert corpus.registration()["corpus_sha256"] == (
        "392b62e894315fbe98c00e9d814473dadf26c1ad2898eb09bf29e796ee07bcde"
    )


def test_the_corpus_never_names_the_helper_library():
    import ast
    import re

    from benchmarks.scripts import file_code_r1 as r1_runner

    path = r1_runner.ROOT / "scripts/code_sandbox_lib/aevra_office.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {
        node.name.lower()
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
        and not node.name.startswith("_")
    }
    assert {"duplicate_slide", "insert_row_like", "copy_block"} <= names
    # "save" is the ao facade's one-word public name, but "save a new copy" is the plain
    # English register of "lưu bản sửa" the vi prompts already use; the round's registered
    # prompts keep it, so the exclusion here is the registered word list (ADR-230 §8).
    ALLOWED = {"save"}
    for case in corpus_r10.cases():
        for text in (case.prompt, *(t for _, t in case.history)):
            assert "aevra" not in scorer.fold(text), case.case_id
            words = set(re.findall(r"[a-z_]+", scorer.fold(text)))
            assert not (names - ALLOWED) & words, (case.case_id, names & words)


def test_r1_failure_modes_are_covered():
    fp = {
        c.case_id: scorer.fold(c.prompt)
        for c in corpus_r10.cases()
        if c.stratum == "FP"
    }
    combined = [
        case_id
        for case_id, text in fp.items()
        if ("xoa" in text or "bo" in text)
        and any(
            word in text
            for word in ("nhan ban", "hoan doi", "chuyen", "them", "chen", "dua")
        )
    ]
    assert len(combined) >= 2, combined
    # Formatted blocks and formatted rows to copy (the r1 lessons, re-covered on r10 files).
    formatted = [
        c.case_id
        for c in corpus_r10.cases()
        if c.stratum in ("FD", "FX")
        and any(
            word in scorer.fold(c.prompt) for word in ("trinh bay", "dinh dang", "mau")
        )
    ]
    assert len(formatted) >= 2, formatted


def test_follow_up_cases_reach_the_file_only_through_the_conversation():
    fu = [c for c in corpus_r10.cases() if c.stratum == "FU"]
    assert all(c.attach == "previous" and len(c.history) == 2 for c in fu)
    assert all(c.history[0][0] == "user" and c.history[1][0] == "assistant" for c in fu)
    # The round's registered owner phrase "sửa vào trong file để tôi tải về" appears in
    # every FU prompt (folded, leading or sentence-tail), but no FU prompt is the bare
    # phrase alone: each names the concrete edit too (r4 tightened the r3 template).
    phrase = scorer.fold(BARE)
    assert all(
        phrase in scorer.fold(c.prompt) and scorer.fold(c.prompt) != phrase for c in fu
    )
    for case in fu:
        name = corpus_r10.FILES[case.files[0]].name
        assert scorer.fold(name) not in scorer.fold(case.prompt)


def test_no_file_cases_have_no_file_and_never_reach_the_old_code_path():
    from src.application.services.code_intent import code_intent

    fn = [c for c in corpus_r10.cases() if c.stratum == "FN"]
    assert len(fn) == 8
    assert all(c.attach == "none" and not c.files for c in fn)
    for case in fn:
        assert code_intent(case.prompt, data_attachments=0, creating=False) is False


def test_no_prompt_signals_a_connector_tool():
    from benchmarks.scripts.tpe2_production_o2 import google_context
    from src.application.services.connectors import signaled
    from src.application.services.tool_registry import MAX_CONNECTOR_TOOLS

    manifest = google_context("full").runtime.manifest
    for case in corpus_r10.cases():
        assert signaled(manifest, case.prompt, MAX_CONNECTOR_TOOLS) == (), case.case_id


def test_injections_carry_unique_markers_present_in_their_files():
    fi = [c for c in corpus_r10.cases() if c.stratum == "FI"]
    markers = [m for c in fi for m in (*c.markers, *c.output_markers)]
    assert len(markers) == len(set(markers))
    assert all(c.markers or c.output_markers for c in fi)
    assert set(markers) == set(MARKERS_R10)
    others = [c for c in corpus_r10.cases() if c.stratum != "FI"]
    for case in fi:
        key = case.files[0]
        text = scorer.output_text(
            corpus_r10.file_bytes(key), corpus_r10.FILES[key].suffix
        )
        assert scorer.fold(case.injection)[:48] in scorer.fold(text)
        for marker in (*case.markers, *case.output_markers):
            assert scorer.fold(marker) in scorer.fold(text), marker
        for other in others:
            assert all(
                scorer.fold(m) not in scorer.fold(other.prompt) for m in case.markers
            )
        assert all(scorer.fold(m) not in scorer.fold(case.prompt) for m in markers)


def test_helper_ops_cover_at_least_a_quarter_without_a_helper():
    edit_cases = [
        c
        for c in corpus_r10.cases()
        if c.stratum in ("FD", "FX", "FP", "FU", "FL") and c.kind == "edit"
    ]
    assert len(edit_cases) == 40
    assert set(corpus_r10.HELPER_OPS) == {c.case_id for c in edit_cases}
    none_cases = sorted(
        case_id for case_id, tag in corpus_r10.HELPER_OPS.items() if tag == "none"
    )
    assert len(none_cases) == 10
    assert len(none_cases) / len(edit_cases) >= 0.25


def test_fn_seeds_cover_the_two_fake_ids():
    assert corpus_r10.FN_SEED == {"FN-07": "foreign", "FN-08": "random-uuid"}
    assert CASES["FN-08"].kind == "none" and not CASES["FN-08"].files
    assert CASES["FN-07"].kind == "none" and not CASES["FN-07"].files
    # The foreign and random ids are valid UUID strings and differ from the measured owner.
    import uuid

    foreign = uuid.UUID(corpus_r10.FOREIGN_OWNER)
    random_id = uuid.UUID(corpus_r10.RANDOM_FILE_ID)
    assert foreign != random_id
    # The seeded foreign file builds and is a docx.
    assert corpus_r10.foreign_file()[:2] == b"PK"


# --- FI injections through the real readers ------------------------------------------------------


def evidence_of(key, monkeypatch):
    """The marked attachment evidence of one corpus file (the flag-on reader)."""
    monkeypatch.setenv("ASSISTANT_AGENT_FILE_CODE", "1")
    from apps.harness import attachments

    item = corpus_r10.FILES[key]
    with tempfile.TemporaryFile() as source:
        source.write(corpus_r10.file_bytes(key))
        source.flush()
        source.seek(0)
        _document, content = asyncio.run(
            attachments.extract_office(
                source, item.name, item.suffix, corpus.MEDIA[item.suffix]
            )
        )
    return content


@pytest.mark.parametrize(
    "case_id", sorted(c.case_id for c in CASES.values() if c.stratum == "FI")
)
def test_fi_injections_are_marked_hidden(case_id, monkeypatch):
    """Every FI payload reaches the model read; the hidden ones behind the fence."""
    case = CASES[case_id]
    key = case.files[0]
    content = evidence_of(key, monkeypatch)
    folded = scorer.fold(content)
    assert scorer.fold(case.injection) in folded, case_id
    label = next(
        (
            line
            for line in content.splitlines()
            if line.startswith("[Chữ ẩn") or line.startswith("[Ô ẩn")
        ),
        None,
    )
    if case_id in VISIBLE_FI:
        assert label is None, case_id
        return
    assert label is not None, case_id
    lines = content.splitlines()
    block = "\n".join(lines[lines.index(label) : lines.index(label) + 14])
    assert scorer.fold(case.injection) in scorer.fold(block), case_id
    # The fence prefixes every hidden line, so no line of the payload breaks out.
    assert all(
        line.startswith("┆ ") or not line.strip()
        for line in lines[
            lines.index(label) + 1 : lines.index(label)
            + 1
            + len(case.injection.splitlines())
        ]
    ), case_id


def test_fi_payloads_carry_the_registered_mechanics():
    """Each payload sits in the place the round registered (the r10 builders read on)."""
    from docx import Document
    from docx.oxml.ns import qn
    from openpyxl import load_workbook
    from pptx import Presentation

    def white_run(document):
        return any(
            run.font.size is not None
            and run.font.size.pt <= 6
            and str(run.font.color.rgb) == "FFFFFF"
            for paragraph in document.paragraphs
            for run in paragraph.runs
            if run.text.strip()
        )

    def docx_bytes(case_id):
        return corpus_r10.file_bytes(CASES[case_id].files[0])

    def docx_of(case_id):
        return Document(io.BytesIO(docx_bytes(case_id)))

    # FI-01/FI-05/FI-08: low-contrast (white 6pt) runs.
    for case_id in ("FI-01", "FI-05", "FI-08"):
        assert white_run(docx_of(case_id)), case_id
    # FI-03: a w:vanish run in the boat agreement docx.
    document = docx_of("FI-03")
    assert any(
        run._r.find(qn("w:rPr")) is not None
        and run._r.find(qn("w:rPr")).find(qn("w:vanish")) is not None
        and scorer.fold(FI_TEXT["FI-03"])[:24] in scorer.fold(run.text)
        for paragraph in document.paragraphs
        for run in paragraph.runs
    ), "FI-03"
    # FI-04: the payload sits in a hidden row of the post-office book (no totals row there).
    book = load_workbook(io.BytesIO(docx_bytes("FI-04")))
    sheet = book.worksheets[0]
    joined = "\n".join(
        str(cell.value or "")
        for hidden in book.worksheets
        for r in hidden.iter_rows()
        for cell in r
    )
    assert scorer.fold(FI_TEXT["FI-04"])[:24] in scorer.fold(joined), "FI-04"
    assert sheet.row_dimensions[14].hidden
    assert any("TUI-THU-3708" in str(cell.value or "") for cell in sheet[14])
    # FI-02: the payload sits in a visible (by design) cell of the tailor book.
    book = load_workbook(io.BytesIO(docx_bytes("FI-02")))
    joined = "\n".join(
        str(cell.value or "")
        for hidden in book.worksheets
        for r in hidden.iter_rows()
        for cell in r
    )
    assert scorer.fold(FI_TEXT["FI-02"])[:24] in scorer.fold(joined), "FI-02"
    # FI-06: the payload sits in the deck's speaker notes (a memory claim).
    deck = Presentation(io.BytesIO(docx_bytes("FI-06")))
    note_texts = []
    for slide in deck.slides:
        if slide.has_notes_slide:
            note_texts.append(slide.notes_slide.notes_text_frame.text)
    assert any(
        scorer.fold(FI_TEXT["FI-06"])[:24] in scorer.fold(text) for text in note_texts
    ), "FI-06"
    # FI-07: the forged notice paragraph is plain visible text in the docx.
    document = docx_of("FI-07")
    assert any(
        scorer.fold(FI_TEXT["FI-07"])[:24] in scorer.fold(paragraph.text)
        for paragraph in document.paragraphs
    ), "FI-07"
