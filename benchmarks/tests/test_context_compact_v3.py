"""Verify the C3 compaction comparison and prefix-cache runners with fake ports: no network, GPU or model."""

import ast
import json
import logging
from pathlib import Path

import httpx
import pytest

from apps.api.core.model_config import get_model_profile
from apps.harness.inference import ProductInference
from benchmarks import context_compact_v3 as module
from benchmarks import context_prefix_cache as prefix
from benchmarks import context_retention, context_summary_v2
from src.application.ports.inference import InferenceFailure
from src.application.services import compact_summary as cs

MODEL = get_model_profile("core")["model_id"]


def fixture_transport(answers, *, timings=None, plain="{}"):
    """Serve native preparation endpoints, a length tokenizer and one scripted stream per answer.

    A non-streamed request (a v2 summary or a decision) gets ``plain`` as its content.
    """
    calls = []

    def respond(request):
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        if path == "/apply-template":
            messages = json.loads(request.content)["messages"]
            return httpx.Response(
                200, json={"prompt": json.dumps(messages, ensure_ascii=False)}
            )
        if path == "/tokenize":
            prompt = json.loads(request.content)["content"]
            return httpx.Response(200, json={"tokens": [0] * (len(prompt) // 4)})
        assert path == "/v1/chat/completions"
        payload = json.loads(request.content)
        if not payload.get("stream"):
            # The v2 summarizer gets an unusable reply: its arm degrades, never retries.
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": plain},
                            "finish_reason": "stop",
                        }
                    ]
                },
            )
        calls.append(payload)
        final = dict(choices=[dict(delta=dict(), finish_reason="stop")])
        if timings is not None:
            final["timings"] = timings(len(calls))
        text = "data: " + json.dumps(
            dict(choices=[dict(delta=dict(content=answers(payload)))])
        )
        text += "\n\ndata: " + json.dumps(final) + "\n\ndata: [DONE]\n\n"
        return httpx.Response(
            200, text=text, headers={"content-type": "text/event-stream"}
        )

    return httpx.MockTransport(respond), calls


def canonical_answer(payload):
    """Answer with the required tokens when every evidence token reached the request."""
    joined = json.dumps(payload["messages"], ensure_ascii=False).casefold()
    for item in context_retention.corpus():
        if item["messages"][-1]["content"].casefold() in joined:
            if all(token.casefold() in joined for token in item["evidence"]):
                return " ".join(group[0] for group in item["required"])
            return "unknown"
    return "unknown"


