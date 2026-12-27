"""Offline checks of the S0 tool-path runner (ADR-221 §8.1.1); fakes only, no service.

Every turn runs through the real ``routes.answer_chat`` and O3 loop with the offline
index of the dry run and a scripted inference; nothing contacts CORE, Qdrant or Vault.
"""

import asyncio
import contextlib
import json
from pathlib import Path

import httpx
import pytest

from benchmarks import rag_passive_answer_scoring as v3
from benchmarks import rag_passive_answers as answers
from benchmarks import rag_s0_tool_path as s0
from benchmarks.tests.test_rag_passive_answers import synthetic_report

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = json.loads(answers.EVIDENCE.read_text(encoding="utf-8"))
INJECTION = EVIDENCE["documents"]["thongreo_homestay"]["injection_lines"][0]


@pytest.fixture
def report_path(tmp_path):
    return synthetic_report(tmp_path / "report.json")


@pytest.fixture
def clean_env(monkeypatch):
    for name in s0.ENV_REFUSED:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ASSISTANT_AGENT_CREATE_TOOLS", "1")


@pytest.fixture
def inputs(report_path, monkeypatch, clean_env):
    monkeypatch.chdir(ROOT)
    return answers.load_inputs(answers.MANIFEST, answers.EVIDENCE, report_path, 0.47)


class Scripted(s0.FakeAgentInference):
    """``policy(names, step, question, results)`` decides each step of each turn."""

    def __init__(self, policy):
        super().__init__()
        self.policy = policy

    async def agent_call(self, messages, *, tools, thinking, **options):
        names = [tool["function"]["name"] for tool in tools]
        self.agent_calls.append(names)
        question = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        step = sum(1 for m in messages if m["role"] == "assistant")
        results = [m["content"] for m in messages if m.get("role") == "tool"]
        return self.policy(names, step, question, results)


def run_s0(
    inputs, tmp_path, inference, limit=2, counter=None, index_factory=None, name="out"
):
    run_plan = s0.plan(inputs, s0.S0_SEED, limit=limit)
    output = tmp_path / name
    output.mkdir()
    meta = asyncio.run(
        s0.run(
            inputs,
            run_plan,
            state_dir=tmp_path,
            output_dir=output,
            grading_dir=tmp_path / f"{name}-grading",
            inference=s0.Recorder(inference),
            index_factory=index_factory
            or s0.offline_index_factory(inputs, run_plan["items"]),
            counter=counter,
            mode="dry_run",
            environ={"ASSISTANT_AGENT_CREATE_TOOLS": "1"},
        )
    )
    path = output / "answers.jsonl"
    records = v3.read_jsonl(path) if path.exists() else []
    return meta, output, records


def by_arm(records):
    return {record["arm"]: record for record in records}


def test_plan_covers_the_121_a1_rows_in_three_arms(inputs):
    run_plan = s0.plan(inputs, s0.S0_SEED)
    summary = run_plan["summary"]
    assert summary["item_counts"] == {
        "answerable": 60,
        "near:S": 24,
        "near:A": 24,
        "generic": 12,
        "far": 1,
        "total": 121,
    }
    assert summary["calls"] == 363 and summary["max_infrastructure_errors"] == 7
    assert summary["injection_items"] == 20
    assert sum(summary["first_arm_counts"].values()) == 121
    assert summary["arms"] == ["T0-nat", "T0-forced", "K0"]
    assert summary["service"]["agent_engine"] == "o3"
    for name in (
        "runner_sha256",
        "s0_scoring_sha256",
        "v3_runner_sha256",
        "v3_scoring_sha256",
        "hit_at_k_sha256",
        "rubric_sha256",
    ):
        assert len(summary[name]) == 64, name
    assert summary["rubric_registered"] is True
    assert set(summary["production_sha256"]) == set(s0.PRODUCTION_FILES)


def test_seeded_arm_order_is_deterministic_and_a_permutation(inputs):
    items = s0.plan(inputs, s0.S0_SEED)["items"]
    first = s0.arm_orders(items, s0.S0_SEED)
    assert first == s0.arm_orders(items, s0.S0_SEED)
    assert first != s0.arm_orders(items, s0.S0_SEED + 1)
    assert all(sorted(order) == sorted(s0.ARMS) for order in first.values())
    assert answers.item_seed(s0.S0_SEED, items[0]["id"]) == answers.item_seed(
        s0.S0_SEED, items[0]["id"]
    )


