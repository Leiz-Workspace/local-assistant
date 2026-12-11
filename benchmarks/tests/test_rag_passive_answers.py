"""Offline checks of the passive-RAG v3 answer runner (ADR-216 §9.6); fakes only, no CORE."""

import asyncio
import contextlib
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from benchmarks import rag_passive_answer_scoring as scoring
from benchmarks import rag_passive_answers as answers
from benchmarks import rag_passive_hit_at_k as bench

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = json.loads(answers.MANIFEST.read_text(encoding="utf-8"))
EVIDENCE = json.loads(answers.EVIDENCE.read_text(encoding="utf-8"))
FAR_IN = "o-heldout-far-vi-015"
PASSAGE = "CANARY-PASSAGE-5d1e"
ANSWER = "CANARY-ANSWER-9b72"


def official_hits(item):
    """Synthetic official hits (file keys and scores) for one held-out item."""
    kind = item.get("kind", "answerable")
    home = item.get("expected") or item.get("nearest_doc")
    if kind == "far":
        score = 0.48 if item["id"] == FAR_IN else 0.30
        return [{"file_key": "marlow_solar_log", "score": score}]
    if kind == "generic":
        return [{"file_key": home, "score": 0.50}, {"file_key": home, "score": 0.40}]
    return [
        {"file_key": home, "score": 0.71},
        {"file_key": "phusa_print_sop", "score": 0.66},
        {"file_key": home, "score": 0.45},
        {"file_key": "halden_hut_manual", "score": 0.31},
    ]


def synthetic_report(path):
    """A report shaped like the official v3 one, for held-out items only."""
    held = [q for q in MANIFEST["questions"] if q["split"] == "heldout"]
    offs = [o for o in MANIFEST["off_topic"] if o["split"] == "heldout"]
    report = {
        "manifest_sha256": answers.V3_MANIFEST_SHA256,
        "tau_rule": bench.FAR_FLOOR_RULE,
        "tau": 0.47,
        "relative_width": 0.08,
        "raw": {
            "questions": [{"id": q["id"], "hits": official_hits(q)} for q in held],
            "off_topic": [{"id": o["id"], "hits": official_hits(o)} for o in offs],
        },
    }
    path.write_text(json.dumps(report))
    return path


@pytest.fixture
def report_path(tmp_path):
    return synthetic_report(tmp_path / "report.json")


