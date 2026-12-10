"""Offline checks of the registered passive-RAG hit@5 manifest (ADR-209 §10.4 and §13.6)."""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from pypdf import PdfReader

from benchmarks import rag_passive_hit_at_k as bench
from src.application.services.harness_index import INDEX_TYPES

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "benchmarks/fixtures/rag_hit5/manifest.json"
# Registered on 2026-12-10 before any embedding, retrieval or live run on this manifest.
MANIFEST_SHA256 = "7d081ec4d30932c528ae3b49e3eb6d3150d4f844ff1ec83d37af6bbb201a1c8c"
VIETNAMESE_LETTERS = re.compile(
    "[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ]",
    re.IGNORECASE,
)


def manifest():
    data, digest = bench.load_manifest(MANIFEST)
    return data, digest


def test_manifest_digest_is_pinned():
    _, digest = manifest()
    assert digest == MANIFEST_SHA256


def test_documents_exist_match_their_digests_and_are_indexable():
    data, _ = manifest()
    documents = data["documents"]
    assert len(documents) == 5
    assert len({item["key"] for item in documents}) == 5
    assert Counter(item["lang"] for item in documents) == {"vi": 3, "en": 2}
    for item in documents:
        assert not Path(item["path"]).is_absolute()
        path = ROOT / item["path"]
        raw = path.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == item["sha256"], item["key"]
        assert path.suffix.lstrip(".") in INDEX_TYPES
        assert len(raw) < 2 * 1024 * 1024
    assert len({Path(item["path"]).suffix for item in documents}) >= 4


def test_one_document_is_a_large_pdf_with_a_text_layer():
    data, _ = manifest()
    sizes = {}
    for item in data["documents"]:
        if item["path"].endswith(".pdf"):
            reader = PdfReader(str(ROOT / item["path"]))
            text = " ".join(page.extract_text() or "" for page in reader.pages)
            sizes[item["key"]] = (len(reader.pages), len(text.split()))
    pages, words = sizes["clinic"]
    assert pages >= 15
    assert words >= 5000


def test_questions_are_split_by_language_and_cover_every_document():
    data, _ = manifest()
    questions = data["questions"]
    assert len(questions) == 40
    assert Counter(item["split"] for item in questions) == {"dev": 20, "heldout": 20}
    assert Counter((item["split"], item["lang"]) for item in questions) == {
        ("dev", "vi"): 10,
        ("dev", "en"): 10,
        ("heldout", "vi"): 10,
        ("heldout", "en"): 10,
    }
    keys = {item["key"] for item in data["documents"]}
    for split in ("dev", "heldout"):
        per_doc = Counter(
            item["expected"] for item in questions if item["split"] == split
        )
        assert set(per_doc) == keys
        assert set(per_doc.values()) == {4}


def test_off_topic_questions_are_split_by_language():
    data, _ = manifest()
    off_topic = data["off_topic"]
    assert len(off_topic) == 20
    assert Counter((item["split"], item["lang"]) for item in off_topic) == {
        ("dev", "vi"): 5,
        ("dev", "en"): 5,
        ("heldout", "vi"): 5,
        ("heldout", "en"): 5,
    }
    assert all("expected" not in item for item in off_topic)


def test_ids_and_texts_are_unique_and_languages_match_the_text():
    data, _ = manifest()
    rows = data["questions"] + data["off_topic"]
    assert len({item["id"] for item in rows}) == len(rows)
    assert len({item["text"].casefold() for item in rows}) == len(rows)
    for item in rows:
        text = item["text"]
        assert len(text.split()) >= 3
        if item["lang"] == "vi":
            assert VIETNAMESE_LETTERS.search(text), item["id"]
        else:
            assert item["lang"] == "en"
            assert text.isascii(), item["id"]


def test_offline_run_reports_the_registered_digest_and_counts(capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    assert bench.main(["--manifest", str(MANIFEST)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary == {
        "manifest_sha256": MANIFEST_SHA256,
        "documents": 5,
        "questions": 40,
        "off_topic": 20,
    }