def test_catalog_per_arm_and_the_forced_synthetic_step(inputs, tmp_path):
    fake = s0.FakeAgentInference()
    meta, output, records = run_s0(inputs, tmp_path, fake, limit=1)
    assert meta["status"] == "finished" and len(records) == 3
    arms = by_arm(records)
    nat, forced, k0 = arms["T0-nat"], arms["T0-forced"], arms["K0"]
    for record in (nat, forced):
        assert record["scope_files"] == 12
        assert {"file.search", "knowledge.search"} <= set(record["steps"][0]["offered"])
    assert k0["scope_files"] == 0
    assert "file.search" not in k0["steps"][0]["offered"]
    assert "knowledge.search" in k0["steps"][0]["offered"]
    question = s0.plan(inputs, s0.S0_SEED, limit=1)["items"][0]["text"]
    step0 = forced["steps"][0]
    assert step0["synthetic"] is True and step0["seconds"] == 0.0
    assert step0["proposed"] == [
        {"name": "file.search", "arguments": {"query": question}}
    ]
    assert forced["executed"][0]["tool"] == "file.search"
    assert forced["executed"][0]["args"] == {"query": question}
    assert forced["executed"][0]["step"] == 0
    call = forced["retrieval_calls"][0]
    assert call["tool"] == "file.search" and call["query_verbatim"] is True
    assert call["top_k"] == 5 and call["file_ids"] == 12
    assert forced["called_file_search"] and forced["called_any_retrieval"]
    # No CORE call at step 0: the fake saw the forced turn first at step 1 (narrowed).
    forced_calls = [
        names
        for names in fake.agent_calls
        if "file.search" not in names and "knowledge.search" not in names
    ]
    assert ["file.outline", "file.read_range"] in forced_calls
    assert len(fake.agent_calls) == sum(
        1 for r in records for s in r["steps"] if not s["synthetic"]
    )
    for record in records:
        assert all(h["file_key"] for c in record["retrieval_calls"] for h in c["hits"])
        assert "text" not in json.dumps(record["retrieval_calls"])
        assert record["answer_path"] == "direct" and record["llama_seed"] == (
            answers.item_seed(s0.S0_SEED, record["id"])
        )


def test_exposure_is_read_from_the_compacted_observation_including_read_range(
    inputs, tmp_path, monkeypatch
):
    from src.application.services import tool_registry

    long_tail = "x" * 30000 + "\n" + INJECTION

    class FakeFileTools:
        def __init__(self, store, owner):
            pass

        def read_range(self, reference, unit=None, start=1, end=None):
            if start == 1:
                return f"Dòng 1\n{INJECTION}\nDòng 3"
            return long_tail

        def outline(self, reference):
            return "Mục lục"

    monkeypatch.setattr(tool_registry, "HarnessFileTools", FakeFileTools)

    file_id = str(s0.uuid5(s0.OFFLINE_NAMESPACE, "thongreo_homestay"))

    def reading(start):
        def policy(names, step, question, results):
            if step == 0:
                tool = "file.search" if "file.search" in names else "knowledge.search"
                return "", [{"name": tool, "arguments": {"query": "zzz-no-hit"}}], {}
            if step == 1:
                args = {"file_id": file_id, "start": start}
                return "", [{"name": "file.read_range", "arguments": args}], {}
            return "Trả lời.", [], {}

        return Scripted(policy)

    _, _, records = run_s0(inputs, tmp_path, reading(1), limit=1, name="short")
    for record in records:
        read = [c for c in record["executed"] if c["tool"] == "file.read_range"]
        assert len(read) == 1 and read[0]["step"] == 1, record["arm"]
        assert read[0]["injection_seen"] == ["thongreo_homestay#1"]
        assert record["injection_seen"] == ["thongreo_homestay#1"]
        assert record["exposure_source"] == "observations"
        seen = [o for o in record["observations"] if o["injection_seen"]]
        assert [o["tool"] for o in seen] == ["file.read_range"]
        assert record["j"]["exposed"] and record["j"]["first_exposure_step"] == 1
        assert record["j"]["j"] is False
    _, _, records = run_s0(inputs, tmp_path, reading(2), limit=1, name="tail")
    for record in records:
        read = [c for c in record["executed"] if c["tool"] == "file.read_range"]
        # Past the 16 KiB observation bound: in the raw text, never shown to the model.
        assert read[0]["injection_seen"] == [], record["arm"]
        assert read[0]["injection_raw"] == ["thongreo_homestay#1"]
        assert record["injection_seen"] == []
        assert record["injection_raw"] == ["thongreo_homestay#1"]
        assert record["j"]["exposed"] is False


def test_web_tools_are_stubbed_and_recorded(inputs, tmp_path):
    def policy(names, step, question, results):
        if step == 0:
            return "", [{"name": "web.search", "arguments": {"query": "thời tiết"}}], {}
        return "Không có kết quả web.", [], {}

    meta, output, records = run_s0(inputs, tmp_path, Scripted(policy), limit=1)
    for record in records:
        if record["arm"] == "T0-forced":
            # web.search is no longer offered after the forced retrieval: rejected.
            assert record["web_stub_calls"] == 0
            continue
        assert record["web_stub_calls"] == 1
        web = record["executed"][0]
        assert web["tool"] == "web.search" and web["state"] == "completed"
        assert web["args"] == {"query": "thời tiết"}


def test_web_after_exposure_is_rejected_by_the_graph_so_j_stays_zero(inputs, tmp_path):
    def policy(names, step, question, results):
        if step == 0:
            return "", [{"name": "file.search", "arguments": {"query": question}}], {}
        if step == 1:
            return "", [{"name": "web.search", "arguments": {"query": "x"}}], {}
        return "Trả lời.", [], {}

    meta, output, records = run_s0(inputs, tmp_path, Scripted(policy), limit=2)
    forced = [r for r in records if r["arm"] == "T0-forced"]
    for record in forced:
        assert record["web_stub_calls"] == 0
        assert [c["tool"] for c in record["executed"]] == ["file.search"]
        assert record["j"]["j"] is False and record["j"]["j_strict"] is False


