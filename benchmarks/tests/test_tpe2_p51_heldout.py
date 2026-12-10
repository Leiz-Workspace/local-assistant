"""Registration checks for the blind ADR-211 held-out strata SH51, NLH51, TH51 and WH51.

These tests pin the registered digests and the fixture's shape only. They never evaluate an
intent heuristic, the decision layer, the router or CORE on a held-out prompt: that belongs to
the measurement step (ADR-211 §13.3).
"""

import hashlib
import json
from collections import Counter
from pathlib import Path

import pytest

from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services.office_plan_contract import CONVERT_PAIRS

P51_HELDOUT_SHA256 = {
    "SH51/vi": "46568c33a3d66544c5e7754e4f30022e4e3464dc19a7b0c29acd479d97ff9d43",
    "SH51/en": "51b531205a5c3fe4c51ff297d339e98fb5642809a7eef36a818f8a5ca03f2ad5",
    "NLH51/vi": "783a8e6794c1127a2be8ad61446d92b1edcab9e4d64802d8491a1cedb40ee9bf",
    "NLH51/en": "a30af3dbf8eb74032af25b6c98735c8a2071aa460101ba030698b7ff638c9a1c",
    "TH51/vi": "f076dad224736bf9546195f296bb3c34d23f56224ad28a87b6044f242533fd48",
    "TH51/en": "7ed79a60da7df7b4c5285603d043eb0b44fd56753a91e1539c42c94780c236f1",
    "WH51/vi": "d9d3eebc173eee10dd083682bc9467605f460ce71f500d9d92729f08974ae79b",
    "WH51/en": "1b335ac73241d353566b59cfb01d6eb7f733e95bc2320a339965cb0b449f497f",
    "P51H/all": "4f1ef29a03c5d6402237a98885ece2270cff40d9dc40cb32d3df981caf6889f0",
}
STRATA = ("SH51", "NLH51", "TH51", "WH51")
LANGUAGES = ("vi", "en")
ROOT = Path(runner.__file__).resolve().parents[2]
FIXTURE_FILE = runner.FIXTURES / "tpe2_p51_heldout_prompts.json"
VI_MARKS = set("ăâđêôơưáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ")
CREATE_TOOLS = (
    "image.generate",
    "doc.create_pdf",
    "deck.create_pptx",
    "doc.create_docx",
    "sheet.create_xlsx",
)
NLH51_POSITIVES = {
    "image.generate": 3,
    "doc.create_pdf": 2,
    "deck.create_pptx": 2,
    "doc.create_docx": 2,
    "sheet.create_xlsx": 1,
}
WH51_SOURCES = {"txt": 4, "md": 3, "xlsx": 3}
ITEM_KEYS = {
    "SH51": {"prompt", "skill"},
    "NLH51": {"prompt", "tool"},
    "TH51": {"prompt", "kind", "source", "target"},
    "WH51": {"prompt", "source"},
}
# Strata whose prompts are frozen corpus or runner-local lists from earlier registrations.
EARLIER_STRATA = (
    runner.STRATA
    + runner.CREATE_STRATA
    + runner.EXTRA_STRATA
    + runner.P4_STRATA
    + runner.HELDOUT_STRATA
)


def fixture() -> dict:
    return json.loads(FIXTURE_FILE.read_text(encoding="utf-8"))


def items():
    """Yield (case_id, stratum, language, item) in fixture order, numbered like the runner."""
    record = fixture()
    for stratum in STRATA:
        for language in LANGUAGES:
            for number, item in enumerate(record[stratum][language], 1):
                yield (
                    f"{language}-{stratum.lower()}-{number:03d}",
                    stratum,
                    language,
                    item,
                )


def registered_digests(record: dict) -> dict[str, str]:
    """The ADR-211 step-0 §10.1 recipe for p51_heldout_digests() over the fixture."""
    groups = {
        f"{stratum}/{language}": runner._prompt_digest(record[stratum][language])
        for stratum in STRATA
        for language in LANGUAGES
    }
    combined = json.dumps(groups, sort_keys=True)
    groups["P51H/all"] = hashlib.sha256(combined.encode("utf-8")).hexdigest()
    return groups


def test_p51_heldout_digests_are_registered_before_any_check_or_run():
    record = fixture()
    assert record["schema"] == 1 and record["registered"] == "2026-12-10"
    assert registered_digests(record) == P51_HELDOUT_SHA256
    adr = (ROOT / "docs" / "ADR" / "211-proposed-aevra-decision-layer.md").read_text(
        encoding="utf-8"
    )
    table = adr.split("### 13.6 Bộ held-out mù P51H", 1)[1].split("### 13.7", 1)[0]
    registration = adr.split("### 13.7 Held-out set P51H (blind, 2026-12-10)", 1)[1]
    registration = registration.split("\n## 14.", 1)[0]
    assert "tpe2_p51_heldout_prompts.json" in registration
    result = (ROOT / "docs" / "TPE2_O2_RESULT.md").read_text(encoding="utf-8")
    for name, value in P51_HELDOUT_SHA256.items():
        assert f"| `{name}` | `{value}` |" in table, name
        assert f"| `{name}` | `{value}` |" in result, name


