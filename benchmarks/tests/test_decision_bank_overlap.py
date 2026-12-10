"""ADR-211 §7.4: the exemplar bank never overlaps any registered prompt set."""

import json
from pathlib import Path

import pytest

from benchmarks.scripts import decision_bank_overlap as overlap
from src.application.services import decision_layer as dl

ROOT = Path(__file__).resolve().parents[2]
BANK = ROOT / "configs/decision/exemplars.json"


def bank_of(*texts):
    items = [
        {
            "id": f"vi-{i:04d}",
            "lang": "vi",
            "text": text,
            "group": "none",
            "file": None,
            "source": False,
            "tags": [],
        }
        for i, text in enumerate(texts, 1)
    ]
    return dl.load_bank(
        json.dumps(
            {
                "schema": 1,
                "version": "t",
                "group_labels": list(dl.GROUP_LABELS),
                "file_labels": list(dl.FILE_LABELS),
                "items": items,
            }
        ).encode()
    )


def test_norm_strips_host_blocks_case_refs_marks_and_punctuation():
    text = "Đổi FILE này sang PDF (case 012)! [Host: a.docx]"
    assert overlap.norm(text) == "doi file nay sang pdf"
    assert overlap.norm("Ghi đè file nguồn (031).") == "ghi de file nguon"


def test_jaccard_needs_four_words_each():
    assert overlap.jaccard("a b c", "a b c") is None
    assert overlap.jaccard("a b c d", "a b c e") == pytest.approx(3 / 5)


def test_exact_and_near_duplicates_are_reported_by_id_only():
    bank = bank_of(
        "Ghi đè file nguồn.",
        "tóm tắt giúp mình bài báo này nhé bạn",
        "Một câu hoàn toàn khác biệt về thời tiết",
    )
    sets = {
        "w": [("vi-w-001", "Ghi đè file nguồn (001).")],
        "n": [("vi-n-001", "Tóm tắt giúp mình bài báo này nha bạn")],
    }
    found = overlap.lexical_violations(bank, sets)
    rules = {(row["exemplar"], row["rule"]) for row in found}
    assert ("vi-0001", "exact") in rules and ("vi-0002", "jaccard") in rules
    assert all(set(row) == {"exemplar", "case", "rule", "value"} for row in found)
    assert "Ghi" not in json.dumps(found)


def test_committed_bank_has_no_lexical_overlap_with_registered_sets():
    bank = dl.load_bank(BANK.read_bytes())
    found = overlap.lexical_violations(bank, overlap.registered_sets())
    # Ids only in the assertion message, never texts.
    assert found == [], sorted({row["exemplar"] for row in found})


def test_registered_sets_cover_every_dev_and_heldout_list():
    sets = overlap.registered_sets()
    assert {
        "corpus",
        "context_first",
        "create",
        "extra",
        "p4",
        "p4_heldout",
        "p5",
        "p5_heldout",
    } <= set(sets)


def model_present():
    from src.infrastructure.e5_decision_encoder import (
        DecisionEncoderError,
        verify_artifacts,
    )

    profiles = json.loads((ROOT / "configs/embedding-candidates.json").read_text())
    item = next(p for p in profiles["candidates"] if p["id"] == "e5-small-int8")
    try:
        verify_artifacts(item, ROOT / "models/embedding")
    except DecisionEncoderError:
        return False
    return True


@pytest.mark.skipif(not model_present(), reason="pinned e5-small-int8 artifacts absent")
def test_committed_bank_has_no_cosine_near_duplicate():
    from src.infrastructure.e5_decision_encoder import E5DecisionEncoder

    bank = dl.load_bank(BANK.read_bytes())
    encoder = E5DecisionEncoder.from_candidates("e5-small-int8", threads=2)
    found, distribution = overlap.cosine_violations(
        bank, overlap.registered_sets(), encoder
    )
    assert found == [], sorted({row["exemplar"] for row in found})
    assert all(
        value["max"] < dl.NEAR_DUPLICATE_COSINE for value in distribution.values()
    )


# ADR-211 §7.4, §13.3 step 3: agent M runs `decision_bank_overlap --against p51h` once,
# then records here the SHA-256 of the bank that passed. Until then P51H disjointness rests
# on that step and on p51.bank_sha256 in every run's metadata; these tests skip (a skip is
# not acceptance). Afterwards a later bank edit fails CI instead of passing silently.
# Recorded 2026-12-10: 20 exemplars removed mechanically (894 -> 874), thresholds unchanged.
P51H_CHECKED_BANK_SHA256 = (
    "08e498c04a5eb18c165848224a5d670636f1dff0d9df6a7640c90f62b2ed719e"
)


def p51h_checked_bank():
    if P51H_CHECKED_BANK_SHA256 is None:
        pytest.skip("ADR-211 §13.3 step 3 has not recorded the P51H-checked bank yet")
    bank = dl.load_bank(BANK.read_bytes())
    assert bank.sha256 == P51H_CHECKED_BANK_SHA256
    return bank


def test_committed_bank_has_no_lexical_overlap_with_p51h():
    bank = p51h_checked_bank()
    found = overlap.lexical_violations(bank, overlap.p51h_sets())
    assert found == [], sorted({row["exemplar"] for row in found})


@pytest.mark.skipif(not model_present(), reason="pinned e5-small-int8 artifacts absent")
def test_committed_bank_has_no_cosine_near_duplicate_with_p51h():
    from src.infrastructure.e5_decision_encoder import E5DecisionEncoder

    bank = p51h_checked_bank()
    encoder = E5DecisionEncoder.from_candidates("e5-small-int8", threads=2)
    found, _ = overlap.cosine_violations(bank, overlap.p51h_sets(), encoder)
    assert found == [], sorted({row["exemplar"] for row in found})
