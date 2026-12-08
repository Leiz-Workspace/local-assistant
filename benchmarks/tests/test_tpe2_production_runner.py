"""Check the production O2 runner's strata selection and recorded creation tools offline."""

import asyncio
from collections import Counter

import pytest

from benchmarks.scripts import tpe2_production_o2 as runner
from benchmarks.tool_policy.corpus import corpus
from src.application.services.tool_registry import CREATE_TOOLS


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
    # set explicitly here, and the image flag only when the image tool is enabled.
    assert runner.creation_flags(set(CREATE_TOOLS.values())) == runner.CreationFlags(
        documents=True, image=True
    )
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
    assert set(CREATE_TOOLS) <= {item["name"] for item in printed["catalog"]}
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
    assert names[-5:] == list(CREATE_TOOLS)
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
        key = "prompt" if name == "image.generate" else "request"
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
