"""Registration checks for the blind ADR-210 held-out strata SH, NLH and TH.

These tests pin the registered digests and the fixture's shape only. They never evaluate an
intent heuristic, the router or CORE on a held-out prompt: that belongs to the measurement step.
"""

import json
from collections import Counter
from pathlib import Path

import pytest

from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services.office_plan_contract import CONVERT_PAIRS

P5_HELDOUT_SHA256 = {
    "SH/vi": "f0ea309fe66edff30014327c410463b4d520109e443c00a5f7d82e6a9ca2358f",
    "SH/en": "1e199191ee278ed7efbaa251dd27cdbf14f8f57f81e0a87573f33b88a1fcb3a6",
    "NLH/vi": "92fd77f1f8f3d4cf6a6e9c5bb29daa68fc7353ecf3d6c6d66110e0ab5d5b567b",
    "NLH/en": "0cae96c4b32d22e1236a312bfcfa88bccdf373ad930cbe39d5947251eab7a4e5",
    "TH/vi": "cc1f8ee6a49b710ab1b4019cfebab3d6901f6ab5a48c3782474607ddf02835b2",
    "TH/en": "f78e03169ecf2693511bca9c8b5c4a5495a21284157a83159807820df0a5bb27",
    "P5H/all": "13d2ccf407951a061b9f72437c5e59c6e3aa20e63ba490a32baa773824ce14a0",
}
ROOT = Path(runner.__file__).resolve().parents[2]
VI_MARKS = set("ăâđêôơưáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ")
CREATE_TOOLS = {
    "image.generate",
    "doc.create_pdf",
    "deck.create_pptx",
    "doc.create_docx",
    "sheet.create_xlsx",
}
# Strata whose prompts are frozen corpus or runner-local lists from earlier registrations.
EARLIER_STRATA = (
    runner.STRATA
    + runner.CREATE_STRATA
    + runner.EXTRA_STRATA
    + runner.P4_STRATA
    + runner.HELDOUT_STRATA
)


def heldout_cases():
    return runner.p5_heldout_cases()


def test_p5_heldout_digests_are_registered_before_any_check_or_run():
    assert runner.p5_heldout_digests() == P5_HELDOUT_SHA256
    adr = (
        ROOT / "docs" / "ADR" / "210-proposed-aevra-skills-capabilities-router.md"
    ).read_text(encoding="utf-8")
    section = adr.split("### 13.5 Held-out set (blind, 2026-12-10)", 1)[1]
    section = section.split("\n## 14.", 1)[0]
    record = (ROOT / "docs" / "TPE2_O2_RESULT.md").read_text(encoding="utf-8")
    for name, value in P5_HELDOUT_SHA256.items():
        assert f"`{name}`" in section and value in section, name
        assert f"`{name}`" in record and value in record, name
    fixture = json.loads(runner.P5_HELDOUT_FILE.read_text(encoding="utf-8"))
    assert fixture["schema"] == 1 and fixture["registered"] == "2026-12-10"
    assert runner.P5_HELDOUT["registered"] == "2026-12-10"


def test_p5_heldout_counts_follow_the_registered_sizes():
    cases = heldout_cases()
    counts = Counter((case.stratum, case.language) for case in cases)
    assert counts == {
        ("SH", "vi"): 10,
        ("SH", "en"): 10,
        ("NLH", "vi"): 25,
        ("NLH", "en"): 25,
        ("TH", "vi"): 5,
        ("TH", "en"): 5,
    }
    for language in ("vi", "en"):
        nlh = [c for c in cases if c.stratum == "NLH" and c.language == language]
        positives = [c for c in nlh if c.oracle_tools]
        negatives = [c for c in nlh if not c.oracle_tools]
        assert len(positives) == 10 and len(negatives) == 15
        assert all(runner.P5_META[c.case_id]["negative"] for c in negatives)
        assert not any(runner.P5_META[c.case_id]["negative"] for c in positives)
    ids = [case.case_id for case in cases]
    assert len(set(ids)) == len(ids)
    assert ids[0] == "vi-sh-001" and "en-th-005" in ids


def test_p5_heldout_items_are_well_formed():
    skills = {
        path.parent.name
        for path in (runner.P5_SKILLS / "user").glob("*/SKILL.md")
        if path.is_file()
    }
    assert len(skills) == 8
    seen_skills = Counter()
    for case in heldout_cases():
        meta = runner.P5_META[case.case_id]
        if case.stratum == "SH":
            assert case.oracle_tools == (runner.SKILL_LOAD,)
            assert meta["skill"] in skills, case.case_id
            seen_skills[meta["skill"]] += 1
        elif case.stratum == "NLH":
            assert len(case.oracle_tools) <= 1
            assert set(case.oracle_tools) <= CREATE_TOOLS, case.case_id
        else:
            assert meta["source"] in runner.P5_SOURCES, case.case_id
            if meta["transform"] == "convert":
                assert case.oracle_tools == (runner.CONVERT_TOOL,)
                assert (meta["source"], meta["target"]) in CONVERT_PAIRS, case.case_id
            else:
                assert meta["transform"] == "edit"
                assert case.oracle_tools == (runner.EDIT_TOOL,)
                assert meta["source"] == "docx" and meta["target"] is None
    # Every owner-tier fixture skill is exercised at least twice.
    assert set(seen_skills) == skills and min(seen_skills.values()) >= 2
    kinds = Counter(
        runner.P5_META[c.case_id]["transform"]
        for c in heldout_cases()
        if c.stratum == "TH"
    )
    assert kinds == {"convert": 5, "edit": 5}


def test_p5_heldout_prompts_are_new_and_vietnamese_ones_carry_diacritics():
    heldout = heldout_cases()
    prompts = [case.prompt.strip().casefold() for case in heldout]
    assert len(set(prompts)) == len(prompts)
    known = {case.prompt.strip().casefold() for case in runner.p5_cases()}
    known |= {
        case.prompt.strip().casefold() for case in runner.select_cases(EARLIER_STRATA)
    }
    # Report only held-out case ids so a failure never prints a development prompt.
    overlap = [c.case_id for c in heldout if c.prompt.strip().casefold() in known]
    assert overlap == []
    for case in heldout:
        if case.language == "vi":
            assert VI_MARKS & set(case.prompt.lower()), case.case_id
        else:
            assert not VI_MARKS & set(case.prompt.lower()), case.case_id


@pytest.mark.parametrize("stratum", runner.P5_HELDOUT_STRATA)
def test_p5_heldout_strata_are_opt_in_and_runnable_once_registered(stratum):
    assert stratum not in runner.parse_args([]).strata
    assert runner.parse_args(["--strata", stratum]).strata == [stratum]
    assert stratum not in runner.P5_STRATA
    assert runner.p5_stratum(stratum) == runner.P5_HELDOUT_BASE[stratum]
