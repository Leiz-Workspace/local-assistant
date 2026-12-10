"""ADR-211 §7: the committed exemplar bank and decision.json (schema, sizes, SHA)."""

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from src.application.services import decision_layer as dl

ROOT = Path(__file__).resolve().parents[1]
BANK = ROOT / "configs/decision/exemplars.json"
CONFIG = ROOT / "configs/decision/decision.json"
# ADR-211 §7.2: minimum items per language.
MINIMUM_GROUPS = {
    "none": 120,
    "image": 30,
    "document:docx": 20,
    "document:xlsx": 20,
    "document:md": 20,
    "document:csv": 20,
    "document:pdf": 20,
    "document:pptx": 20,
    "compute": 20,
    "memory": 15,
    "convert": 20,
    "edit_docx": 15,
}
MINIMUM_FILES = {"create": 20, "convert": 20, "edit": 20, "overwrite": 20, "none": 40}
# ADR-211 §7.3/§7.4: the minimums hold for the bank as frozen; after the P51H registration
# the only allowed change is the mechanical removal of exemplars that overlap P51H, with no
# replacement. These are the items that removal took (2026-12-10, 20 ids), per language.
P51H_REMOVED_GROUPS = {
    "vi": {"none": 9, "convert": 2, "document:csv": 1, "document:pdf": 1},
    "en": {"none": 3, "convert": 4},
}
P51H_REMOVED_FILES = {
    "vi": {"overwrite": 4, "convert": 2, "create": 1},
    "en": {"convert": 4, "overwrite": 2},
}
P51H_REMOVED_HARD_NEGATIVES = {"vi": 4, "en": 1}
VI_MARKS = re.compile(
    r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", re.I
)


@pytest.fixture(scope="module")
def raw():
    return BANK.read_bytes()


@pytest.fixture(scope="module")
def bank(raw):
    return dl.load_bank(raw)


def test_bank_schema_and_closed_labels(raw, bank):
    record = json.loads(raw)
    assert record["schema"] == 1
    assert tuple(record["group_labels"]) == dl.GROUP_LABELS
    assert tuple(record["file_labels"]) == dl.FILE_LABELS
    for item in bank.items:
        assert item.group in dl.GROUP_LABELS and item.lang in {"vi", "en"}
        assert (item.file is None) == (not item.source)
        if item.source:
            assert item.file in dl.FILE_LABELS
        assert set(item.tags) <= dl.ITEM_TAGS


def test_ids_and_texts_are_unique(bank):
    ids = [item.id for item in bank.items]
    assert len(ids) == len(set(ids))
    assert all(dl.ITEM_ID.match(i) for i in ids)
    texts = [item.text for item in bank.items]
    assert len(texts) == len(set(texts))


@pytest.mark.parametrize("lang", ["vi", "en"])
def test_minimum_sizes(bank, lang):
    items = [item for item in bank.items if item.lang == lang]
    groups = Counter(item.group for item in items)
    removed_groups = P51H_REMOVED_GROUPS[lang]
    for label, minimum in MINIMUM_GROUPS.items():
        assert groups[label] + removed_groups.get(label, 0) >= minimum, label
    files = Counter(item.file for item in items if item.source)
    removed_files = P51H_REMOVED_FILES[lang]
    for label, minimum in MINIMUM_FILES.items():
        assert files[label] + removed_files.get(label, 0) >= minimum, label
    hard = [
        item for item in items if item.group == "none" and "hard_negative" in item.tags
    ]
    assert len(hard) + P51H_REMOVED_HARD_NEGATIVES[lang] >= 60


def test_p51h_removal_is_exactly_the_recorded_count(bank):
    removed = sum(sum(v.values()) for v in P51H_REMOVED_GROUPS.values())
    assert removed == 20
    assert len(bank.items) == 894 - removed


def test_vietnamese_items_carry_marks_unless_tagged(bank):
    for item in bank.items:
        if item.lang == "vi" and "unaccented" not in item.tags:
            assert VI_MARKS.search(item.text), item.id


def test_no_host_blocks_or_urls(bank):
    for item in bank.items:
        assert "[Host:" not in item.text, item.id
        assert not re.search(r"https?://|www\.", item.text), item.id


def test_bank_sha_matches_the_config(raw, bank):
    config = dl.load_config(CONFIG.read_bytes())
    assert config.bank_sha256 == bank.sha256 == dl.bank_sha256(json.loads(raw))
    assert config.bank_path == "configs/decision/exemplars.json"


def test_config_sha_is_stable():
    record = json.loads(CONFIG.read_bytes())
    assert dl.load_config(CONFIG.read_bytes()).sha256 == dl.config_sha256(record)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(schema=2),
        lambda r: r["items"][0].update(group="bogus"),
        lambda r: r["items"][0].update(id="xx-1"),
        lambda r: r["items"][0].update(extra=1),
        lambda r: r["items"].append(dict(r["items"][0])),
        lambda r: r["items"][0].update(text="[Host: x] abc"),
        lambda r: r.update(group_labels=["none"]),
    ],
)
def test_broken_banks_are_config_invalid(raw, mutate):
    record = json.loads(raw)
    mutate(record)
    with pytest.raises(dl.DecisionConfigError) as error:
        dl.load_bank(json.dumps(record).encode("utf-8"))
    assert error.value.code == "config_invalid"


def test_unparseable_bank_is_config_invalid():
    with pytest.raises(dl.DecisionConfigError):
        dl.load_bank(b"not json")
