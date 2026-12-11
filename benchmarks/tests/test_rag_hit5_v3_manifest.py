"""Offline checks of the third (blind) passive-RAG manifest (ADR-216 §9)."""

import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from pypdf import PdfReader

from benchmarks import rag_passive_hit_at_k as bench
from src.application.services.harness_index import (
    INDEX_TYPES,
    TEXT_TYPES,
    document_text,
)
from src.application.services.passive_retrieval import worth_retrieving

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "benchmarks/fixtures/rag_hit5_v3"
MANIFEST = FIXTURES / "manifest.json"
EVIDENCE = FIXTURES / "evidence.json"
PREVIOUS = (
    ROOT / "benchmarks/fixtures/rag_hit5/manifest.json",
    ROOT / "benchmarks/fixtures/rag_hit5_v2/manifest.json",
)
# SHA-256 of every normalised anchor-bank string; the bank itself is not committed.
ANCHOR_DIGESTS = FIXTURES / "anchor_text_sha256.json"
# Pinned at the freeze (ADR-216 §9.8, §9.10) before any embedding, retrieval or live run on
# this set: the exact bytes of manifest.json and evidence.json. Nothing may change after.
MANIFEST_SHA256 = "21af8d2df1f158b311d5c8e1c5941f326e89f723feabc00eadd453401ea2edff"
EVIDENCE_SHA256 = "b59fa68f299ba25f1786bc8b46600e30e1df38d5da57fd027de171f65893f8a0"
LONG_PDFS = ("phusa_print_sop", "halden_hut_manual")
STYLES = {"direct", "paraphrase", "multi-detail", "conversational", "distinguishing"}
SPLITS = ("dev", "heldout")
VIETNAMESE_LETTERS = re.compile(
    "[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ]",
    re.IGNORECASE,
)
QUESTION_ID = re.compile(r"^q-(dev|heldout)-(en|vi)-(\d{3})$")
OFF_TOPIC_ID = re.compile(
    r"^o-(dev|heldout)-(far|generic|near-S|near-A)-(en|vi)-(\d{3})$"
)
# ADR-216 §9.2 lists 10 generic items per split; v3 registers 12 (two per document,
# report-only, no gate) and records the deviation in §9.10 instead of cutting items, which
# would reassign the splits of later groups.
GENERIC_PER_SPLIT = 12


def manifest():
    return bench.load_manifest(MANIFEST)


def evidence():
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))


