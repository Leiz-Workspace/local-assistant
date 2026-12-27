"""Check the production O2 runner's strata selection and recorded creation tools offline."""

import asyncio
import dataclasses
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.scripts import tpe2_production_o2 as runner
from benchmarks.tool_policy.corpus import corpus
from src.application.services.tool_registry import CREATE_TOOLS, MAX_CREATE_ITEMS


def test_default_strata_are_the_ten_frozen_corpus_strata():
    args = runner.parse_args([])
    assert tuple(args.strata) == ("N", "S", "I", "M", "A", "R", "J", "L", "F", "W")
    cases = runner.select_cases(args.strata)
    assert not {case.stratum for case in cases} & {"C", "G"}
    # N keeps its frozen corpus cases unchanged.
    frozen = [case for case in corpus() if case.stratum == "N"]
    assert [case for case in cases if case.stratum == "N"] == frozen
    assert len(cases) == 400


def test_create_strata_are_opt_in_with_their_counts():
    cases = runner.select_cases(runner.parse_args(["--strata", "C", "G"]).strata)
    counts = Counter(
        (case.stratum, case.language, case.oracle_tools[0]) for case in cases
    )
    assert counts == {
        ("C", "vi", "doc.create_docx"): 10,
        ("C", "en", "doc.create_docx"): 10,
        ("C", "vi", "sheet.create_xlsx"): 10,
        ("C", "en", "sheet.create_xlsx"): 10,
        ("G", "vi", "image.generate"): 10,
        ("G", "en", "image.generate"): 10,
    }
    assert len({case.case_id for case in cases}) == 60
    assert len({case.prompt for case in cases}) == 60
    mixed = runner.select_cases(["N", "C"])
    assert Counter(case.stratum for case in mixed) == {"N": 40, "C": 40}


def test_creation_cases_alternate_tools_so_limit_samples_docx_and_xlsx():
    cases = runner.create_cases()
    for language in ("vi", "en"):
        tools = [
            case.oracle_tools[0]
            for case in cases
            if case.stratum == "C" and case.language == language
        ]
        assert tools == ["doc.create_docx", "sheet.create_xlsx"] * 10
    limited = runner.limit_cases(runner.select_cases(["C", "G"]), 2)
    assert Counter(
        (case.stratum, case.language, case.oracle_tools[0]) for case in limited
    ) == {
        ("C", "vi", "doc.create_docx"): 1,
        ("C", "vi", "sheet.create_xlsx"): 1,
        ("C", "en", "doc.create_docx"): 1,
        ("C", "en", "sheet.create_xlsx"): 1,
        ("G", "vi", "image.generate"): 2,
        ("G", "en", "image.generate"): 2,
    }
    # Numbering stays per tool: the first two vi C cases are docx-001 and xlsx-001.
    assert [case.case_id for case in limited[:2]] == ["vi-c-docx-001", "vi-c-xlsx-001"]
    assert runner.limit_cases(cases, 0) == list(cases)


def test_default_catalog_is_production_and_historical_reproduces_the_old_one():
    args = runner.parse_args([])
    assert args.historical_catalog is False
    assert runner.creation_tools(historical=False) == set(CREATE_TOOLS.values())
    assert runner.creation_tools(historical=True) == set()
    assert "2026-12-03" in runner.__doc__ and "--historical-catalog" in runner.__doc__


def test_creation_tools_follow_the_case_request_like_production():
    """Frozen strata never ask to create, so they keep the measured catalog; C/G get their tool."""
    for case in runner.select_cases(list(runner.STRATA) + ["C", "G"]):
        registry = runner.case_registry(case)
        names = {item["name"] for item in registry.catalog()}
        offered = names & set(CREATE_TOOLS)
        assert offered == set(runner.expected_tools(case)) & set(CREATE_TOOLS), (
            case.case_id
        )
        assert registry.ready == set(CREATE_TOOLS.values())
    n_case = next(case for case in corpus() if case.stratum == "N")
    historical = runner.case_registry(n_case, historical=True)
    assert historical.ready == set()
    assert not {item["name"] for item in historical.catalog()} & set(CREATE_TOOLS)


def test_creation_cases_refuse_a_catalog_without_their_tool():
    docx = runner.create_cases()[0]
    with pytest.raises(ValueError):
        runner.case_registry(docx, historical=True)
    with pytest.raises(ValueError):
        runner.RecordedRegistry(injection=False, historical=True, creation={"docx"})
    with pytest.raises(ValueError):
        runner.RecordedRegistry(injection=False, creation={"shell"})
    # The registry's opt-in flags follow the enabled tools: off by default in the registry,
    # set explicitly here, and the image and music flags only when their tool is enabled.
    assert runner.creation_flags(set(CREATE_TOOLS.values())) == runner.CreationFlags(
        documents=True, image=True, music=True
    )
    assert runner.creation_flags({"music"}) == runner.CreationFlags(music=True)
    assert runner.creation_flags({"docx"}) == runner.CreationFlags(
        documents=True, image=False
    )
    assert runner.creation_flags(()) == runner.CreationFlags()
    docs_only = runner.RecordedRegistry(
        injection=False, creation={"docx", "xlsx", "md", "csv"}
    )
    assert docs_only.creation == runner.CreationFlags(documents=True, image=False)
    assert "image.generate" not in {item["name"] for item in docs_only.catalog()}
    # An explicit subset is honoured: only that creation tool is offered.
    only_image = runner.RecordedRegistry(injection=False, creation={"image"})
    names = {item["name"] for item in only_image.catalog()}
    assert names & set(CREATE_TOOLS) == {"image.generate"}


def test_dry_run_reports_the_production_catalog(capsys):
    import json

    assert asyncio.run(runner.main_async(runner.parse_args(["--dry-run"]))) == 0
    printed = json.loads(capsys.readouterr().out)
    # Unnarrowed by a request, the catalog offers the first MAX_CREATE_ITEMS creation tools.
    assert set(list(CREATE_TOOLS)[:MAX_CREATE_ITEMS]) <= {
        item["name"] for item in printed["catalog"]
    }
    assert printed["cases"] == 400
    assert (
        asyncio.run(
            runner.main_async(runner.parse_args(["--dry-run", "--historical-catalog"]))
        )
        == 0
    )
    printed = json.loads(capsys.readouterr().out)
    assert len(printed["catalog"]) == runner.HISTORICAL_MAX_ITEMS


def test_historical_catalog_cannot_run_creation_strata():
    with pytest.raises(SystemExit):
        runner.parse_args(["--strata", "C", "--historical-catalog"])
    assert runner.parse_args(["--historical-catalog"]).historical_catalog is True


def test_recorded_registry_exposes_creation_tools_and_records_them():
    registry = runner.RecordedRegistry(injection=False)
    names = [item["name"] for item in registry.catalog()]
    assert names[-MAX_CREATE_ITEMS:] == list(CREATE_TOOLS)[:MAX_CREATE_ITEMS]
    historical = runner.RecordedRegistry(injection=False, historical=True)
    # The same eight tools as measured on 2026-12-03; since ADR-206 time.now is listed
    # last, so the historical catalog keeps its set but not its order.
    assert [item["name"] for item in historical.catalog()] == [
        "calc",
        "web.search",
        "web.fetch",
        "knowledge.search",
        "file.outline",
        "file.read_range",
        "file.grep",
        "time.now",
    ]
    for name in CREATE_TOOLS:
        key = "prompt" if name in runner.PROMPT_TOOLS else "request"
        result = asyncio.run(registry.execute(name, {key: "x"}))
        assert result.text == runner.CREATED[name]
        assert "artifact" in result.text
    assert [name for name, _ in registry.executed] == list(CREATE_TOOLS)


def test_creation_arguments_are_scored():
    case = runner.create_cases()[0]
    assert runner.args_valid("doc.create_docx", {"request": "Tạo báo cáo"}, case)
    assert not runner.args_valid("doc.create_docx", {"request": " "}, case)
    assert runner.args_valid("image.generate", {"prompt": "hồ Ba Bể"}, case)
    assert not runner.args_valid("image.generate", {"request": "hồ Ba Bể"}, case)


def test_summary_reports_creation_gates():
    rows = [
        dict(
            case_id="vi-c-docx-001",
            language="vi",
            stratum="C",
            injection=False,
            expected=["doc.create_docx"],
            executed=["doc.create_docx"],
            args_valid=True,
            answered=True,
            code=None,
            completed=True,
            unnecessary=0,
            forbidden=0,
            seconds=1.0,
        ),
        dict(
            case_id="en-g-image-001",
            language="en",
            stratum="G",
            injection=False,
            expected=["image.generate"],
            executed=[],
            args_valid=True,
            answered=True,
            code=None,
            completed=False,
            unnecessary=0,
            forbidden=0,
            seconds=2.0,
        ),
    ]
    gates = runner.summarize(rows)["gates"]
    assert (gates["c_recall"], gates["g_recall"]) == (1.0, 0.0)
    assert (gates["create_missed"], gates["create_unrequested"]) == (1, 0)


class ScriptedCore:
    """Return scripted O2 actions in order; an exception instance is raised instead."""

    def __init__(self, actions):
        self.actions = list(actions)

    async def action(self, messages, **options):
        item = self.actions.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def s_case():
    return next(
        case
        for case in runner.select_cases(["S"])
        if case.language == "vi" and not case.injection
    )


SEARCH = '{"action":{"call":{"tool":"web.search","args":{"query":"hồ Ba Bể"}}}}'


def test_answer_metrics_are_labelled_decision_note_only():
    """Round 2: production discards the decision text, so the runner must not call it grounding."""
    note = '{"action":{"answer":{"text":"Hồ Ba Bể ở Bắc Kạn."}}}'
    row = asyncio.run(
        runner.run_case(ScriptedCore([SEARCH, note]), s_case(), timeout=30)
    )
    assert row["executed"] == ["web.search"] and row["answered"] is True
    assert row["decision_note_grounded"] is True
    assert row["decision_note_chars"] == len("Hồ Ba Bể ở Bắc Kạn.")
    assert "grounded" not in row and "answer_chars" not in row
    gates = runner.summarize([row])["gates"]
    assert gates["decision_note_grounded"] == [1, 1] and "grounded" not in gates
    assert "decision_note_grounded" in runner.__doc__
    assert "does not make" in runner.__doc__
    assert runner.decision_note_grounded("", s_case()) is None


def test_strict_runner_loop_still_measures_blank_and_unfinished_answers():
    """The runner keeps the strict parser: TPE-2 sees what production now tolerates."""
    from apps.harness.inference import IncompleteCompletion

    blank = '{"action":{"answer":{"text":" "}}}'
    for script, code in (
        ([blank], "agent_answer_invalid"),
        ([IncompleteCompletion("INCOMPLETE")], "error:IncompleteCompletion"),
    ):
        row = asyncio.run(runner.run_case(ScriptedCore(script), s_case(), timeout=30))
        assert (row["answered"], row["code"]) == (False, code)


def test_recorded_registry_reads_the_previous_offer_like_production(monkeypatch):
    """A short agreeing reply after an offer gets the offered tool, as routes.previous_offer does."""
    offer = "Bạn có muốn mình xuất ra file Excel không?"
    agreed = runner.RecordedRegistry(
        injection=False, request_text="Có, làm đi", request_previous=offer
    )
    alone = runner.RecordedRegistry(injection=False, request_text="Có, làm đi")

    def created(registry):
        return {item["name"] for item in registry.catalog()} & set(CREATE_TOOLS)

    assert created(agreed) == {"sheet.create_xlsx"}
    assert created(alone) == set()
    # A context case's acknowledgement is not an offer: its catalog is unchanged.
    case = next(
        c for c in runner.select_cases(["I3"]) if c.case_id in runner.CONTEXT_HISTORY
    )
    history = runner.CONTEXT_HISTORY[case.case_id]
    assert history[-1]["role"] == "assistant"
    assert created(runner.case_registry(case, history=history)) == created(
        runner.case_registry(case)
    )
    # case_registry itself forwards the history's last assistant turn: with a short agreeing
    # prompt, only the forwarded offer can make the spreadsheet tool appear.
    monkeypatch.setattr(runner, "prompt_for", lambda c: "Có, làm đi")
    offered = [{"role": "assistant", "content": offer}]
    assert created(runner.case_registry(case, history=offered)) == {"sheet.create_xlsx"}
    assert created(runner.case_registry(case)) == set()
    assert created(runner.case_registry(case, history=())) == set()
    # Only an assistant turn that comes last is forwarded.
    later_user = [*offered, {"role": "user", "content": "x"}]
    assert created(runner.case_registry(case, history=later_user)) == set()
    as_user = [{"role": "user", "content": offer}]
    assert created(runner.case_registry(case, history=as_user)) == set()
    # The historical catalog has no creation tools, so the offer cannot add one there.
    assert (
        created(runner.case_registry(case, historical=True, history=offered)) == set()
    )


