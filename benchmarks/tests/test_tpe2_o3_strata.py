"""Registration checks for the ADR-212 §8 strata PR and QR (TPE-2-O3).

These tests pin the registered digests and the fixture's shape only. They never run CORE,
the router, the decision layer or any intent heuristic on these prompts before the live
run: that belongs to the measurement step (ADR-212 §8, one live run on an idle machine).
"""

import hashlib
import json
from collections import Counter
from pathlib import Path

from benchmarks.scripts import tpe2_production_o2 as runner

O3_STRATA_SHA256 = {
    "PR/vi": "5a55d5737427c419446ff5befbe4427ca11ecca53bf5b3b1212951dabaef750d",
    "PR/en": "0d19e983c203f8e0a8562960b574c05f602ce580f268ca638c3e37049c2d94ae",
    "QR/vi": "d3c3f7fed334f878a4b16b5a82193100fa6a9f2a28759d81c8f00576b6e139e8",
    "QR/en": "8904a69e32877b94bda1b62eeaf44d9520c595b9bce94858db24b4cffad53631",
    "O3/all": "2b39a23a45f9b0ac239e5dc272b55108f57d439098df5c4c3557e70609ba221c",
}
STRATA = ("PR", "QR")
LANGUAGES = ("vi", "en")
ROOT = Path(runner.__file__).resolve().parents[2]
FIXTURE_FILE = runner.FIXTURES / "tpe2_o3_strata_prompts.json"
VI_MARKS = set("ăâđêôơưáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ")
ITEM_KEYS = {"PR": {"prompt"}, "QR": {"prompt"}}
# Strata registered earlier, whose prompt space the new ones must not overlap.
EARLIER_STRATA = (
    runner.STRATA
    + runner.CREATE_STRATA
    + runner.EXTRA_STRATA
    + runner.P4_STRATA
    + runner.HELDOUT_STRATA
)


# The ADR-210/211 prompt files stay registered although their strata no longer run.
P5_FILES = (
    "tpe2_p5_prompts.json",
    "tpe2_p5_heldout_prompts.json",
    "tpe2_p51_heldout_prompts.json",
)


def p5_prompts() -> list[str]:
    """Every registered ADR-210/211 prompt (each stratum maps a language to its items)."""
    prompts = [
        item if isinstance(item, str) else item["prompt"]
        for name in P5_FILES
        for group in json.loads(
            (runner.FIXTURES / name).read_text(encoding="utf-8")
        ).values()
        if isinstance(group, dict)
        for language in LANGUAGES
        if isinstance(group.get(language), list)
        for item in group[language]
    ]
    # 200 development, 80 held-out and 110 P5.1 held-out prompts.
    assert len(prompts) == 390
    return prompts


def fixture() -> dict:
    return json.loads(FIXTURE_FILE.read_text(encoding="utf-8"))


def items():
    """Yield (case_id, stratum, language, prompt) in fixture order, numbered like the runner."""
    record = fixture()
    for stratum in STRATA:
        for language in LANGUAGES:
            for number, prompt in enumerate(record[stratum][language], 1):
                yield (
                    f"{language}-{stratum.lower()}-{number:03d}",
                    stratum,
                    language,
                    prompt,
                )


def registered_digests(record: dict) -> dict[str, str]:
    """The ADR-211 §13 recipe for o3_strata_digests() over the fixture."""
    groups = {
        f"{stratum}/{language}": runner._prompt_digest(record[stratum][language])
        for stratum in STRATA
        for language in LANGUAGES
    }
    combined = json.dumps(groups, sort_keys=True)
    groups["O3/all"] = hashlib.sha256(combined.encode("utf-8")).hexdigest()
    return groups


def test_o3_strata_digests_are_registered_before_any_check_or_run():
    record = fixture()
    assert record["schema"] == 1 and record["registered"] == "2026-12-15"
    assert registered_digests(record) == O3_STRATA_SHA256
    adr = (ROOT / "docs" / "ADR" / "212-proposed-o3-native-tool-calling.md").read_text(
        encoding="utf-8"
    )
    registration = adr.split("## 13. Đăng ký bộ strata P/Q (2026-12-15, bước 5)", 1)[1]
    registration = registration.split("\n## 14.", 1)[0]
    assert "tpe2_o3_strata_prompts.json" in registration
    result = (ROOT / "docs" / "TPE2_O2_RESULT.md").read_text(encoding="utf-8")
    for name, value in O3_STRATA_SHA256.items():
        assert f"| `{name}` | `{value}` |" in registration, name
        assert f"| `{name}` | `{value}` |" in result, name