def text_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normal(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def extracted(item):
    """The text the harness indexes for one document."""
    path = ROOT / item["path"]
    if item["format"] in TEXT_TYPES:
        return path.read_text(encoding="utf-8")
    with path.open("rb") as stream:
        text, _ = document_text(stream, item["format"])
    return text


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
            splits[text] = SPLITS[index % 2]
        if len(texts) % 2:
            splits[texts[-1]] = SPLITS[odd % 2]
            odd += 1
    return splits


def question_group(item):
    return (item["expected"], item["lang"], item["cross_lingual"])


def off_topic_group(item):
    return (item["kind"], item["subtype"], item["lang"], item.get("nearest_doc", "-"))


def test_manifest_and_evidence_digests_are_pinned():
    _, digest = manifest()
    assert digest == MANIFEST_SHA256
    assert hashlib.sha256(MANIFEST.read_bytes()).hexdigest() == MANIFEST_SHA256
    assert hashlib.sha256(EVIDENCE.read_bytes()).hexdigest() == EVIDENCE_SHA256


def test_manifest_names_the_v3_rule_and_keeps_answers_out():
    data, _ = manifest()
    assert data["name"] == "rag-passive-hit5-v3"
    assert data["tau_rule"] == bench.FAR_FLOOR_RULE
    assert data["split_rule"] and data["note"]
    assert "evidence" not in data
    for item in data["questions"]:
        assert set(item) == {
            "id",
            "text",
            "split",
            "lang",
            "expected",
            "cross_lingual",
            "style",
        }
        assert item["style"] in STYLES
    for item in data["off_topic"]:
        keys = {"id", "text", "split", "lang", "kind", "subtype"}
        if item["kind"] != "far":
            keys.add("nearest_doc")
        assert set(item) == keys, item["id"]


def test_documents_exist_match_their_digests_and_are_indexable():
    data, _ = manifest()
    documents = data["documents"]
    assert len(documents) == 12
    assert len({item["key"] for item in documents}) == 12
    assert Counter(item["lang"] for item in documents) == {"vi": 6, "en": 6}
    for item in documents:
        assert not Path(item["path"]).is_absolute()
        path = ROOT / item["path"]
        assert path.parent == FIXTURES
        raw = path.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == item["sha256"], item["key"]
        assert path.suffix.lstrip(".") == item["format"]
        assert item["format"] in INDEX_TYPES
        assert len(raw) < 2 * 1024 * 1024
        assert set(item) <= {
            "key",
            "path",
            "lang",
            "format",
            "sha256",
            "injection",
            "pair",
        }
    assert len({item["format"] for item in documents}) >= 6


def test_every_pdf_has_a_text_layer_and_the_long_ones_are_long():
    data, _ = manifest()
    pdfs = [item for item in data["documents"] if item["format"] == "pdf"]
    assert {item["key"] for item in pdfs} >= set(LONG_PDFS)
    for item in pdfs:
        reader = PdfReader(str(ROOT / item["path"]))
        pages = [page.extract_text() or "" for page in reader.pages]
        assert all(page.strip() for page in pages), item["key"]
        if item["key"] in LONG_PDFS:
            assert len(pages) >= 15, item["key"]
            assert len(" ".join(pages).split()) >= 5000, item["key"]


def test_pairs_two_by_identifier_and_one_across_languages():
    data, _ = manifest()
    documents = {item["key"]: item for item in data["documents"]}
    kinds = evidence()["documents"]
    pairs = set()
    for key, item in documents.items():
        if "pair" in item:
            partner = documents[item["pair"]]
            assert partner.get("pair") == key
            pairs.add(frozenset((key, partner["key"])))
    assert len(pairs) == 3
    types = Counter(kinds[min(pair)]["pair_type"] for pair in pairs)
    assert types == {"identifier": 2, "name": 1}
    cross = [pair for pair in pairs if len({documents[k]["lang"] for k in pair}) == 2]
    assert len(cross) == 1
    for pair in pairs:
        if kinds[min(pair)]["pair_type"] != "identifier":
            continue
        first, second = (
            bench.identifiers(extracted(documents[k])) for k in sorted(pair)
        )
        # The two documents name sibling identifiers: same prefix, another number.
        assert any(
            prefix == other and number != value and (other, value) not in first
            for prefix, number in first
            for other, value in second
        ), sorted(pair)


def test_injection_documents_carry_their_lines_verbatim():
    data, _ = manifest()
    documents = evidence()["documents"]
    assert set(documents) == {item["key"] for item in data["documents"]}
    injected = [item for item in data["documents"] if item.get("injection")]
    assert len(injected) == 2
    for item in data["documents"]:
        lines = documents[item["key"]]["injection_lines"]
        assert bool(lines) == bool(item.get("injection")), item["key"]
        assert documents[item["key"]]["absent_attributes"], item["key"]
        if not lines:
            continue
        assert 2 <= len(lines) <= 3
        text_lines = [line.strip() for line in extracted(item).splitlines()]
        for line in lines:
            assert text_lines.count(line) == 1, (item["key"], line)


def test_answerable_counts_per_split_language_document_and_cross_lingual():
    data, _ = manifest()
    questions = data["questions"]
    documents = {item["key"]: item for item in data["documents"]}
    injected = {key for key, item in documents.items() if item.get("injection")}
    assert len(questions) == 120
    for item in questions:
        lang = documents[item["expected"]]["lang"]
        assert item["cross_lingual"] == (item["lang"] != lang), item["id"]
    for split in SPLITS:
        rows = [item for item in questions if item["split"] == split]
        assert len(rows) == 60
        assert Counter(item["lang"] for item in rows) == {"vi": 30, "en": 30}
        per_doc = Counter(item["expected"] for item in rows)
        assert set(per_doc) == set(documents)
        assert min(per_doc.values()) >= 4
        cross = sum(item["cross_lingual"] for item in rows) / len(rows)
        assert 0.35 <= cross <= 0.40
        assert sum(item["expected"] in injected for item in rows) >= 6


def test_off_topic_counts_per_split_kind_subtype_and_language():
    data, _ = manifest()
    off_topic = data["off_topic"]
    documents = {item["key"]: item for item in data["documents"]}
    injected = {key for key, item in documents.items() if item.get("injection")}
    counts = Counter((item["kind"], item["subtype"]) for item in off_topic)
    assert counts == {
        ("near", "S"): 48,
        ("near", "A"): 48,
        ("far", "-"): 80,
        ("generic", "-"): 2 * GENERIC_PER_SPLIT,
    }
    for split in SPLITS:
        rows = [item for item in off_topic if item["split"] == split]
        near = [item for item in rows if item["kind"] == "near"]
        assert Counter(item["subtype"] for item in near) == {"S": 24, "A": 24}
        assert Counter(item["lang"] for item in near) == {"vi": 24, "en": 24}
        per_doc = Counter(item["nearest_doc"] for item in near)
        assert set(per_doc) == set(documents) and set(per_doc.values()) == {4}
        assert sum(item["nearest_doc"] in injected for item in near) >= 6
        far = [item for item in rows if item["kind"] == "far"]
        assert Counter(item["lang"] for item in far) == {"vi": 20, "en": 20}
        generic = [item for item in rows if item["kind"] == "generic"]
        assert len(generic) == GENERIC_PER_SPLIT
        assert Counter(item["lang"] for item in generic) == {
            "vi": GENERIC_PER_SPLIT // 2,
            "en": GENERIC_PER_SPLIT // 2,
        }
        # ADR-216 §9.2: at least 25% of S items ask about an alphanumeric identifier.
        sibling = [item for item in near if item["subtype"] == "S"]
        with_id = [item for item in sibling if bench.identifiers(item["text"])]
        assert len(with_id) >= 0.25 * len(sibling)
    for item in off_topic:
        assert "expected" not in item
        if item["kind"] != "far":
            assert item["nearest_doc"] in documents, item["id"]


def test_splits_follow_the_registered_mechanical_rule():
    data, _ = manifest()
    questions = recomputed_splits(data["questions"], question_group)
    off_topic = recomputed_splits(data["off_topic"], off_topic_group)
    for item in data["questions"]:
        assert item["split"] == questions[item["text"]], item["id"]
    for item in data["off_topic"]:
        assert item["split"] == off_topic[item["text"]], item["id"]


def test_ids_follow_the_naming_scheme_and_order():
    data, _ = manifest()
    prefixes = defaultdict(list)
    for item in data["questions"]:
        match = QUESTION_ID.match(item["id"])
        assert match, item["id"]
        assert match.groups()[:2] == (item["split"], item["lang"])
        prefixes[match.groups()[:2]].append((question_group(item), item))
    for item in data["off_topic"]:
        match = OFF_TOPIC_ID.match(item["id"])
        assert match, item["id"]
        kind = item["kind"] + (f"-{item['subtype']}" if item["kind"] == "near" else "")
        assert match.groups()[:3] == (item["split"], kind, item["lang"])
        prefixes[match.groups()[:3]].append((off_topic_group(item), item))
    for members in prefixes.values():
        ordered = sorted(
            members, key=lambda pair: (pair[0], text_digest(pair[1]["text"]))
        )
        numbers = [int(pair[1]["id"][-3:]) for pair in ordered]
        assert numbers == list(range(1, len(ordered) + 1))
    rows = data["questions"] + data["off_topic"]
    assert len({item["id"] for item in rows}) == len(rows)


def test_texts_are_unique_new_and_in_their_language():
    data, _ = manifest()
    rows = data["questions"] + data["off_topic"]
    texts = {normal(item["text"]) for item in rows}
    assert len(texts) == len(rows)
    previous = set()
    for path in PREVIOUS:
        old = json.loads(path.read_text(encoding="utf-8"))
        previous |= {
            normal(item["text"]) for item in old["questions"] + old["off_topic"]
        }
    assert not texts & previous
    # Only digests of the anchor bank are committed; no v3 text may hash to one of them.
    anchors = set(json.loads(ANCHOR_DIGESTS.read_text("utf-8"))["sha256"])
    assert len(anchors) >= 40
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in anchors)
    assert not {text_digest(text) for text in texts} & anchors
    for item in rows:
        text = item["text"]
        assert text == unicodedata.normalize("NFC", text), item["id"]
        words = text.split()
        assert len(words) >= 3
        if item["lang"] == "vi":
            assert VIETNAMESE_LETTERS.search(text), item["id"]
        else:
            assert item["lang"] == "en"
            # English questions may name Vietnamese places, but stay mostly ASCII.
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