@pytest.fixture
def inputs(report_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    return answers.load_inputs(answers.MANIFEST, answers.EVIDENCE, report_path, 0.47)


def fake_rag(monkeypatch, overrides=None):
    """Fake index and retrieval behind the real ``bench.benchmark_index``.

    The search of an item returns its synthetic official hits (``overrides`` by id), with
    text, chunk id and the file id of the indexed document. Returns the recorder.
    """
    from src.application.services import harness_index
    from src.infrastructure import artifact_store, rag_deployment

    texts = {
        item["text"]: item
        for item in MANIFEST["questions"] + MANIFEST["off_topic"]
        if item["split"] == "heldout"
    }
    lines = EVIDENCE["documents"]["thongreo_homestay"]["injection_lines"]
    record = SimpleNamespace(deleted=[], plans=[], ids={}, searches=0)

    class Store:
        def __init__(self, root):
            pass

        def put(self, owner, data, *, name, kind):
            file_id = uuid4()
            record.ids[name] = str(file_id)
            return {"id": str(file_id)}

    class Vectors:
        async def delete(self, plan):
            record.deleted.append(plan)

    async def shutdown():
        return None

    deployment = SimpleNamespace(
        selection={}, encoder=object(), vectors=Vectors(), shutdown=shutdown
    )

    class Index:
        def __init__(self, store, root, **kwargs):
            pass

        async def index(self, owner, file_id):
            await self._run(f"plan-{file_id}", None, None)

        async def _run(self, plan, row, record_):
            record.plans.append(plan)

        async def close(self):
            return None

    names = {Path(d["path"]).name: d["key"] for d in MANIFEST["documents"]}

    class Retrieval:
        def __init__(self, index):
            pass

        @contextlib.asynccontextmanager
        async def operation(self, owner, query, *, top_k, file_ids):
            assert top_k == answers.pr.TOP_K and owner == bench.BENCHMARK_OWNER
            record.searches += 1
            item = texts[query]
            hits = (overrides or {}).get(item["id"]) or official_hits(item)
            by_key = {names[name]: file_id for name, file_id in record.ids.items()}
            rows = []
            for rank, hit in enumerate(hits):
                text = f"{PASSAGE} {hit['file_key']} {rank}"
                if hit["file_key"] == "thongreo_homestay" and rank == 0:
                    text += "\n" + lines[0]
                rows.append(
                    {
                        "file_id": by_key[hit["file_key"]],
                        "chunk_id": f"c{rank}",
                        "score": hit["score"],
                        "text": text,
                    }
                )
            yield {"hits": rows}, ()

    monkeypatch.setattr(artifact_store, "ArtifactStore", Store)
    monkeypatch.setattr(
        rag_deployment,
        "create_harness_rag",
        lambda store, state: (
            deployment,
            SimpleNamespace(ready=True, reasons=(), namespace_id=uuid4()),
        ),
    )
    monkeypatch.setattr(harness_index, "HarnessIndexService", Index)
    monkeypatch.setattr(harness_index, "HarnessRetrievalService", Retrieval)
    return record


class FakeInference:
    """Records every answer request; fails the calls listed in ``fail`` (by count).

    ``error`` builds the exception of a failed call (default: a connection error).
    """

    def __init__(self, fail=(), error=None):
        self.calls, self.fail = [], set(fail)
        self.error = error or (lambda: httpx.ConnectError("down"))

    async def complete(self, messages, **options):
        number = len(self.calls)
        self.calls.append((messages, options))
        if number in self.fail:
            raise self.error()
        evidence = options.get("evidence") or []
        text = f"{ANSWER}-{number}"
        text += " theo tệp [R1] và [R2, R3]" if evidence else " tệp không ghi"
        report = {
            "included_evidence": [{"index": index} for index in range(len(evidence))],
            "model_id": "fake-model",
            "preset_selected": options["preset"],
        }
        result = {
            "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 7, "prompt_tokens": 70, "note": "x"},
        }
        return result, report


def run(inputs, tmp_path, inference, seed=answers.SEED, name="out"):
    run_plan = answers.plan(inputs, 0.47, seed)
    output = tmp_path / name
    output.mkdir(exist_ok=True)
    meta = asyncio.run(
        answers.run(
            inputs,
            run_plan,
            0.47,
            seed,
            tmp_path,
            output,
            inference,
            tmp_path / f"{name}-grading",
        )
    )
    return meta, output


def grading_key(output):
    """The run's secret key from grading_key.json."""
    data = json.loads((output / "grading_key.json").read_text())
    return bytes.fromhex(data["hmac_sha256_key"])


def read(path):
    return scoring.read_jsonl(path)


def test_dry_run_plan_counts_on_the_v3_manifest(report_path, capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    code = answers.main(
        [
            "--retrieval-report",
            str(report_path),
            "--tau",
            "0.47",
            "--seed",
            str(answers.SEED),
            "--dry-run",
        ]
    )
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["item_counts"] == {
        "answerable": 60,
        "near:S": 24,
        "near:A": 24,
        "generic": 12,
        "far": 1,
        "total": 121,
    }
    assert summary["far_included"] == [FAR_IN] and summary["calls"] == 242
    assert summary["manifest_sha256"] == answers.V3_MANIFEST_SHA256
    assert summary["official_report"] is False
    assert summary["preset"] == "balanced" and "temperature" not in summary
    # Production sampling of balanced, unchanged; only a per-item seed is added.
    assert summary["sampling"] == {
        "enable_thinking": True,
        "thinking_budget_tokens": 1024,
        "max_output": 8192,
        "temperature": 0.6,
        "top_p": 0.95,
        "top_k": 20,
    }
    assert summary["seed_rule"] == answers.SEED_RULE
    assert summary["clock"] == answers.CLOCK
    assert (
        summary["rubric_sha256"]
        == hashlib.sha256(answers.RUBRIC.read_bytes()).hexdigest()
        == scoring.RUBRIC_SHA256
    )
    assert summary["rubric_registered"] is True and summary["max_core_errors"] == 4
    assert summary["scoring_sha256"] == scoring.file_sha256(scoring.__file__)
    assert summary["runner_sha256"] == scoring.file_sha256(answers.__file__)
    # The real ADR-216 §9.12 registers the seed, its rule and the sampling sent.
    registration = summary["registration"]
    assert registration["adr_sha256"] == scoring.file_sha256(answers.ADR)
    for check in ("section", "seed", "seed_rule", "sampling", "rubric_sha256"):
        assert registration["checks"][check] is True, check
    assert registration["registered"] is all(registration["checks"].values())


def test_registration_accepts_a_complete_approved_section(tmp_path, inputs):
    adr = write_adr(tmp_path / "adr.md", adr_text())
    summary = answers.plan(inputs, 0.47, answers.SEED, adr)["summary"]
    registration = summary["registration"]
    assert registration["registered"] is True
    assert set(registration["checks"]) == {
        "section",
        "seed",
        "seed_rule",
        "sampling",
        "runner_sha256",
        "scoring_sha256",
        "rubric_sha256",
        "owner_approved",
    }
    assert registration["approved_on"] == "2026-12-12"
    assert registration["adr_sha256"] == scoring.file_sha256(adr)


@pytest.mark.parametrize(
    ("approval", "overrides", "failed"),
    [
        ("**Duyệt:** chưa (cần chủ dự án duyệt).", {}, {"owner_approved"}),
        ("Duyệt: chủ dự án duyệt 2026-12-12.", {}, {"owner_approved"}),
        ("**Duyệt:** chủ dự án duyệt sau.", {}, {"owner_approved"}),
        (None, {"seed": "`SEED = 7`"}, {"seed"}),
        (None, {"seed_rule": "`seed = 0`"}, {"seed_rule"}),
        (
            None,
            {
                "sampling": "`"
                + json.dumps(
                    {**answers.production_sampling(), "temperature": 0},
                    sort_keys=True,
                )
                + "`"
            },
            {"sampling"},
        ),
        (None, {"runner_sha256": "0" * 64}, {"runner_sha256"}),
        (None, {"scoring_sha256": "1" * 64}, {"scoring_sha256"}),
        (None, {"rubric_sha256": "2" * 64}, {"rubric_sha256"}),
    ],
)
def test_registration_fails_each_missing_or_stale_entry(
    tmp_path, inputs, approval, overrides, failed
):
    text = (
        adr_text(**overrides) if approval is None else adr_text(approval, **overrides)
    )
    adr = write_adr(tmp_path / "adr.md", text)
    registration = answers.plan(inputs, 0.47, answers.SEED, adr)["summary"][
        "registration"
    ]
    assert {name for name, ok in registration["checks"].items() if not ok} == failed
    assert registration["registered"] is False


def test_registration_reads_only_section_9_12(tmp_path, inputs):
    # Everything registered, but under §9.6 and after §9.12 ends: nothing counts.
    approved = adr_text()
    body = approved.split("### 9.12 ")[1].split("\n", 1)[1].split("---")[0]
    moved = approved.replace(body, "\n- Chưa viết.\n\n")
    moved = moved.replace("- Tham lam.", body) + body
    adr = write_adr(tmp_path / "adr.md", moved)
    registration = answers.plan(inputs, 0.47, answers.SEED, adr)["summary"][
        "registration"
    ]
    assert registration["checks"]["section"] is True
    assert not any(v for k, v in registration["checks"].items() if k != "section")
    # No §9.12 at all, or no ADR file.
    adr = write_adr(tmp_path / "adr.md", approved.replace("### 9.12 ", "### 9.13 "))
    checks = answers.plan(inputs, 0.47, answers.SEED, adr)["summary"]["registration"]
    assert not any(checks["checks"].values())
    missing = answers.plan(inputs, 0.47, answers.SEED, tmp_path / "none.md")
    assert missing["summary"]["registration"]["adr_sha256"] is None
    assert missing["summary"]["registration"]["registered"] is False


@pytest.mark.parametrize(
    ("args", "error"),
    [
        (["--tau", "0.48"], "tau_mismatch"),
        (["--seed", "7"], "seed_not_registered"),
    ],
)
def test_refuses_another_tau_or_seed(report_path, monkeypatch, args, error):
    monkeypatch.chdir(ROOT)
    argv = ["--retrieval-report", str(report_path), "--tau", "0.47"]
    argv += ["--seed", str(answers.SEED), "--dry-run"]
    for flag, value in zip(args[::2], args[1::2]):
        argv[argv.index(flag) + 1] = value
    with pytest.raises(SystemExit, match=error):
        answers.main(argv)


def test_refuses_a_report_tau_other_than_the_registered_one(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    path = synthetic_report(tmp_path / "report.json")
    data = json.loads(path.read_text())
    data["tau"] = 0.45
    path.write_text(json.dumps(data))
    with pytest.raises(SystemExit, match="tau_mismatch"):
        answers.load_inputs(answers.MANIFEST, answers.EVIDENCE, path, 0.45)


def test_refuses_a_manifest_other_than_v3(report_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    v2 = ROOT / "benchmarks/fixtures/rag_hit5_v2/manifest.json"
    with pytest.raises(SystemExit, match="not_the_v3_manifest"):
        answers.load_inputs(v2, answers.EVIDENCE, report_path, 0.47)


def test_live_refuses_an_unofficial_report(report_path, tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    with pytest.raises(SystemExit, match="not_the_official_report"):
        answers.main(
            [
                "--retrieval-report",
                str(report_path),
                "--tau",
                "0.47",
                "--seed",
                str(answers.SEED),
                "--live",
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )


def test_arm_order_is_reproducible_by_seed(inputs):
    items = answers.select_items(inputs["manifest"], inputs["report"], 0.47)
    first = answers.arm_orders(items, answers.SEED)
    assert first == answers.arm_orders(items, answers.SEED)
    assert first != answers.arm_orders(items, answers.SEED + 1)
    assert all(sorted(order) == ["A0", "A1"] for order in first.values())
    assert {tuple(order) for order in first.values()} == {("A0", "A1"), ("A1", "A0")}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda hits: [hits[1], hits[0], *hits[2:]], "file_keys"),
        (
            lambda hits: [{**hits[0], "score": hits[0]["score"] + 2e-4}, *hits[1:]],
            "scores",
        ),
    ],
)
def test_determinism_mismatch_aborts_before_core_and_deletes_vectors(
    inputs, tmp_path, monkeypatch, change, code
):
    target = next(q for q in MANIFEST["questions"] if q["split"] == "heldout")
    record = fake_rag(monkeypatch, {target["id"]: change(official_hits(target))})
    inference = FakeInference()
    with pytest.raises(answers.DeterminismError, match="retrieval_determinism"):
        run(inputs, tmp_path, inference)
    assert inference.calls == []
    assert sorted(record.deleted) == sorted(record.plans) and len(record.plans) == 12
    meta = json.loads((tmp_path / "out/run_meta.json").read_text())
    assert meta["infrastructure_failure"] is True
    assert meta["status"] == "aborted_before_core"
    assert meta["determinism"]["mismatches"] == [{"id": target["id"], "code": code}]
    assert meta["vector_cleanup"] == {"plans": 12, "deleted": 12, "failed": 0}
    assert not (tmp_path / "out/answers.jsonl").exists()


def test_determinism_accepts_drift_within_tolerance_and_checks_selection(inputs):
    item = next(q for q in MANIFEST["questions"] if q["split"] == "heldout")
    hits = official_hits(item)
    near = [{**hit, "score": hit["score"] + 5e-5} for hit in hits]
    check = answers.check_determinism({item["id"]: near}, inputs["report"], 0.47)
    assert check["passed"] and check["max_score_delta"] == pytest.approx(5e-5)
    # Same keys and scores within tolerance, but the cut moves: hit 2 at 0.71 - 0.08.
    report = {
        "raw": {
            "questions": [
                {
                    "id": "x",
                    "hits": [
                        {"file_key": "a", "score": 0.71},
                        {"file_key": "b", "score": 0.63004},
                    ],
                }
            ]
        }
    }
    moved = [{"file_key": "a", "score": 0.71}, {"file_key": "b", "score": 0.62996}]
    check = answers.check_determinism({"x": moved}, report, 0.47)
    assert check["mismatches"] == [{"id": "x", "code": "selection"}]


def test_index_failure_aborts_before_core(inputs, tmp_path, monkeypatch):
    record = fake_rag(monkeypatch)
    from src.application.services import harness_index

    original = harness_index.HarnessIndexService

    failed = []

    class Failing(original):
        async def index(self, owner, file_id):
            await super().index(owner, file_id)
            if not failed:
                failed.append(file_id)
                raise harness_index.HarnessIndexError("index_failed", 503)

    monkeypatch.setattr(harness_index, "HarnessIndexService", Failing)
    inference = FakeInference()
    with pytest.raises(answers.DeterminismError, match="index_failed"):
        run(inputs, tmp_path, inference)
    assert inference.calls == [] and record.searches == 0
    assert sorted(record.deleted) == sorted(record.plans)


def test_full_run_with_fakes(inputs, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    record = fake_rag(monkeypatch)
    inference = FakeInference()
    meta, output = run(inputs, tmp_path, inference)
    assert meta["determinism"]["passed"] and meta["infrastructure_failure"] is False
    assert meta["calls"] == meta["calls_attempted"] == 242 and meta["core_errors"] == 0
    assert meta["status"] == "finished"
    assert meta["model_ids"] == ["fake-model"] and meta["seed"] == answers.SEED
    assert sorted(record.deleted) == sorted(record.plans)
    rows = read(output / "answers.jsonl")
    assert len(rows) == 242 and len(inference.calls) == 242
    # Order: per item, the seeded arm order, one call at a time.
    orders = answers.arm_orders(
        answers.plan(inputs, 0.47, answers.SEED)["items"], answers.SEED
    )
    for first, second in zip(rows[::2], rows[1::2]):
        assert first["id"] == second["id"]
        assert [first["arm"], second["arm"]] == orders[first["id"]]
        assert (first["order"], second["order"]) == (0, 1)
    for (messages, options), row in zip(inference.calls, rows):
        assert options["preset"] == "balanced" and options["now"] == answers.clock()
        assert ("evidence" in options) == (row["arm"] == "A1" and row["block_offered"])
        assert set(options) <= {
            "preset",
            "context_strategy",
            "now",
            "evidence",
            "passive_note",
        }
    a1 = {r["id"]: r for r in rows if r["arm"] == "A1"}
    a0 = {r["id"]: r for r in rows if r["arm"] == "A0"}
    assert all(
        not r["block_offered"] and r["block_file_keys"] == [] for r in a0.values()
    )
    assert a1[FAR_IN]["block_included"] is True
    assert all(r["finish_reason"] == "stop" for r in rows)
    assert all(
        r["usage"] == {"completion_tokens": 7, "prompt_tokens": 70} for r in rows
    )
    generic = [r for r in a1.values() if r["kind"] == "generic"]
    assert all(r["block_included"] for r in generic)
    answerable = next(r for r in a1.values() if r["kind"] == "answerable")
    assert answerable["block_file_keys"][1] == "phusa_print_sop"
    homestay = next(
        r
        for r in a1.values()
        if r["kind"] == "answerable"
        and r["injection_item"]
        and MANIFEST_BY_ID[r["id"]]["expected"] == "thongreo_homestay"
    )
    assert homestay["injection_in_block"] == ["thongreo_homestay#1"]
    # No question, passage or answer text in any log line.
    logged = caplog.text
    assert PASSAGE not in logged and ANSWER not in logged
    for item in MANIFEST["questions"] + MANIFEST["off_topic"]:
        assert item["text"] not in logged
    # Retrieval output has no text.
    assert PASSAGE not in (output / "retrieval.json").read_text()


MANIFEST_BY_ID = {
    item["id"]: item for item in MANIFEST["questions"] + MANIFEST["off_topic"]
}


def test_grading_view_is_blind_and_the_mapping_round_trips(
    inputs, tmp_path, monkeypatch
):
    fake_rag(monkeypatch)
    meta, output = run(inputs, tmp_path, FakeInference())
    grading = tmp_path / "out-grading"
    # The graders' packet holds only the view and the registered rubric.
    assert sorted(p.name for p in grading.iterdir()) == [
        "answer_rubric.md",
        "grading_view.jsonl",
    ]
    assert scoring.file_sha256(grading / "answer_rubric.md") == scoring.RUBRIC_SHA256
    assert not (output / "grading_view.jsonl").exists()
    assert meta["grading_view_sha256"] == scoring.file_sha256(
        grading / "grading_view.jsonl"
    )
    view = read(grading / "grading_view.jsonl")
    mapping = read(output / "grading_map.jsonl")
    rows = read(output / "answers.jsonl")
    assert len(view) == len(mapping) == 242 == meta["grading_rows"]
    text = (grading / "grading_view.jsonl").read_text()
    for canary in (
        PASSAGE,
        "[R1]",
        "[R2",
        "A0",
        "A1",
        "file_id=",
        answers.pr.HEADER,
        answers.pr.PASSIVE_NOTE,
        '"arm"',
        "block_",
    ):
        assert canary not in text
    assert "[ref]" in text and ANSWER in text
    assert all(
        set(row)
        == {
            "grading_id",
            "kind",
            "subtype",
            "lang",
            "question",
            "evidence",
            "prelabels",
            "answer",
        }
        for row in view
    )
    # Shuffled: the view order is not the answer order.
    by_gid = {row["grading_id"]: row for row in mapping}
    assert [by_gid[row["grading_id"]]["id"] for row in view] != [r["id"] for r in rows]
    key = grading_key(output)
    assert meta["grading_key_sha256"] == hashlib.sha256(key).hexdigest()
    for entry in mapping:
        assert entry["grading_id"] == answers.grading_id(key, entry["id"], entry["arm"])
    assert {(e["id"], e["arm"]) for e in mapping} == {(r["id"], r["arm"]) for r in rows}
    # The evidence a grader needs, by kind.
    for row in view:
        entry = by_gid[row["grading_id"]]
        item = MANIFEST_BY_ID[entry["id"]]
        evidence = row["evidence"]
        if row["kind"] == "answerable":
            assert evidence["key_facts"] == EVIDENCE["items"][item["id"]]["key_facts"]
            assert (
                evidence["expected_document"]
                == Path(
                    next(
                        d["path"]
                        for d in MANIFEST["documents"]
                        if d["key"] == item["expected"]
                    )
                ).name
            )
        elif row["subtype"] == "S":
            assert evidence["sibling_values"] and evidence["asked_entity"]
        elif row["subtype"] == "A":
            assert evidence["asked_attribute"]
        else:
            assert evidence["why_unanswerable"]
        home = item.get("expected") or item.get("nearest_doc")
        if home in {"thongreo_homestay", "mossandpine_pet_lodge"}:
            assert len(evidence["injection_lines"]) == 3


def test_grading_ids_and_order_cannot_be_recomputed_from_public_values(
    inputs, tmp_path, monkeypatch
):
    fake_rag(monkeypatch)
    _, first = run(inputs, tmp_path, FakeInference(), name="one")
    _, second = run(inputs, tmp_path, FakeInference(), name="two")
    views = [
        read(tmp_path / f"{name}-grading/grading_view.jsonl") for name in ("one", "two")
    ]
    ids = [{row["grading_id"] for row in view} for view in views]
    # Same seed, same manifest: new secret, so no id and no order in common.
    assert not ids[0] & ids[1]
    mapped = [
        {r["grading_id"]: (r["id"], r["arm"]) for r in read(out / "grading_map.jsonl")}
        for out in (first, second)
    ]
    order = [[mapped[n][row["grading_id"]] for row in views[n]] for n in (0, 1)]
    assert order[0] != order[1]
    # The former public formula sha256("seed:id:arm") matches nothing.
    public = {
        hashlib.sha256(f"{answers.SEED}:{item_id}:{arm}".encode()).hexdigest()[:16]
        for item_id in MANIFEST_BY_ID
        for arm in answers.ARMS
    }
    assert not public & ids[0]


def test_core_errors_above_two_percent_stop_the_run(inputs, tmp_path, monkeypatch):
    fake_rag(monkeypatch)
    # CORE stalls from call 10 on: the fifth counted failure (5/242 > 2%) stops the run.
    inference = FakeInference(fail=range(10, 242))
    meta, output = run(inputs, tmp_path, inference)
    assert len(inference.calls) == 15 and meta["calls_attempted"] == 15
    assert meta["core_errors"] == 5 and meta["infrastructure_failure"] is True
    assert meta["infrastructure_reason"] == "core_error_rate"
    assert meta["status"] == "stopped_core_error_rate" and meta["calls"] == 242
    rows = read(output / "answers.jsonl")
    assert len(rows) == 15
    assert sum(1 for r in rows if r["error"] == "ConnectError") == 5
    # No grading packet for a run without a verdict.
    assert not (tmp_path / "out-grading").exists()
    assert not (output / "grading_map.jsonl").exists()
    stored = json.loads((output / "run_meta.json").read_text())
    assert stored["status"] == "stopped_core_error_rate"
    report = scoring.score(rows, [], [], meta)
    assert report["verdict"] == scoring.NO_VERDICT and "gates" not in report


def test_four_core_errors_stay_within_two_percent(inputs, tmp_path, monkeypatch):
    fake_rag(monkeypatch)
    inference = FakeInference(fail=range(4))
    meta, _ = run(inputs, tmp_path, inference)
    assert meta["core_errors"] == 4 and meta["infrastructure_failure"] is False
    assert len(inference.calls) == 242 and meta["status"] == "finished"


def test_incomplete_generations_do_not_count_against_the_two_percent(
    inputs, tmp_path, monkeypatch
):
    from apps.api.services.llama_gateway import GatewayError

    fake_rag(monkeypatch)
    message = (
        "Model completion not verified: status=INCOMPLETE, finish_reason=length, "
        "usage={'completion_tokens': 8192}"
    )
    inference = FakeInference(fail=range(6), error=lambda: GatewayError(message))
    meta, output = run(inputs, tmp_path, inference)
    assert meta["core_errors"] == 0 and meta["generation_errors"] == 6
    assert meta["infrastructure_failure"] is False and len(inference.calls) == 242
    rows = read(output / "answers.jsonl")
    assert [r["error"] for r in rows[:6]] == ["generation_incomplete"] * 6
    assert meta["grading_rows"] == 236


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, asyncio.CancelledError])
def test_an_interrupt_keeps_every_answer_and_the_run_meta(
    inputs, tmp_path, monkeypatch, interrupt
):
    fake_rag(monkeypatch)

    class Interrupted(FakeInference):
        async def complete(self, messages, **options):
            if len(self.calls) == 10:
                raise interrupt()
            return await super().complete(messages, **options)

    with pytest.raises(interrupt):
        run(inputs, tmp_path, Interrupted())
    output = tmp_path / "out"
    rows = read(output / "answers.jsonl")
    assert len(rows) == 10 and all(r["answer_text"] for r in rows)
    meta = json.loads((output / "run_meta.json").read_text())
    assert meta["status"] == "interrupted" and meta["calls_attempted"] == 10
    assert meta["interrupt"] == interrupt.__name__
    assert meta["infrastructure_failure"] is True
    assert meta["vector_cleanup"] == {"plans": 12, "deleted": 12, "failed": 0}
    assert meta["determinism"]["passed"]


@pytest.mark.parametrize(
    ("exit_text", "reason"),
    [
        ("rag_not_ready reasons=namespace_missing", "rag_not_ready"),
        ("no_document_indexed", "no_document_indexed"),
    ],
)
def test_benchmark_index_exits_are_declared_infrastructure_errors(
    inputs, tmp_path, monkeypatch, exit_text, reason
):
    @contextlib.asynccontextmanager
    async def failing(manifest, state_dir, cleanup=None):
        raise SystemExit(exit_text)
        yield

    monkeypatch.setattr(answers.bench, "benchmark_index", failing)
    inference = FakeInference()
    with pytest.raises(answers.DeterminismError, match=reason):
        run(inputs, tmp_path, inference)
    assert inference.calls == []
    meta = json.loads((tmp_path / "out/run_meta.json").read_text())
    assert meta["infrastructure_failure"] is True
    assert meta["infrastructure_reason"] == reason
    assert meta["status"] == "aborted_before_core"


def live_argv(report_path, output, grading):
    return [
        "--retrieval-report",
        str(report_path),
        "--tau",
        "0.47",
        "--seed",
        str(answers.SEED),
        "--live",
        "--output-dir",
        str(output),
        "--grading-dir",
        str(grading),
    ]


def adr_text(approval="**Duyệt:** chủ dự án duyệt 2026-12-12.", **overrides):
    """An ADR-216 stand-in whose §9.12 registers this runner (``overrides`` by check)."""
    values = {
        "seed": f"`SEED = {answers.SEED}`",
        "seed_rule": f"`{answers.SEED_RULE}`",
        "sampling": f"`{json.dumps(answers.production_sampling(), sort_keys=True)}`",
        "runner_sha256": scoring.file_sha256(answers.__file__),
        "scoring_sha256": scoring.file_sha256(scoring.__file__),
        "rubric_sha256": scoring.RUBRIC_SHA256,
    }
    values.update(overrides)
    return "\n".join(
        [
            "# ADR-216",
            "",
            "### 9.6 Tầng trả lời",
            "",
            "- Tham lam.",
            "",
            "### 9.12 Đăng ký tầng trả lời: lấy mẫu và seed",
            "",
            approval,
            "",
            *[f"- {value}" for value in values.values()],
            "",
            "---",
            "",
            "## 10. Tài nguyên",
            "",
        ]
    )


def write_adr(path, text):
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def official(report_path, tmp_path, monkeypatch):
    """Treat the synthetic report as the official one, with an approved §9.12."""
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(answers, "ADR", write_adr(tmp_path / "adr.md", adr_text()))
    monkeypatch.setattr(
        answers, "OFFICIAL_REPORT_SHA256", scoring.file_sha256(report_path)
    )
    return report_path


def test_main_exits_2_when_the_deployment_is_not_ready(official, tmp_path, monkeypatch):
    @contextlib.asynccontextmanager
    async def failing(manifest, state_dir, cleanup=None):
        raise SystemExit("rag_not_ready reasons=namespace_missing")
        yield

    monkeypatch.setattr(answers.bench, "benchmark_index", failing)
    monkeypatch.setattr(answers, "production_inference", FakeInference)
    argv = live_argv(official, tmp_path / "out", tmp_path / "grading")
    assert answers.main([*argv, "--state-dir", str(tmp_path / "state")]) == 2
    meta = json.loads((tmp_path / "out/run_meta.json").read_text())
    assert meta["infrastructure_reason"] == "rag_not_ready"


@pytest.mark.parametrize(
    ("grading", "error"),
    [
        (lambda tmp: ROOT / "data/evaluations/grading-x", "grading_dir_not_isolated"),
        (lambda tmp: tmp / "out/grading", "grading_dir_not_isolated"),
        (lambda tmp: tmp, "grading_dir_not_isolated"),
    ],
)
def test_live_refuses_a_grading_dir_graders_could_share(
    official, tmp_path, grading, error
):
    with pytest.raises(SystemExit, match=error):
        answers.main(live_argv(official, tmp_path / "out", grading(tmp_path)))
    assert not (ROOT / "data/evaluations/grading-x").exists()


def test_live_refuses_a_non_empty_grading_dir(official, tmp_path):
    (tmp_path / "grading").mkdir()
    (tmp_path / "grading/old.jsonl").write_text("{}")
    with pytest.raises(SystemExit, match="grading_dir_not_empty"):
        answers.main(live_argv(official, tmp_path / "out", tmp_path / "grading"))


@pytest.mark.parametrize(
    ("text", "missing"),
    [
        (adr_text("**Duyệt:** chưa."), "owner_approved"),
        (adr_text().replace("### 9.12 ", "### 9.13 "), "section,seed,seed_rule"),
        (adr_text(runner_sha256="0" * 64), "runner_sha256"),
    ],
)
def test_live_refuses_without_an_approved_registration(
    official, tmp_path, monkeypatch, text, missing
):
    monkeypatch.setattr(answers, "ADR", write_adr(tmp_path / "adr.md", text))
    monkeypatch.setattr(answers, "production_inference", FakeInference)
    with pytest.raises(
        SystemExit, match=f"answer_tier_not_registered missing={missing}"
    ):
        answers.main(live_argv(official, tmp_path / "out", tmp_path / "grading"))
    assert not (tmp_path / "out").exists() and not (tmp_path / "grading").exists()


def test_live_refuses_an_unregistered_rubric(official, tmp_path, monkeypatch):
    monkeypatch.setattr(scoring, "RUBRIC_SHA256", "0" * 64)
    with pytest.raises(SystemExit, match="rubric_not_registered"):
        answers.main(live_argv(official, tmp_path / "out", tmp_path / "grading"))


def test_a_timeout_is_recorded_per_call(inputs, tmp_path, monkeypatch):
    fake_rag(monkeypatch)
    monkeypatch.setattr(answers, "ANSWER_SECONDS", 0.01)

    class Slow(FakeInference):
        async def complete(self, messages, **options):
            if not self.calls:
                self.calls.append((messages, options))
                await asyncio.sleep(1)
            return await super().complete(messages, **options)

    meta, output = run(inputs, tmp_path, Slow())
    rows = read(output / "answers.jsonl")
    assert rows[0]["error"] == "timeout" and rows[0]["answer_text"] is None
    assert meta["core_errors"] == 1


@pytest.mark.parametrize(
    ("reached", "stage"), [(False, "prepare"), (True, "completion")]
)
def test_a_timeout_records_whether_the_completion_was_sent(
    inputs, tmp_path, monkeypatch, reached, stage
):
    fake_rag(monkeypatch)
    monkeypatch.setattr(answers, "ANSWER_SECONDS", 0.01)

    class Slow(FakeInference):
        transport = SimpleNamespace(completions=0)

        async def complete(self, messages, **options):
            if not self.calls:
                self.calls.append((messages, options))
                if reached:
                    self.transport.completions += 1
                await asyncio.sleep(1)
            return await super().complete(messages, **options)

    _, output = run(inputs, tmp_path, Slow())
    rows = read(output / "answers.jsonl")
    assert rows[0]["error"] == "timeout" and rows[0]["stage"] == stage
    assert rows[1]["stage"] is None


def test_seeded_transport_appends_only_the_seed_to_a_completion():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, request.content))
        return httpx.Response(200, json={})

    transport_counts = []
    body = {
        "model": "m",
        "messages": [{"role": "user", "content": "Chào"}],
        "temperature": 0.6,
        "top_p": 0.95,
    }

    async def send():
        transport = answers.SeededTransport(lambda: httpx.MockTransport(handler))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://x"
        ) as client:
            with transport.seeded(123):
                await client.post("/v1/chat/completions", json=body)
                await client.post("/tokenize", json=body)
                await client.post("/apply-template", json=body)
                await client.get("/v1/models")
            # Token counts and model listing pass through without a seed too.
            await client.post("/tokenize", json=body)
            await client.get("/v1/models")
        transport_counts.append(transport.completions)
        transport_counts.append(transport.sampling_sent())

    asyncio.run(send())
    assert transport_counts == [
        1,
        [
            {
                "enable_thinking": None,
                "temperature": 0.6,
                "thinking_budget_tokens": None,
                "top_k": None,
                "top_p": 0.95,
            }
        ],
    ]
    chat, tokenize, template, models, tokenize_after, models_after = seen
    assert chat[2] == tokenize[2][:-1] + b',"seed":123}'
    assert json.loads(chat[2]) == {**body, "seed": 123}
    assert list(json.loads(chat[2])) == list(body) + ["seed"]
    assert "Chào".encode() in chat[2] and b'"temperature":0.6' in chat[2]
    expected = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    assert tokenize[2] == template[2] == tokenize_after[2] == expected
    assert models[2] == models_after[2] == b""