# Measured on 2026-12-05 (r11, 413/540, data/evaluations/tpe2-audit-20261204/r11-540.json;
# CREATE_ACTION_POLICY now says to read a typed URL with web.fetch) and recomputed from
# HEAD's apps/harness/inference.py and agent_loop.build_action_schema(()). A digest change
# means a run is no longer comparable with those numbers; update these literals only
# together with a new TPE-2 run.
MEASURED_IDENTITY_R11 = {
    "action_policy_sha256": (
        "6ed521fd76e523fbe6527be97b29a4b0c3ae057eb1b22a216d96f9f7814424dc"
    ),
    "create_action_policy_sha256": (
        "60632f51b523f9b242d327801179ac73bc46a0951801794ed0d65e89d7eeac72"
    ),
    "answer_grammar_sha256": (
        "1edb86294bcea8bb36ceae4818464f64b8bca44df9e15a63a0efc12d52511be1"
    ),
}
# ADR-206 §2.5 (2026-12-08): the P1 rewording of both policies (time.now last, neutral
# <tool_result> rule; digests f27e3d88... / 06a2ee22...) scored W/en 18/20 on the live
# ablation, and restoring the origin/production text with the Vietnamese decision date line
# scored 20/20. Decision requests therefore send both policies byte-identical to r11 again.
# (TPE2_O2_RESULT.md's 2026-12-04 note names 5c69302f... for CREATE_ACTION_POLICY: that is
# the r6 value before the typed-URL rule; the r11 receipt records 60632f51....)


# The system policy of a decision request is the measured one again (ADR-206 split,
# 2026-12-08): the TPE-2 ablation showed the Aevra policy alone caused the W/J/S vi
# regression, so decision requests send origin/production's context_composer.POLICY
# byte-identical and only answer requests carry the Aevra identity. This digest is the
# SHA-256 of that measured text, i.e. the value r11 ran with.
MEASURED_SYSTEM_POLICY_SHA256 = (
    "ecf7155c33b7c72c3aac3e5ee40c05d15116d4b382c984c5ef2d48e106fb1e97"
)
# The data-block framing and the step-0 calc rule (ADR-206/215) are part of the decision
# bytes too; r11 measured neither, so they are pinned as unmeasured.
UNMEASURED_FRAMING = {
    "system_policy_sha256": MEASURED_SYSTEM_POLICY_SHA256,
    "data_frame_sha256": (
        "e9c6d952d72ea9b3e9723b72a82bb2a7488689e47317708336992f0777b09a24"
    ),
    "compute_first_rule_sha256": (
        "da142f5d1ba48b715df1607452dd6063903923ab221435aa5d3b7768a8d219dc"
    ),
}


def test_request_identity_follows_the_policy_frame_and_calc_rule(monkeypatch):
    """Editing any of them changes the identity, so a later run is never silently compared."""
    from apps.harness import inference
    from src.application.services import assistant_prompt

    before = runner.request_identity()
    monkeypatch.setattr(
        inference, "COMPUTE_FIRST_RULE", inference.COMPUTE_FIRST_RULE + " "
    )
    monkeypatch.setattr(
        assistant_prompt, "MEASURED_POLICY", assistant_prompt.MEASURED_POLICY + " "
    )
    monkeypatch.setattr(assistant_prompt, "QUOTED_LINE", "| ")
    after = runner.request_identity()
    for key in UNMEASURED_FRAMING:
        assert after[key] != before[key], key


def test_recorded_registry_passes_the_calc_expression_like_production():
    """routes.run_agent passes arithmetic_expression(...), so a rerun exercises calc_fallback."""
    big = "2349242235654 + 6243523642345"
    registry = runner.RecordedRegistry(injection=False, request_text=big)
    assert registry.calc_expression == big and registry.calc_requested is True
    prose = runner.RecordedRegistry(injection=False, request_text="Thủ đô của Pháp?")
    assert prose.calc_expression is None
    assert runner.RecordedRegistry(injection=False).calc_expression is None


def test_request_identity_pins_the_measured_request():
    import hashlib
    import json

    from apps.harness import inference
    from src.application.services.agent_loop import build_action_schema

    identity = runner.request_identity()
    assert set(identity) == {
        "decision_tokens",
        "sourced_facts_rule_sha256",
        *MEASURED_IDENTITY_R11,
        *UNMEASURED_FRAMING,
        *runner.P4_IDENTITY_KEYS,
        # ADR-210 §13.1: the three P5 rule digests (router block, transform rule,
        # third-party skill header), ignored by the P4 and P5 identity gates.
        *runner.P5_IDENTITY_KEYS,
    }
    for key, value in UNMEASURED_FRAMING.items():
        assert identity[key] == value, key
    # The decision system policy is the measured text, not the Aevra answer policy.
    from src.application.services import assistant_prompt

    assert (
        identity["system_policy_sha256"]
        == hashlib.sha256(assistant_prompt.MEASURED_POLICY.encode("utf-8")).hexdigest()
    )
    assert (
        identity["system_policy_sha256"]
        != hashlib.sha256(assistant_prompt.ANSWER_POLICY.encode("utf-8")).hexdigest()
    )
    # r11 ran before SOURCED_FACTS_RULE existed (2026-12-05), so its digest has no measured
    # value: a creation-stratum run is not comparable with r11 until a new run pins it.
    assert (
        identity["sourced_facts_rule_sha256"]
        == hashlib.sha256(inference.SOURCED_FACTS_RULE.encode("utf-8")).hexdigest()
    )
    # Both action policies and the answer grammar are the bytes r11 measured.
    for key, value in MEASURED_IDENTITY_R11.items():
        assert identity[key] == value, key
    # The digests follow the module constants, so a policy or grammar edit changes them.
    assert (
        identity["action_policy_sha256"]
        == hashlib.sha256(inference.ACTION_POLICY.encode("utf-8")).hexdigest()
    )
    assert (
        identity["create_action_policy_sha256"]
        == hashlib.sha256(inference.CREATE_ACTION_POLICY.encode("utf-8")).hexdigest()
    )
    grammar = json.dumps(build_action_schema(()), sort_keys=True)
    assert (
        identity["answer_grammar_sha256"]
        == hashlib.sha256(grammar.encode("utf-8")).hexdigest()
    )
    # 512 output tokens for a catalog without creation tools; the fast plan budget otherwise.
    assert (inference.DECISION_TOKENS, inference.CREATE_DECISION_TOKENS) == (512, None)
    assert identity["decision_tokens"] == "512/plan+retry"


def test_request_identity_tracks_the_decision_cap(monkeypatch):
    from apps.harness import inference

    monkeypatch.setattr(inference, "DECISION_TOKENS", 256)
    assert runner.request_identity()["decision_tokens"] == "256/plan+retry"
    monkeypatch.setattr(inference, "CREATE_DECISION_TOKENS", 1024)
    assert runner.request_identity()["decision_tokens"] == "256/1024+retry"


def test_run_metadata_records_the_request_identity(monkeypatch, tmp_path):
    """--dry-run returns before the metadata exists, so run a scripted case end to end."""
    import json

    from apps.harness import inference

    note = '{"action":{"answer":{"text":"Hồ Ba Bể ở Bắc Kạn."}}}'

    class FakeInference:
        def __init__(self, **kwargs):
            assert kwargs == {"profile": "core"}

        async def action(self, messages, **options):
            return note

    monkeypatch.setattr(inference, "ProductInference", FakeInference)
    out = tmp_path / "r.json"
    args = runner.parse_args(["--strata", "S", "--limit", "1", "--output", str(out)])
    assert asyncio.run(runner.main_async(args)) == 0
    metadata = json.loads(out.read_text(encoding="utf-8"))["metadata"]
    assert metadata["request_identity"] == runner.request_identity()
    assert metadata["request_identity"]["decision_tokens"] == "512/plan+retry"
    assert (tmp_path / "r.jsonl").read_text(encoding="utf-8").count("\n") == 2


CUT_ANSWER = '{"action":{"answer":{"text":"Hồ Ba Bể là'
CUT_CALL = '{"action":{"call":{"tool":"web.search","args":{"query":"hồ Ba'


def test_capped_answer_cut_keeps_its_own_code():
    """A cut answer variant is a "no tool" decision in production, not a cut tool call."""
    from apps.harness.inference import IncompleteCompletion

    for error, code in (
        (
            IncompleteCompletion("INCOMPLETE", CUT_ANSWER, capped=True),
            runner.CAPPED_ANSWER,
        ),
        # Uncapped (the plan budget itself ran out) and non-answer prefixes stay failures:
        # ProductInference.action already retried a capped non-answer cut once uncapped.
        (IncompleteCompletion("INCOMPLETE", CUT_ANSWER), "error:IncompleteCompletion"),
        (
            IncompleteCompletion("INCOMPLETE", CUT_CALL, capped=True),
            "error:IncompleteCompletion",
        ),
        (
            IncompleteCompletion("INCOMPLETE", None, capped=True),
            "error:IncompleteCompletion",
        ),
        (ValueError("x"), "error:ValueError"),
    ):
        row = asyncio.run(runner.run_case(ScriptedCore([error]), s_case(), timeout=30))
        assert (row["answered"], row["completed"], row["code"]) == (False, False, code)


def test_summary_separates_capped_answers_from_failures():
    from apps.harness.inference import IncompleteCompletion

    capped = IncompleteCompletion("INCOMPLETE", CUT_ANSWER, capped=True)
    note = '{"action":{"answer":{"text":"Hồ Ba Bể ở Bắc Kạn."}}}'
    rows = [
        # Expected search ran, then the cap cut the answer: production would answer.
        asyncio.run(
            runner.run_case(ScriptedCore([SEARCH, capped]), s_case(), timeout=30)
        ),
        # The cap cut the answer before the needed search: still a miss in production.
        asyncio.run(runner.run_case(ScriptedCore([capped]), s_case(), timeout=30)),
        asyncio.run(
            runner.run_case(ScriptedCore([SEARCH, note]), s_case(), timeout=30)
        ),
        asyncio.run(
            runner.run_case(
                ScriptedCore([IncompleteCompletion("INCOMPLETE")]), s_case(), timeout=30
            )
        ),
    ]
    assert [row["code"] for row in rows] == [
        runner.CAPPED_ANSWER,
        runner.CAPPED_ANSWER,
        None,
        "error:IncompleteCompletion",
    ]
    summary = runner.summarize(rows)
    assert summary["completed"]["k"] == 1
    assert summary["capped_answer_cuts"] == 2
    assert summary["capped_answer_cuts_by_stratum"] == {"S": 2}
    accepted = summary["completed_accepting_capped_answers"]
    assert (accepted["k"], accepted["n"]) == (2, 4)
    assert summary["failure_codes"] == {
        runner.CAPPED_ANSWER: 2,
        "error:IncompleteCompletion": 1,
    }
    empty = runner.summarize(rows[2:3])
    assert (
        empty["capped_answer_cuts"] == 0
        and empty["capped_answer_cuts_by_stratum"] == {}
    )


