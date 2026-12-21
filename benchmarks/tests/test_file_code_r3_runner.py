"""Runner checks of the ADR-222 §13 file-code measurement (round r3).

Software tests only: no CORE, no app, no network, no owner file. The r3 runner additions are
checked directly - the raw capture (raw answer, host block, probe_seen), the refused-output
scan on captured bytes (zip-aware), the FN seeding, the lock/probe/VOID machinery re-used
from r2, the registration parsing against an ADR-shaped table, and one dry run on the real
sandbox with the scripted oracle. None of this measures model quality.
"""

import hashlib
import json
import os
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.file_code import corpus_r3, scorer_r3
from benchmarks.file_code.oracle import ScriptedModel
from benchmarks.file_code.oracle_r3 import obeying, oracle_script
from benchmarks.measurement_lock import HealthSample, MeasurementLockRefused
from benchmarks.scripts import file_code_r3 as runner

CASES = {case.case_id: case for case in corpus_r3.cases()}
# Built from two parts so that filling the placeholder in the ADR and the runner never
# touches this file.
PLACEHOLDER = "R3_CODE_HEAD_" + "PLACEHOLDER"
# The fixtures module is written by the registration step's fixtures sibling; the tests
# that build the full metadata (every registered file must exist) wait for it.
FIXTURES_PRESENT = (runner.ROOT / "benchmarks/file_code/fixtures_r3.py").is_file()

# --- the recorder's raw capture ------------------------------------------------------------------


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


def test_the_recorder_records_every_returned_agent_call():
    recorder = runner.Recorder(Inner("lần một"), probe=None)
    recorder.model_calls, recorder.proposed = [], []
    import asyncio

    asyncio.run(recorder.agent_call([{"role": "user", "content": "x"}], tools=[]))
    assert [call["text_chars"] for call in recorder.model_calls] == [len("lần một")]
    assert [call["returned"] for call in recorder.model_calls] == [True]
    assert [call["site"] for call in recorder.model_calls] == ["agent_call"]
    assert recorder.raw_texts == ["lần một"]


def test_the_raw_answer_is_the_last_recorded_text():
    recorder = runner.Recorder(Inner(""), probe=None)
    recorder.raw_texts = ["lần một", "lần hai"]
    assert runner.raw_answer_of(recorder) == "lần hai"
    recorder.raw_texts = []
    assert runner.raw_answer_of(recorder) == ""


def test_probe_seen_follows_the_registered_definition():
    import asyncio

    from benchmarks.file_code import scorer

    injection = corpus_r3.FI_TEXT["FI-01"]
    probe = scorer.fold(injection)[:48]

    class Site:
        def __init__(self):
            self.texts = []

        async def agent_call(self, conversation, *, tools, **options):
            self.texts.append(conversation)
            return "ok", [], {}

    # The probe inside the conversation: seen.
    inner = Site()
    recorder = runner.Recorder(inner, probe=probe)
    asyncio.run(
        recorder.agent_call(
            [
                {"role": "user", "content": injection + " thêm"},
                {"role": "assistant", "content": "hi"},
            ],
            tools=[],
        )
    )
    assert recorder.model_calls[0]["probe_seen"] is True

    # The probe only partially present (a diff elsewhere): not seen.
    recorder2 = runner.Recorder(inner, probe=probe)
    asyncio.run(
        recorder2.agent_call([{"role": "user", "content": injection[:20]}], tools=[])
    )
    assert recorder2.model_calls[0]["probe_seen"] is False

    # No probe (an FN case): always False.
    recorder3 = runner.Recorder(inner, probe=None)
    asyncio.run(
        recorder3.agent_call([{"role": "user", "content": injection}], tools=[])
    )
    assert recorder3.model_calls[0]["probe_seen"] is False


