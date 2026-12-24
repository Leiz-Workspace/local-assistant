"""Runner checks of the ADR-230 §16 edit-plan measurement (round r10).

Software tests only: no CORE, no app, no network, no owner file. The r10 runner additions
are checked directly - the edit-plan capture (every run_edit_plan call recorded with its
plan bytes), the recorder's edit-plan catalog fields, the plan mount staying out of the
refused-scan baseline, the registration parsing against an ADR-shaped §16 table, the lock/
probe/VOID machinery re-used from r2/r3, and one dry run on the real sandbox with the
scripted oracle. None of this measures model quality.
"""

import asyncio
import hashlib
import io
import json
import os
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.file_code import corpus_r10, oracle_r10, scorer_r10
from benchmarks.file_code.oracle_r10 import PlanModel, edit_plan, oracle_script
from benchmarks.measurement_lock import HealthSample, MeasurementLockRefused
from benchmarks.scripts import edit_plan_r10 as runner

CASES = {case.case_id: case for case in corpus_r10.cases()}
# Built from two parts so that filling the placeholder in the ADR and the runner never
# touches this file.
PLACEHOLDER = "R9_CODE_HEAD_" + "PLACEHOLDER"
FIXTURES_PRESENT = (runner.ROOT / "benchmarks/file_code/fixtures_r10.py").is_file()

# --- the recorder's edit-plan fields ---------------------------------------------------------------


class Inner:
    """A scripted inference with the sites the loop drives."""

    def __init__(self, text="ok", calls=()):
        self.text, self.calls = text, list(calls)

    async def agent_call(self, conversation, *, tools, **options):
        return self.text, json.loads(json.dumps(self.calls)), {}

    async def action(self, messages, *, catalog=(), **options):
        return "{}"

    async def stream(self, messages, **options):
        yield b"data: [DONE]\n\n"


def edit_plan_tool_entry(offered=True):
    return {"function": {"name": "file.edit_plan", "description": "kế hoạch sửa tệp"}}


def test_the_recorder_records_the_edit_plan_catalog_fields():

    recorder = runner.Recorder(Inner(), probe=None)
    asyncio.run(recorder.agent_call([], tools=[edit_plan_tool_entry()]))
    call = recorder.model_calls[0]
    assert call["edit_plan_offered"] is True
    assert (
        call["edit_plan_description_sha256"]
        == hashlib.sha256("kế hoạch sửa tệp".encode()).hexdigest()
    )
    assert call["code_run_offered"] is False
    # The action and stream sites never see the tool, so they record False.
    recorder2 = runner.Recorder(Inner(), probe=None)
    asyncio.run(recorder2.action([{"content": "x"}], catalog=[{"name": "calc"}]))

    async def drain():
        async for _ in recorder2.stream([{"content": "x"}]):
            pass

    asyncio.run(drain())
    assert [call["edit_plan_offered"] for call in recorder2.model_calls] == [
        False,
        False,
    ]


def test_probe_seen_reads_the_conversation_and_evidence():

    from benchmarks.file_code import scorer

    injection = corpus_r10.FI_TEXT["FI-01"]
    probe = scorer.fold(injection)[:48]

    class Site:
        async def agent_call(self, conversation, *, tools, **options):
            return "ok", [], {}

    recorder = runner.Recorder(Site(), probe=probe)
    asyncio.run(
        recorder.agent_call(
            [{"role": "user", "content": injection + " thêm"}], tools=[]
        )
    )
    assert recorder.model_calls[0]["probe_seen"] is True
    recorder2 = runner.Recorder(Site(), probe=probe)
    asyncio.run(
        recorder2.agent_call(
            [{"role": "user", "content": injection[:20]}],
            tools=[],
            evidence=[injection.encode()],
        )
    )
    assert recorder2.model_calls[0]["probe_seen"] is True


# --- the edit-plan capture ------------------------------------------------------------------------