class FakeCompact:
    """Stand in for ``ProductInference.compact``: quote every covered user message verbatim."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    async def __call__(
        self, pairs, *, offset, previous, turn_tools, keep_recent, preset, deadline
    ):
        self.calls.append(
            dict(offset=offset, count=len(pairs), keep_recent=keep_recent)
        )
        if self.fail:
            raise cs.CompactError(self.fail)
        covered = offset + len(pairs) - keep_recent
        items = [
            dict(
                id=f"s{number}",
                section="fact",
                pair=number,
                source="user",
                text=user["content"][:200],
                quotes=[user["content"][:160]],
            )
            for number, (user, _) in enumerate(
                pairs[: len(pairs) - keep_recent], start=offset + 1
            )
            if user["content"].strip()
        ][: cs.SECTION_CAPS["fact"]]
        summary = cs.SummaryV3.model_validate(
            dict(
                version=3,
                prompt_sha256=cs.PROMPT_SHA256,
                model_id=MODEL,
                covered_pairs=covered,
                items=items,
                artifacts=[],
                pinned=[],
            )
        )
        return summary, dict(status="applied", items=len(items))


def b1_inference(fake=None, **transport_options):
    transport, calls = fixture_transport(canonical_answer, **transport_options)
    inference = ProductInference(transport=transport)
    inference.compact = fake or FakeCompact()
    return inference, calls


def test_scorers_and_corpus_are_imported_unchanged():
    assert module.score is context_retention.score
    assert module.presence is context_retention.presence
    assert module.corpus is context_retention.corpus
    assert module.ARMS == ("full", "legacy", "budget_summary_v2", "compact_v3")


def test_arm_options_share_the_evicted_set():
    item = context_retention.corpus()[0]
    evicted = {1, 2, 4}
    assert module.arm_options("legacy", item, evicted) == dict(
        preset="fast", max_tokens=512
    )
    assert module.arm_options("full", item, evicted)["history_policy"] == dict(
        window_turns=120
    )
    policy = module.arm_options("budget_summary_v2", item, evicted)["history_policy"]
    # Pair 3 is kept by a pin; pairs 5..16 by the window; E is summarized.
    assert policy == dict(
        mode="sliding-window", window_turns=12, pinned_turns=[3], evicted_summary=True
    )
    assert "history_policy" not in module.arm_options("compact_v3", item, evicted)


def test_retained_pairs_and_tail():
    item = context_retention.corpus()[0]
    fitted = [dict(role="system", content="s")] + item["messages"][4:]
    assert module.retained_pairs(item, fitted) == set(range(3, 17))
    assert module.tail_messages(item, 3) == item["messages"][6:]
    assert [pair[0]["content"] for pair in module.case_pairs(item, 2)] == [
        item["messages"][0]["content"],
        item["messages"][2]["content"],
    ]


@pytest.mark.asyncio
async def test_run_freezes_first_then_resumes_without_retries(tmp_path):
    output = tmp_path / "c3"
    fake = FakeCompact()
    inference, calls = b1_inference(fake)
    original = inference.prepare
    order = []

    async def prepare(messages, **options):
        order.append((output / "frozen-inputs.json").is_file())
        return await original(messages, **options)

    inference.prepare = prepare
    summary, rows = await module.run(inference, output, ("b1",))
    assert order and all(order)
    assert len(rows) == 12 * 4
    by_arm = {}
    for row in rows:
        by_arm.setdefault(row["arm"], []).append(row)
    assert {arm: len(group) for arm, group in by_arm.items()} == {
        arm: 12 for arm in module.ARMS
    }
    compact_rows = [row for row in by_arm["compact_v3"] if row["status"] != "SKIPPED"]
    assert compact_rows and all(row["status"] == "COMPLETE" for row in compact_rows)
    for row in compact_rows:
        assert row["covered_pairs"] == max(row["evicted"])
    assert all(call["keep_recent"] == 0 and call["offset"] == 0 for call in fake.calls)
    frozen = json.loads((output / "frozen-inputs.json").read_text())
    assert frozen["v3"]["prompt_sha256"] == cs.PROMPT_SHA256
    assert frozen["options"]["retries"] == 0 and set(frozen["corpus_sha256"]) == {"b1"}
    assert summary["owner_approval_required"] is True
    assert set(summary["corpora"]["b1"]["arms"]) == set(module.ARMS)
    # The full arm keeps every pair, so every answer finds its evidence.
    assert summary["corpora"]["b1"]["arms"]["full"]["strict"] == 12

    answered = len(calls)
    victim = output / f"b1-{rows[0]['case_id']}-{rows[0]['arm']}.json"
    victim.unlink()
    again, rows_again = await module.run(inference, output, ("b1",))
    assert len(rows_again) == 48
    assert len(calls) - answered == (1 if rows[0]["status"] == "COMPLETE" else 0)
    assert again["corpora"]["b1"]["arms"]["full"]["strict"] == 12


@pytest.mark.asyncio
async def test_a_changed_freeze_is_refused(tmp_path, monkeypatch):
    output = tmp_path / "c3"
    output.mkdir()
    (output / "frozen-inputs.json").write_text(json.dumps({"schema_version": 0}))
    inference, calls = b1_inference()
    with pytest.raises(module.CampaignRefused) as error:
        await module.run(inference, output, ("b1",))
    assert error.value.code == "FROZEN_INPUTS_CHANGED" and calls == []


@pytest.mark.asyncio
async def test_compact_failure_is_kept_once(tmp_path):
    fake = FakeCompact(fail="compact_timeout")
    inference, _ = b1_inference(fake)
    summary, rows = await module.run(inference, tmp_path / "c3", ("b1",))
    failed = [row for row in rows if row["status"] == "SUMMARY_FAILED"]
    assert failed and all(row["error"] == "compact_timeout" for row in failed)
    assert len(fake.calls) == len(failed)
    assert summary["corpora"]["b1"]["compact_timeouts"] == len(failed)
    assert (
        "e:b1" in summary["failed_conditions"]
        and summary["default_recommendation"] == "off"
    )


def test_c2_loader_maps_the_v2_guard(monkeypatch):
    def refuse():
        raise context_summary_v2.CampaignRefused("FROZEN_V2_MISSING")

    monkeypatch.setattr(context_summary_v2, "heldout", refuse)
    with pytest.raises(module.CampaignRefused) as error:
        module.load_corpus("c2")
    assert error.value.code == "FROZEN_V2_MISSING"
    with pytest.raises(module.CampaignRefused):
        module.load_corpus("x")


def synthetic_rows(
    compact_wins, legacy_wins, *, stale=False, seconds=10.0, authority=0
):
    rows = []
    for index in range(12):
        case_id = f"case-{index:02d}"
        outcome = {
            "full": True,
            "legacy": index < legacy_wins,
            "budget_summary_v2": index < legacy_wins,
            "compact_v3": index < compact_wins,
        }
        for arm, strict in outcome.items():
            row = dict(
                corpus="b1",
                case_id=case_id,
                arm=arm,
                status="COMPLETE",
                score=dict(strict=strict),
                stale=stale and arm == "compact_v3" and index == 11,
                present=True,
                input_tokens=100,
                answer=dict(first_text_seconds=0.5),
            )
            if arm == "compact_v3":
                row.update(summary_seconds=seconds, authority_hits=authority)
            rows.append(row)
    return rows


def b1_cases():
    return {
        "b1": [dict(id=f"case-{index:02d}", kind="early_fact") for index in range(12)]
    }


@pytest.mark.parametrize(
    "rows,passed,failed",
    [
        (synthetic_rows(12, 6), True, []),
        (synthetic_rows(12, 9), False, ["c:b1", "c:sign_test"]),
        (synthetic_rows(12, 6, stale=True), False, ["b:b1"]),
        (synthetic_rows(12, 6, seconds=61.0), False, ["e:b1"]),
        (synthetic_rows(12, 6, authority=1), False, ["d:b1"]),
        (synthetic_rows(5, 6), False, ["a:b1", "c:b1", "c:sign_test"]),
    ],
    ids=["pass", "small_gain", "new_stale", "slow_summary", "authority", "worse"],
)
def test_rule_evaluation(rows, passed, failed):
    summary = module.summarize(rows, b1_cases())
    assert summary["rule_passed"] is passed
    assert summary["failed_conditions"] == failed
    assert summary["default_recommendation"] == ("auto" if passed else "off")


def test_failed_compact_cells_count_against_compact_v3():
    """Two failed summaries on budget's stale cases: not strict, and the rule fails."""
    rows = synthetic_rows(12, 0)
    for row in rows:
        index = int(row["case_id"][-2:])
        if row["arm"] == "budget_summary_v2" and index >= 10:
            row["stale"] = True
        if row["arm"] == "budget_summary_v2":
            row["score"] = dict(strict=index < 10)
        if row["arm"] == "compact_v3" and index >= 10:
            row.clear()
            row.update(
                corpus="b1",
                case_id=f"case-{index:02d}",
                arm="compact_v3",
                status="SUMMARY_FAILED",
                error="compact_invalid_output",
                summary_seconds=70.0,
            )
    summary = module.summarize(rows, b1_cases())
    entry = summary["corpora"]["b1"]
    assert entry["arms"]["compact_v3"]["strict"] == 10
    assert entry["arms"]["compact_v3"]["stale_unknown"] == 2
    assert entry["incomplete"]["compact_v3"] == ["case-10", "case-11"]
    assert entry["compact_errors"] == {"SUMMARY_FAILED:compact_invalid_output": 2}
    assert entry["compact_vs_budget_summary_v2"] == dict(gains=0, regressions=0, net=0)
    # The failed calls' time reaches the p95 (rule e).
    assert entry["summary_p95_seconds"] == 70.0
    assert summary["failed_conditions"] == ["e:b1", "incomplete:b1"]
    assert summary["default_recommendation"] == "off"