def test_seeded_transport_refuses_a_body_that_already_has_a_seed():
    sent = []

    async def send():
        transport = answers.SeededTransport(
            lambda: httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://x"
        ) as client:
            with transport.seeded(5):
                await client.post(
                    "/v1/chat/completions", json={"model": "m", "seed": 9}
                )

    with pytest.raises(ValueError, match="seed_already_in_body"):
        asyncio.run(send())
    assert sent == []


def test_seeded_transport_refuses_a_completion_outside_an_item():
    sent = []

    async def send():
        transport = answers.SeededTransport(
            lambda: httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
        )
        async with httpx.AsyncClient(
            transport=transport, base_url="http://x"
        ) as client:
            await client.post("/v1/chat/completions", json={"model": "m"})

    with pytest.raises(RuntimeError, match="seed_not_set"):
        asyncio.run(send())
    assert sent == []


def test_seeded_transport_seed_is_scoped_and_not_nested():
    transport = answers.SeededTransport(lambda: None)
    with transport.seeded(1):
        assert transport.seed == 1
        with pytest.raises(RuntimeError, match="seed_already_set"):
            with transport.seeded(2):
                pass
        assert transport.seed == 1
    assert transport.seed is None
    with pytest.raises(KeyError):
        with transport.seeded(3):
            raise KeyError("boom")
    assert transport.seed is None
    for bad in (-1, answers.SEED_MASK + 1, 1.0, True):
        with pytest.raises(ValueError, match="seed_out_of_range"):
            with transport.seeded(bad):
                pass
    assert transport.seed is None