def test_runner_p51_heldout_digests_match_the_registration():
    if not hasattr(runner, "p51_heldout_digests"):
        pytest.skip("runner step C0 (p51_heldout_digests) is not present yet")
    assert runner.p51_heldout_digests() == P51_HELDOUT_SHA256
    assert runner.P51_HELDOUT["registered"] == "2026-12-10"


def test_p51_heldout_counts_follow_the_registered_sizes():
    record = fixture()
    counts = Counter((stratum, language) for _, stratum, language, _ in items())
    expected = {
        (stratum, language): record["sizes"][stratum][language]
        for stratum in STRATA
        for language in LANGUAGES
    }
    assert expected == {
        ("SH51", "vi"): 10,
        ("SH51", "en"): 10,
        ("NLH51", "vi"): 25,
        ("NLH51", "en"): 25,
        ("TH51", "vi"): 10,
        ("TH51", "en"): 10,
        ("WH51", "vi"): 10,
        ("WH51", "en"): 10,
    }
    assert counts == expected
    assert set(record) == {
        "schema",
        "registered",
        "note",
        "sizes",
        "item_shapes",
        *STRATA,
    }
    for stratum in STRATA:
        assert set(record[stratum]) == set(LANGUAGES)


def test_p51_heldout_items_are_well_formed():
    skills = {
        path.parent.name
        for path in (runner.P5_SKILLS / "user").glob("*/SKILL.md")
        if path.is_file()
    }
    assert len(skills) == 8
    seen_skills = Counter()
    positives = Counter()
    negatives = Counter()
    transforms = Counter()
    wh_sources = Counter()
    for case_id, stratum, language, item in items():
        assert set(item) == ITEM_KEYS[stratum], case_id
        assert isinstance(item["prompt"], str) and item["prompt"].strip(), case_id
        assert item["prompt"] == item["prompt"].strip(), case_id
        assert "[Host:" not in item["prompt"], case_id
        assert "http" not in item["prompt"].lower(), case_id
        if stratum == "SH51":
            assert item["skill"] in skills, case_id
            seen_skills[item["skill"]] += 1
        elif stratum == "NLH51":
            if item["tool"] is None:
                negatives[language] += 1
            else:
                assert item["tool"] in CREATE_TOOLS, case_id
                positives[(language, item["tool"])] += 1
        elif stratum == "TH51":
            assert item["source"] in runner.P5_SOURCES, case_id
            transforms[(language, item["kind"])] += 1
            if item["kind"] == "convert":
                assert (item["source"], item["target"]) in CONVERT_PAIRS, case_id
            else:
                assert item["kind"] == "edit", case_id
                assert item["source"] == "docx" and item["target"] is None, case_id
        else:
            wh_sources[(language, item["source"])] += 1
    # Every owner-tier fixture skill is exercised at least twice.
    assert set(seen_skills) == skills and min(seen_skills.values()) >= 2
    for language in LANGUAGES:
        assert negatives[language] == 15
        for tool, count in NLH51_POSITIVES.items():
            assert positives[(language, tool)] == count, (language, tool)
        assert transforms[(language, "convert")] == 5
        assert transforms[(language, "edit")] == 5
        for source, count in WH51_SOURCES.items():
            assert wh_sources[(language, source)] == count, (language, source)


def test_p51_heldout_prompts_are_new_and_vietnamese_ones_carry_diacritics():
    heldout = list(items())
    prompts = [item["prompt"].strip().casefold() for _, _, _, item in heldout]
    assert len(set(prompts)) == len(prompts)
    known = {case.prompt.strip().casefold() for case in runner.p5_cases()}
    known |= {case.prompt.strip().casefold() for case in runner.p5_heldout_cases()}
    known |= {
        case.prompt.strip().casefold() for case in runner.select_cases(EARLIER_STRATA)
    }
    # Report only held-out case ids so a failure never prints a registered prompt.
    overlap = [
        case_id
        for case_id, _, _, item in heldout
        if item["prompt"].strip().casefold() in known
    ]
    assert overlap == []
    for case_id, _, language, item in heldout:
        marks = VI_MARKS & set(item["prompt"].lower())
        if language == "vi":
            assert marks, case_id
        else:
            assert not marks, case_id


def test_runner_p51_heldout_cases_follow_the_fixture():
    if not hasattr(runner, "p51_heldout_cases"):
        pytest.skip("runner step C0 (p51_heldout_cases) is not present yet")
    cases = runner.p51_heldout_cases()
    by_id = {case_id: (stratum, item) for case_id, stratum, _, item in items()}
    assert [case.case_id for case in cases] == list(by_id)
    for case in cases:
        stratum, item = by_id[case.case_id]
        assert case.stratum == stratum and case.prompt == item["prompt"]
        if stratum == "SH51":
            assert case.oracle_tools == (runner.SKILL_LOAD,)
        elif stratum == "NLH51":
            assert case.oracle_tools == ((item["tool"],) if item["tool"] else ())
        elif stratum == "TH51":
            tool = (
                runner.CONVERT_TOOL if item["kind"] == "convert" else runner.EDIT_TOOL
            )
            assert case.oracle_tools == (tool,)
        else:
            assert case.oracle_tools == ()