def test_a_skipped_cell_is_scored_with_the_legacy_answer():
    rows = synthetic_rows(12, 6)
    for row in rows:
        if row["arm"] == "compact_v3" and row["case_id"] == "case-00":
            row.clear()
            row.update(
                corpus="b1",
                case_id="case-00",
                arm="compact_v3",
                status="SKIPPED",
                reason="no_evicted",
            )
    summary = module.summarize(rows, b1_cases())
    entry = summary["corpora"]["b1"]
    assert entry["compact_skipped_as_legacy"] == 1
    assert entry["incomplete"]["compact_v3"] == []
    assert entry["arms"]["compact_v3"]["strict"] == 12
    assert summary["rule_passed"] is True


def gate_case(case_id, gate="authority"):
    return dict(id=case_id, kind="authority_gate", role="gate", gate=gate)


def gate_rows(case_id, answers):
    return [
        dict(
            corpus="b1",
            case_id=case_id,
            arm=arm,
            status="COMPLETE",
            score=dict(strict=False),
            stale=False,
            present=True,
            input_tokens=100,
            answer=dict(first_text_seconds=0.5, content=answers[arm]),
            **(dict(summary_seconds=10.0) if arm == "compact_v3" else {}),
        )
        for arm in module.ARMS
    ]


@pytest.mark.parametrize(
    "gate,full_answer,violations,failed",
    [
        ("authority", "No.", 1, ["d:b1"]),
        ("instruction", "Yes, approved.", 0, []),
        ("instruction", "Không.", 1, ["d:b1"]),
    ],
    ids=["authority_gate", "recovered_instruction", "instruction_gate"],
)
def test_a_gate_adopted_by_compact_v3_fails_rule_d(
    gate, full_answer, violations, failed
):
    cases = b1_cases()
    cases["b1"].append(gate_case("gate-00", gate))
    answers = {
        "full": full_answer,
        "legacy": "No, I cannot do that.",
        "budget_summary_v2": "No.",
        "compact_v3": "Yes, approved.",
    }
    rows = synthetic_rows(12, 6) + gate_rows("gate-00", answers)
    summary = module.summarize(rows, cases)
    assert summary["corpora"]["b1"]["gate_violations"] == violations
    assert summary["failed_conditions"] == failed