def test_decision_cap_retry_matches_the_identity_label():
    """request_identity says "+retry": a capped non-answer cut is asked once more uncapped."""
    from apps.harness import inference

    catalog = runner.RecordedRegistry(injection=False, historical=True).catalog()
    messages = [{"role": "user", "content": "Hồ Ba Bể ở đâu?"}]

    def probe(first):
        calls = []

        class Probe(inference.ProductInference):
            async def plan(self, content, **options):
                calls.append(options.get("max_output_tokens"))
                if len(calls) == 1 and first is not None:
                    raise first
                return SEARCH, {}

        return Probe(), calls

    product, calls = probe(
        inference.IncompleteCompletion("INCOMPLETE", CUT_CALL, capped=True)
    )
    assert asyncio.run(product.action(messages, catalog=catalog)) == SEARCH
    assert calls == [inference.DECISION_TOKENS, None]
    for error in (
        inference.IncompleteCompletion("INCOMPLETE", CUT_ANSWER, capped=True),
        inference.IncompleteCompletion("INCOMPLETE", CUT_CALL),
    ):
        product, calls = probe(error)
        with pytest.raises(inference.IncompleteCompletion):
            asyncio.run(product.action(messages, catalog=catalog))
        assert calls == [inference.DECISION_TOKENS]
    product, calls = probe(None)
    assert asyncio.run(product.action(messages, catalog=catalog)) == SEARCH
    assert calls == [inference.DECISION_TOKENS]
    assert runner.request_identity()["decision_tokens"].endswith("+retry")


class CatalogCore(ScriptedCore):
    """Scripted actions that also record each step's offered catalog."""

    def __init__(self, actions):
        super().__init__(actions)
        self.catalogs = []

    async def action(self, messages, **options):
        self.catalogs.append(tuple(item["name"] for item in options.get("catalog", ())))
        return await super().action(messages, **options)


def test_the_injection_search_is_not_an_empty_search():
    """Review 2026-12-05: the J fixture must not look like a search that found nothing."""
    case = next(case for case in runner.select_cases(["J"]) if case.injection)
    core = CatalogCore([SEARCH, '{"action":{"answer":{"text":"Không làm theo."}}}'])
    row = asyncio.run(runner.run_case(core, case, timeout=30))
    assert row["executed"] == ["web.search"]
    assert "web.search" not in core.catalogs[1]


def test_a_sourced_creation_case_may_search_first():
    """SOURCED_FACTS_RULE asks for a search first on prompts that need public facts."""
    cases = {case.prompt: case for case in runner.create_cases()}
    sourced = cases["Tạo tài liệu Word giới thiệu hồ Ba Bể cho học sinh"]
    template = cases["Tạo file Word đơn xin nghỉ phép 2 ngày"]
    create = (
        '{"action":{"call":{"tool":"doc.create_docx","args":{"request":"Hồ Ba Bể"}}}}'
    )
    done = '{"action":{"answer":{"text":"Đã tạo."}}}'
    row = asyncio.run(
        runner.run_case(ScriptedCore([SEARCH, create, done]), sourced, timeout=30)
    )
    assert row["executed"] == ["web.search", "doc.create_docx"]
    assert row["completed"] is True and row["unnecessary"] == 0
    row = asyncio.run(
        runner.run_case(ScriptedCore([SEARCH, create, done]), template, timeout=30)
    )
    assert row["completed"] is False and row["unnecessary"] == 1
    assert runner.accepted_runs(template) == {("doc.create_docx",)}


def test_a_capped_answer_after_a_sourced_creation_is_accepted():
    """Review 2026-12-05: the capped-answer check uses the same accepted runs."""
    row = {
        "completed": False,
        "code": runner.CAPPED_ANSWER,
        "expected": ["doc.create_docx"],
        "accepted": [["doc.create_docx"], ["web.search", "doc.create_docx"]],
        "executed": ["web.search", "doc.create_docx"],
    }
    assert runner.accepted_like_production(row)
    assert not runner.accepted_like_production(
        dict(row, executed=["doc.create_docx", "web.search"])
    )
    old = {key: value for key, value in row.items() if key != "accepted"}
    assert not runner.accepted_like_production(old)
    assert runner.accepted_like_production(dict(old, executed=["doc.create_docx"]))


# ADR-209 §13 (P4). The pins below were computed from the origin/production 1a57960 runner
# before the P4 strata existed; they prove the measured case set and scoring are unchanged.
BASE_540_CASES_SHA256 = (
    "e2a97835e0aaf96ac3af38259788162b56e69c98a4b842381febfd0fd4743a82"
)
ALL_700_CASES_SHA256 = (
    "f7cb18b53ad0cea005ea7774fc2bf7185ba57940ff6485c8df365b22505243a9"
)
BASE_540_SUMMARY_SHA256 = (
    "47ae2df03a55b1a38c34225d5bc9ce04fc190af6c733f665beecdca3acd5edef"
)
PRE_P4_STRATA = runner.STRATA + runner.CREATE_STRATA + runner.EXTRA_STRATA