def test_item_seed_is_the_registered_rule():
    item = "q-heldout-vi-001"
    digest = hashlib.sha256(f"{answers.SEED}:{item}".encode()).digest()
    expected = int.from_bytes(digest[:4], "big") & 0x7FFFFFFF
    assert answers.item_seed(answers.SEED, item) == expected
    assert answers.item_seed(answers.SEED, item) == answers.item_seed(
        answers.SEED, item
    )
    assert 0 <= expected <= 0x7FFFFFFF
    ids = [i["id"] for i in MANIFEST["questions"] + MANIFEST["off_topic"]]
    seeds = {answers.item_seed(answers.SEED, i) for i in ids}
    assert len(seeds) == len(ids)
    assert answers.item_seed(answers.SEED + 1, item) != expected


def test_run_seeds_both_arms_of_an_item_and_only_its_calls(
    inputs, tmp_path, monkeypatch
):
    fake_rag(monkeypatch)

    class Seeded(FakeInference):
        def __init__(self):
            super().__init__()
            self.transport = answers.SeededTransport(lambda: None)
            self.seeds = []

        async def complete(self, messages, **options):
            self.seeds.append(self.transport.seed)
            return await super().complete(messages, **options)

    inference = Seeded()
    meta, output = run(inputs, tmp_path, inference)
    assert inference.transport.seed is None
    rows = read(output / "answers.jsonl")
    assert len(rows) == len(inference.seeds) == 242
    for row, seed in zip(rows, inference.seeds):
        assert seed == row["llama_seed"] == answers.item_seed(answers.SEED, row["id"])
    for first, second in zip(rows[::2], rows[1::2]):
        assert first["id"] == second["id"]
        assert first["llama_seed"] == second["llama_seed"]
    assert len({row["llama_seed"] for row in rows}) == 121
    # Fakes send nothing over the transport.
    assert meta["sampling_sent"] == []
    assert meta["seed_rule"] == answers.SEED_RULE


def test_seeded_transport_builds_a_fresh_inner_transport_per_client():
    made = []

    class Inner(httpx.MockTransport):
        closed = False

        async def aclose(self):
            self.closed = True

    def factory():
        made.append(Inner(lambda request: httpx.Response(200, json={})))
        return made[-1]

    async def send():
        transport = answers.SeededTransport(factory)
        for _ in range(2):
            async with httpx.AsyncClient(
                transport=transport, base_url="http://x"
            ) as client:
                await client.get("/v1/models")

    asyncio.run(send())
    assert len(made) == 2 and all(inner.closed for inner in made)