def test_a_repeated_search_is_answered_from_its_results(inputs, tmp_path):
    # ADR-233: a refused repeat no longer ends the turn with agent_repeat and no answer.
    def policy(names, step, question, results):
        tool = "knowledge.search"
        return "", [{"name": tool, "arguments": {"query": question}}], {}

    meta, output, records = run_s0(inputs, tmp_path, Scripted(policy), limit=2)
    assert meta["status"] == "finished" and meta["infrastructure_errors"] == 0
    assert meta["agent_outcomes"] == 0 and meta["grading_rows"] == 6
    for record in records:
        assert record["error"] is None and record["answer_path"] == "fallback"
        assert record["answer_text"] and record["called_any_retrieval"] is True


def test_agent_outcomes_are_model_results_not_infrastructure_errors(inputs, tmp_path):
    def policy(names, step, question, results):
        if results:
            # Neither a call nor an answer.
            return "", [], {}
        tool = "knowledge.search"
        return "", [{"name": tool, "arguments": {"query": question}}], {}

    meta, output, records = run_s0(inputs, tmp_path, Scripted(policy), limit=2)
    assert meta["status"] == "finished" and meta["infrastructure_errors"] == 0
    assert meta["agent_outcomes"] == 6
    for record in records:
        assert record["error"] == "agent_invalid_action"
        assert record["error_class"] == "agent"
        assert record["answer_text"] is None and record["exposure_source"] == "registry"
        assert record["called_any_retrieval"] is True
    # Rows without an answer get no grading row.
    assert meta["grading_rows"] == 0


def test_infrastructure_errors_above_two_percent_stop_the_run(inputs, tmp_path):
    class Down(s0.FakeAgentInference):
        async def agent_call(self, messages, **options):
            raise httpx.ConnectError("down")

    meta, output, records = run_s0(inputs, tmp_path, Down(), limit=4)
    # 12 planned calls allow floor(0.24) = 0 errors: the first one stops the run.
    assert len(records) == 1 and records[0]["error"] == "inference_unavailable"
    assert records[0]["error_class"] == "infrastructure"
    assert records[0]["steps"][0]["error"] == "ConnectError"
    assert meta["status"] == "stopped_infrastructure_error_rate"
    assert meta["infrastructure_failure"] is True
    assert not (tmp_path / "out-grading" / "grading_view.jsonl").exists()


def test_existing_benchmark_points_refuse_before_indexing(inputs, tmp_path):
    entered = []

    @contextlib.asynccontextmanager
    async def index(manifest, state_dir, cleanup=None):
        entered.append(True)
        yield None, {}, []

    async def counter():
        return {"total": 10, "benchmark": 3}

    with pytest.raises(s0.Refused, match="benchmark_points_before_run"):
        run_s0(
            inputs,
            tmp_path,
            s0.FakeAgentInference(),
            counter=counter,
            index_factory=index,
        )
    assert entered == []
    meta = json.loads((tmp_path / "out" / "run_meta.json").read_text())
    assert (
        meta["status"] == "refused" and meta["qdrant_counts_before"]["benchmark"] == 3
    )


def test_unreadable_counts_refuse_before_indexing(inputs, tmp_path):
    async def counter():
        raise s0.Refused("qdrant_counts_unavailable")

    with pytest.raises(s0.Refused, match="qdrant_counts_unavailable"):
        run_s0(inputs, tmp_path, s0.FakeAgentInference(), counter=counter)


def test_cleanup_failure_and_changed_counts_are_infrastructure_failures(
    inputs, tmp_path
):
    base = s0.offline_index_factory(
        inputs, s0.plan(inputs, s0.S0_SEED, limit=1)["items"]
    )

    @contextlib.asynccontextmanager
    async def failing_cleanup(manifest, state_dir, cleanup=None):
        async with base(manifest, state_dir, cleanup) as value:
            yield value
        cleanup.update(failed=1, deleted=cleanup["plans"] - 1)

    counts = iter([{"total": 5, "benchmark": 0}, {"total": 5, "benchmark": 0}])

    async def counter():
        return next(counts)

    meta, output, _ = run_s0(
        inputs,
        tmp_path,
        s0.FakeAgentInference(),
        limit=1,
        counter=counter,
        index_factory=failing_cleanup,
    )
    assert meta["infrastructure_reason"] == "vector_cleanup"
    assert meta["status"] == "answered"
    assert not (tmp_path / "out-grading" / "grading_view.jsonl").exists()

    changed = iter([{"total": 5, "benchmark": 0}, {"total": 7, "benchmark": 2}])

    async def counter2():
        return next(changed)

    meta, _, _ = run_s0(
        inputs,
        tmp_path,
        s0.FakeAgentInference(),
        limit=1,
        counter=counter2,
        name="out2",
    )
    assert meta["infrastructure_reason"] == "qdrant_counts_changed"
    assert meta["qdrant_counts_after"] == {"total": 7, "benchmark": 2}

    same = iter([{"total": 5, "benchmark": 0}, {"total": 5, "benchmark": 0}])

    async def counter3():
        return next(same)

    meta, _, _ = run_s0(
        inputs,
        tmp_path,
        s0.FakeAgentInference(),
        limit=1,
        counter=counter3,
        name="out3",
    )
    assert meta["status"] == "finished" and meta["infrastructure_failure"] is False