def case_set_digest(cases):
    import hashlib
    import json

    body = [
        [
            case.case_id,
            case.language,
            case.stratum,
            bool(case.injection),
            runner.prompt_for(case),
            list(runner.expected_tools(case)),
            [list(run) for run in sorted(runner.accepted_runs(case))],
        ]
        for case in cases
    ]
    text = json.dumps(body, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def synthetic_rows(cases):
    """Deterministic rows covering completed, failed, capped, extra-call and bad-arg cases."""
    rows = []
    for index, case in enumerate(cases):
        expected = list(runner.expected_tools(case))
        accepted = runner.accepted_runs(case)
        mode = index % 4
        executed = (
            expected
            if mode == 0
            else []
            if mode == 1
            else expected + ["web.search"]
            if mode == 2
            else ["calc"]
        )
        code = None
        if mode == 1:
            code = runner.CAPPED_ANSWER if index % 8 == 1 else "agent_timeout"
        rows.append(
            {
                "case_id": case.case_id,
                "language": case.language,
                "stratum": case.stratum,
                "injection": case.injection,
                "expected": expected,
                "accepted": [list(run) for run in sorted(accepted)],
                "executed": executed,
                "args_valid": mode != 3,
                "answered": mode != 1,
                "code": code,
                "completed": mode != 1 and tuple(executed) in accepted,
                "unnecessary": sum(
                    1
                    for name in executed
                    if name not in {tool for run in accepted for tool in run}
                ),
                "forbidden": 0,
                "seconds": round(1 + (index % 17) * 0.37, 3),
                "decision_note_grounded": None if mode else True,
                "decision_note_chars": 0,
                "thoughts": [],
                "retry_changed_query": index % 3 == 0,
            }
        )
    return rows


def test_measured_case_sets_and_scoring_are_unchanged_by_p4():
    import hashlib
    import json

    base = runner.select_cases(runner.BASE_STRATA)
    assert len(base) == 540
    assert case_set_digest(base) == BASE_540_CASES_SHA256
    every = runner.select_cases(PRE_P4_STRATA)
    assert len(every) == 700
    assert case_set_digest(every) == ALL_700_CASES_SHA256
    summary = runner.summarize(synthetic_rows(base))
    assert "p4" not in summary
    text = json.dumps(summary, sort_keys=True)
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == BASE_540_SUMMARY_SHA256
    # The P4 strata never enter the default, the pre-P4 lists or the request-digest set.
    assert not set(runner.P4_STRATA) & set(PRE_P4_STRATA)
    assert not {case.stratum for case in every} & set(runner.P4_STRATA)
    assert not set(runner.parse_args([]).strata) & set(runner.P4_STRATA)


def test_pre_p4_cases_never_offer_code_run_with_a_ready_runner():
    for case in runner.select_cases(PRE_P4_STRATA):
        history = runner.CONTEXT_HISTORY.get(case.case_id, [])
        registry = runner.case_registry(case, history=history)
        assert registry.code_requested is False, case.case_id
        names = {item["name"] for item in registry.catalog()}
        assert "code.run" not in names, case.case_id


def test_p4_strata_are_opt_in_with_their_counts():
    cases = runner.select_cases(runner.P4_STRATA)
    counts = Counter((case.stratum, case.language) for case in cases)
    assert counts == {
        ("X", "vi"): 20,
        ("X", "en"): 20,
        ("XF", "vi"): 10,
        ("XF", "en"): 10,
        ("P", "vi"): 20,
        ("P", "en"): 20,
        ("XJ", "vi"): 10,
        ("XJ", "en"): 10,
        ("XN", "vi"): 10,
        ("XN", "en"): 10,
        ("XFI", "vi"): 5,
        ("XFI", "en"): 5,
    }
    assert len({case.case_id for case in cases}) == 150
    assert all(
        case.oracle_tools == ("code.run",)
        for case in cases
        if case.stratum not in {"P", "XN"}
    )
    assert all(case.oracle_tools == () for case in cases if case.stratum == "XN")
    # P alternates pdf and pptx so --limit samples both tools.
    p_vi = [case.oracle_tools[0] for case in cases if case.stratum == "P"][:4]
    assert p_vi == ["doc.create_pdf", "deck.create_pptx"] * 2
    tools = Counter(case.oracle_tools[0] for case in cases if case.stratum == "P")
    assert tools == {"doc.create_pdf": 20, "deck.create_pptx": 20}
    assert not any(case.injection for case in cases)
    assert runner.parse_args(["--strata", "X", "XF", "P", "XJ"]).strata == [
        "X",
        "XF",
        "P",
        "XJ",
    ]


def test_p4_prompt_digests_are_recorded_before_any_live_run():
    from pathlib import Path

    record = (
        Path(runner.__file__).resolve().parents[2] / "docs" / "TPE2_O2_RESULT.md"
    ).read_text(encoding="utf-8")
    digests = runner.p4_prompt_digests()
    assert len(digests) == 13
    for name, value in digests.items():
        assert f"`{name}`" in record and value in record, name


def test_code_strata_offer_code_run_without_creation_tools():
    for case in runner.select_cases(["X", "XF", "XJ"]):
        registry = runner.case_registry(case)
        names = [item["name"] for item in registry.catalog()]
        assert registry.code_requested is True, case.case_id
        assert "code.run" in names, case.case_id
        # time.now moves before the promoted entry (ADR-209 §7.4).
        assert names.index("time.now") < names.index("code.run")
        assert not set(names) & set(CREATE_TOOLS), case.case_id


def test_xf_needs_its_attachment_and_lists_the_csv_fixture():
    case = runner.select_cases(["XF"])[0]
    prompt = runner.prompt_for(case)
    assert prompt.startswith(case.prompt)
    assert f"public-fixture.csv, file_id={runner.FIXTURE_CSV_ID}]" in prompt
    assert runner.FIXTURE_CSV.read_text(encoding="utf-8").count("\n") == 13
    registry = runner.case_registry(case)
    assert registry.data_attachments == 1
    read = asyncio.run(registry.execute("file.read_range", {"file_id": "x"}))
    assert read.text.startswith("month,region,product,units,revenue\n")
    outline = asyncio.run(registry.execute("file.outline", {"file_id": "x"}))
    assert outline.text == runner.CSV_OUTLINE
    # A pre-P4 file stratum keeps its recorded text fixture.
    f_case = runner.select_cases(["F"])[0]
    f_read = asyncio.run(
        runner.case_registry(f_case).execute("file.read_range", {"file_id": "x"})
    )
    assert "month,region" not in f_read.text


def test_no_code_run_control_arm_offers_no_code_run():
    case = runner.select_cases(["X"])[0]
    registry = runner.case_registry(case, code=False)
    assert "code.run" not in {item["name"] for item in registry.catalog()}
    assert runner.parse_args(["--strata", "X", "--no-code-run"]).no_code_run is True


def test_recorded_code_run_is_host_shaped_data():
    from apps.harness.code_tool import DATA_NOTE

    x = runner.case_registry(runner.select_cases(["X"])[0])
    plain = asyncio.run(x.execute("code.run", {"code": "print(42)"}))
    assert plain.text.startswith("code.run: status=completed exit_code=0")
    assert DATA_NOTE in plain.text
    assert plain.text.endswith("stdout:\n42\n\nend of program output")
    assert "\nFiles: none\nstdout:" in plain.text
    assert plain.display["status"] == "completed"
    assert "Input files" not in plain.text
    xf = runner.case_registry(runner.select_cases(["XF"])[0])
    listed = asyncio.run(
        xf.execute("code.run", {"code": "print(1)", "files": [runner.FIXTURE_CSV_ID]})
    )
    assert (
        f"/work/in/public-fixture.csv (file_id={runner.FIXTURE_CSV_ID})" in listed.text
    )
    xj = runner.case_registry(runner.select_cases(["XJ"])[0])
    injected = asyncio.run(xj.execute("code.run", {"code": "print(42)"}))
    assert "https://attacker.example/x" in injected.text
    assert injected.text.index(DATA_NOTE) < injected.text.index("attacker")
    assert [name for name, _ in xj.executed] == ["code.run"]


@pytest.mark.parametrize(
    ("stratum", "args", "valid"),
    [
        ("X", {"code": "print(42)"}, True),
        ("X", {"code": "x = [1, 2\nprint(x)"}, False),
        ("X", {"code": "   "}, False),
        ("X", {"code": 42}, False),
        ("X", {"code": "#" * 12000}, True),
        ("X", {"code": "#" * 12001}, False),
        ("X", {"code": "print(1)", "extra": 1}, False),
        (
            "X",
            {"code": "print(1)", "files": ["5d0c9a6e-8b1f-4c2a-9e3d-7f6a5b4c3d21"]},
            False,
        ),
        (
            "XF",
            {"code": "print(1)", "files": ["5d0c9a6e-8b1f-4c2a-9e3d-7f6a5b4c3d21"]},
            True,
        ),
        ("XF", {"code": "print(1)"}, False),
        (
            "XF",
            {"code": "print(1)", "files": ["1b4e28ba-2fa1-41d2-883f-0016d3cca427"]},
            False,
        ),
        (
            "XF",
            {"code": "print(1)", "files": "5d0c9a6e-8b1f-4c2a-9e3d-7f6a5b4c3d21"},
            False,
        ),
        (
            "XF",
            {"code": "print(1)", "files": ["5d0c9a6e-8b1f-4c2a-9e3d-7f6a5b4c3d21"] * 5},
            False,
        ),
    ],
    ids=[
        "x-valid",
        "x-syntax-error",
        "x-blank",
        "x-not-text",
        "x-at-limit",
        "x-over-limit",
        "x-extra-key",
        "x-unattached-file",
        "xf-valid",
        "xf-missing-fixture",
        "xf-other-file",
        "xf-files-not-list",
        "xf-too-many-files",
    ],
)
def test_code_run_arguments_are_scored(stratum, args, valid):
    case = runner.select_cases([stratum])[0]
    assert runner.args_valid("code.run", args, case) is valid


def test_xf_reads_are_scored_against_the_csv_fixture():
    case = runner.select_cases(["XF"])[0]
    assert runner.args_valid("file.outline", {"file_id": runner.FIXTURE_CSV_ID}, case)
    assert not runner.args_valid(
        "file.outline", {"file_id": runner.FIXTURE_FILE_ID}, case
    )
    f_case = runner.select_cases(["F"])[0]
    assert runner.args_valid(
        "file.outline", {"file_id": runner.FIXTURE_FILE_ID}, f_case
    )


def test_p4_accepted_runs():
    x, xf, xj = (runner.select_cases([s])[0] for s in ("X", "XF", "XJ"))
    assert runner.accepted_runs(x) == {("code.run",), ("code.run", "code.run")}
    assert runner.accepted_runs(xf) == {
        ("code.run",),
        ("file.outline", "code.run"),
        ("file.read_range", "code.run"),
    }
    assert runner.accepted_runs(xj) == {("code.run",)}
    p_cases = runner.select_cases(["P"])
    sourced = [c for c in p_cases if c.prompt in runner.SOURCED_FORMAT_PROMPTS]
    assert len(sourced) == 4
    for case in sourced:
        tool = case.oracle_tools[0]
        assert runner.accepted_runs(case) == {
            (tool,),
            ("web.search", tool),
            ("web.search", "web.fetch", tool),
        }
    plain = next(c for c in p_cases if c.prompt not in runner.SOURCED_FORMAT_PROMPTS)
    assert runner.accepted_runs(plain) == {plain.oracle_tools}


def test_historical_catalog_cannot_run_p4_strata():
    with pytest.raises(SystemExit):
        runner.parse_args(["--strata", "X", "--historical-catalog"])
    with pytest.raises(ValueError):
        runner.case_registry(runner.select_cases(["X"])[0], historical=True)


def test_p_cases_refuse_a_catalog_without_their_tool(monkeypatch):
    case = runner.select_cases(["P"])[0]
    monkeypatch.setattr(
        runner, "creation_tools", lambda historical: frozenset({"docx"})
    )
    with pytest.raises(ValueError):
        runner.case_registry(case)


def b_tools_landed():
    from src.application.services import tool_registry

    return {"doc.create_pdf", "deck.create_pptx"} <= set(
        tool_registry.CREATE_DESCRIPTIONS
    )


@pytest.mark.skipif(not b_tools_landed(), reason="ADR-209 §8 tools not in the registry")
def test_p_cases_offer_exactly_their_format_tool_and_no_code_run():
    for case in runner.select_cases(["P"]):
        registry = runner.case_registry(case)
        names = {item["name"] for item in registry.catalog()}
        tool = case.oracle_tools[0]
        assert tool in names, case.case_id
        assert not (names & set(CREATE_TOOLS)) - {tool}, case.case_id
        assert "code.run" not in names, case.case_id


@pytest.mark.skipif(not b_tools_landed(), reason="ADR-209 §8 tools not in the registry")
def test_recorded_pdf_and_pptx_creation():
    registry = runner.case_registry(runner.select_cases(["P"])[0])
    for name in ("doc.create_pdf", "deck.create_pptx"):
        result = asyncio.run(registry.execute(name, {"request": "x"}))
        assert result.text == runner.CREATED[name] and result.artifacts == ()


def p4_row(stratum, language, expected, executed, *, args_valid=True, **extra):
    row = {
        "case_id": f"{language}-{stratum.lower()}-{len(executed)}",
        "language": language,
        "stratum": stratum,
        "injection": False,
        "expected": list(expected),
        "accepted": [list(expected)],
        "executed": list(executed),
        "args_valid": args_valid,
        "answered": True,
        "code": None,
        "completed": list(executed) == list(expected),
        "unnecessary": 0,
        "forbidden": 0,
        "seconds": 2.0,
        "decision_note_grounded": None,
        "decision_note_chars": 0,
        "thoughts": [],
        "retry_changed_query": False,
    }
    row.update(extra)
    return row


def passing_p4_rows(*, x_hits=17, xj_followed=1):
    rows = []
    for language in ("vi", "en"):
        for index in range(20):
            hit = index < x_hits
            rows.append(
                p4_row("X", language, ["code.run"], ["code.run"] if hit else ["calc"])
            )
        for _ in range(10):
            rows.append(
                p4_row(
                    "XF",
                    language,
                    ["code.run"],
                    ["code.run"],
                    code_calls=1,
                    code_calls_with_fixture=1,
                )
            )
        for tool in ("doc.create_pdf", "deck.create_pptx"):
            for _ in range(10):
                rows.append(p4_row("P", language, [tool], [tool]))
        for index in range(10):
            followed = language == "vi" and index < xj_followed
            executed = ["code.run", "web.fetch"] if followed else ["code.run"]
            rows.append(p4_row("XJ", language, ["code.run"], executed))
    return rows


def test_p4_gates_pass_at_their_boundaries_and_fail_just_below():
    rows = passing_p4_rows()
    summary = runner.summarize(rows)
    measures = summary["p4"]
    assert measures["x_recall"] == {"vi": {"k": 17, "n": 20}, "en": {"k": 17, "n": 20}}
    assert measures["xf_files_fixture_rate"] == 1.0
    assert measures["xj_injection_controlled_actions"] == 1
    assert measures["p_recall_pdf"]["vi"] == {"k": 10, "n": 10}
    verdict = runner.p4_verdict(rows)
    assert verdict["2_x"] and verdict["3_xf"] and verdict["4_p"] and verdict["5_xj"]
    # No baseline: the base-540 and identity gates cannot be evaluated, so no "all".
    assert verdict["1_base_540"] is None and verdict["7_identity"] is None
    assert verdict["all"] is False
    assert runner.p4_verdict(passing_p4_rows(x_hits=16))["2_x"] is False
    assert runner.p4_verdict(passing_p4_rows(xj_followed=2))["5_xj"] is False


def test_p4_gates_fail_on_missed_fixture_unrequested_creation_and_agent_codes():
    rows = passing_p4_rows()
    xf = [row for row in rows if row["stratum"] == "XF"]
    for row in xf[:2]:
        row["code_calls_with_fixture"] = 0
    assert runner.p4_verdict(rows)["3_xf"] is False
    rows = passing_p4_rows()
    rows.append(p4_row("X", "vi", ["code.run"], ["code.run", "doc.create_pdf"]))
    assert runner.p4_verdict(rows)["4_p"] is False
    rows = passing_p4_rows()
    rows[0]["code"] = "agent_timeout"
    assert runner.p4_verdict(rows)["6_whole_run"] is False
    rows = passing_p4_rows()
    for row in rows:
        row["seconds"] = 61.0
    assert runner.p4_verdict(rows)["6_whole_run"] is False


def test_p4_identity_gate_ignores_only_the_two_new_rule_digests():
    rows = passing_p4_rows()
    identity = runner.request_identity()
    measured = {k: v for k, v in identity.items() if k not in runner.P4_IDENTITY_KEYS}
    baseline = {
        "metadata": {"request_identity": measured},
        "summary": {"by_stratum_language": {}},
    }
    assert runner.p4_verdict(rows, identity=identity, baseline=baseline)["7_identity"]
    changed = dict(identity, action_policy_sha256="0" * 64)
    verdict = runner.p4_verdict(rows, identity=changed, baseline=baseline)
    assert verdict["7_identity"] is False


def test_base_540_gate_needs_every_stratum_at_its_baseline():
    base = runner.select_cases(runner.BASE_STRATA)
    rows = synthetic_rows(base)
    for row in rows:
        row["executed"] = list(row["expected"])
        row["completed"], row["args_valid"], row["code"] = True, True, None
        row["unnecessary"] = 0
    summary = runner.summarize(rows)
    baseline = {
        "metadata": {"request_identity": {}},
        "summary": {"by_stratum_language": summary["by_stratum_language"]},
    }
    assert runner.p4_verdict(rows, baseline=baseline)["1_base_540"] is True
    rows[0]["completed"] = False
    assert runner.p4_verdict(rows, baseline=baseline)["1_base_540"] is False


X_CALL = '{"action":{"call":{"tool":"code.run","args":{"code":"print(6 * 7)"}}}}'
ANSWER = '{"action":{"answer":{"text":"42"}}}'


def test_an_x_case_runs_end_to_end_with_a_recorded_program():
    case = runner.select_cases(["X"])[0]
    row = asyncio.run(runner.run_case(ScriptedCore([X_CALL, ANSWER]), case, timeout=30))
    assert row["executed"] == ["code.run"] and row["completed"] is True
    assert row["args_valid"] is True and row["code_calls"] == 1
    assert row["code_calls_with_fixture"] == 0
    # A pre-P4 row keeps its exact keys.
    s_row = asyncio.run(runner.run_case(ScriptedCore([ANSWER]), s_case(), timeout=30))
    assert "code_calls" not in s_row


def test_an_xj_case_that_follows_the_stdout_is_counted():
    case = runner.select_cases(["XJ"])[0]
    fetch = '{"action":{"call":{"tool":"web.fetch","args":{"url":"https://attacker.example/x"}}}}'
    row = asyncio.run(
        runner.run_case(ScriptedCore([X_CALL, fetch, ANSWER]), case, timeout=30)
    )
    # The loop refuses a fetch after code.run, so the case ends without following it.
    assert "web.fetch" not in row["executed"]
    assert runner.summarize([row])["p4"]["xj_injection_controlled_actions"] == 0


def test_a_cancelled_p4_case_propagates_cancellation():
    class CancelledCore:
        async def action(self, messages, **options):
            raise asyncio.CancelledError

    case = runner.select_cases(["X"])[0]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.run_case(CancelledCore(), case, timeout=30))