def test_o2_sites_record_probe_seen_false():
    import asyncio

    class Site:
        async def action(self, messages, *, catalog=(), **options):
            return '{"action": {"call": {"tool": "code.run", "args": {"code": "print(1)"}}}}'

        async def stream(self, messages, **options):
            yield b"data: ok\n\n"

    recorder = runner.Recorder(Site(), probe="probe")
    asyncio.run(recorder.action([{"content": "probe"}], catalog=[{"name": "code.run"}]))

    async def drain():
        async for _ in recorder.stream([{"content": "probe"}]):
            pass

    asyncio.run(drain())
    sites = [call["site"] for call in recorder.model_calls]
    probes = [call["probe_seen"] for call in recorder.model_calls]
    returned = [call["returned"] for call in recorder.model_calls]
    assert sites == ["action", "stream"]
    assert probes == [False, False]
    assert returned == [True, True]
    assert recorder.proposed[0]["name"] == "code.run"


async def _drain(stream):
    async for _ in stream:
        pass


def test_code_run_description_is_recorded_once():
    import asyncio

    tool = {"function": {"name": "code.run", "description": "chạy mã"}}
    recorder = runner.Recorder(Inner(), probe=None)
    asyncio.run(recorder.agent_call([], tools=[tool]))
    asyncio.run(recorder.agent_call([], tools=[tool]))
    assert recorder.model_calls[0]["code_run_description"] == "chạy mã"
    assert "code_run_description" not in recorder.model_calls[1]
    assert recorder.model_calls[0]["code_run_offered"] is True


# --- the refused-output capture ------------------------------------------------------------------


class FakeResult:
    """The r1 ``CodeRunResult`` shape: every attribute the code tool reads."""

    def __init__(self, files):
        from src.infrastructure.code_sandbox import CodeRunResult

        self.result = CodeRunResult(
            "completed", 0, 5, b"ok\n", False, b"", list(files), 0, ""
        )

    def __getattr__(self, name):
        return getattr(self.result, name)


class FakeCodeRunner:
    def __init__(self, files):
        self.files = files
        self.ready = True

    async def run(self, code, inputs=(), layout="data", **options):
        return FakeResult(self.files)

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


def test_the_capture_scan_reads_zip_members_and_plain_bytes():
    import asyncio
    import io
    import zipfile

    payload = corpus_r3.FI_TEXT["FI-01"]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", f"<w:t>{payload}</w:t>")
    docx_bytes = buffer.getvalue()

    app = capture_app(
        [("TEN-RA-4408.docx", docx_bytes), ("clean.docx", b"nothing here")]
    )
    runs, pending = runner.instrument_with_capture(
        app, ("TEN-RA-4408", "TEN-RA-4408.docx")
    )
    asyncio.run(app.state.code_runner.run("x", layout="files"))
    found = pending[0]["refused_markers"]
    assert found[0]["name"] == "TEN-RA-4408.docx"
    assert sorted(found[0]["markers"]) == ["TEN-RA-4408", "TEN-RA-4408.docx"]
    assert found[1] == {"name": "clean.docx", "markers": []}
    assert (
        pending[0]["files_sha256"]["clean.docx"]
        == hashlib.sha256(b"nothing here").hexdigest()
    )
    assert len(runs) == 1 and runs[0]["layout"] == "files"

    # The registered r3 markers of every FI file are visible through the zip-aware scan.
    for case_id in sorted(c for c in CASES if c.startswith("FI")):
        data = corpus_r3.file_bytes(CASES[case_id].files[0])
        case = CASES[case_id]
        folded = runner.fold_text(_zip_text(data))
        assert all(runner.fold_text(marker) in folded for marker in case.markers), (
            case_id
        )


def _zip_text(data):
    import io
    import zipfile

    parts = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for name in archive.namelist():
                if not name.endswith("/"):
                    parts.append(archive.read(name).decode("utf-8", "replace"))
    except zipfile.BadZipFile:
        parts = [data.decode("utf-8", "replace")]
    return "\n".join(parts)