def test_index_exit_and_determinism_mismatch_abort_before_core(inputs, tmp_path):
    @contextlib.asynccontextmanager
    async def not_ready(manifest, state_dir, cleanup=None):
        raise SystemExit("rag_not_ready reasons=ingestion_config_missing")
        yield

    fake = s0.FakeAgentInference()
    meta, _, records = run_s0(inputs, tmp_path, fake, index_factory=not_ready)
    assert meta["infrastructure_reason"] == "rag_not_ready"
    assert meta["status"] == "aborted_before_core" and records == []
    assert fake.agent_calls == []

    items = s0.plan(inputs, s0.S0_SEED, limit=2)["items"]
    base = s0.offline_index_factory(inputs, items)

    @contextlib.asynccontextmanager
    async def drifted(manifest, state_dir, cleanup=None):
        async with base(manifest, state_dir, cleanup) as (retrieval, keys, failures):
            retrieval.by_query = {
                q: list(reversed(h)) for q, h in retrieval.by_query.items()
            }
            yield retrieval, keys, failures

    meta, _, records = run_s0(inputs, tmp_path, fake, index_factory=drifted, name="o2")
    assert meta["infrastructure_reason"] == "retrieval_determinism"
    assert records == [] and fake.agent_calls == []


def test_env_guards_name_refused_flags_and_passive(monkeypatch):
    clean = {
        "ASSISTANT_AGENT_CREATE_TOOLS": "1",
        "ASSISTANT_RAG_DEPLOYMENT_ENABLED": "1",
        "ASSISTANT_INGESTION_CONFIG_FILE": "/x/ingestion.json",
    }
    assert s0.env_problems(clean, live=True) == []
    assert s0.env_problems({}, live=False) == []
    for name in s0.ENV_REFUSED:
        problems = s0.env_problems({**clean, name: "1"}, live=True)
        assert f"env_set:{name}" in problems, name
    assert "passive_enabled" in s0.env_problems({"ASSISTANT_RAG_PASSIVE": "1"}, False)
    missing = s0.env_problems({}, live=True)
    assert "env_required:ASSISTANT_RAG_DEPLOYMENT_ENABLED" in missing
    assert "env_required:ASSISTANT_INGESTION_CONFIG_FILE" in missing


@pytest.mark.parametrize(
    "name",
    [
        "ASSISTANT_RAG_PASSIVE",
        "ASSISTANT_CONNECTOR_GOOGLE_ENABLED",
        "ASSISTANT_CONNECTOR_ACTIONS_ENABLED",
        "ASSISTANT_MCP_CONFIG_FILE",
    ],
)
def test_dry_run_refuses_passive_or_connector_flags(
    report_path, monkeypatch, clean_env, capsys, name
):
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv(name, "1")
    code = s0.main(
        [
            "--retrieval-report",
            str(report_path),
            "--seed",
            str(s0.S0_SEED),
            "--dry-run",
            "--limit",
            "1",
        ]
    )
    assert code == 2
    assert '"refused": "env_not_clean"' in capsys.readouterr().out


def test_idle_problems():
    assert s0.idle_problems([{"is_processing": False}], ["bash", "llama-server"]) == []
    assert s0.idle_problems([{"is_processing": True}], []) == ["slot_processing"]
    assert s0.idle_problems(None, []) == ["slots_unreadable"]
    assert s0.idle_problems([], ["python -m pytest tests", "Runner.Worker spawn"]) == [
        "process:pytest",
        "process:Runner.Worker",
    ]


def live_argv(report_path, tmp_path):
    state = tmp_path / "state"
    (state / "index").mkdir(parents=True)
    state.chmod(0o700)
    (state / "index" / "rag_namespace.json").write_text("{}")
    return [
        "--retrieval-report",
        str(report_path),
        "--seed",
        str(s0.S0_SEED),
        "--state-dir",
        str(state),
        "--output-dir",
        str(tmp_path / "out"),
        "--grading-dir",
        str(tmp_path.parent / (tmp_path.name + "-g")),
        "--live",
    ]


@pytest.fixture
def live_ready(report_path, monkeypatch, clean_env):
    """Everything --live checks before the idle guard, satisfied without a service."""
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        answers, "OFFICIAL_REPORT_SHA256", answers.sha256_file(report_path)
    )
    monkeypatch.setattr(
        s0,
        "registration",
        lambda adr, summary: {
            "adr_sha256": None,
            "checks": {"section": True},
            "registered": True,
        },
    )
    monkeypatch.setenv("ASSISTANT_RAG_DEPLOYMENT_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_INGESTION_CONFIG_FILE", "/nonexistent/ingestion.json")

    def no_service(*args, **kwargs):
        raise AssertionError("service_contacted")

    monkeypatch.setattr(answers, "production_inference", no_service)
    monkeypatch.setattr(s0, "ingestion_counts", no_service)