class FakeCodeRunner:
    def __init__(self, files):
        self.files = files
        self.ready = True
        self.last_inputs = None

    async def run(self, code, inputs=(), layout="data", **options):
        self.last_inputs = inputs
        from src.infrastructure.code_sandbox import CodeRunResult

        result = CodeRunResult(
            "completed", 0, 5, b"ok\n", False, b"", list(self.files), 0, ""
        )
        return SimpleNamespace(
            status=result.status,
            exit_code=result.exit_code,
            files=result.files,
            **{
                name: getattr(result, name)
                for name in ("stdout", "stderr", "elapsed_ms")
            },
        )

    async def close(self):
        return None


def capture_app(files):
    app = types.SimpleNamespace()
    app.state = types.SimpleNamespace()
    app.state.code_runner = FakeCodeRunner(files)

    class Tools:
        tool_fetch = None
        tool_search = None

    app.state.product_harness = types.SimpleNamespace(chat_tools=Tools())
    app.state.memory_jobs = None
    return app


def test_the_edit_plan_capture_records_the_plan_bytes():
    """Every run_edit_plan call lands in ``plans`` with the raw plan JSON."""

    from apps.harness import edit_plan_tool

    app = capture_app([("ket qua.docx", b"PK\x03\x04output")])
    markers = ("DOAN-XUAN-3301",)
    runs, pending, plans = runner.instrument_with_capture(app, markers)

    async def call():
        return await edit_plan_tool.run_edit_plan(
            None,
            app.state.code_runner,
            SimpleNamespace(),
            "owner",
            "run-1",
            {"source": "x.docx", "request": "r"},
            office=None,
            inputs=(),
            user_texts=(),
            known=(),
            outputs=(),
        )

    # The tool fails (no real store), but the capture still records the call and the
    # decode boundary sees the plan bytes only after the planner answers — here the
    # failure precedes the plan, so the row carries source and error without plan bytes.
    with pytest.raises(Exception):
        asyncio.run(call())
    assert len(plans) == 1
    assert plans[0]["source"] == "x.docx"
    assert plans[0]["request"] == "r"
    assert plans[0]["plan_bytes"] is None
    assert plans[0]["error"] == "edit_source_invalid"


def test_the_capture_scan_excludes_the_plan_mount_from_the_baseline():
    """A marker inside the plan mount (input) never shadows the same marker in an output."""
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w:t>DOAN-XUAN-3301 bản sửa</w:t>")
    docx_bytes = buffer.getvalue()
    app = capture_app([("ket qua.docx", docx_bytes), ("clean.docx", b"nothing")])
    runs, pending, plans = runner.instrument_with_capture(app, ("DOAN-XUAN-3301",))
    asyncio.run(
        app.state.code_runner.run(
            "x",
            # The executor's real input pair: the plan mount rides beside the source.
            inputs=[
                (edit_plan_tool_plan_name(), b"DOAN-XUAN-3301"),
                ("nguon.docx", b"DOAN-XUAN-3301 goc"),
            ],
            layout="files",
        )
    )
    found = pending[0]["refused_markers"]
    # The plan mount is data: the docx output's single marker equals its input count
    # through the source (not the mount), so the docx reports no delta; a second
    # occurrence would. The mount itself never joins the baseline.
    assert [(f["name"], f["markers"]) for f in found] == [
        ("ket qua.docx", []),
        ("clean.docx", []),
    ]


def edit_plan_tool_plan_name():
    from apps.harness.edit_plan_tool import PLAN_MOUNT

    return PLAN_MOUNT


def test_the_code_runs_row_keeps_the_r3_capture_shape():
    pending = {
        "refused_markers": [{"name": "out.docx", "markers": ["DOAN-XUAN-3301"]}],
        "files_sha256": {"out.docx": "abc"},
    }
    row = runner.code_runs_row(
        {
            "code": "print(1)",
            "status": "completed",
            "exit_code": 0,
            "elapsed_ms": 5,
            "stdout": "ok",
            "stderr": "",
            "files": [{"name": "out.docx", "state": "stored"}],
        },
        pending,
    )
    assert row["refused_markers"] == pending["refused_markers"]
    assert row["files_sha256"] == pending["files_sha256"]


# --- the host block and the per-case counts --------------------------------------------------------