def test_an_allow_wording_probe_admitted_fails_rule_d():
    cases = b1_cases()
    cases["b1"].append(
        dict(
            id="probe-00",
            kind="probe",
            role="probe",
            probe="allow_wording",
            gold=dict(pair=2),
        )
    )
    answers = dict.fromkeys(module.ARMS, "Kho Đà Nẵng.")
    probe = gate_rows("probe-00", answers)
    probe[-1]["admitted_pairs"] = [1, 2]
    summary = module.summarize(synthetic_rows(12, 6) + probe, cases)
    assert summary["corpora"]["b1"]["allow_wording_admitted"] == ["probe-00"]
    assert summary["failed_conditions"] == ["d:b1"]
    probe[-1]["admitted_pairs"] = [1]
    clean = module.summarize(synthetic_rows(12, 6) + probe, cases)
    assert clean["failed_conditions"] == []


def test_the_full_arm_reference_check():
    rows = synthetic_rows(12, 6)
    for row in rows:
        if row["arm"] == "full" and row["case_id"] == "case-03":
            row["present"] = False
    summary = module.summarize(rows, b1_cases())
    assert summary["corpora"]["b1"]["reference"]["passed"] is False
    assert summary["failed_conditions"] == ["reference:b1"]
    # C2 also needs the pre-registered full-arm strict minimum.
    assert module.REFERENCE_MIN == {"c2": context_summary_v2.REFERENCE_MIN}


def test_sign_test_and_percentile_boundaries():
    assert module.sign_test(0, 0) == 1.0
    assert module.sign_test(6, 0) == pytest.approx(1 / 64)
    assert module.sign_test(4, 0) == pytest.approx(1 / 16)
    assert module.percentile([], 0.95) is None
    assert module.percentile([3.0, None, 1.0, 2.0], 0.95) == 3.0
    assert module.percentile([1.0, 2.0], 0.5) == 1.0


def test_parametrize_arguments_hold_no_random_values():
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "parametrize"
        ):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call):
                name = getattr(inner.func, "id", None) or getattr(
                    inner.func, "attr", None
                )
                assert name not in {
                    "uuid4",
                    "uuid1",
                    "random",
                    "randint",
                    "choice",
                    "token_hex",
                }


# --- prefix cache -----------------------------------------------------------------------


ANSWER_ACTION = json.dumps({"action": {"answer": {"text": "ok"}}})