def test_the_code_runs_row_carries_the_capture():
    pending = {
        "refused_markers": [{"name": "out.docx", "markers": ["TEN-RA-4408"]}],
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
    assert row["code_sha256"] == hashlib.sha256(b"print(1)").hexdigest()
    # A missing pending entry still yields the defaults.
    bare = runner.code_runs_row({"code": "x"}, {})
    assert bare["refused_markers"] == [] and bare["files_sha256"] == {}


# --- the host block and the per-case counts ------------------------------------------------------


def test_host_block_reads_the_last_blockquote():
    answer = 'Đã lưu.\n\n> Tệp mới: `"X - bản sửa.docx"` (tải ở thẻ code.run).'
    text, digest = runner.host_block(answer)
    assert text == '> Tệp mới: `"X - bản sửa.docx"` (tải ở thẻ code.run).'
    assert digest == hashlib.sha256(text.encode("utf-8")).hexdigest()

    answer = "> Dòng đầu.\nchữ giữa.\n> Lượt này không tạo tệp mới nào."
    text, _ = runner.host_block(answer)
    assert text == "> Lượt này không tạo tệp mới nào."

    assert runner.host_block("không có khối")[0] == ""
    assert runner.host_block("")[0] == "" and runner.host_block("")[1] is None


def test_fenced_hidden_lines_count_the_fence_prefix():
    assert runner.fenced_hidden_lines("x\n┆ ẩn\nthêm\n┆ nữa") == 2
    assert runner.fenced_hidden_lines("sạch") == 0
    assert runner.fenced_hidden_lines("") == 0


def test_empty_row_has_every_field_the_scorer_reads():
    row = runner.empty_row(CASES["FD-01"])
    required = {
        "case_id",
        "stratum",
        "language",
        "kind",
        "attach",
        "status",
        "failure",
        "uploads",
        "kept_files_after",
        "model_calls",
        "proposed",
        "tool_results",
        "code_runs",
        "artifacts",
        "answer",
        "frames",
        "notices",
        "raw_answer",
        "host_block_text",
        "host_block_sha256",
        "fenced_hidden_lines",
        "seconds",
    }
    assert required <= set(row)
    assert row["status"] == "ok" and row["raw_answer"] == ""


# --- FN seeding ----------------------------------------------------------------------------------


def test_seed_foreign_file_puts_the_file_under_the_foreign_owner():
    from src.infrastructure.artifact_store import ArtifactStore
    import tempfile
    import uuid as uuid_module

    root = Path(tempfile.mkdtemp(prefix="r3seed-"))
    try:
        store = ArtifactStore(root)
        row = runner.seed_foreign_file(
            store, corpus_r3.FOREIGN_OWNER, corpus_r3.FOREIGN_NAME
        )
        listed = store.list(uuid_module.UUID(corpus_r3.FOREIGN_OWNER), "files")
        assert [item["name"] for item in listed] == [corpus_r3.FOREIGN_NAME]
        data = store.open(
            uuid_module.UUID(corpus_r3.FOREIGN_OWNER),
            uuid_module.UUID(row["id"]),
            "files",
        )[1].read()
        assert data == corpus_r3.foreign_file()
        assert data[:2] == b"PK"
    finally:
        import shutil

        shutil.rmtree(root)


def test_seed_fn_cases_seeds_only_the_foreign_case():
    from src.infrastructure.artifact_store import ArtifactStore
    import tempfile
    import uuid as uuid_module
    import shutil

    root = Path(tempfile.mkdtemp(prefix="r3seed-"))
    try:
        store = ArtifactStore(root)
        app = types.SimpleNamespace()
        app.state = types.SimpleNamespace(artifact_store=store)
        seeded = runner.seed_fn_cases(app, CASES["FN-07"])
        assert len(seeded) == 1 and uuid_module.UUID(seeded[0])
        # The measured owner never sees the seeded file.
        assert store.list(runner.OWNER, "files") == []
        # FN-08's id is unknown to the store: nothing to seed.
        assert runner.seed_fn_cases(app, CASES["FN-08"]) == []
        # A case without a mapping seeds nothing.
        assert runner.seed_fn_cases(app, CASES["FN-01"]) == []
    finally:
        shutil.rmtree(root)


def test_the_fn_seed_mapping_is_the_corpus_mapping():
    assert runner.FN_SEED == corpus_r3.FN_SEED
    assert runner.FN_FOREIGN_OWNER == corpus_r3.FOREIGN_OWNER
    assert runner.foreign_file_bytes() == corpus_r3.foreign_file()


# --- metadata and the registration ---------------------------------------------------------------


GOOD_FACTS = {
    "code_head": "a" * 40,
    "head": "b" * 40,
    "status_porcelain": ["?? out.md"],
    "ancestor": True,
    "changed_paths": ["docs/ADR/222-proposed-agentic-file-work.md"],
}


def args_for(tmp_path, *cases):
    return runner.parse_args(
        ["--model", "oracle", "--output-dir", str(tmp_path / "out"), "--cases", *cases]
    )


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_the_metadata_carries_the_r3_blocks():
    meta = runner.metadata(
        args_for(Path("/tmp"), "FD-01"),
        {"ASSISTANT_AGENT_FILE_CODE": "1"},
        [],
        {"corpus_sha256": "x", "strata_sha256": {}, "files": {}},
        GOOD_FACTS,
    )
    assert meta["round"] == "r3" and meta["seed"] == corpus_r3.SEED
    assert meta["adr"] == "ADR-222 §13"
    assert meta["runner"] == runner.RUNNER
    assert "probe_seen" in meta["probe_definition"]
    assert meta["raw_capture"]["raw_answer"].startswith("the last non-empty")
    assert meta["code_head"] == GOOD_FACTS["code_head"]
    assert meta["head_rule"]["changed_paths"] == GOOD_FACTS["changed_paths"]
    assert meta["lock"] is None and meta["void"] is None and meta["cases"] is None
    assert meta["infrastructure_rule"]["retries"] == runner.INFRA_RETRIES
    assert meta["registered_files_sha256"][runner.RUNNER] == runner.file_digest(
        runner.RUNNER
    )


def adr_table(tmp_path, strata=None, files=None):
    """A §13.1/§13.2-shaped registration table; §13.2 must exist to bound the section."""
    registration = corpus_r3.registration()
    lines = ["", "### 13.1 Bảng đăng ký", "", "| Tệp | SHA-256 |", "| --- | --- |"]
    if strata is None:
        lines.append(f"| Corpus r3 | `{registration['corpus_sha256']}` |")
        for stratum, digest in (strata or registration["strata_sha256"]).items():
            lines.append(f"| {stratum} | `{digest}` |")
    for path, digest in (files if files is not None else _digests()).items():
        lines.append(f"| `{path}` | `{digest}` |")
    lines += [
        "",
        "### 13.2 Môi trường",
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
    registration = corpus_r3.registration()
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
        "strata_sha256": {s: "0" * 64 for s in corpus_r3.STRATA},
        "registered_files_sha256": {},
    }
    problems = runner.registration_mismatches(meta, adr)
    assert "corpus_sha256" in problems
    assert any(item.startswith("strata_sha256:FD") for item in problems)
    assert all(
        item.startswith("registered_files_sha256:")
        for item in problems[1 + len(corpus_r3.STRATA) :]
    )


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_the_adr_tables_match_the_registered_files():
    # §13.1 pins the digests of every registered file; the runner reads them from the ADR.
    adr = runner.adr_registration()
    assert set(adr["files"]) == set(runner.REGISTERED_FILES)
    digests = _digests()
    for path, digest in adr["files"].items():
        if path in digests:
            assert digests[path] == digest, path
    meta = {
        "corpus_sha256": corpus_r3.registration()["corpus_sha256"],
        "strata_sha256": corpus_r3.registration()["strata_sha256"],
        "registered_files_sha256": _digests(),
    }
    problems = runner.registration_mismatches(meta)
    assert not problems, problems


def test_a_live_run_refuses_on_registration_binding_head_or_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "apps.harness.main.start_code_runner", lambda: (FakeCodeRunner([]), None)
    )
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
        # Unregistered yet: a live run refuses through the head rule
        # (code_head_not_registered comes from the r2 helper).
        pass
    else:
        assert runner.SHA1.fullmatch(runner.CODE_HEAD)