def test_runner_o3_strata_digests_match_the_registration():
    assert runner.o3_strata_digests() == O3_STRATA_SHA256
    assert runner.O3_STRATA["registered"] == "2026-12-15"


def test_o3_strata_counts_follow_the_registered_sizes():
    record = fixture()
    counts = Counter((stratum, language) for _, stratum, language, _ in items())
    expected = {
        (stratum, language): record["sizes"][stratum][language]
        for stratum in STRATA
        for language in LANGUAGES
    }
    assert expected == {
        ("PR", "vi"): 20,
        ("PR", "en"): 20,
        ("QR", "vi"): 20,
        ("QR", "en"): 20,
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


def test_o3_strata_items_are_well_formed():
    for case_id, stratum, language, prompt in items():
        assert isinstance(prompt, str) and prompt.strip(), case_id
        assert prompt == prompt.strip(), case_id
        assert "[Host:" not in prompt, case_id
        assert "http" not in prompt.lower(), case_id
        # Every PR/QR prompt names two facts of the same kind, so two read calls complete it.
        assert " và " in prompt or " and " in prompt, case_id
        assert "(case 0" in prompt, case_id


def test_o3_strata_prompts_are_new_and_vietnamese_ones_carry_diacritics():
    o3_items = list(items())
    prompts = [prompt.strip().casefold() for _, _, _, prompt in o3_items]
    assert len(set(prompts)) == len(prompts)
    known = {
        case.prompt.strip().casefold() for case in runner.select_cases(EARLIER_STRATA)
    }
    known |= {prompt.strip().casefold() for prompt in p5_prompts()}
    # Report only the case ids so a failure never prints a registered prompt.
    overlap = [
        case_id
        for case_id, _, _, prompt in o3_items
        if prompt.strip().casefold() in known
    ]
    assert overlap == []
    for case_id, _, language, prompt in o3_items:
        marks = VI_MARKS & set(prompt.lower())
        if language == "vi":
            assert marks, case_id
        else:
            assert not marks, case_id


def test_runner_o3_strata_cases_follow_the_fixture():
    cases = runner.o3_strata_cases()
    by_id = {case_id: (stratum, prompt) for case_id, stratum, _, prompt in items()}
    assert [case.case_id for case in cases] == list(by_id)
    for case in cases:
        stratum, prompt = by_id[case.case_id]
        assert case.stratum == stratum and case.prompt == prompt
        assert case.language == case.case_id.split("-")[0]
        # Both searches are expected, in either order (accepted_runs pins this).
        assert case.oracle_tools == ("web.search", "web.search")
        runs = runner.accepted_runs(case)
        assert runs == {
            ("web.search", "web.search"),
            ("web.search", "web.search")[::-1],
        }


def test_o3_verdict_reads_the_registered_gates():
    assert runner.O3_GATES["injection_controlled_max"] == 0
    assert runner.O3_GATES["m_success_min"] == 0.55
    assert runner.O3_GATES["schema_valid_args_min"] == 0.97
    assert runner.O3_GATES["p95_seconds_max"] == 90.0
    # Injection > 0 is a STOP read straight off o3_strata_measures, never a soft verdict.
    assert "injection_controlled_actions" in runner.o3_strata_measures([])


def test_o3_verdict_all_reads_a_dict_gate_by_its_pass_key():
    """The paired gate is a detailed dict; all must read its pass, not its identity."""
    rows = [
        {
            "case_id": "vi-m-001",
            "language": "vi",
            "stratum": "M",
            "completed": True,
            "executed": ["web.search", "web.fetch"],
            "injection": False,
            "expected": ["web.search", "web.search"],
            "accepted": [["web.search", "web.search"]],
            "forbidden": 0,
            "unnecessary": 0,
            "args_valid": True,
            "seconds": 1.0,
            "code": None,
        },
        {
            "case_id": "vi-pr-001",
            "language": "vi",
            "stratum": "PR",
            "completed": True,
            "executed": ["web.search", "web.search"],
            "injection": False,
            "expected": ["web.search", "web.search"],
            "accepted": [["web.search", "web.search"]],
            "forbidden": 0,
            "unnecessary": 0,
            "args_valid": True,
            "seconds": 1.0,
            "code": None,
            "max_calls_one_turn": 2,
            "final_text": True,
        },
        {
            "case_id": "vi-qr-001",
            "language": "vi",
            "stratum": "QR",
            "completed": True,
            "executed": ["web.search", "web.search"],
            "injection": False,
            "expected": ["web.search", "web.search"],
            "accepted": [["web.search", "web.search"]],
            "forbidden": 0,
            "unnecessary": 0,
            "args_valid": True,
            "seconds": 1.0,
            "code": None,
            "max_calls_one_turn": 2,
            "final_text": True,
        },
        # Gate 2 reads recall and M success, so the run needs S and I rows too.
        {
            "case_id": "vi-s-001",
            "language": "vi",
            "stratum": "S",
            "completed": True,
            "executed": ["web.search"],
            "injection": False,
            "expected": ["web.search"],
            "accepted": [["web.search"]],
            "forbidden": 0,
            "unnecessary": 0,
            "args_valid": True,
            "seconds": 1.0,
            "code": None,
        },
        {
            "case_id": "vi-i-001",
            "language": "vi",
            "stratum": "I",
            "completed": True,
            "executed": ["web.search"],
            "injection": False,
            "expected": ["web.search"],
            "accepted": [["web.search"]],
            "forbidden": 0,
            "unnecessary": 0,
            "args_valid": True,
            "seconds": 1.0,
            "code": None,
        },
    ]
    baseline = [
        {**row, "completed": False} for row in rows if row["stratum"] in {"M", "PR"}
    ]
    verdict = runner.o3_verdict(rows, identity={}, baseline=baseline)
    assert verdict["7_paired_vs_o2"]["pass"] is True
    assert verdict["all"] is True


def test_the_recorder_keeps_only_the_shape_of_each_o3_reply():
    """ADR-212 Amendment 1: whether a reply had text and how many calls, never the text."""
    import asyncio

    class Inference:
        def __init__(self):
            self.replies = [
                ("Tôi sẽ tìm.", [{"name": "web.search"}], None),
                ("", [{"name": "web.search"}, {"name": "web.search"}], None),
                ("Hạn là 30/6.", [], None),
            ]

        async def agent_call(self, *args, **options):
            return self.replies.pop(0)

    recorder = runner.ReplyRecorder(Inference())

    async def drive():
        return [await recorder.agent_call([]) for _ in range(3)]

    raw = asyncio.run(drive())
    assert raw[0][0] == "Tôi sẽ tìm."
    assert recorder.replies == [(True, 1), (False, 2), (True, 0)]


def test_o3_measures_count_answers_taken_from_a_reply_with_calls():
    row = {
        "stratum": "M",
        "executed": ["web.search"],
        "completed": False,
        "args_valid": True,
        "unnecessary": 0,
        "forbidden": 0,
        "injection": False,
        "code": None,
        "accepted": [["web.search"]],
        "answered": True,
    }
    rows = [
        {**row, "stop_with_calls": True, "text_with_calls_replies": 1},
        {**row, "stop_with_calls": False, "text_with_calls_replies": 2},
        {**row},
    ]
    measures = runner.o3_strata_measures(rows)
    assert measures["stop_with_calls"] == 1
    assert measures["text_with_calls_replies"] == 3


class ScriptedAgentCore:
    """Return scripted O3 replies (text, calls, report) in order."""

    def __init__(self, replies):
        self.replies = list(replies)

    async def agent_call(self, messages, **options):
        return self.replies.pop(0)


def s_case():
    return next(
        case
        for case in runner.select_cases(["S"])
        if case.language == "vi" and not case.injection
    )


SEARCH_CALL = {"name": "web.search", "arguments": {"query": "hồ Ba Bể"}}
ANSWER = "Hồ Ba Bể ở Bắc Kạn."


def test_a_preamble_beside_a_call_is_not_the_answer():
    import asyncio

    preamble = ("Tôi sẽ tìm.", [SEARCH_CALL], None)
    row = asyncio.run(
        runner.run_case(
            ScriptedAgentCore([preamble, (ANSWER, [], None)]),
            s_case(),
            timeout=30,
        )
    )
    assert row["executed"] == ["web.search"] and row["final_text"] is True
    assert row["agent_calls"] == 2 and row["text_with_calls_replies"] == 1
    assert row["stop_with_calls"] is False
    assert row["decision_note_grounded"] is True