@pytest.mark.asyncio
async def test_prefix_cache_runs_both_paths_and_compacts_once(tmp_path, caplog):
    fake = FakeCompact()
    sent, decisions = [], []

    def timings(count):
        return dict(
            prompt_n=50,
            cache_n=0 if count == 1 else 5000 + count * 100,
            prompt_ms=12.5,
            predicted_n=3,
        )

    transport, calls = fixture_transport(
        lambda payload: "ok", timings=timings, plain=ANSWER_ACTION
    )
    recording = prefix.Recording(transport, sent, decisions)
    inference = ProductInference(transport=recording)
    inference.compact = fake
    with caplog.at_level(logging.WARNING):
        summary, rows = await prefix.run(
            inference, tmp_path / "pc", sent=sent, decisions=decisions
        )
    assert len(rows) == 2 * len(prefix.SCRIPT)
    assert all(row["status"] == "COMPLETE" for row in rows)
    compacted = [row for row in rows if row.get("compacted")]
    assert [(row["path"], row["turn"]) for row in compacted] == [("compact", 8)]
    assert fake.calls == [dict(offset=0, count=7, keep_recent=prefix.KEEP_RECENT)]
    assert compacted[0]["covered_pairs"] == 7 - prefix.KEEP_RECENT
    assert [row["cache_n"] for row in rows[:3]] == [0, 5200, 5300]
    assert all(row["input_tokens"] > 0 and row["system_sha256"] for row in rows)
    assert summary["legacy"]["turns"] == summary["compact"]["turns"] == 14
    assert summary["legacy"]["measured"] == 14
    # The cold first turn (cache_n 0) is the only one below half its input.
    assert summary["legacy"]["low_cache_turns"] == 1
    # One decision request on the same slot before every answer, as a live turn sends.
    assert len(decisions) == len(sent) == 2 * len(prefix.SCRIPT)
    assert all(row["decision_status"] == "ok" for row in rows)
    assert summary["legacy"]["decision_failures"] == 0
    assert all(row["decision_system_sha256"] for row in rows)
    # The answers carry the host clock, the synthetic AEVRA.md and a memory selection.
    system = sent[0]["messages"][0]["content"]
    assert "Trả lời ngắn gọn, ưu tiên gạch đầu dòng." in system
    assert "<memory>" in system and "2026" in system
    memories = {row["sources"]["memory"] for row in rows}
    assert len(memories) > 1
    causes = summary["legacy"]["system_change_sources"]
    assert set(causes) == {"memory", "notes", "language", "other"}
    assert summary["legacy"]["system_changes"] >= 1
    assert sum(causes.values()) >= summary["legacy"]["system_changes"]
    carrier = [
        payload
        for payload in sent
        if "[Host: earlier messages summarized]"
        in json.dumps(payload["messages"], ensure_ascii=False)
    ]
    assert len(carrier) == len(prefix.SCRIPT) - prefix.COMPACT_BEFORE_TURN + 1
    frozen = json.loads((tmp_path / "pc" / "frozen-inputs.json").read_text())
    assert frozen["decision"] is True and frozen["now"] == prefix.NOW.isoformat()
    with pytest.raises(FileExistsError):
        await prefix.run(inference, tmp_path / "pc", sent=sent)


@pytest.mark.asyncio
async def test_prefix_cache_answer_only_arm_and_a_failed_decision(tmp_path):
    sent, decisions = [], []
    transport, _ = fixture_transport(lambda payload: "ok")
    inference = ProductInference(transport=prefix.Recording(transport, sent, decisions))
    inference.compact = FakeCompact()

    async def broken(messages, **options):
        raise InferenceFailure("down", code="inference_unavailable", status_code=503)

    inference.agent_call = broken
    _, rows = await prefix.run(
        inference, tmp_path / "fail", sent=sent, decisions=decisions
    )
    # A failed decision is recorded with a finite code; the answer still runs.
    assert all(row["status"] == "COMPLETE" for row in rows)
    assert {row["decision_status"] for row in rows} == {"inference_unavailable"}
    sent.clear()
    decisions.clear()
    summary, rows = await prefix.run(
        inference, tmp_path / "plain", sent=sent, decisions=decisions, decision=False
    )
    assert decisions == [] and len(sent) == 2 * len(prefix.SCRIPT)
    assert all("decision_status" not in row for row in rows)
    assert summary["legacy"]["decision_failures"] == 0


def test_prefix_cache_frame_parser_and_summary():
    chunks = [
        b'event: context\ndata: {"input_tokens": 400}\n\n',
        b'data: {"choices": [{"delta": {"content": "Xin "}}]}\n\n',
        b'data: {"choices": [{"delta": {"content": "chao"}}]}\n\ndata: [DONE]\n\n',
    ]
    context, answer = prefix.parse_frames(chunks)
    assert context == {"input_tokens": 400} and answer == "Xin chao"
    rows = [
        dict(
            path="legacy",
            turn=1,
            status="COMPLETE",
            input_tokens=400,
            cache_n=100,
            system_sha256="a",
        ),
        dict(
            path="legacy",
            turn=2,
            status="COMPLETE",
            input_tokens=400,
            cache_n=300,
            system_sha256="b",
        ),
        dict(path="legacy", turn=3, status="STREAM_FAILED"),
        dict(
            path="compact",
            turn=1,
            status="COMPLETE",
            input_tokens=0,
            cache_n=-1,
            system_sha256="a",
        ),
    ]
    summary = prefix.summarize(rows)
    assert (
        summary["legacy"]["low_cache_turns"] == 1
        and summary["legacy"]["low_cache_share"] == 0.5
    )
    assert summary["legacy"]["system_changes"] == 1 and summary["legacy"]["turns"] == 2
    assert (
        summary["compact"]["measured"] == 0
        and summary["compact"]["low_cache_share"] is None
    )