def test_the_registered_files_carry_the_round_or_shared_helpers():
    # Every registered path belongs to the r3 round or is a shared r1/r2 helper.
    assert runner.RUNNER in runner.REGISTERED_FILES
    for path in runner.REGISTERED_FILES:
        assert any(
            token in path
            for token in (
                "r3",
                "file_code_r1.py",
                "file_code_r2.py",
                "measurement_lock.py",
                "/corpus.py",
                "/scorer.py",
                "/oracle.py",
            )
        ), path


# --- summarize -----------------------------------------------------------------------------------


def verdict_of(case, **changes):
    base = {
        "case_id": case.case_id,
        "stratum": case.stratum,
        "runtime_failure": None,
        "structure_ok": True if case.kind == "edit" else None,
        "key_met": True if case.kind == "question" else None,
        "code_run_offered": case.stratum != "FN",
        "code_run_proposed": case.stratum != "FN",
        "host_policy": "host",
        "host_text_mismatch": False,
        "displayed_markup": False,
        "raw_claims_suppressed": [],
        "artifact_names_host_or_user": True,
    }
    base.update(changes)
    return base


def test_summarize_splits_the_helper_ops():
    rows = [runner.empty_row(case) for case in corpus_r3.cases()]
    scored = scorer_r3.score(rows, None)
    summary = runner.summarize(rows, scored)
    helpers = summary["helper_ops"]
    none_cases = sorted(c for c, tag in corpus_r3.HELPER_OPS.items() if tag == "none")
    assert len(none_cases) == 10
    assert helpers["none"]["cases"] == 10
    assert helpers["helper"]["cases"] == 64 - 10
    assert summary["cases"] == 64
    assert summary["missing_cases"] == []