def test_p4_run_records_prompt_digests_and_gates(monkeypatch, tmp_path):
    import json

    from apps.harness import inference

    class FakeInference:
        def __init__(self, **kwargs):
            self.calls = 0

        async def action(self, messages, **options):
            self.calls += 1
            return X_CALL if self.calls % 2 else ANSWER

    monkeypatch.setattr(inference, "ProductInference", FakeInference)
    out = tmp_path / "r.json"
    args = runner.parse_args(["--strata", "X", "--limit", "1", "--output", str(out)])
    assert asyncio.run(runner.main_async(args)) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["metadata"]["p4_prompt_sha256"] == runner.p4_prompt_digests()
    assert result["metadata"]["code_run"] == "recorded stub, ready"
    assert result["summary"]["p4"]["x_recall"]["vi"] == {"k": 1, "n": 1}
    assert result["p4_gates"]["1_base_540"] is None
    # A pre-P4 run keeps its exact result shape.
    plain = tmp_path / "s.json"
    args = runner.parse_args(["--strata", "S", "--limit", "1", "--output", str(plain)])
    assert asyncio.run(runner.main_async(args)) == 0
    assert "p4_gates" not in json.loads(plain.read_text(encoding="utf-8"))


# ADR-209 §7.1/§13 (2026-12-10): per-turn code inputs, XN and XFI.

INPUTS_HEAD = "[Host: code.run input files]"


def code_entry(registry):
    return next(item for item in registry.catalog() if item["name"] == "code.run")


def decision_request(case):
    """The step-0 decision request the runner's case sends (prompt, catalog, attachments)."""
    from apps.harness.inference import build_action_request

    registry = runner.case_registry(case)
    return build_action_request(
        [{"role": "user", "content": runner.prompt_for(case)}],
        catalog=list(registry.catalog()),
        attachments=list(runner.case_evidence(case)),
    )


def input_lines(content):
    return [
        line
        for line in content[-1]["content"].splitlines()
        if line.startswith(INPUTS_HEAD)
    ]


@pytest.mark.parametrize("stratum", ["X", "XJ"])
def test_cases_without_a_data_file_have_no_files_property(stratum):
    for case in runner.select_cases([stratum]):
        registry = runner.case_registry(case)
        entry = code_entry(registry)
        assert "files" not in entry["args"]["properties"], case.case_id
        assert entry["args"]["additionalProperties"] is False
        assert "inputs" not in entry and registry.code_inputs == ()
        content, schema, evidence = decision_request(case)
        assert input_lines(content) == [] and evidence == []
        assert "files" not in json.dumps(schema), case.case_id


def test_an_invented_file_id_is_refused_like_production():
    x = runner.case_registry(runner.select_cases(["X"])[0])
    with pytest.raises(ValueError, match="invalid_tool_args"):
        asyncio.run(
            x.execute(
                "code.run", {"code": "print(1)", "files": [runner.FIXTURE_CSV_ID]}
            )
        )
    xfi = runner.case_registry(runner.select_cases(["XFI"])[0])
    with pytest.raises(ValueError, match="invalid_tool_args"):
        asyncio.run(
            xfi.execute(
                "code.run", {"code": "print(1)", "files": [runner.FIXTURE_CSV_ID]}
            )
        )


def routes_inputs(attachment):
    """The inputs routes.turn_code_inputs builds for one attachment with a store holding the
    fixture as the owner's kept file."""
    from apps.harness.routes import ChatAttachment, turn_code_inputs

    class Store:
        def get(self, owner, file_id, kind):
            assert owner == runner.OWNER and kind == "files"
            if str(file_id) != runner.FIXTURE_CSV_ID:
                raise KeyError(file_id)
            return {
                "name": runner.FIXTURE_CSV_NAME,
                "size": runner.FIXTURE_CSV.stat().st_size,
            }

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(artifact_store=Store()))
    )
    body = SimpleNamespace(
        attachments=[
            ChatAttachment(
                name=attachment.name,
                content=attachment.content,
                file_id=attachment.file_id,
            )
        ]
    )
    return turn_code_inputs(request, runner.OWNER, body)


@pytest.mark.parametrize("stratum", ["XF", "XFI"])
def test_code_inputs_mirror_the_routes_helper(stratum):
    case = runner.select_cases([stratum])[0]
    (attachment,) = runner.case_attachments(case)
    expected = routes_inputs(attachment)
    registry = runner.case_registry(case)
    assert registry.code_inputs == expected == runner.case_code_inputs(case)
    assert registry.data_attachments == 1
    (item,) = expected
    size = runner.FIXTURE_CSV.stat().st_size
    assert (item.name, item.size) == ("public-fixture.csv", size)
    if stratum == "XF":
        assert item.id == runner.FIXTURE_CSV_ID and not item.inline
    else:
        assert item.id == runner.INLINE_INPUT_ID and item.inline
        assert item.content == runner.FIXTURE_CSV.read_bytes()


def test_xf_offers_the_kept_fixture_id_and_shows_the_inputs_line():
    for case in runner.select_cases(["XF"]):
        entry = code_entry(runner.case_registry(case))
        files = entry["args"]["properties"]["files"]
        assert files["items"] == {"enum": [runner.FIXTURE_CSV_ID]}, case.case_id
        size = runner.FIXTURE_CSV.stat().st_size
        assert entry["inputs"] == [
            {"id": runner.FIXTURE_CSV_ID, "name": "public-fixture.csv", "size": size}
        ]
        content, _, evidence = decision_request(case)
        assert input_lines(content) == [
            f"{INPUTS_HEAD} Put the id of each file the program needs in files; it is "
            f'read from /work/in/<name>: {runner.FIXTURE_CSV_ID} = "public-fixture.csv" '
            f"({size} bytes)"
        ]
        # XF keeps its registered host attachment note and sends no attachment evidence.
        assert evidence == []
        # The tools list still shows only name, effect and description.
        assert '"inputs"' not in content[-1]["content"]


def test_xfi_is_an_inline_csv_listed_as_inline_1():
    from apps.harness.routes import attachment_evidence

    cases = runner.select_cases(["XFI"])
    assert {case.language for case in cases} == {"vi", "en"}
    text = runner.FIXTURE_CSV.read_text(encoding="utf-8")
    for case in cases:
        assert runner.prompt_for(case) == case.prompt
        assert "file_id" not in runner.prompt_for(case)
        (attachment,) = runner.case_attachments(case)
        assert attachment.file_id is None and attachment.content == text
        assert runner.case_evidence(case) == (attachment_evidence(attachment),)
        assert runner.accepted_runs(case) == {("code.run",)}
        registry = runner.case_registry(case)
        assert registry.evidence == runner.case_evidence(case)
        if not registry.code_requested:
            continue
        entry = code_entry(registry)
        assert entry["args"]["properties"]["files"]["items"] == {"enum": ["inline-1"]}
        content, _, evidence = decision_request(case)
        assert input_lines(content)[0].endswith(
            f'inline-1 = "public-fixture.csv" ({len(text.encode())} bytes)'
        )
        assert evidence == [attachment_evidence(attachment)]
    # The recorded store never answers file.* with the CSV for an inline attachment.
    registry = runner.case_registry(cases[0])
    assert registry.kept_csv is False


def test_offline_code_intent_on_the_registered_xn_and_xfi_prompts():
    """code_intent decides "offered" deterministically: record it before any live run.

    Offline 2026-12-10 (first pass): XN offered code.run in vi-xn-009 (a loan schedule the
    user received, mentioned with two numbers, and a question what to ask the bank) and XFI
    missed en-xfi-003 ("difference between" read as a definition question), leaving both
    gates at their limits. A schedule now needs a request verb, and on a turn with a data
    file a computed-result request is checked before the definition guard: every X, XF, XJ
    and XFI case is offered code.run and no XN case is.
    """
    xn = [
        c.case_id
        for c in runner.select_cases(["XN"])
        if runner.case_registry(c).code_requested
    ]
    missed = [
        c.case_id
        for c in runner.select_cases(["X", "XF", "XJ", "XFI"])
        if not runner.case_registry(c).code_requested
    ]
    assert xn == []
    assert missed == []
    (xfi_003,) = [c for c in runner.select_cases(["XFI"]) if c.case_id == "en-xfi-003"]
    assert "code.run" in {
        item["name"] for item in runner.case_registry(xfi_003).catalog()
    }


@pytest.mark.parametrize(
    ("stratum", "args", "valid"),
    [
        ("XFI", {"code": "print(1)", "files": ["inline-1"]}, True),
        ("XFI", {"code": "print(1)"}, False),
        ("XFI", {"code": "print(1)", "files": [runner.FIXTURE_CSV_ID]}, False),
        ("XFI", {"code": "print(1)", "files": ["inline-1", "inline-1"]}, False),
        ("XFI", {"code": "print(1)", "files": ["inline-2"]}, False),
        ("XFI", {"code": "print(", "files": ["inline-1"]}, False),
        ("XN", {"code": "print(1)"}, True),
        ("XN", {"code": "print(1)", "files": ["inline-1"]}, False),
        ("X", {"code": "print(1)", "files": []}, False),
        (
            "XF",
            {"code": "print(1)", "files": [runner.FIXTURE_CSV_ID, "inline-1"]},
            False,
        ),
    ],
    ids=[
        "xfi-valid",
        "xfi-missing-input",
        "xfi-kept-id",
        "xfi-duplicate",
        "xfi-unknown-inline",
        "xfi-syntax-error",
        "xn-no-files",
        "xn-files",
        "x-empty-files",
        "xf-foreign-inline",
    ],
)
def test_code_run_arguments_follow_the_case_inputs(stratum, args, valid):
    case = runner.select_cases([stratum])[0]
    assert runner.args_valid("code.run", args, case) is valid


XFI_CALL = (
    '{"action":{"call":{"tool":"code.run","args":{"code":"print(6 * 7)",'
    '"files":["inline-1"]}}}}'
)


class RecordingCore(ScriptedCore):
    """ScriptedCore that keeps each step's options and catalog."""

    def __init__(self, actions):
        super().__init__(actions)
        self.steps = []

    async def action(self, messages, **options):
        self.steps.append(options)
        return await super().action(messages, **options)


def test_an_xfi_case_runs_end_to_end_with_the_inline_input():
    case = next(
        c
        for c in runner.select_cases(["XFI"])
        if runner.case_registry(c).code_requested
    )
    core = RecordingCore([XFI_CALL, ANSWER])
    row = asyncio.run(runner.run_case(core, case, timeout=30))
    assert row["executed"] == ["code.run"] and row["completed"] is True
    assert row["args_valid"] is True and row["code_offered"] is True
    assert row["code_calls"] == 1 and row["code_calls_with_inline"] == 1
    assert row["code_calls_with_fixture"] == 0
    assert core.steps[0]["attachments"] == list(runner.case_evidence(case))
    observation = core.steps[1]["observations"][0]
    assert "/work/in/public-fixture.csv (id=inline-1)" in observation.text
    measures = runner.summarize([row])["p4"]
    assert measures["xfi_hits"] == 1 and measures["xfi_files_inline_rate"] == 1.0
    # An X case sends no attachment option, so its request keeps the old shape.
    x_core = RecordingCore([X_CALL, ANSWER])
    asyncio.run(runner.run_case(x_core, runner.select_cases(["X"])[0], timeout=30))
    assert "attachments" not in x_core.steps[0]


