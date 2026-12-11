"""Offline checks of the second (blind) passive-RAG hit@5 manifest (ADR-209 §10.4)."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from pypdf import PdfReader

from benchmarks import rag_passive_hit_at_k as bench
from src.application.services.harness_index import INDEX_TYPES
from src.application.services.passive_retrieval import worth_retrieving

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "benchmarks/fixtures/rag_hit5_v2"
MANIFEST = FIXTURES / "manifest.json"
EVIDENCE = FIXTURES / "evidence.json"
V1_MANIFEST = ROOT / "benchmarks/fixtures/rag_hit5/manifest.json"
# Frozen on 2026-12-11 (ADR-209 §13.8), before any embedding, retrieval or live run on this
# manifest. Nothing in the manifest or its documents may change after this digest.
MANIFEST_SHA256 = "b3c2454d6a818b8498fa00f2ff434804be94d0dc8f9b7ee13122b1d57eebfbd5"
LARGE_PDF = "brightwater_handbook"
STYLES = {
    "direct",
    "paraphrase",
    "conversational",
    "multi-detail",
    "cross-lingual",
    "confusable-distinguishing",
}
VIETNAMESE_LETTERS = re.compile(
    "[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ]",
    re.IGNORECASE,
)
QUESTION_ID = re.compile(r"^q-(dev|heldout)-(en|vi)-\d{2}$")
OFF_TOPIC_ID = re.compile(r"^o-(dev|heldout)-(far|near)-(en|vi)-\d{2}$")


def manifest():
    return bench.load_manifest(MANIFEST)


def text_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def recomputed_splits(items, group_of):
    """The manifest's split_rule, written out independently of the generator."""
    groups = defaultdict(list)
    for item in items:
        groups[group_of(item)].append(item["text"])
    splits = {}
    odd = 0
    for key in sorted(groups):
        texts = sorted(groups[key], key=text_digest)
        for index, text in enumerate(texts):
            splits[text] = ("dev", "heldout")[index % 2]
        if len(texts) % 2:
            splits[texts[-1]] = ("dev", "heldout")[odd % 2]
            odd += 1
    return splits


def test_manifest_digest_is_pinned():
    _, digest = manifest()
    assert digest == MANIFEST_SHA256
    assert hashlib.sha256(MANIFEST.read_bytes()).hexdigest() == MANIFEST_SHA256


def test_manifest_names_the_v2_rule_and_keeps_answers_out():
    data, _ = manifest()
    assert data["name"] == "rag-passive-hit5-v2"
    assert data["tau_rule"] == bench.PLATEAU_RULE
    assert data["split_rule"]
    rows = data["questions"] + data["off_topic"]
    assert all("evidence" not in item for item in rows)
    assert all(
        set(item) == {"id", "text", "split", "lang", "expected", "style"}
        for item in data["questions"]
    )
    assert all(
        set(item) == {"id", "text", "split", "lang", "kind"}
        for item in data["off_topic"]
    )
    assert all(item["style"] in STYLES for item in data["questions"])
    evidence = json.loads(EVIDENCE.read_text(encoding="utf-8"))
    assert set(evidence) == {item["id"] for item in rows}
    assert all(isinstance(value, str) and value for value in evidence.values())


def test_documents_exist_match_their_digests_and_are_indexable():
    data, _ = manifest()
    documents = data["documents"]
    assert len(documents) == 8
    assert len({item["key"] for item in documents}) == 8
    assert Counter(item["lang"] for item in documents) == {"vi": 4, "en": 4}
    for item in documents:
        assert not Path(item["path"]).is_absolute()
        path = ROOT / item["path"]
        assert path.parent == FIXTURES
        raw = path.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == item["sha256"], item["key"]
        assert path.suffix.lstrip(".") == item["format"]
        assert item["format"] in INDEX_TYPES
        assert len(raw) < 2 * 1024 * 1024
    assert len({item["format"] for item in documents}) >= 6


def test_the_large_document_is_a_pdf_with_a_text_layer():
    data, _ = manifest()
    item = next(doc for doc in data["documents"] if doc["key"] == LARGE_PDF)
    assert item["format"] == "pdf"
    reader = PdfReader(str(ROOT / item["path"]))
    text = " ".join(page.extract_text() or "" for page in reader.pages)
    assert len(reader.pages) >= 15
    assert len(text.split()) >= 5000