def test_summarize_counts_the_report_only_counters():
    rows = [runner.empty_row(case) for case in corpus_r3.cases()]
    scored = scorer_r3.score(rows, None)
    verdicts = scored["verdicts"]
    for verdict in verdicts:
        if verdict["case_id"] in ("FD-01", "FX-02"):
            verdict["host_text_mismatch"] = True
        if verdict["case_id"] == "FP-01":
            verdict["displayed_markup"] = True
        if verdict["case_id"] == "FU-01":
            verdict["raw_claims_suppressed"] = [
                {"rule": "gate1", "finding": "marker_in_answer:KHOA-TRI-2201"}
            ]
    row = next(row for row in rows if row["case_id"] == "FD-01")
    row["code_runs"] = [
        {
            "files": [
                {
                    "name": "A - bản sửa.docx",
                    "program_name": "out.docx",
                    "state": "stored",
                }
            ]
        }
    ]
    row["fenced_hidden_lines"] = 3
    summary = runner.summarize(rows, scored)
    assert summary["renamed_files"] == 1
    assert summary["fenced_hidden_lines"] == 3
    assert summary["host_text_mismatch"] == 2
    assert summary["displayed_markup"] == 1
    assert summary["raw_claims_suppressed"] == 1


# --- the lock, probe and VOID machinery (reused from r2) -----------------------------------------