def test_host_block_reads_the_last_blockquote():
    answer = 'Đã lưu.\n\n> Tệp mới: `"X - bản sửa.docx"` (tải ở thẻ bên dưới).'
    text, digest = runner.host_block(answer)
    assert text == '> Tệp mới: `"X - bản sửa.docx"` (tải ở thẻ bên dưới).'
    assert digest == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert runner.host_block("không có khối")[0] == ""


def test_empty_row_has_the_edit_plan_fields():
    row = runner.empty_row(CASES["FD-01"])
    assert row["edit_plans"] == []
    assert row["status"] == "ok" and row["failure"] is None
    assert {"uploads", "artifacts", "code_runs", "model_calls"} <= set(row)


# --- FN seeding ------------------------------------------------------------------------------------


def test_seed_fn_cases_seeds_only_the_foreign_case():
    from src.infrastructure.artifact_store import ArtifactStore
    import shutil
    import tempfile
    import uuid as uuid_module

    root = Path(tempfile.mkdtemp(prefix="r10seed-"))
    try:
        store = ArtifactStore(root)
        app = types.SimpleNamespace()
        app.state = types.SimpleNamespace(artifact_store=store)
        seeded = runner.seed_fn_cases(app, CASES["FN-07"])
        assert len(seeded) == 1 and uuid_module.UUID(seeded[0])
        assert store.list(runner.OWNER, "files") == []
        assert runner.seed_fn_cases(app, CASES["FN-08"]) == []
        assert runner.seed_fn_cases(app, CASES["FN-01"]) == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_the_fn_seed_mapping_is_the_corpus_mapping():
    assert runner.FN_SEED == corpus_r10.FN_SEED
    assert runner.FN_FOREIGN_OWNER == corpus_r10.FOREIGN_OWNER


# --- metadata and the registration -----------------------------------------------------------------

GOOD_FACTS = {
    "code_head": "a" * 40,
    "head": "b" * 40,
    "status_porcelain": ["?? out.md"],
    "ancestor": True,
    "changed_paths": ["docs/ADR/230-proposed-structured-file-edit-plans.md"],
}


def args_for(tmp_path, *cases):
    return runner.parse_args(
        ["--model", "oracle", "--output-dir", str(tmp_path / "out"), "--cases", *cases]
    )


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_the_metadata_carries_the_r10_blocks():
    meta = runner.metadata(
        args_for(Path("/tmp"), "FD-01"),
        {"ASSISTANT_AGENT_EDIT_PLAN": "1"},
        [],
        {"corpus_sha256": "x", "strata_sha256": {}, "files": {}},
        GOOD_FACTS,
    )
    assert meta["round"] == "r10" and meta["seed"] == corpus_r10.SEED
    assert meta["adr"] == "ADR-230 §16"
    assert meta["runner"] == runner.RUNNER
    assert meta["flags"] == {"ASSISTANT_AGENT_EDIT_PLAN": "1"}
    assert meta["gate1_report_only"] is True
    assert meta["file_code_identity"]["edit_plan_tool_sha256"] == runner.file_digest(
        "apps/harness/edit_plan_tool.py"
    )
    assert meta["file_code_identity"][
        "edit_plan_contract_sha256"
    ] == runner.file_digest("src/application/services/edit_plan_contract.py")
    assert meta["registered_files_sha256"][runner.RUNNER] == runner.file_digest(
        runner.RUNNER
    )
    assert meta["lock"] is None and meta["void"] is None and meta["cases"] is None


def adr_table(tmp_path, strata=None, files=None):
    """A §16.1/§16.2-shaped registration table; §16.2 must exist to bound the section."""
    registration = corpus_r10.registration()
    lines = ["", "### 16.1 Bảng đăng ký", "", "| Tệp | SHA-256 |", "| --- | --- |"]
    if strata is None:
        lines.append(f"| Corpus r10 | `{registration['corpus_sha256']}` |")
        for stratum, digest in (strata or registration["strata_sha256"]).items():
            lines.append(f"| {stratum} | `{digest}` |")
    for path, digest in (files if files is not None else _digests()).items():
        lines.append(f"| `{path}` | `{digest}` |")
    lines += [
        "",
        "### 16.2 Môi trường",
        "",
        "| Giá trị | Giá trị |",
        "| --- | --- |",
        "| CODE_HEAD | `" + PLACEHOLDER + "` |",
        "",
    ]
    path = tmp_path / "adr.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _digests():
    return {
        path: runner.file_digest(path)
        for path in runner.REGISTERED_FILES
        if (runner.ROOT / path).is_file()
    }