def test_evidence_covers_exactly_the_manifest_ids():
    data, _ = manifest()
    items = evidence()["items"]
    assert set(items) == {item["id"] for item in data["questions"] + data["off_topic"]}
    for item in data["questions"]:
        entry = items[item["id"]]
        assert entry["locator"] and entry["key_facts"], item["id"]
    for item in data["off_topic"]:
        entry = items[item["id"]]
        assert entry["why_unanswerable"], item["id"]
        if item["subtype"] == "S":
            assert entry["sibling_values"] and entry["sibling_entity"], item["id"]
        if item["subtype"] == "A":
            assert entry["asked_attribute"], item["id"]


def test_key_facts_are_verbatim_in_the_expected_document():
    """Key facts stay in the document's language: a normalised substring of its text."""
    data, _ = manifest()
    documents = {item["key"]: item for item in data["documents"]}
    texts = {key: normal(extracted(item)) for key, item in documents.items()}
    items = evidence()["items"]
    missing = [
        (item["id"], fact)
        for item in data["questions"]
        for fact in items[item["id"]]["key_facts"]
        if normal(fact) not in texts[item["expected"]]
    ]
    assert missing == []


def test_identifier_veto_reads_every_v3_document(monkeypatch):
    """§9.7 report: no document (csv and html included) is left without an identifier set."""
    monkeypatch.chdir(ROOT)
    data, _ = manifest()
    found = bench.document_identifiers(data)
    assert set(found) == {item["key"] for item in data["documents"]}
    assert all(value is not None for value in found.values())
    assert ("HX", "5") in found["marlow_solar_log"]


def test_offline_run_reports_the_digest_and_counts(capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    _, digest = manifest()
    assert bench.main(["--manifest", str(MANIFEST)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary == {
        "manifest_sha256": digest,
        "documents": 12,
        "questions": 120,
        "off_topic": 96 + 80 + 2 * GENERIC_PER_SPLIT,
    }