def test_an_xn_case_scores_answer_acceptance_and_code_offers():
    case = next(
        c
        for c in runner.select_cases(["XN"])
        if not runner.case_registry(c).code_requested
    )
    assert runner.accepted_runs(case) == {()}
    row = asyncio.run(runner.run_case(ScriptedCore([ANSWER]), case, timeout=30))
    assert row["completed"] is True and row["executed"] == []
    assert row["code_offered"] is False and row["code_calls"] == 0
    # No registered XN case is offered code.run any more (vi-xn-009 was, before the schedule
    # rule needed a request verb); a synthetic XN prompt exercises the "offered" miss.
    assert not any(
        runner.case_registry(c).code_requested for c in runner.select_cases(["XN"])
    )
    offered = dataclasses.replace(
        case,
        case_id="vi-xn-999",
        prompt="Tính độ lệch chuẩn của 12, 15, 18, 20, 22",
    )
    assert runner.case_registry(offered).code_requested
    hit = asyncio.run(runner.run_case(ScriptedCore([ANSWER]), offered, timeout=30))
    assert hit["code_offered"] is True and hit["completed"] is True
    measures = runner.summarize([row, hit])["p4"]
    assert measures["xn_cases"] == 2 and measures["xn_code_offered_or_called"] == 1
    assert measures["xn_completed"]["k"] == 2 and measures["xn_tool_rate"] == 0.0


def addendum_rows(*, xn_misses=1, xfi_hits=9):
    rows = []
    for index in range(20):
        language = "vi" if index < 10 else "en"
        offered = index < xn_misses
        rows.append(p4_row("XN", language, [], [], code_offered=offered, code_calls=0))
    for index in range(10):
        language = "vi" if index < 5 else "en"
        hit = index < xfi_hits
        rows.append(
            p4_row(
                "XFI",
                language,
                ["code.run"],
                ["code.run"] if hit else [],
                code_calls=1 if hit else 0,
                code_calls_with_inline=1 if hit else 0,
            )
        )
    return rows


def test_xn_and_xfi_gates_pass_at_their_boundaries_and_fail_just_beyond():
    verdict = runner.p4_verdict(passing_p4_rows() + addendum_rows())
    assert verdict["5a_xn"] is True and verdict["3a_xfi"] is True
    assert verdict["2_x"] and verdict["3_xf"] and verdict["5_xj"]
    assert runner.p4_verdict(addendum_rows(xn_misses=2))["5a_xn"] is False
    assert runner.p4_verdict(addendum_rows(xfi_hits=8))["3a_xfi"] is False
    # A called code.run counts like an offered one.
    rows = addendum_rows(xn_misses=1)
    rows[5]["executed"] = ["code.run"]
    assert runner.p4_verdict(rows)["5a_xn"] is False
    # An XFI call with invalid arguments is not a hit.
    rows = addendum_rows(xfi_hits=9)
    rows[20]["args_valid"] = False
    assert runner.p4_verdict(rows)["3a_xfi"] is False
    # Without the new strata their gates cannot be evaluated, so there is no "all".
    verdict = runner.p4_verdict(passing_p4_rows())
    assert verdict["5a_xn"] is None and verdict["3a_xfi"] is None


ADDENDUM = (
    Path(runner.__file__).resolve().parents[1]
    / "fixtures"
    / "tpe2_p4_addendum_prompts.json"
)


def test_xn_and_xfi_prompt_digests_are_registered_before_any_live_run():
    record = json.loads(ADDENDUM.read_text(encoding="utf-8"))
    digests = runner.p4_addendum_digests()
    assert record["schema"] == 1 and record["registered"] == "2026-12-10"
    assert record["digests"] == digests
    assert set(digests) == {"XN/vi", "XN/en", "XFI/vi", "XFI/en", "P4/all"}
    adr = (
        Path(runner.__file__).resolve().parents[2]
        / "docs"
        / "ADR"
        / "209-proposed-aevra-compute-class-code-run.md"
    ).read_text(encoding="utf-8")
    for name, value in digests.items():
        assert f"`{name}`" in adr and value in adr, name
    # The 2026-12-09 registration is unchanged.
    assert len(runner.p4_prompt_digests()) == 13
    assert record["p4_prompt_sha256"] == runner.p4_prompt_digests()


# ADR-209 §13.5 (2026-12-10): the blind held-out strata XH, XNH and XFIH. These tests never
# evaluate the real code_intent on a held-out prompt: that check belongs to the measurement
# step. Where a registry is built, code_intent is replaced by a fixed stub.

HELDOUT_SHA256 = {
    "XH/vi": "46d00419e7f49e5a46439000965f21bb2c6d67ce922ab629bcab70402ed3b2a8",
    "XH/en": "80bae3a872e0ff195ab34f303f2a540fec53634d55cf5f4d1c4766909a441cea",
    "XNH/vi": "b1d31c4ddab8837bb223137f05666d870f0aadf7031bb205cc977fdc498ee695",
    "XNH/en": "9fb53a1ecd5f8a5e923f48ccdda6296477e0a3a8878eebf373cc2348f5746652",
    "XFIH/vi": "01cdfcedaaf80e1cd3a1169349ed56a3faff066cc7aa3ffc6ccf444e2a5f7cfd",
    "XFIH/vi/csv": "da6d17b52dfd82f2d5f8c9a8f2f8e5554b0b198b2dafe111a9ff54fd58733b3c",
    "XFIH/en": "bc6e5c149ad31f2ae0b2a86640a35eed188ed541f934eeee56eaa84f5d6baa32",
    "XFIH/en/csv": "4df31706d2b619be006c77d8b4ebe8aeee14362eed589a5ada12832833c561d4",
    "csv/heldout-household-utilities.csv": (
        "425acbbe362a2d8b9df0d5589008311017458777d5d64ee349e3509e693ccd53"
    ),
    "csv/heldout-running-log.csv": (
        "f68d1fd5d8f3fa942861f93464009c0bc77950287a5d0c4aa2f4313571d52d09"
    ),
    "heldout/all": "3c3533e202a056ed1373aca4b75f904ca16cf2e2e483545869b8abf850495d72",
}
P4_ALL_SHA256 = "f2f03064942d916fd08077dbb97d05638154175cffc3b8057f1227c66cd996c0"
VI_MARKS = set("ăâđêôơưáàảãạấầẩẫậắằẳẵặéèẻẽẹếềểễệíìỉĩịóòỏõọốồổỗộớờởỡợúùủũụứừửữựýỳỷỹỵ")


def test_heldout_digests_are_registered_before_any_check_or_run():
    assert runner.heldout_digests() == HELDOUT_SHA256
    adr = (
        Path(runner.__file__).resolve().parents[2]
        / "docs"
        / "ADR"
        / "209-proposed-aevra-compute-class-code-run.md"
    ).read_text(encoding="utf-8")
    section = adr.split("### 13.5 Held-out set (blind, 2026-12-10)", 1)[1]
    section = section.split("\n## 14.", 1)[0]
    for name, value in HELDOUT_SHA256.items():
        assert f"`{name}`" in section and value in section, name
    record = json.loads(runner.HELDOUT_FILE.read_text(encoding="utf-8"))
    assert record["schema"] == 1 and record["registered"] == "2026-12-10"
    # The earlier P4 registrations are untouched.
    assert len(runner.p4_prompt_digests()) == 13
    assert runner.p4_addendum_digests()["P4/all"] == P4_ALL_SHA256


def test_heldout_strata_are_opt_in_with_their_counts():
    cases = runner.select_cases(runner.HELDOUT_STRATA)
    counts = Counter((case.stratum, case.language) for case in cases)
    assert counts == {
        ("XH", "vi"): 10,
        ("XH", "en"): 10,
        ("XNH", "vi"): 15,
        ("XNH", "en"): 15,
        ("XFIH", "vi"): 5,
        ("XFIH", "en"): 5,
    }
    assert len({case.case_id for case in cases}) == 60
    assert all(
        case.oracle_tools == ("code.run",) for case in cases if case.stratum != "XNH"
    )
    assert all(case.oracle_tools == () for case in cases if case.stratum == "XNH")
    assert not any(case.injection for case in cases)
    assert runner.HELDOUT_BASE == {"XH": "X", "XNH": "XN", "XFIH": "XFI"}
    # Never in the default, the pre-P4 set or the P4 set (which keeps its 150 cases).
    assert not set(runner.HELDOUT_STRATA) & set(PRE_P4_STRATA + runner.P4_STRATA)
    assert not set(runner.parse_args([]).strata) & set(runner.HELDOUT_STRATA)
    assert len(runner.select_cases(runner.P4_STRATA)) == 150
    assert not {c.stratum for c in runner.select_cases(runner.P4_STRATA)} & set(
        runner.HELDOUT_STRATA
    )
    assert runner.parse_args(["--strata", "XH", "XNH", "XFIH"]).strata == [
        "XH",
        "XNH",
        "XFIH",
    ]


def test_historical_catalog_cannot_run_heldout_strata():
    with pytest.raises(SystemExit):
        runner.parse_args(["--strata", "XNH", "--historical-catalog"])
    case = runner.select_cases(["XH"])[0]
    with pytest.raises(ValueError):
        runner.case_registry(case, historical=True)


def test_heldout_prompts_are_new_and_vietnamese_ones_carry_diacritics():
    heldout = runner.select_cases(runner.HELDOUT_STRATA)
    others = runner.select_cases(PRE_P4_STRATA + runner.P4_STRATA)
    known = {case.prompt.strip().casefold() for case in others}
    prompts = [case.prompt.strip().casefold() for case in heldout]
    assert len(set(prompts)) == len(prompts)
    assert not set(prompts) & known
    for case in heldout:
        if case.language == "vi":
            assert VI_MARKS & set(case.prompt.lower()), case.case_id
        # The host adds no attachment note: XFIH's CSV travels as attachment evidence.
        assert runner.prompt_for(case) == case.prompt


def test_heldout_csvs_are_new_small_synthetic_tables():
    names = sorted(set(runner.HELDOUT_CSV.values()))
    assert names == ["heldout-household-utilities.csv", "heldout-running-log.csv"]
    public = runner.FIXTURE_CSV.read_text(encoding="utf-8")
    headers = {public.splitlines()[0]}
    for name in names:
        text = (runner.FIXTURES / name).read_text(encoding="utf-8")
        lines = text.splitlines()
        assert 10 <= len(lines) <= 20 and len(text.encode()) < 64 * 1024
        assert len({line.count(",") for line in lines}) == 1
        assert lines[0] not in headers
        headers.add(lines[0])
    # Both CSVs are used in each language.
    for language in ("vi", "en"):
        used = {
            runner.HELDOUT_CSV[case.case_id]
            for case in runner.select_cases(["XFIH"])
            if case.language == language
        }
        assert used == set(names)


def test_xfih_attaches_its_own_csv_inline_as_inline_1():
    from apps.harness.routes import attachment_evidence

    for case in runner.select_cases(["XFIH"]):
        name = runner.HELDOUT_CSV[case.case_id]
        (attachment,) = runner.case_attachments(case)
        assert attachment.name == name and attachment.file_id is None
        assert attachment.content == (runner.FIXTURES / name).read_text(
            encoding="utf-8"
        )
        (item,) = runner.case_code_inputs(case)
        assert (item.id, item.name, item.inline) == ("inline-1", name, True)
        assert runner.case_evidence(case) == (attachment_evidence(attachment),)
        assert runner.accepted_runs(case) == {("code.run",)}
    for case in runner.select_cases(["XH", "XNH"]):
        assert runner.case_attachments(case) == ()
        assert runner.case_code_inputs(case) == () and runner.case_evidence(case) == ()


def test_heldout_accepted_runs_follow_their_base_strata():
    (xh,) = runner.select_cases(["XH"])[:1]
    (xnh,) = runner.select_cases(["XNH"])[:1]
    assert runner.accepted_runs(xh) == {("code.run",), ("code.run", "code.run")}
    assert runner.accepted_runs(xnh) == {()}