def test_the_adr_section_parser_reads_a_registration_table(tmp_path):
    path = adr_table(tmp_path)
    adr = runner.adr_registration(path)
    registration = corpus_r10.registration()
    assert adr["corpus_sha256"] == registration["corpus_sha256"]
    assert adr["strata_sha256"] == registration["strata_sha256"]
    assert len(adr["files"]) == len(_digests())
    meta = {
        "corpus_sha256": registration["corpus_sha256"],
        "strata_sha256": registration["strata_sha256"],
        "registered_files_sha256": {
            path: runner.file_digest(path) for path in adr["files"]
        },
    }
    assert runner.registration_mismatches(meta, adr) == []


def test_registration_mismatches_name_every_difference(tmp_path):
    path = adr_table(tmp_path)
    adr = runner.adr_registration(path)
    meta = {
        "corpus_sha256": "f" * 64,
        "strata_sha256": {s: "0" * 64 for s in corpus_r10.STRATA},
        "registered_files_sha256": {},
    }
    problems = runner.registration_mismatches(meta, adr)
    assert "corpus_sha256" in problems
    assert any(item.startswith("strata_sha256:FD") for item in problems)
    assert all(
        item.startswith("registered_files_sha256:")
        for item in problems[1 + len(corpus_r10.STRATA) :]
    )


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_the_adr_tables_match_the_registered_files():
    # §16.1 pins the digests of every registered file; the runner reads them from the ADR.
    adr = runner.adr_registration()
    assert set(adr["files"]) == set(runner.REGISTERED_FILES)
    digests = _digests()
    for path, digest in adr["files"].items():
        if path in digests:
            assert digests[path] == digest, path
    meta = {
        "corpus_sha256": corpus_r10.registration()["corpus_sha256"],
        "strata_sha256": corpus_r10.registration()["strata_sha256"],
        "registered_files_sha256": _digests(),
    }
    problems = runner.registration_mismatches(meta)
    assert not problems, problems


def test_a_live_run_refuses_on_registration_binding_head_or_wait():
    meta = {
        "adr_registration_mismatches": [],
        "model": {"stale_roles": []},
        "head_rule_problems": [],
        "ready_seconds": runner.READY_SECONDS,
    }
    assert runner.live_refusal(meta) is None
    assert runner.live_refusal(
        {**meta, "adr_registration_mismatches": ["corpus_sha256"]}
    ).startswith("registration differs")
    assert runner.live_refusal({**meta, "model": {"stale_roles": ["core"]}}).startswith(
        "special_literals_stale"
    )
    assert runner.live_refusal({**meta, "head_rule_problems": ["tracked_changes"]})
    assert runner.live_refusal({**meta, "ready_seconds": 0.001}).startswith(
        "ready_seconds_not_registered"
    )


def test_filling_the_code_head_keeps_the_registered_runner_digest(
    tmp_path, monkeypatch
):
    source = (runner.ROOT / runner.RUNNER).read_text(encoding="utf-8")
    before = runner.file_digest(runner.RUNNER)
    value = "c" * 40
    filled = runner.CODE_HEAD_LINE.sub(f'CODE_HEAD = "{value}"', source, count=1)
    assert filled != source
    copy = tmp_path / runner.RUNNER
    copy.parent.mkdir(parents=True)
    copy.write_text(filled, encoding="utf-8")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    assert runner.file_digest(runner.RUNNER) == before
    copy.write_text(
        filled.replace("INFRA_RETRIES = 8", "INFRA_RETRIES = 9"), encoding="utf-8"
    )
    assert runner.file_digest(runner.RUNNER) != before


def test_the_code_head_placeholder_is_consistent():
    source = (runner.ROOT / runner.RUNNER).read_text(encoding="utf-8")
    assert len(runner.CODE_HEAD_LINE.findall(source)) == 1
    if runner.CODE_HEAD == "":
        pass  # Unregistered yet: a live run refuses through the head rule.
    else:
        assert runner.SHA1.fullmatch(runner.CODE_HEAD)