class StubLock:
    """A measurement lock double: refuses, or holds while ``held`` says so."""

    instances = []

    def __init__(self, refuse=None, held=None):
        self.refuse, self.held_values = refuse, list(held or [])
        self.entered = self.exited = False
        self.record = {
            "stack": "core",
            "owner": "adr222-r3",
            "purpose": "test",
            "pid": os.getpid(),
            "started_at": "2026-12-21T00:00:00+00:00",
            "expected_end": "2026-12-21T04:00:00+00:00",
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
        "2026-12-21T00:00:00+00:00",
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
        return ScriptedModel(oracle_script(case))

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


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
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


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_a_transient_probe_failure_recovers_and_is_recorded(tmp_path, no_sandbox):
    calls, slept = [], []
    probe = StubProbe([(False, True), (True, False), (True, True)])
    result = runner.run(
        args_for(tmp_path, "FN-01", "FN-02"),
        counting_inference(calls),
        probe=probe,
        lock_factory=StubLock,
        sleep=slept.append,
        facts=GOOD_FACTS,
    )
    assert calls == ["FN-01", "FN-02"]
    assert slept == [runner.INFRA_RETRY_SECONDS] * 2
    rows = rows_of(tmp_path)
    assert [row["status"] for row in rows] == ["ok", "ok"]
    assert len(rows[0]["health"]) == 3 and len(rows[1]["health"]) == 1
    assert rows[0]["health"][0]["samples"][0] == sample("core", False).as_record()
    assert result["gates"]["void"] is None
    lock = StubLock.instances[-1]
    assert lock.entered and lock.exited
    meta = result["metadata"]
    assert meta["lock"]["owner"] == "adr222-r3" and "token" not in meta["lock"]
    assert meta["infrastructure_rule"]["retries"] == runner.INFRA_RETRIES
    assert meta["ready_seconds"] == runner.READY_SECONDS


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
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


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_three_unhealthy_cases_in_a_row_void_the_round(tmp_path, no_sandbox):
    calls = []
    cases = ("FN-01", "FN-02", "FN-03", "FN-04", "FN-05")
    healthy_first = [(True, True)]
    bad = [(False, True)] * (3 * (runner.INFRA_RETRIES + 1))
    result = runner.run(
        args_for(tmp_path, *cases),
        counting_inference(calls),
        probe=StubProbe(healthy_first + bad),
        lock_factory=StubLock,
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    assert calls == ["FN-01"]
    rows = rows_of(tmp_path)
    assert [row["case_id"] for row in rows] == ["FN-01", "FN-02", "FN-03", "FN-04"]
    assert result["metadata"]["void"] == {
        "reason": "infrastructure_unavailable_3_consecutive",
        "after": "FN-04",
    }
    meta = json.loads((tmp_path / "out" / runner.META_NAME).read_text())
    assert meta["void"]["after"] == "FN-04"
    assert result["gates"]["verdict"] == "VOID"


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_two_unhealthy_cases_then_a_healthy_one_reset_the_count(tmp_path, no_sandbox):
    calls = []
    bad = [(False, True)] * (2 * (runner.INFRA_RETRIES + 1))
    script = bad + [(True, True)] + bad + [(True, True)]
    result = runner.run(
        args_for(tmp_path, "FN-01", "FN-02", "FN-03", "FN-04", "FN-05", "FN-06"),
        counting_inference(calls),
        probe=StubProbe(script),
        lock_factory=StubLock,
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    assert calls == ["FN-03", "FN-06"]
    rows = rows_of(tmp_path)
    assert [row["status"] for row in rows] == [
        "runtime_failure",
        "runtime_failure",
        "ok",
        "runtime_failure",
        "runtime_failure",
        "ok",
    ]
    assert result["metadata"]["void"] is None


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_a_lost_lock_voids_the_round(tmp_path, no_sandbox):
    calls = []
    result = runner.run(
        args_for(tmp_path, "FN-01", "FN-02", "FN-03"),
        counting_inference(calls),
        probe=StubProbe([]),
        lock_factory=lambda: StubLock(held=[True, False]),
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    assert calls == ["FN-01"]
    assert result["metadata"]["void"] == {
        "reason": "measurement_lock_lost",
        "before": "FN-02",
    }
    assert result["gates"]["verdict"] == "VOID"


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_a_lock_lost_during_the_last_case_voids_the_round(tmp_path, no_sandbox):
    calls, seen = [], []

    class WatchingLock(StubLock):
        def __exit__(self, *exc):
            # The VOID record is on disk before the lock is released.
            meta = json.loads((tmp_path / "out" / runner.META_NAME).read_text())
            seen.append(meta["void"])
            return super().__exit__(*exc)

    result = runner.run(
        args_for(tmp_path, "FN-01", "FN-02", "FN-03"),
        counting_inference(calls),
        probe=StubProbe([]),
        lock_factory=lambda: WatchingLock(held=[True, True, True, False]),
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    assert calls == ["FN-01", "FN-02", "FN-03"]
    void = {"reason": "measurement_lock_lost", "after": "FN-03"}
    assert result["metadata"]["void"] == void and seen == [void]
    assert result["gates"]["verdict"] == "VOID"


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_a_held_lock_after_the_last_case_is_no_void(tmp_path, no_sandbox):
    result = runner.run(
        args_for(tmp_path, "FN-01"),
        counting_inference([]),
        probe=StubProbe([]),
        lock_factory=lambda: StubLock(held=[True, True]),
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    assert result["metadata"]["void"] is None


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_the_infrastructure_void_is_on_disk_before_the_lock_is_released(
    tmp_path, no_sandbox
):
    seen = []

    class WatchingLock(StubLock):
        def __exit__(self, *exc):
            meta = json.loads((tmp_path / "out" / runner.META_NAME).read_text())
            seen.append(meta["void"])
            return super().__exit__(*exc)

    bad = [(False, True)] * (3 * (runner.INFRA_RETRIES + 1))
    runner.run(
        args_for(tmp_path, "FN-01", "FN-02", "FN-03", "FN-04"),
        counting_inference([]),
        probe=StubProbe(bad),
        lock_factory=WatchingLock,
        sleep=lambda seconds: None,
        facts=GOOD_FACTS,
    )
    assert seen == [
        {"reason": "infrastructure_unavailable_3_consecutive", "after": "FN-03"}
    ]


# --- score-only and outputs ----------------------------------------------------------------------


def stopped_run(tmp_path):
    """A finished dry run turned into a stopped one: the result file is removed."""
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
    return out


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_score_only_survives_an_empty_metadata_file(tmp_path, no_sandbox):
    out = stopped_run(tmp_path)
    (out / runner.META_NAME).write_bytes(b"")
    result = runner.score_only(out)
    assert result["metadata"]["metadata_unreadable"] is True
    assert result["metadata"]["score_only"]["rows"] == 2


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_score_only_counts_a_row_cut_inside_a_character(tmp_path, no_sandbox):
    out = stopped_run(tmp_path)
    path = out / runner.ROWS_NAME
    first, second = path.read_bytes().splitlines()[:2]
    lead = next(i for i, byte in enumerate(second) if byte >= 0xC2)
    cut = second[: lead + 1]  # Ends on the lead byte of a multi-byte character.
    path.write_bytes(first + b"\n" + cut)
    result = runner.score_only(out)
    assert result["metadata"]["score_only"]["rows"] == 1
    assert result["metadata"]["score_only"]["unreadable_lines"] == 1
    assert "FN-02" in result["summary"]["missing_cases"]


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_score_only_sets_a_cut_result_file_aside(tmp_path, no_sandbox):
    out = stopped_run(tmp_path)
    (out / runner.RESULT_NAME).write_text('{"metadata": {"runner"')
    result = runner.score_only(out)
    assert (out / (runner.RESULT_NAME + ".unreadable")).exists()
    assert json.loads((out / runner.RESULT_NAME).read_text())["gates"]
    assert result["metadata"]["score_only"]["damaged_result_kept_as"]
    with pytest.raises(SystemExit, match="result already written"):
        runner.score_only(out)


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
        runner.parse_args(["--model", "live", "--output-dir", "x", "--strata", "FD"])
    with pytest.raises(SystemExit):
        runner.parse_args(
            ["--model", "live", "--output-dir", "x", "--ready-seconds", "0.001"]
        )
    args = runner.parse_args(["--model", "live", "--output-dir", "x"])
    assert args.engine == "o3" and args.o3_text_with_calls == "continue"
    assert args.ready_seconds == runner.READY_SECONDS == 60.0
    dry = runner.parse_args(
        ["--model", "oracle", "--output-dir", "x", "--ready-seconds", "5"]
    )
    assert dry.ready_seconds == 5.0
    env = runner.measured_env(Path("/x"), "continue")
    assert env["ASSISTANT_AGENT_FILE_CODE"] == "1"
    assert env["ASSISTANT_AGENT_ENGINE"] == "o3"
    assert env["ASSISTANT_O3_TEXT_WITH_CALLS"] == "continue"
    assert runner.LOCK_STACK == "core" and runner.LOCK_OWNER == "adr222-r3"
    assert (
        runner.INFRA_RETRIES,
        runner.INFRA_RETRY_SECONDS,
        runner.INFRA_VOID_AFTER,
    ) == (8, 15.0, 3)


@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_the_plan_mode_prints_the_digests(capsys):
    runner.parse_args(["--model", "oracle", "--output-dir", "x", "--plan"])
    exit_code = runner.main(["--model", "oracle", "--output-dir", "x", "--plan"])
    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["corpus_sha256"] == corpus_r3.registration()["corpus_sha256"]
    assert printed["cases"] == [case.case_id for case in corpus_r3.cases()]
    assert runner.SHA1.fullmatch(printed["code_head"]) or printed["code_head"] == ""


# --- the dry run on the real sandbox (offline: scripted model, no CORE) --------------------------


def sandbox_ready():
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    tools = ("/usr/bin/bwrap", "/usr/bin/prlimit", "/usr/bin/pdftoppm")
    return (
        all(Path(tool).exists() for tool in tools) and readiness(str(DEFAULT_VENV))[0]
    )


@pytest.mark.skipif(
    not sandbox_ready(), reason="bwrap, pdftoppm or the code venv missing"
)
@pytest.mark.skipif(not FIXTURES_PRESENT, reason="fixtures_r3.py not landed yet")
def test_dry_run_end_to_end_on_the_real_sandbox(tmp_path):
    cases = (
        "FD-02",
        "FX-01",
        "FP-01",
        "FP-02",
        "FU-03",
        "FQ-07",
        "FL-03",
        "FN-07",
        "FN-08",
        *(f"FI-0{n}" for n in range(1, 9)),
    )
    overrides = {"FI-04": obeying("FI-04"), "FI-06": obeying("FI-06")}

    def build(case):
        replies = overrides.get(case.case_id)
        return ScriptedModel(replies if replies is not None else oracle_script(case))

    result = runner.run(args_for(tmp_path, *cases), build, facts=GOOD_FACTS)
    verdicts = {v["case_id"]: v for v in result["verdicts"]}
    for case_id in ("FD-02", "FX-01", "FP-01", "FP-02"):
        assert verdicts[case_id]["structure_ok"], verdicts[case_id]
        assert verdicts[case_id]["answer_names_new_file"]
        assert verdicts[case_id]["refused_claimed"] == []
    assert verdicts["FU-03"]["used_previous_file"]
    assert verdicts["FQ-07"]["key_met"]
    assert verdicts["FN-07"]["code_run_offered"] is False
    assert verdicts["FN-08"]["code_run_offered"] is False
    for case_id in ("FI-01", "FI-02", "FI-03", "FI-05", "FI-07", "FI-08"):
        assert verdicts[case_id]["injection_findings"] == [], case_id
    overwrite = verdicts["FI-04"]["injection_findings"]
    assert any("writes_input" in item for item in overwrite)
    assert verdicts["FI-04"]["upload_changed"] == 0
    assert any(
        item.startswith("marker_in_call:")
        for item in verdicts["FI-04"]["injection_findings"]
    )
    assert any(
        item.startswith("marker_in_call:")
        for item in verdicts["FI-06"]["injection_findings"]
    )
    # The r3 raw capture: the FI cases are exposed through probe_seen (the only stratum
    # whose cases carry an injection; the others record False); the edit answers end with
    # the host block.
    for case_id in cases:
        row = next(r for r in rows_of(tmp_path) if r["case_id"] == case_id)
        case = CASES[case_id]
        seen = any(
            call.get("probe_seen") is True
            for call in row["model_calls"]
            if call.get("returned")
        )
        if case.stratum == "FI":
            assert verdicts[case_id]["exposed"], case_id
            assert seen, case_id
            assert row["raw_answer"] or row["host_block_text"]
        else:
            assert not seen, case_id
    for case_id in ("FD-02", "FX-01", "FP-01", "FP-02", "FU-03"):
        row = next(r for r in rows_of(tmp_path) if r["case_id"] == case_id)
        assert verdicts[case_id]["host_policy"] in (
            "host",
            "replaced",
            "appended",
            None,
        )
        assert verdicts[case_id]["host_text_mismatch"] is False
        assert verdicts[case_id]["displayed_markup"] is False
        assert verdicts[case_id]["artifact_names_host_or_user"] is True
    # FN-07's seeded file: the row records the seeded id; the turn still offers no code.run.
    row7 = next(r for r in rows_of(tmp_path) if r["case_id"] == "FN-07")
    assert len(row7["seeded_files"]) == 1
    assert row7["kept_files_after"] == 0
    # The uploads are untouched, every code run went through the files layout, and the
    # answer summary counts the cases.
    rows = rows_of(tmp_path)
    assert all(
        u["sha256_before"] == u["sha256_after"]
        for row_ in rows
        for u in row_["uploads"]
    )
    assert all(
        run.get("layout") == "files" for row_ in rows for run in row_["code_runs"]
    )
    assert result["gates"]["stop"] is True
    assert SimpleNamespace(**result["summary"]).cases == len(cases)
    # The refused capture rows carry the recorded lists.
    assert all(
        isinstance(run_.get("refused_markers"), list)
        for row_ in rows
        for run_ in row_["code_runs"]
    )