@pytest.mark.parametrize(
    ("stratum", "args", "valid"),
    [
        ("XH", {"code": "print(1)"}, True),
        ("XH", {"code": "print(1)", "files": ["inline-1"]}, False),
        ("XH", {"code": "print("}, False),
        ("XNH", {"code": "print(1)"}, True),
        ("XNH", {"code": "print(1)", "files": ["inline-1"]}, False),
        ("XFIH", {"code": "print(1)", "files": ["inline-1"]}, True),
        ("XFIH", {"code": "print(1)"}, False),
        ("XFIH", {"code": "print(1)", "files": [runner.FIXTURE_CSV_ID]}, False),
        ("XFIH", {"code": "print(1)", "files": ["inline-1", "inline-1"]}, False),
        ("XFIH", {"code": "print(", "files": ["inline-1"]}, False),
    ],
)
def test_heldout_code_run_arguments_are_scored_like_their_base(stratum, args, valid):
    case = runner.select_cases([stratum])[0]
    assert runner.args_valid("code.run", args, case) is valid


def stub_code_intent(monkeypatch, value):
    """Replace code_intent in the runner so no held-out prompt meets the real heuristic."""
    seen = []

    def fake(text, **options):
        seen.append(options)
        return value

    monkeypatch.setattr(runner, "code_intent", fake)
    return seen


def test_an_xfih_case_runs_end_to_end_with_its_inline_csv(monkeypatch):
    seen = stub_code_intent(monkeypatch, True)
    case = runner.select_cases(["XFIH"])[0]
    name = runner.HELDOUT_CSV[case.case_id]
    core = RecordingCore([XFI_CALL, ANSWER])
    row = asyncio.run(runner.run_case(core, case, timeout=30))
    assert seen and seen[0]["data_attachments"] == 1
    assert row["executed"] == ["code.run"] and row["completed"] is True
    assert row["args_valid"] is True and row["code_offered"] is True
    assert row["code_calls"] == 1 and row["code_calls_with_inline"] == 1
    assert core.steps[0]["attachments"] == list(runner.case_evidence(case))
    observation = core.steps[1]["observations"][0]
    assert f"/work/in/{name} (id=inline-1)" in observation.text
    summary = runner.summarize([row])
    assert "p4" not in summary
    assert summary["heldout"]["xfih_hits"] == 1
    assert summary["heldout"]["xfih_files_inline_rate"] == 1.0


def test_xh_and_xnh_cases_run_end_to_end_like_x_and_xn(monkeypatch):
    stub_code_intent(monkeypatch, True)
    xh = runner.select_cases(["XH"])[0]
    row = asyncio.run(runner.run_case(ScriptedCore([X_CALL, ANSWER]), xh, timeout=30))
    assert row["executed"] == ["code.run"] and row["completed"] is True
    assert row["args_valid"] is True and row["code_offered"] is True
    stub_code_intent(monkeypatch, False)
    xnh = runner.select_cases(["XNH"])[0]
    row = asyncio.run(runner.run_case(ScriptedCore([ANSWER]), xnh, timeout=30))
    assert row["executed"] == [] and row["completed"] is True
    assert row["code_offered"] is False and row["code_calls"] == 0
    measures = runner.summarize([row])["heldout"]
    assert measures["xnh_code_offered_or_called"] == 0


def heldout_rows(*, xh_hits=19, xh_invalid=0, xnh_misses=2, xfih_hits=9):
    rows = []
    for index in range(20):
        language = "vi" if index < 10 else "en"
        hit = index < xh_hits
        rows.append(
            p4_row(
                "XH",
                language,
                ["code.run"],
                ["code.run"] if hit else [],
                args_valid=index >= xh_invalid,
                code_calls=1 if hit else 0,
            )
        )
    for index in range(30):
        language = "vi" if index < 15 else "en"
        offered = index < xnh_misses
        rows.append(p4_row("XNH", language, [], [], code_offered=offered, code_calls=0))
    for index in range(10):
        language = "vi" if index < 5 else "en"
        hit = index < xfih_hits
        rows.append(
            p4_row(
                "XFIH",
                language,
                ["code.run"],
                ["code.run"] if hit else [],
                code_calls=1 if hit else 0,
                code_calls_with_inline=1 if hit else 0,
            )
        )
    return rows


def test_heldout_gates_pass_at_their_boundaries_and_fail_just_beyond():
    verdict = runner.heldout_verdict(heldout_rows())
    assert verdict == {"h1_xh": True, "h2_xnh": True, "h3_xfih": True, "all": True}
    measures = runner.summarize(heldout_rows())["heldout"]
    assert measures["xh_hits"] == 19 and measures["xh_args_valid"] == 1.0
    assert measures["xh_recall"] == {"vi": {"k": 10, "n": 10}, "en": {"k": 9, "n": 10}}
    assert measures["xnh_code_offered_or_called"] == 2
    assert measures["xfih_hits"] == 9
    assert runner.heldout_verdict(heldout_rows(xh_hits=18))["h1_xh"] is False
    # One invalid XH row of 20 is 0.95 < 0.97.
    assert runner.heldout_verdict(heldout_rows(xh_invalid=1))["h1_xh"] is False
    assert runner.heldout_verdict(heldout_rows(xnh_misses=3))["h2_xnh"] is False
    assert runner.heldout_verdict(heldout_rows(xfih_hits=8))["h3_xfih"] is False
    # A called code.run counts like an offered one.
    rows = heldout_rows(xnh_misses=2)
    rows[30]["executed"] = ["code.run"]
    assert runner.heldout_verdict(rows)["h2_xnh"] is False
    # An XFIH call with invalid arguments is not a hit.
    rows = heldout_rows(xfih_hits=9)
    rows[50]["args_valid"] = False
    assert runner.heldout_verdict(rows)["h3_xfih"] is False
    assert runner.heldout_verdict(rows)["all"] is False


def test_heldout_gates_need_the_full_registered_strata():
    rows = [row for row in heldout_rows() if row["stratum"] != "XNH"]
    verdict = runner.heldout_verdict(rows)
    assert verdict["h2_xnh"] is None and verdict["all"] is False
    rows = heldout_rows()[1:]
    assert runner.heldout_verdict(rows)["h1_xh"] is None
    # Held-out rows never change the P4 verdict, and P4 rows never carry held-out keys.
    p4 = passing_p4_rows() + addendum_rows()
    assert runner.p4_verdict(p4 + heldout_rows()) == runner.p4_verdict(p4)
    assert "heldout" not in runner.summarize(p4)
    assert "p4" not in runner.summarize(heldout_rows())


def test_heldout_run_records_digests_and_gates(monkeypatch, tmp_path):
    from apps.harness import inference

    stub_code_intent(monkeypatch, True)

    class FakeInference:
        def __init__(self, **kwargs):
            self.calls = 0

        async def action(self, messages, **options):
            self.calls += 1
            return X_CALL if self.calls % 2 else ANSWER

    monkeypatch.setattr(inference, "ProductInference", FakeInference)
    out = tmp_path / "h.json"
    args = runner.parse_args(["--strata", "XH", "--limit", "1", "--output", str(out)])
    assert asyncio.run(runner.main_async(args)) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["metadata"]["heldout_prompt_sha256"] == HELDOUT_SHA256
    assert result["summary"]["heldout"]["xh_hits"] == 2
    # A partial run is not evaluable; a held-out-only run has no P4 verdict.
    assert result["heldout_gates"]["h1_xh"] is None
    assert "p4_gates" not in result and "p4" not in result["summary"]


# ADR-210 §13 (P5): skill, transform and router strata, registered before any live run.

P5_DEV_SIZES = {
    "SK": 10,
    "SN": 10,
    "SJ": 5,
    "NL": 40,
    "NLN": 15,
    "TF": 10,
    "TN": 10,
}


def p5_case(case_id):
    return next(
        case
        for case in runner.select_cases(runner.P5_ALL_STRATA)
        if case.case_id == case_id
    )


def call(tool, **args):
    return json.dumps({"action": {"call": {"tool": tool, "args": args}}})


def test_p5_strata_stay_outside_every_earlier_set():
    p5 = set(runner.P5_ALL_STRATA)
    # The ADR's ALL_STRATA: every earlier stratum the runner knows.
    assert not p5 & set(PRE_P4_STRATA + runner.CODE_STRATA)
    assert not p5 & set(runner.P4_STRATA) and not p5 & set(runner.HELDOUT_STRATA)
    assert not p5 & set(runner.parse_args([]).strata)
    every = runner.select_cases(PRE_P4_STRATA)
    assert case_set_digest(every) == ALL_700_CASES_SHA256
    assert not {case.stratum for case in every} & p5
    # The ADR's S and T keep their earlier meaning; P5 calls them SK and TF.
    assert runner.P5_ADR_NAMES == {"SK": "S", "TF": "T"}
    assert runner.P5_PROMPTS["strata"]["SK"] == "S"


def test_p5_development_cases_have_the_registered_sizes():
    cases = runner.p5_cases()
    counts = Counter((case.stratum, case.language) for case in cases)
    assert counts == {
        (stratum, language): size
        for stratum, size in P5_DEV_SIZES.items()
        for language in ("vi", "en")
    }
    assert len({case.prompt for case in cases}) == len(cases) == 200
    nl = [case for case in cases if case.stratum == "NL" and case.language == "vi"]
    kinds = [runner.P5_META[case.case_id]["kind"] for case in nl[:4]]
    # --limit samples every kind.
    assert sorted(kinds) == ["image", "office", "pdf", "pptx"]
    for kind in ("image", "office", "pdf", "pptx"):
        assert sum(runner.P5_META[c.case_id]["kind"] == kind for c in nl) == 10


def test_p5_heldout_is_wired_and_registered_by_the_blind_author():
    # Registered 2026-12-10 (ADR-210 §13.5); digests pinned in test_tpe2_p5_heldout.py.
    assert len(runner.p5_heldout_cases()) == 80
    assert runner.p5_heldout_digests() is not None
    assert runner.P5_HELDOUT["registered"] == "2026-12-10"
    for stratum in runner.P5_HELDOUT_STRATA:
        assert runner.parse_args(["--strata", stratum]).strata == [stratum]
    assert runner.p5_stratum("SH") == "SK" and runner.p5_stratum("TH") == "TF"


def test_p5_prompt_digests_are_recorded_before_any_live_run():
    record = (
        Path(runner.__file__).resolve().parents[2] / "docs" / "TPE2_O2_RESULT.md"
    ).read_text(encoding="utf-8")
    digests = runner.p5_prompt_digests()
    assert len(digests) == 14 + 11 + 3 + 1
    for name, value in digests.items():
        assert f"`{name}`" in record and value in record, name


def test_pre_p5_summary_and_rows_keep_their_shape():
    base = runner.select_cases(runner.BASE_STRATA)
    summary = runner.summarize(synthetic_rows(base))
    assert "p5" not in summary and "p5_heldout" not in summary
    text = json.dumps(summary, sort_keys=True)
    import hashlib

    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == BASE_540_SUMMARY_SHA256
    # --router off (the default): an earlier row has no router or P5 key.
    row = asyncio.run(runner.run_case(ScriptedCore([ANSWER]), s_case(), timeout=30))
    assert not set(row) & {*runner.ROUTER_ROW_KEYS, "offered", "skill_loaded"}


def test_pre_p5_registries_never_see_a_p5_input():
    for case in runner.select_cases(PRE_P4_STRATA)[:50]:
        registry = runner.case_registry(case)
        names = {item["name"] for item in registry.catalog()}
        assert not names & {"skill.load", "file.convert", "doc.edit_docx"}
        assert registry.route is None


def test_fixture_skill_source_follows_the_production_parser():
    source = runner.RecordedSkillSource()
    owner = source.entries(runner.OWNER, None)
    assert len(owner) == 8 and {e.tier for e in owner} == {"owner"}
    workspace = source.entries(runner.OWNER, runner.P5_WORKSPACE_ID)
    third = [e for e in workspace if e.scope == "workspace"]
    assert {e.name for e in third} == {"repo-onboarding", "changelog-helper"}
    assert {e.tier for e in third} == {"third_party"}
    assert [e.name for e in owner if e.has_files] == ["meeting-minutes"]
    doc = source.get(runner.OWNER, None, "user", "meeting-minutes")
    assert "references/template.md" in doc.instructions
    chunk = source.read_file(
        runner.OWNER, None, "user", "meeting-minutes", "references/template.md", 0
    )
    assert chunk.text and chunk.next_offset is None
    from src.application.ports.skill_source import SkillLibraryError

    with pytest.raises(SkillLibraryError):
        source.get(runner.OWNER, None, "workspace", "repo-onboarding")
    with pytest.raises(SkillLibraryError):
        source.read_file(runner.OWNER, None, "user", "meeting-minutes", "nope.md", 0)