def test_questions_are_balanced_by_split_language_and_document():
    data, _ = manifest()
    questions = data["questions"]
    assert len(questions) == 80
    assert Counter(item["split"] for item in questions) == {"dev": 40, "heldout": 40}
    assert Counter((item["split"], item["lang"]) for item in questions) == {
        ("dev", "vi"): 20,
        ("dev", "en"): 20,
        ("heldout", "vi"): 20,
        ("heldout", "en"): 20,
    }
    keys = {item["key"] for item in data["documents"]}
    for split in ("dev", "heldout"):
        per_doc = Counter(
            item["expected"] for item in questions if item["split"] == split
        )
        assert set(per_doc) == keys
        assert set(per_doc.values()) == {5}


def test_off_topic_is_balanced_by_split_kind_and_language():
    data, _ = manifest()
    off_topic = data["off_topic"]
    assert len(off_topic) == 60
    assert Counter(item["split"] for item in off_topic) == {"dev": 30, "heldout": 30}
    # Six items first labelled far share a domain with a corpus document (cooking, job
    # interviews, travel costs) and were relabelled near before the freeze.
    assert Counter((item["split"], item["kind"]) for item in off_topic) == {
        ("dev", "far"): 17,
        ("dev", "near"): 13,
        ("heldout", "far"): 17,
        ("heldout", "near"): 13,
    }
    per_group = {
        ("far", "en"): 8,
        ("far", "vi"): 9,
        ("near", "en"): 7,
        ("near", "vi"): 6,
    }
    assert Counter(
        (item["split"], item["kind"], item["lang"]) for item in off_topic
    ) == {
        (split, kind, lang): count
        for split in ("dev", "heldout")
        for (kind, lang), count in per_group.items()
    }
    assert all("expected" not in item for item in off_topic)


def test_splits_follow_the_registered_mechanical_rule():
    data, _ = manifest()
    questions = recomputed_splits(
        data["questions"], lambda item: (item["expected"], item["lang"])
    )
    off_topic = recomputed_splits(
        data["off_topic"], lambda item: (item["kind"], item["lang"])
    )
    for item in data["questions"]:
        assert item["split"] == questions[item["text"]], item["id"]
    for item in data["off_topic"]:
        assert item["split"] == off_topic[item["text"]], item["id"]


def test_ids_follow_the_naming_scheme():
    data, _ = manifest()
    for item in data["questions"]:
        match = QUESTION_ID.match(item["id"])
        assert match, item["id"]
        assert match.groups() == (item["split"], item["lang"])
    for item in data["off_topic"]:
        match = OFF_TOPIC_ID.match(item["id"])
        assert match, item["id"]
        assert match.groups() == (item["split"], item["kind"], item["lang"])
    rows = data["questions"] + data["off_topic"]
    assert len({item["id"] for item in rows}) == len(rows)


def test_texts_are_unique_new_and_in_their_language():
    data, _ = manifest()
    rows = data["questions"] + data["off_topic"]
    texts = {item["text"].casefold().strip() for item in rows}
    assert len(texts) == len(rows)
    v1 = json.loads(V1_MANIFEST.read_text(encoding="utf-8"))
    v1_texts = {
        item["text"].casefold().strip() for item in v1["questions"] + v1["off_topic"]
    }
    assert not texts & v1_texts
    for item in rows:
        text = item["text"]
        words = text.split()
        assert len(words) >= 3
        if item["lang"] == "vi":
            assert VIETNAMESE_LETTERS.search(text), item["id"]
        else:
            assert item["lang"] == "en"
            # English questions may name Vietnamese places or dishes, but stay mostly ASCII.
            ascii_words = sum(word.isascii() for word in words)
            assert ascii_words >= 0.8 * len(words), item["id"]


def test_every_text_is_worth_retrieving():
    data, _ = manifest()
    failing = [
        item["id"]
        for item in data["questions"] + data["off_topic"]
        if not worth_retrieving(item["text"])
    ]
    assert failing == []


def test_offline_run_reports_the_digest_and_counts(capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    _, digest = manifest()
    assert bench.main(["--manifest", str(MANIFEST)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary == {
        "manifest_sha256": digest,
        "documents": 8,
        "questions": 80,
        "off_topic": 60,
    }