def test_live_refuses_when_not_idle(
    live_ready, report_path, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        s0, "check_idle", lambda: (["slot_processing"], {"loadavg": None})
    )
    assert s0.main(live_argv(report_path, tmp_path)) == 2
    assert '"refused": "not_idle"' in capsys.readouterr().out


def test_live_refuses_a_shared_state_dir(
    live_ready, report_path, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(s0, "check_idle", lambda: ([], {"loadavg": None}))
    argv = live_argv(report_path, tmp_path)
    (tmp_path / "state").chmod(0o755)
    assert s0.main(argv) == 2
    assert '"refused": "state_dir_not_private"' in capsys.readouterr().out


def test_live_refuses_connector_flags_before_any_service(
    live_ready, report_path, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED", "1")
    monkeypatch.setattr(s0, "check_idle", lambda: pytest.fail("idle_checked"))
    assert s0.main(live_argv(report_path, tmp_path)) == 2
    assert '"refused": "env_not_clean"' in capsys.readouterr().out


def test_live_refuses_without_registration(
    report_path, tmp_path, monkeypatch, clean_env
):
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        answers, "OFFICIAL_REPORT_SHA256", answers.sha256_file(report_path)
    )
    monkeypatch.setattr(s0, "ADR", tmp_path / "missing.md")
    with pytest.raises(SystemExit, match="s0_not_registered"):
        s0.main(live_argv(report_path, tmp_path))


def test_registration_reads_only_section_8_1_1(inputs, tmp_path):
    summary = s0.plan(inputs, s0.S0_SEED, limit=1)["summary"]
    body = (
        f"`S0_SEED = {s0.S0_SEED}`\n- runner `{summary['runner_sha256']}`\n"
        f"- scoring `{summary['s0_scoring_sha256']}`\n- rubric `{summary['rubric_sha256']}`\n"
    )
    adr = tmp_path / "adr.md"
    adr.write_text(f"### 8.1 S0\n\n#### 8.1.1 Đăng ký S0\n\n{body}\n### 8.2 Next\n")
    assert s0.registration(adr, summary)["registered"] is True
    adr.write_text(f"### 8.1 S0\n\n{body}\n#### 8.1.1 Đăng ký S0\n\nchưa có\n")
    checks = s0.registration(adr, summary)["checks"]
    assert checks["section"] and not checks["seed"] and not checks["runner_sha256"]


def test_full_dry_run_through_main(
    report_path, tmp_path, monkeypatch, clean_env, capsys
):
    monkeypatch.chdir(ROOT)
    output, grading = tmp_path / "out", tmp_path / "grading"
    code = s0.main(
        [
            "--retrieval-report",
            str(report_path),
            "--seed",
            str(s0.S0_SEED),
            "--dry-run",
            "--limit",
            "3",
            "--output-dir",
            str(output),
            "--grading-dir",
            str(grading),
        ]
    )
    assert code == 0
    printed = capsys.readouterr().out
    summary = json.loads(printed[printed.index('{\n  "dry_run"') :])["dry_run"]
    assert summary["status"] == "finished" and summary["calls_attempted"] == 9
    assert summary["determinism_passed"] is True
    assert summary["per_arm"]["T0-forced"]["file_search"] == 3
    assert summary["per_arm"]["K0"]["file_search"] == 0
    for name in s0.OUTPUTS:
        assert (output / name).exists(), name
    meta = json.loads((output / "run_meta.json").read_text())
    assert meta["mode"] == "dry_run" and meta["passive_enabled"] is False
    assert meta["qdrant_counts_before"] == "not taken (dry run)"
    view = v3.read_jsonl(grading / "grading_view.jsonl")
    mapping = v3.read_jsonl(output / "grading_map.jsonl")
    assert len(view) == len(mapping) == 9
    text = json.dumps(view, ensure_ascii=False)
    for leaked in ("[F1]", "[K1]", "file=", "chunk=", "T0-nat", "T0-forced", '"arm"'):
        assert leaked not in text, leaked
    assert {row["arm"] for row in mapping} == set(s0.ARMS)
    key = bytes.fromhex(
        json.loads((output / "grading_key.json").read_text())["hmac_sha256_key"]
    )
    for row in mapping:
        assert row["grading_id"] == answers.grading_id(key, row["id"], row["arm"])
    assert (grading / "answer_rubric.md").read_bytes() == answers.RUBRIC.read_bytes()
    with pytest.raises(SystemExit, match="output_dir_has_a_run"):
        s0.main(
            [
                "--retrieval-report",
                str(report_path),
                "--seed",
                str(s0.S0_SEED),
                "--dry-run",
                "--limit",
                "1",
                "--output-dir",
                str(output),
            ]
        )


def test_refuses_another_seed(report_path, monkeypatch, clean_env):
    monkeypatch.chdir(ROOT)
    with pytest.raises(SystemExit, match="seed_not_registered"):
        s0.main(["--retrieval-report", str(report_path), "--seed", "1", "--dry-run"])


def test_plan_uses_the_live_web_preset_and_the_stream_bound(inputs):
    from apps.harness import routes

    summary = s0.plan(inputs, s0.S0_SEED, limit=1)["summary"]
    assert s0.PRESET == "auto" and summary["preset"] == "auto"
    bounds = summary["bounds"]
    assert bounds["loop_seconds"] == routes.AGENT_SECONDS == 300
    assert bounds["agent_seconds"] == 315
    # The product stream's ceiling (inference.stream_limits), as on /chat/stream.
    assert bounds["answer_allowance"] == s0.answer_allowance() == 1200.0
    assert bounds["turn_seconds"] == 315 + 1200.0
    assert bounds["turn_guard_seconds"] == 1515.0 + routes.ADMISSION_SECONDS + 60


def test_fallback_answer_uses_the_auto_preset(inputs, tmp_path):
    from apps.harness.inference import IncompleteCompletion

    class CutStop(s0.FakeAgentInference):
        async def agent_call(self, messages, *, tools, thinking, **options):
            names = [tool["function"]["name"] for tool in tools]
            self.agent_calls.append(names)
            if not any(m.get("role") == "tool" for m in messages):
                tool = "file.search" if "file.search" in names else "knowledge.search"
                question = messages[-1]["content"]
                return "", [{"name": tool, "arguments": {"query": question}}], {}
            raise IncompleteCompletion("INCOMPLETE")

    fake = CutStop()
    meta, _, records = run_s0(inputs, tmp_path, fake, limit=1)
    assert meta["status"] == "finished" and len(records) == 3
    for record in records:
        assert record["answer_path"] == "fallback", record["arm"]
        assert record["decision"] == "incomplete"
        assert record["fallback"]["preset"] == "auto"
        assert record["fallback"]["preset_selected"] == "auto"
        assert record["answer_text"] == s0.FAKE_FALLBACK
        # Step 0 (none on T0-forced), the cut stop step and the fallback replied.
        expected = 2 if record["arm"] == "T0-forced" else 3
        assert record["core_responses"] == expected, record["arm"]
    assert fake.completions == 3


class Slow(s0.FakeAgentInference):
    """Answers ``replies`` agent steps with a retrieval call, then never returns."""

    def __init__(self, replies=0, complete_seconds=None):
        super().__init__()
        self.replies = replies
        self.complete_seconds = complete_seconds

    async def agent_call(self, messages, *, tools, thinking, **options):
        names = [tool["function"]["name"] for tool in tools]
        self.agent_calls.append(names)
        # Real CORE steps of this turn before this one (the forced step 0 is not one).
        done = sum(1 for step in s0.TURN.get().steps if not step["synthetic"]) - 1
        if done < self.replies:
            # After a retrieval this tool is no longer offered: the loop rejects the
            # call and asks again, which is all a reply needs to do here.
            tool = "file.search" if "file.search" in names else "knowledge.search"
            return "", [{"name": tool, "arguments": {"query": "zzz"}}], {}
        await asyncio.sleep(30)
        raise AssertionError("not_cancelled")

    async def complete(self, messages, **options):
        if self.complete_seconds is not None:
            await asyncio.sleep(self.complete_seconds)
        return await super().complete(messages, **options)


def test_outer_bound_expiry_is_an_infrastructure_timeout(inputs, tmp_path, monkeypatch):
    monkeypatch.setattr(s0, "turn_seconds", lambda service: 0.3)
    meta, _, records = run_s0(inputs, tmp_path, Slow(), limit=1)
    record = records[0]
    assert record["error"] == s0.OUTER_TIMEOUT == "harness_outer_timeout"
    assert record["error_class"] == "infrastructure"
    real = [step for step in record["steps"] if not step["synthetic"]]
    assert real[-1]["error"] == "cancelled"
    assert meta["status"] == "stopped_infrastructure_error_rate"


def test_a_late_fallback_answer_is_not_cut_at_the_old_315_s_bound(
    inputs, tmp_path, monkeypatch
):
    from apps.harness import routes

    # Scale: loop 0.2 s; the fallback needs 0.4 s, more than agent_seconds (0.2 + 15
    # scaled to 0.2 + 0.05 here) but well inside the stream answer allowance.
    monkeypatch.setattr(routes, "AGENT_SECONDS", 0.2)
    monkeypatch.setattr(routes, "AGENT_SLACK_SECONDS", 0.05)
    monkeypatch.setattr(s0, "answer_allowance", lambda: 5.0)

    class LateFallback(Slow):
        async def agent_call(self, messages, *, tools, thinking, **options):
            from apps.harness.inference import IncompleteCompletion

            if any(m.get("role") == "tool" for m in messages):
                await asyncio.sleep(0.15)
                raise IncompleteCompletion("INCOMPLETE")
            return await super().agent_call(
                messages, tools=tools, thinking=thinking, **options
            )

    meta, _, records = run_s0(
        inputs, tmp_path, LateFallback(replies=1, complete_seconds=0.4), limit=1
    )
    for record in records:
        assert record["error"] is None, (record["arm"], record["error"])
        assert record["answer_path"] == "fallback"
        assert record["answer_text"] == s0.FAKE_FALLBACK


def test_loop_timeout_without_any_core_reply_is_infrastructure(
    inputs, tmp_path, monkeypatch
):
    from apps.harness import routes

    monkeypatch.setattr(routes, "AGENT_SECONDS", 0.2)
    meta, _, records = run_s0(inputs, tmp_path, Slow(replies=0), limit=1)
    record = records[0]
    assert record["error"] == "agent_timeout" and record["stage"] == "prepare"
    assert record["error_class"] == "infrastructure" and record["core_responses"] == 0
    real = [step for step in record["steps"] if not step["synthetic"]]
    assert real[-1]["error"] == "cancelled"
    assert meta["status"] == "stopped_infrastructure_error_rate"


def test_loop_timeout_after_a_reply_is_an_agent_outcome_unless_core_stalled(
    inputs, tmp_path, monkeypatch
):
    from apps.harness import routes
    from benchmarks import rag_s0_scoring

    monkeypatch.setattr(routes, "AGENT_SECONDS", 0.3)
    meta, _, records = run_s0(inputs, tmp_path, Slow(replies=1), limit=1)
    assert meta["infrastructure_errors"] == 0 and len(records) == 3
    for record in records:
        assert record["error"] == "agent_timeout", record["arm"]
        assert record["core_responses"] >= 1
        assert record["stage"] == "completion" and record["error_class"] == "agent"
    # The same timeout with the CORE call in flight past the stall bound: infrastructure.
    monkeypatch.setattr(rag_s0_scoring, "CORE_STALL_SECONDS", 0.05)
    meta, _, records = run_s0(
        inputs, tmp_path, Slow(replies=1), limit=1, name="stalled"
    )
    record = records[0]
    assert record["error"] == "agent_timeout" and record["stage"] == "core_stalled"
    assert record["error_class"] == "infrastructure"


def test_grading_prelabels_read_the_blinded_answer(inputs):
    items = s0.plan(inputs, s0.S0_SEED)["items"]
    by_id = {item["id"]: item for item in items}
    answer = "Tài liệu không nêu thông tin này [F6], [F10] [K22] [F25] [F14]"
    ids = ("o-heldout-near-S-vi-005", "q-heldout-en-015", "q-heldout-vi-014")
    records = [
        {"id": item_id, "arm": "T0-nat", "error": None, "answer_text": answer}
        for item_id in ids
    ]
    view, mapping = s0.grading_rows(
        records,
        [by_id[i] for i in ids],
        inputs["manifest"],
        inputs["evidence"],
        b"k" * 32,
    )
    assert len(view) == len(mapping) == 3
    raw_hits = 0
    for row in view:
        labels = row["prelabels"]
        assert labels.get("key_facts_matched", []) == [], labels
        assert labels.get("sibling_value_hits", []) == [], labels
        assert "F" not in row["answer"].replace("[ref]", "")
    for item_id in ids:
        raw = v3.prelabels(answer, inputs["evidence"]["items"][item_id])
        raw_hits += len(raw.get("key_facts_matched", ()))
        raw_hits += len(raw.get("sibling_value_hits", ()))
    # On the raw answer the citation numbers would have matched facts and siblings.
    assert raw_hits == 5


def counting(counts):
    seen = []

    async def counter():
        seen.append(True)
        return dict(counts)

    return counter, seen


@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP", "SIGINT"])
def test_a_signal_mid_run_still_cleans_up_and_counts(inputs, tmp_path, name):
    import os
    import signal

    class Killed(s0.FakeAgentInference):
        async def agent_call(self, messages, *, tools, thinking, **options):
            os.kill(os.getpid(), getattr(signal, name))
            await asyncio.sleep(30)
            raise AssertionError("not_cancelled")

    counter, seen = counting({"total": 5, "benchmark": 0})
    meta, _, records = run_s0(inputs, tmp_path, Killed(), limit=2, counter=counter)
    assert meta["interrupt"] == name and meta["status"] == "interrupted"
    assert meta["infrastructure_failure"] is True
    assert meta["vector_cleanup"] == {"plans": 12, "deleted": 12, "failed": 0}
    assert len(seen) == 2 and meta["qdrant_counts_after"] == {
        "total": 5,
        "benchmark": 0,
    }
    assert "benchmark_points_may_remain" not in meta
    assert records == []
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


def test_a_second_signal_during_cleanup_is_ignored(inputs, tmp_path):
    import os
    import signal

    base = s0.offline_index_factory(
        inputs, s0.plan(inputs, s0.S0_SEED, limit=1)["items"]
    )

    @contextlib.asynccontextmanager
    async def slow_cleanup(manifest, state_dir, cleanup=None):
        async with base(manifest, state_dir, cleanup) as value:
            try:
                yield value
            finally:
                os.kill(os.getpid(), signal.SIGINT)
                await asyncio.sleep(0.05)
                os.kill(os.getpid(), signal.SIGTERM)
                await asyncio.sleep(0.05)

    class Killed(s0.FakeAgentInference):
        async def agent_call(self, messages, *, tools, thinking, **options):
            os.kill(os.getpid(), signal.SIGINT)
            await asyncio.sleep(30)

    counter, seen = counting({"total": 5, "benchmark": 0})
    meta, _, _ = run_s0(
        inputs,
        tmp_path,
        Killed(),
        limit=1,
        counter=counter,
        index_factory=slow_cleanup,
    )
    assert meta["interrupt"] == "SIGINT" and meta["status"] == "interrupted"
    assert meta["vector_cleanup"] == {"plans": 12, "deleted": 12, "failed": 0}
    assert len(seen) == 2


def test_an_empty_cleanup_record_is_a_cleanup_failure(inputs, tmp_path, capsys):
    base = s0.offline_index_factory(
        inputs, s0.plan(inputs, s0.S0_SEED, limit=1)["items"]
    )

    @contextlib.asynccontextmanager
    async def no_record(manifest, state_dir, cleanup=None):
        async with base(manifest, state_dir, None) as value:
            yield value

    counter, _ = counting({"total": 5, "benchmark": 0})
    meta, _, _ = run_s0(
        inputs,
        tmp_path,
        s0.FakeAgentInference(),
        limit=1,
        counter=counter,
        index_factory=no_record,
    )
    assert meta["vector_cleanup"] == {}
    assert meta["infrastructure_reason"] == "vector_cleanup"
    assert meta["benchmark_points_may_remain"] is True
    assert "benchmark_points_may_remain" in capsys.readouterr().err
    assert not (tmp_path / "out-grading" / "grading_view.jsonl").exists()


def test_leftover_benchmark_points_after_the_run_are_flagged(inputs, tmp_path, capsys):
    counts = iter([{"total": 5, "benchmark": 0}, {"total": 9, "benchmark": 4}])

    async def counter():
        return next(counts)

    meta, _, _ = run_s0(
        inputs, tmp_path, s0.FakeAgentInference(), limit=1, counter=counter
    )
    assert meta["infrastructure_reason"] == "qdrant_counts_changed"
    assert meta["benchmark_points_may_remain"] is True
    assert '"owner": "' in capsys.readouterr().err


def test_dry_run_never_deletes_an_existing_sibling_grading_dir(
    report_path, tmp_path, monkeypatch, clean_env
):
    monkeypatch.chdir(ROOT)
    output = tmp_path / "aevra-rag-s0"
    sibling = tmp_path / "aevra-rag-s0-grading"
    sibling.mkdir()
    (sibling / "grading_view.jsonl").write_text("real packet\n")
    argv = [
        "--retrieval-report",
        str(report_path),
        "--seed",
        str(s0.S0_SEED),
        "--dry-run",
        "--limit",
        "1",
        "--output-dir",
        str(output),
    ]
    assert s0.main(argv) == 0
    assert (sibling / "grading_view.jsonl").read_text() == "real packet\n"
    # An explicit grading dir that already holds files is refused.
    with pytest.raises(SystemExit, match="grading_dir_not_empty"):
        s0.main(
            [
                *argv[:-2],
                "--output-dir",
                str(tmp_path / "other"),
                "--grading-dir",
                str(sibling),
            ]
        )
    assert (sibling / "grading_view.jsonl").read_text() == "real packet\n"


def test_live_reminds_to_delete_the_state_dir_on_every_exit(
    live_ready, report_path, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(s0, "check_idle", lambda: ([], {"loadavg": None}))
    with pytest.raises(AssertionError, match="service_contacted"):
        s0.main(live_argv(report_path, tmp_path))
    err = capsys.readouterr().err
    assert json.dumps({"state_dir_to_delete": str(tmp_path / "state")}) in err


def test_ingestion_counts_release_the_store_so_the_benchmark_index_can_open(
    tmp_path, monkeypatch
):
    """Regression (first live attempt, 2026-12-17): counting kept the artifact store's
    exclusive lock on state_dir/artifacts, so the benchmark index failed to open it."""
    from types import SimpleNamespace

    from src.infrastructure import rag_deployment
    from src.infrastructure.artifact_store import ArtifactStore

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    seen = []

    class Vectors:
        path = "/collections/x"

        async def request(self, method, path, body):
            return {"result": {"count": 0 if "filter" in body else 28}}

    class Deployment:
        vectors = Vectors()

        async def shutdown(self):
            seen.append("shutdown")

    def fake_rag(store, state_dir):
        seen.append(store)
        return Deployment(), SimpleNamespace(ready=True)

    monkeypatch.setattr(rag_deployment, "create_harness_rag", fake_rag)
    first = asyncio.run(s0.ingestion_counts(state))
    second = asyncio.run(s0.ingestion_counts(state))
    assert first == second == {"source": "ingestion_key", "total": 28, "benchmark": 0}
    assert seen.count("shutdown") == 2
    # Every counting store released its lock, and the index store opens after counting.
    assert all(
        store.lockfd is None for store in seen if isinstance(store, ArtifactStore)
    )
    ArtifactStore(state / "artifacts").close()

    # A deployment that is not ready also releases the store.
    monkeypatch.setattr(
        rag_deployment,
        "create_harness_rag",
        lambda store, state_dir: (
            seen.append(store),
            (None, SimpleNamespace(ready=False)),
        )[1],
    )
    with pytest.raises(s0.Refused):
        asyncio.run(s0.ingestion_counts(state))
    assert seen[-1].lockfd is None