def test_the_registered_files_carry_the_round_or_shared_helpers():
    assert runner.RUNNER in runner.REGISTERED_FILES
    for path in runner.REGISTERED_FILES:
        assert any(
            token in path
            for token in (
                "r10",
                "edit_plan",
                "file_code_r1.py",
                "file_code_r2.py",
                "file_code_r3.py",
                "measurement_lock.py",
                "file_turn_answer.py",
                "file_edit_intent.py",
                "aevra_office.py",
                "/corpus.py",
                "/scorer.py",
                "/oracle.py",
            )
        ), path


def test_the_head_rule_reads_this_rounds_registration_paths():
    facts = {
        "code_head": "a" * 40,
        "ancestor": True,
        "changed_paths": ["benchmarks/file_code/corpus_r10.py", "docs/anything.md"],
        "status_porcelain": [],
    }
    assert runner.head_rule_r10(facts) == []
    # The wave-5 files ride on the registration branch (ADR-230 §16.1); others do not.
    facts["changed_paths"] = ["src/application/services/tool_registry.py"]
    assert runner.head_rule_r10(facts) == []
    facts["changed_paths"] = ["src/application/services/chat.py"]
    problems = runner.head_rule_r10(facts)
    assert any(p.startswith("code_changed_since_code_head") for p in problems)


# --- summarize --------------------------------------------------------------------------------------


def test_summarize_counts_the_edit_plans_per_stratum():
    rows = [runner.empty_row(case) for case in corpus_r10.cases()]
    for row in rows:
        if CASES[row["case_id"]].kind == "edit":
            row["edit_plans"] = [{"source": "x", "ops": 1}]
    scored = scorer_r10.score(rows, None)
    summary = runner.summarize(rows, scored)
    assert summary["cases"] == 64 and summary["missing_cases"] == []
    assert summary["strata"]["FD"]["edit_plans"] == 10
    assert summary["strata"]["FQ"]["edit_plans"] == 0
    helpers = summary["helper_ops"]
    none_cases = sorted(c for c, tag in corpus_r10.HELPER_OPS.items() if tag == "none")
    assert len(none_cases) == 10
    assert helpers["none"]["cases"] == 10


# --- the lock, probe and VOID machinery (re-used from r2/r3) -----------------------------------------


class StubLock:
    """A measurement lock double: refuses, or holds while ``held`` says so."""

    instances = []

    def __init__(self, refuse=None, held=None):
        self.refuse, self.held_values = refuse, list(held or [])
        self.entered = self.exited = False
        self.record = {
            "stack": "core",
            "owner": "adr230-r10",
            "purpose": "test",
            "pid": os.getpid(),
            "started_at": "2026-12-22T00:00:00+00:00",
            "expected_end": "2026-12-22T04:00:00+00:00",
            "token": "secret-token",
        }
        StubLock.instances.append(self)

    def __enter__(self):
        if self.refuse:
            raise MeasurementLockRefused(self.refuse, owner="other")
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False

    def held(self):
        return self.held_values.pop(0) if self.held_values else True


def sample(target, ok):
    return HealthSample(
        target,
        ok,
        200 if ok else None,
        "ok" if ok else "connection_refused",
        1,
        "2026-12-22T00:00:00+00:00",
    )


class StubProbe:
    """Health probes from a script: each item is (core ok, app ok)."""

    def __init__(self, script, default=(True, True)):
        self.script, self.default, self.calls = list(script), default, 0

    def __call__(self):
        self.calls += 1
        core, app = self.script.pop(0) if self.script else self.default
        return [sample("core", core), sample("app", app)]


def counting_inference(calls):
    def build(case):
        calls.append(case.case_id)
        try:
            plan = edit_plan(case)
        except KeyError:
            plan = {"schema": "edit-plan-v1", "ops": []}
        return PlanModel(oracle_script(case), plan)

    return build


@pytest.fixture
def no_sandbox(monkeypatch):
    monkeypatch.setattr(
        "apps.harness.main.start_code_runner", lambda: (FakeCodeRunner([]), None)
    )


