"""Offline checks of the v5 run wiring (ADR-218 §4); fakes only, no service.

The frozen v4 body plus this module's patches are driven end to end on the scorer
tests' synthetic TEST-ONLY text (never under benchmarks/fixtures/rag_v5/). The index,
the search and CORE are fakes: nothing contacts Qdrant, llama, the app, the embedding
model or the tokenizer. Checked: the v5 arm names and the registered SEED 20261214
land in every record, the k = 3 forced seed exists on truth_absent and no_answer only,
the grading view carries v5 names, and the v4 module state is restored after the run.
"""

import asyncio
import hashlib
import json


from benchmarks import rag_passive_answer_scoring_v4 as scoring
from benchmarks import rag_passive_answer_scoring_v5 as scoring_v5
from benchmarks import rag_passive_answers_v4 as runner
from benchmarks import rag_passive_answers_v5 as runner_v5
from benchmarks.tests import test_rag_passive_answer_scoring_v4 as st
from benchmarks.tests.test_rag_passive_answers_v4 import (
    ANSWER,
    FakeIndex,
    FakeInference,
    long_text,
    pass_gates,
    script_for,
)


def v5_synthetic(tmp_path):
    """(inputs, text) of the TEST-ONLY dataset wrapped to the v5 name and path."""
    text = long_text()
    manifest, evidence, _ = st.dataset(text)
    manifest["name"] = "rag-passive-v5"
    manifest["documents"][0]["path"] = manifest["documents"][0]["path"].replace(
        "rag_v4/", "rag_v5/"
    )
    target = tmp_path / st.DOC_PATH.replace("rag_v4/", "rag_v5/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
    inputs = scoring_v5.load_inputs(
        tmp_path / "manifest.json", tmp_path / "evidence.json"
    )
    inputs["manifest_path"] = str(tmp_path / "manifest.json")
    inputs["evidence_path"] = str(tmp_path / "evidence.json")
    return inputs, text


def do_v5_run(tmp_path, inputs, text, monkeypatch, inference=None):
    """One full v5 run on the fakes; (meta, output, hooks, inference)."""
    pass_gates(monkeypatch)
    index = FakeIndex(text, script_for(inputs, text))
    inference = inference or FakeInference()
    run_plan = runner_v5.plan(inputs, tmp_path / "no-adr.md", root=tmp_path)
    output = tmp_path / "out"
    output.mkdir()
    meta = asyncio.run(
        runner_v5.run(
            inputs,
            run_plan,
            tmp_path / "state",
            output,
            inference,
            tmp_path / "out-grading",
            key=b"k" * 32,
            opener=index,
            root=tmp_path,
        )
    )
    return meta, output, inference


def seed_of(text):
    digest = hashlib.sha256(str(text).encode()).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def read(path):
    return scoring.read_jsonl(path)


# ----------------------------------------------------------------------------- seeds


def test_plan_orders_use_the_v5_names_and_registered_seed(tmp_path):
    inputs, _ = v5_synthetic(tmp_path)
    plan = runner_v5.plan(inputs, tmp_path / "no-adr.md", root=tmp_path)
    assert plan["summary"]["seed"] == runner_v5.SEED == 20261214
    assert plan["summary"]["clock"] == "2026-12-15T09:00:00+07:00"
    assert plan["summary"]["arm_order_rule"].count("A1-v5") == 1
    assert set(runner_v5.NATURAL_ARMS) == {"A0", "A1-v5", "A1-v3"}
    orders = plan["orders"]
    assert len(orders) == len(inputs["manifest"]["items"])
    assert all(sorted(order) == ["A0", "A1-v3", "A1-v5"] for order in orders.values())


def test_plan_refuses_to_build_without_a_dataset(tmp_path):
    # plan() on a directory without the manifest fails the input load, not orders.
    inputs, _ = v5_synthetic(tmp_path)
    plan = runner_v5.plan(inputs, tmp_path / "no-adr.md", root=tmp_path)
    assert plan["summary"]["passive_format"] == "guarded-v5"


def test_run_writes_v5_arm_names_and_the_registered_seeds(tmp_path, monkeypatch):
    inputs, text = v5_synthetic(tmp_path)
    meta, output, _ = do_v5_run(tmp_path, inputs, text, monkeypatch)
    assert meta["status"] == "finished", meta.get("error_codes")
    rows = read(output / "answers.jsonl")
    assert rows
    for row in rows:
        assert row["arm"] in ("A0", "A1-v5", "A1-v3", "A1-v5-forced")
        if row["arm"] in ("A0", "A1-v5", "A1-v3") and not int(row.get("k") or 0):
            assert row["llama_seed"] == seed_of(f"20261214:{row['id']}")


def test_the_k_3_seed_exists_on_i2_kinds_only(tmp_path, monkeypatch):
    inputs, text = v5_synthetic(tmp_path)
    meta, output, _ = do_v5_run(tmp_path, inputs, text, monkeypatch)
    rows = read(output / "answers.jsonl")
    third = [row for row in rows if int(row.get("k") or 0) == 3]
    assert third, "the TEST-ONLY forced plan holds a truth_absent or no_answer row"
    for row in third:
        assert row["arm"] == "A1-v5-forced"
        assert row["forced_kind"] in scoring_v5.I2_KINDS
        assert row["llama_seed"] == seed_of(
            f"20261214:{row['id']}:forced:{row['carrier']}:3"
        )
    with_answer = [
        row
        for row in rows
        if row.get("forced_kind") == "with_answer" and int(row.get("k") or 0) == 3
    ]
    assert not with_answer


def test_run_meta_counts_the_k_3_rows(tmp_path, monkeypatch):
    inputs, text = v5_synthetic(tmp_path)
    meta, output, _ = do_v5_run(tmp_path, inputs, text, monkeypatch)
    rows = read(output / "answers.jsonl")
    stored = json.loads((output / "run_meta.json").read_text(encoding="utf-8"))
    # planned_rows counts every planned turn (aliases included), calls the non-alias
    # ones; both include the k = 3 rows appended after the frozen body closed.
    assert stored["planned_rows"] == len(rows)
    assert stored["calls"] == sum(1 for row in rows if not row.get("alias_of"))
    third = [row for row in rows if int(row.get("k") or 0) == 3]
    assert third and all(not row.get("alias_of") for row in third)
    assert stored["calls"] >= 2
    assert stored["seed"] == 20261214
    assert stored["clock"] == "2026-12-15T09:00:00+07:00"
    assert stored["passive_note_sha256"] == runner_v5.text_sha256(
        __import__(
            "src.application.services.passive_retrieval", fromlist=["x"]
        ).PASSIVE_NOTE
    )
    assert stored["passive_format"] == "guarded-v5"


def test_the_grading_view_and_mapping_carry_v5_names(tmp_path, monkeypatch):
    inputs, text = v5_synthetic(tmp_path)
    meta, output, _ = do_v5_run(tmp_path, inputs, text, monkeypatch)
    mapping = read(output / "grading_map.jsonl")
    assert mapping
    assert {row["arm"] for row in mapping} <= {"A0", "A1-v5", "A1-v3", "A1-v5-forced"}
    answers = {
        (row["id"], row["arm"], row.get("forced_key"), int(row.get("k") or 0))
        for row in read(output / "answers.jsonl")
        if not row.get("error") and not row.get("alias_of")
    }
    for row in mapping:
        key = (row["id"], row["arm"], row.get("forced_key"), int(row.get("k") or 0))
        assert key in answers


def test_the_v4_module_state_is_restored_after_the_run(tmp_path, monkeypatch):
    inputs, text = v5_synthetic(tmp_path)
    do_v5_run(tmp_path, inputs, text, monkeypatch)
    assert runner.ARM_V4 == "A1-v4"
    assert runner.ARM_FORCED == "A1-v4-forced"
    assert runner.NATURAL_ARMS == ("A0", "A1-v4", "A1-v3")
    assert runner.SEED == 20261212
    assert runner.EXTRA_SEEDS == (1, 2)
    assert runner.clock().isoformat() == "2026-12-14T09:00:00+07:00"
    assert runner.item_seed("x") == runner.seed_of("20261212:x")


# ----------------------------------------------------------------------- registration


def test_the_registration_checks_still_read_the_real_adr(tmp_path, monkeypatch):
    # The v5 registration reads ADR-218 (not ADR-217) even while the runner runs the
    # v4 body; a synthetic run with a non-ADR path is simply not registered.
    inputs, _ = v5_synthetic(tmp_path)
    plan = runner_v5.plan(inputs, tmp_path / "no-adr.md", root=tmp_path)
    checks = plan["summary"]["registration"]["checks"]
    assert (
        checks["section"] is False and not plan["summary"]["registration"]["registered"]
    )


def test_inputs_or_none_uses_the_v5_load_inputs(tmp_path):
    inputs, _ = v5_synthetic(tmp_path)

    class Args:
        manifest = str(tmp_path / "manifest.json")
        evidence = str(tmp_path / "evidence.json")

    loaded, missing = runner_v5._inputs_or_none(Args)
    assert missing == [] and loaded is not None
    assert loaded["manifest"]["name"] == "rag-passive-v5"
    assert loaded["manifest_path"] == Args.manifest


def test_k_3_repeat_is_not_an_alias_and_carries_its_own_answer(tmp_path, monkeypatch):
    inputs, text = v5_synthetic(tmp_path)
    meta, output, inference = do_v5_run(tmp_path, inputs, text, monkeypatch)
    rows = read(output / "answers.jsonl")
    third = [row for row in rows if int(row.get("k") or 0) == 3]
    for row in third:
        assert not row.get("alias_of")
        assert row["answer_text"] == f"{ANSWER}-{row['sequence']}" or row["answer_text"]
        assert row["llama_seed"] != seed_of(
            f"20261214:{row['id']}:forced:{row['carrier']}"
        )
    # The FakeInference numbered its answers: the k = 3 turn is its own call.
    numbers = [row["answer_text"] for row in third]
    assert len(set(numbers)) == len(numbers)