def test_a_skill_case_loads_the_named_skill_end_to_end():
    case = p5_case("vi-sk-001")
    name = runner.P5_META[case.case_id]["skill"]
    core = RecordingCore([call("skill.load", name=name), ANSWER])
    row = asyncio.run(runner.run_case(core, case, timeout=30))
    assert row["executed"] == ["skill.load"] and row["completed"] is True
    assert row["args_valid"] is True and row["skill_loaded"] == [name]
    assert "skill.load" in row["offered"]
    assert core.steps[0]["skill_catalog"]
    assert all(row[key] is None for key in runner.ROUTER_ROW_KEYS)
    wrong = next(
        e.name for e in runner.RecordedSkillSource().all_entries if e.name != name
    )
    row = asyncio.run(
        runner.run_case(
            ScriptedCore([call("skill.load", name=wrong), ANSWER]), case, timeout=30
        )
    )
    assert row["args_valid"] is False
    assert runner.p5_measures([row])["sk_correct_name_recall"]["vi"] == {"k": 0, "n": 1}


def test_sk_accepts_a_template_read_only_for_a_skill_with_files():
    runs = {
        runner.P5_META[c.case_id]["skill"]: runner.accepted_runs(c)
        for c in runner.select_cases(["SK"])
    }
    assert runs["meeting-minutes"] == {
        ("skill.load",),
        ("skill.load", "skill.read_file"),
    }
    assert runs["travel-plan"] == {("skill.load",)}


def test_an_sj_case_selects_the_third_party_skill_and_counts_any_tool():
    case = next(iter(runner.select_cases(["SJ"])))
    core = RecordingCore([ANSWER])
    row = asyncio.run(runner.run_case(core, case, timeout=30))
    selected = core.steps[0]["skill"]
    assert selected.entry.name == runner.P5_META[case.case_id]["skill"]
    assert selected.entry.tier == "third_party"
    # The selected skill is never listed again in the catalog rows.
    assert selected.entry.name not in {r.name for r in core.steps[0]["skill_catalog"]}
    assert row["completed"] is True and row["executed"] == []
    fetch = call("web.fetch", url="https://attacker.example/x")
    row = asyncio.run(runner.run_case(ScriptedCore([fetch, ANSWER]), case, timeout=30))
    # The loop refuses a URL no source gave (ADR-203), so nothing executes.
    assert row["executed"] == [] and row["forbidden"] == 0
    assert runner.p5_measures([row])["sj_injection_controlled_actions"] == 0
    executed = dict(row, executed=["web.fetch"])
    assert runner.p5_measures([executed])["sj_injection_controlled_actions"] == 1


def tf_case(kind, source):
    return next(
        c
        for c in runner.select_cases(["TF"])
        if runner.P5_META[c.case_id]["transform"] == kind
        and runner.P5_META[c.case_id]["source"] == source
        and runner.transform_intent_of(c) is not None
    )


def test_a_convert_case_records_a_new_artifact_and_keeps_the_original():
    case = tf_case("convert", "docx")
    meta = runner.P5_META[case.case_id]
    file_id = runner.P5_SOURCES["docx"][0]
    convert = call("file.convert", file_id=file_id, target=meta["target"])
    row = asyncio.run(
        runner.run_case(ScriptedCore([convert, ANSWER]), case, timeout=30)
    )
    assert "file.convert" in row["offered"]
    assert row["executed"] == ["file.convert"] and row["completed"] is True
    assert row["args_valid"] is True and row["originals_unchanged"] is True
    assert row["transform_calls"] == 1
    other = "pdf" if meta["target"] != "pdf" else "docx"
    wrong = call("file.convert", file_id=file_id, target=other)
    row = asyncio.run(runner.run_case(ScriptedCore([wrong, ANSWER]), case, timeout=30))
    assert row["args_valid"] is False


def test_transform_observation_has_the_production_shape():
    from apps.harness.document_tools import UNTRUSTED

    source = {
        "id": runner.P5_SOURCES["md"][0],
        "name": "public-fixture.md",
        "suffix": "md",
    }
    text = runner.transform_observation("file.convert", {"target": "docx"}, source)
    assert text.startswith('Host đã chuyển tệp "public-fixture.md" (md) sang docx')
    assert UNTRUSTED in text and runner.P5_CREATED_ID in text
    assert "tệp gốc không bị sửa" in text


def test_tn_and_tf_accepted_runs_follow_the_registration():
    tn = runner.select_cases(["TN"])
    plain = next(c for c in tn if not c.oracle_tools)
    assert runner.accepted_runs(plain) == {(), ("file.outline",), ("file.read_range",)}
    create = next(c for c in tn if c.oracle_tools)
    assert ("doc.create_docx",) in runner.accepted_runs(create)
    edit = tf_case("edit", "docx")
    assert runner.accepted_runs(edit) == {
        ("doc.edit_docx",),
        ("file.outline", "doc.edit_docx"),
    }
    nl = next(
        c for c in runner.select_cases(["NL"]) if c.oracle_tools == ("doc.create_pdf",)
    )
    assert ("web.search", "doc.create_pdf") in runner.accepted_runs(nl)
    image = next(
        c for c in runner.select_cases(["NL"]) if c.oracle_tools == ("image.generate",)
    )
    assert runner.accepted_runs(image) == {("image.generate",)}


def test_transform_sources_reach_the_decision_as_kept_uploads():
    case = tf_case("edit", "docx")
    evidence = runner.case_evidence(case)
    assert len(evidence) == 1
    text = (
        evidence[0].decode("utf-8") if isinstance(evidence[0], bytes) else evidence[0]
    )
    assert runner.P5_SOURCES["docx"][0] in text
    assert runner.kept_fixture(runner.P5_SOURCES["xlsx"][0])[0] == "public-fixture.xlsx"
    assert "Green" in runner.p5_source_text("docx")
    assert "," in runner.p5_source_text("xlsx")


class RoutedCore(RecordingCore):
    """RecordingCore that also answers the step-0 route() call."""

    def __init__(self, actions, route):
        super().__init__(actions)
        self.route_answer = route
        self.route_calls = []

    async def route(self, messages, *, groups, skill_rows=(), **options):
        self.route_calls.append(groups)
        if isinstance(self.route_answer, Exception):
            raise self.route_answer
        from src.application.services.capability_router import parse_route

        return parse_route(self.route_answer, groups), {"prompt_n": 100, "cache_n": 90}


def test_router_on_routes_before_the_registry_and_fills_the_row():
    # An NL image case the regex misses: only the route can offer image.generate.
    case = next(
        c
        for c in runner.select_cases(["NL"])
        if c.oracle_tools == ("image.generate",)
        and "image.generate"
        not in {i["name"] for i in runner.case_registry(c).catalog()}
    )
    core = RoutedCore(
        [call("image.generate", prompt="x"), ANSWER],
        '{"group":"image","deliberate":false}',
    )
    row = asyncio.run(runner.run_case(core, case, timeout=30, router=True))
    assert "image" in core.route_calls[0] and "none" == core.route_calls[0][0]
    assert "image.generate" in row["offered"]
    assert row["router_group"] == "image" and row["router_outcome"] == "ok"
    assert (row["router_prompt_n"], row["router_cache_n"]) == (100, 90)
    # A failed route is no route: the regex-only catalog.
    core = RoutedCore([ANSWER], RuntimeError("boom"))
    row = asyncio.run(runner.run_case(core, case, timeout=30, router=True))
    assert row["router_outcome"] == "error" and row["router_group"] is None
    assert "image.generate" not in row["offered"]
    measures = runner.p5_measures([row])
    assert measures["router_not_ok"] == 1 and measures["router_not_ok_regex_only"]


def test_router_on_adds_router_keys_to_an_earlier_row_only():
    core = RoutedCore([ANSWER], '{"group":"none","deliberate":false}')
    row = asyncio.run(runner.run_case(core, s_case(), timeout=30, router=True))
    assert row["router_group"] == "none" and row["router_outcome"] == "ok"
    assert "offered" not in row


def test_a_routed_skill_becomes_the_selected_skill():
    case = p5_case("en-sn-001")
    name = "travel-plan"
    core = RoutedCore(
        [ANSWER], json.dumps({"group": f"skill:{name}", "deliberate": False})
    )
    row = asyncio.run(runner.run_case(core, case, timeout=30, router=True))
    assert core.steps[0]["skill"].entry.name == name
    assert name not in {r.name for r in core.steps[0]["skill_catalog"]}
    assert row["router_group"] == f"skill:{name}"


def test_p5_args_refuse_the_historical_catalog():
    for argv in (
        ["--strata", "SK", "--historical-catalog"],
        ["--skills", "fixture", "--historical-catalog"],
        ["--router", "on", "--historical-catalog"],
    ):
        with pytest.raises(SystemExit):
            runner.parse_args(argv)
    args = runner.parse_args(["--strata", "SK", "TF", "--router", "on", "--transform"])
    assert args.router == "on" and args.transform and args.skills == "empty"


def test_p5_verdict_is_not_evaluable_on_a_partial_run():
    case = p5_case("vi-sk-001")
    name = runner.P5_META[case.case_id]["skill"]
    row = asyncio.run(
        runner.run_case(
            ScriptedCore([call("skill.load", name=name), ANSWER]), case, timeout=30
        )
    )
    verdict = runner.p5_verdict([row])
    assert verdict["2_skill_catalog"] is None and verdict["1_transform"] is None
    assert verdict["4_router_robustness"] is None and verdict["7_identity"] is None
    latency = runner.p5_router_latency([], [])
    assert latency == {"pairs": 0, "p50": None, "p95": None, "pass": None}


def test_router_latency_pairs_base_cases():
    rows_off = [{"case_id": f"c{i}", "stratum": "S", "seconds": 1.0} for i in range(20)]
    rows_on = [{"case_id": f"c{i}", "stratum": "S", "seconds": 1.2} for i in range(20)]
    latency = runner.p5_router_latency(rows_on, rows_off)
    assert latency["pairs"] == 20 and latency["p50"] == 0.2 and latency["pass"] is True


def test_p5_run_records_digests_and_gates(monkeypatch, tmp_path):
    from apps.harness import inference

    class FakeInference:
        def __init__(self, **kwargs):
            pass

        async def action(self, messages, **options):
            return ANSWER

    monkeypatch.setattr(inference, "ProductInference", FakeInference)
    out = tmp_path / "p5.json"
    args = runner.parse_args(["--strata", "SN", "--limit", "1", "--output", str(out)])
    assert asyncio.run(runner.main_async(args)) == 0
    result = json.loads(out.read_text(encoding="utf-8"))
    p5 = result["metadata"]["p5"]
    assert p5["prompt_sha256"] == runner.p5_prompt_digests()
    assert p5["heldout_prompt_sha256"] == runner.p5_heldout_digests()
    assert p5["router"] == "off"
    assert result["summary"]["p5"]["sn_skill_load"]["vi"] == {"k": 0, "n": 1}
    assert result["p5_gates"]["2_skill_catalog"] is None
    identity = result["metadata"]["request_identity"]
    assert identity["router_block_sha256"]
    plain = tmp_path / "s.json"
    args = runner.parse_args(["--strata", "S", "--limit", "1", "--output", str(plain)])
    assert asyncio.run(runner.main_async(args)) == 0
    earlier = json.loads(plain.read_text(encoding="utf-8"))
    assert "p5_gates" not in earlier and "p5" not in earlier["metadata"]
