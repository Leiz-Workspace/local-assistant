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
    assert [item["name"] for item in historical.catalog()] == [
        "time.now",
        "calc",
        "web.search",
        "web.fetch",
        "knowledge.search",
        "file.outline",
        "file.read_range",
        "file.grep",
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