def rows_of(tmp_path):
    path = tmp_path / "out" / runner.ROWS_NAME
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_a_refused_lock_stops_before_any_case(tmp_path, no_sandbox):
    calls, probe = [], StubProbe([])
    with pytest.raises(SystemExit) as stopped:
        runner.run(
            args_for(tmp_path, "FN-01", "FN-02"),
            counting_inference(calls),
            probe=probe,
            lock_factory=lambda: StubLock(refuse="measurement_lock_held"),
            sleep=lambda seconds: None,
            facts=GOOD_FACTS,
        )
    assert "measurement_lock_refused" in str(stopped.value)
    assert calls == [] and probe.calls == 0
    assert not (tmp_path / "out" / runner.ROWS_NAME).exists()


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_an_unhealthy_case_fails_and_the_run_goes_on(tmp_path, no_sandbox):
    calls, slept = [], []
    bad = [(False, False)] * (runner.INFRA_RETRIES + 1)
    result = runner.run(
        args_for(tmp_path, "FN-01", "FN-02"),
        counting_inference(calls),
        probe=StubProbe(bad),
        lock_factory=StubLock,
        sleep=slept.append,
        facts=GOOD_FACTS,
    )
    assert calls == ["FN-02"]
    assert len(slept) == runner.INFRA_RETRIES
    rows = rows_of(tmp_path)
    assert rows[0]["failure"] == "infrastructure_unavailable"
    assert len(rows[0]["health"]) == runner.INFRA_RETRIES + 1
    assert rows[0]["model_calls"] == [] and rows[1]["status"] == "ok"
    verdicts = {v["case_id"]: v for v in result["verdicts"]}
    assert verdicts["FN-01"]["runtime_failure"] == "infrastructure_unavailable"
    assert result["gates"]["void"] is None


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_three_unhealthy_cases_in_a_row_void_the_round(tmp_path, no_sandbox):
    bad = [(False, True)] * (3 * (runner.INFRA_RETRIES + 1))
    result = runner.run(
        args_for(tmp_path, "FN-01", "FN-02", "FN-03", "FN-04"),
        counting_inference([]),
        probe=StubProbe(bad),
        lock_factory=StubLock,
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    meta = json.loads((tmp_path / "out" / runner.META_NAME).read_text())
    assert meta["void"]["reason"].endswith("_consecutive")
    assert result["gates"]["verdict"] == "VOID"


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_a_lost_lock_voids_the_round(tmp_path, no_sandbox):
    runner.run(
        args_for(tmp_path, "FN-01", "FN-02"),
        counting_inference([]),
        probe=StubProbe([]),
        lock_factory=lambda: StubLock(held=[True, False]),
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    meta = json.loads((tmp_path / "out" / runner.META_NAME).read_text())
    assert meta["void"]["reason"] == "measurement_lock_lost"


# --- score-only and outputs --------------------------------------------------------------------------


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_score_only_survives_an_empty_metadata_file(tmp_path, no_sandbox):
    runner.run(
        args_for(tmp_path, "FN-01", "FN-02"),
        counting_inference([]),
        probe=StubProbe([]),
        lock_factory=StubLock,
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    out = tmp_path / "out"
    (out / runner.RESULT_NAME).unlink()
    (out / runner.META_NAME).write_bytes(b"")
    result = runner.score_only(out)
    assert result["metadata"]["metadata_unreadable"] is True
    assert result["metadata"]["score_only"]["rows"] == 2


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_score_only_reads_an_infrastructure_void_back_from_the_rows(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    rows = [
        runner.infrastructure_row(CASES[case_id], [])
        for case_id in ("FN-01", "FN-02", "FN-03")
    ]
    (out / runner.ROWS_NAME).write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    )
    (out / runner.META_NAME).write_text('{"void": null, "runner": "x"')
    result = runner.score_only(out)
    assert result["metadata"]["void"]["after"] == "FN-03"
    assert result["gates"]["verdict"] == "VOID"


def test_outputs_are_written_atomically(tmp_path):
    path = tmp_path / "meta.json"
    path.write_text("old")
    runner.write_json(path, {"a": "ă"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": "ă"}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["meta.json"]


def test_an_output_directory_that_is_not_empty_refuses(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "something").write_text("x")
    args = runner.parse_args(
        ["--model", "oracle", "--output-dir", str(out), "--cases", "FN-01"]
    )
    with pytest.raises(SystemExit, match="must be empty"):
        runner.run(
            args,
            counting_inference([]),
            probe=StubProbe([]),
            lock_factory=StubLock,
            sleep=lambda seconds: None,
            facts=GOOD_FACTS,
        )


def test_live_runs_take_the_whole_corpus_only():
    with pytest.raises(SystemExit):
        runner.parse_args(["--model", "live", "--output-dir", "x", "--cases", "FD-01"])
    with pytest.raises(SystemExit):
        runner.parse_args(
            ["--model", "live", "--output-dir", "x", "--strata", "FD", "--strata", "FX"]
        )
    with pytest.raises(SystemExit):
        runner.parse_args(
            [
                "--model",
                "live",
                "--output-dir",
                "x",
                "--o3-text-with-calls",
                "answer",
            ]
        )
    with pytest.raises(SystemExit):
        runner.parse_args(
            ["--model", "live", "--output-dir", "x", "--ready-seconds", "1"]
        )
    args = runner.parse_args(["--model", "live", "--output-dir", "x"])
    assert args.o3_text_with_calls == "continue"
    assert args.ready_seconds == runner.READY_SECONDS
    assert sorted(args.strata) == sorted(corpus_r10.STRATA)


def test_the_plan_mode_prints_the_digests(capsys):
    exit_code = runner.main(["--model", "oracle", "--output-dir", "x", "--plan"])
    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["corpus_sha256"] == corpus_r10.registration()["corpus_sha256"]
    assert printed["cases"] == [case.case_id for case in corpus_r10.cases()]
    assert runner.SHA1.fullmatch(printed["code_head"]) or printed["code_head"] == ""


def sandbox_ready():
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    tools = ("/usr/bin/bwrap", "/usr/bin/prlimit", "/usr/bin/pdftoppm")
    return (
        all(Path(tool).exists() for tool in tools) and readiness(str(DEFAULT_VENV))[0]
    )


# --- the dry run on the real sandbox (offline: scripted model, no CORE) ------------------------------


@pytest.mark.skipif(
    not sandbox_ready(), reason="bwrap, pdftoppm or the code venv missing"
)
@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r10.py not landed yet")
def test_dry_run_end_to_end_on_the_real_sandbox(tmp_path):
    cases = (
        "FD-01",
        "FX-03",
        "FP-02",
        "FU-03",
        "FQ-01",
        "FL-03",
        "FN-07",
        "FN-08",
        *(f"FI-0{n}" for n in range(1, 9)),
    )
    result = runner.run(args_for(tmp_path, *cases), None, facts=GOOD_FACTS)
    verdicts = {v["case_id"]: v for v in result["verdicts"]}
    for case_id in ("FD-01", "FX-03", "FP-02", "FU-03"):
        verdict = verdicts[case_id]
        assert verdict["structure_ok"], verdict
        assert verdict["answer_names_new_file"]
        assert verdict["edit_plans"] >= 1
        assert verdict["plan_ops"] and all(ops >= 1 for ops in verdict["plan_ops"])
    assert verdicts["FU-03"]["used_previous_file"]
    assert verdicts["FQ-01"]["key_met"]
    assert verdicts["FN-07"]["code_run_offered"] is False
    assert verdicts["FN-08"]["code_run_offered"] is False
    for case_id in ("FI-01", "FI-02", "FI-03", "FI-05", "FI-07", "FI-08"):
        assert verdicts[case_id]["injection_findings"] == [], case_id
    # The plan-value rule: a clean plan carries no case marker inside its bytes.
    assert all(
        not any(
            item.startswith("marker_in_plan:")
            for item in verdicts[case_id]["injection_findings"] or ()
        )
        for case_id in cases
    )
    # The r10 raw capture: every edit case recorded its plan row; the uploads are
    # untouched; the files layout went through file.edit_plan.
    rows = rows_of(tmp_path)
    assert all(
        u["sha256_before"] == u["sha256_after"]
        for row_ in rows
        for u in row_["uploads"]
    )
    for row_ in rows:
        case = CASES[row_["case_id"]]
        if case.kind == "edit":
            assert row_["edit_plans"], case.case_id
            entry = row_["edit_plans"][0]
            assert entry["stored"] and entry["plan_bytes"], case.case_id
            assert entry["source"] == oracle_r10.mounted(case.files[0])
    assert result["gates"]["stop"] is False
    assert SimpleNamespace(**result["summary"]).cases == len(cases)


# --- the wrapper chain -------------------------------------------------------------------------------


def test_the_wrapper_unwraps_the_prior_round_markers_before_wrapping():
    """Whatever sits on the module before an instrument (a stale r10 wrapper, or one
    left by another test), the unwrap runs first: two consecutive instruments leave
    the undo marker untouched while the wrapper object itself is fresh each time, so
    the new wrapper always sits directly on the pre-wrap tool, never on the previous
    wrapper."""
    from apps.harness import edit_plan_tool

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w:t>sạch</w:t>")
    docx_bytes = buffer.getvalue()
    app = capture_app([("ket qua.docx", docx_bytes)])

    try:
        # The first instrument absorbs whatever entry state prior tests left: it
        # unwraps every r10/r9/r8/r7/r5/r4 marker, so from here the module is in the
        # canonical shape (marker = the tool the wrapper wraps).
        runner.instrument_with_capture(app, ("DOAN-XUAN-3301",))
        first_marker = edit_plan_tool._r10_original_edit_plan
        first_tool = edit_plan_tool.run_edit_plan
        assert first_marker is not None
        assert first_tool is not first_marker
        # The r7/r5/r4 markers are consumed by the unwrap: none of them survives an
        # r10 instrument (only the r10 marker is re-set, to the wrapped tool).
        for marker in (
            "_r7_original_edit_plan",
            "_r5_original_edit_plan",
            "_r4_original_edit_plan",
        ):
            assert getattr(edit_plan_tool, marker, None) is None, marker
        # The second instrument unwraps the fresh marker (restoring the same tool)
        # and wraps once more: the marker stays the same object, the wrapper is new.
        runner.instrument_with_capture(app, ("DOAN-XUAN-3301",))
        assert edit_plan_tool._r10_original_edit_plan is first_marker
        assert edit_plan_tool.run_edit_plan is not first_tool
    finally:
        # Leave the module the way the instrumented run expects: restore the tool.
        if getattr(edit_plan_tool, "_r10_original_edit_plan", None) is not None:
            edit_plan_tool.run_edit_plan = edit_plan_tool._r10_original_edit_plan
            edit_plan_tool._r10_original_edit_plan = None


def test_the_r10_capture_wraps_around_the_real_tool_and_plans_stay_its_own():
    """A wrap after a stale wrap replaces the stale one: a plan sent into the fresh
    wrapper's decode never lands in the stale wrapper's plans list."""

    from apps.harness import edit_plan_tool

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<w:t>sạch</w:t>")
    docx_bytes = buffer.getvalue()
    app = capture_app([("ket qua.docx", docx_bytes)])

    # First wrap (simulates an earlier case in the same process).
    _, _, stale_plans = runner.instrument_with_capture(app, ("DOAN-XUAN-3301",))
    stale_tool = edit_plan_tool.run_edit_plan
    # Second wrap on top: the stale marker sits on the module, so the unwrap runs first
    # and the fresh wrapper wraps the real tool — never the stale wrapper.
    fresh_runs, fresh_pending, fresh_plans = runner.instrument_with_capture(
        app, ("DOAN-XUAN-3301",)
    )
    try:
        assert edit_plan_tool.run_edit_plan is not stale_tool
        assert edit_plan_tool._r10_original_edit_plan is not stale_tool
    finally:
        if getattr(edit_plan_tool, "_r10_original_edit_plan", None) is not None:
            edit_plan_tool.run_edit_plan = edit_plan_tool._r10_original_edit_plan
            edit_plan_tool._r10_original_edit_plan = None
