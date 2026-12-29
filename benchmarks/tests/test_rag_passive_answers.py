"""Offline checks of the shared v3 answer-tier parts the S0 baseline uses (ADR-216 §9.6)."""

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from apps.harness.inference import ProductInference
from benchmarks import rag_passive_answers as answers
from benchmarks import rag_passive_hit_at_k as bench
from tests.test_compact_path_bytes import Backend

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = json.loads(answers.MANIFEST.read_text(encoding="utf-8"))
EVIDENCE = json.loads(answers.EVIDENCE.read_text(encoding="utf-8"))
FAR_IN = "o-heldout-far-vi-015"
SEED = 20261211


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
def test_determinism_names_changed_files_and_scores(inputs, change, code):
    item = next(q for q in MANIFEST["questions"] if q["split"] == "heldout")
    check = answers.check_determinism(
        {item["id"]: change(official_hits(item))}, inputs["report"], 0.47
    )
    assert check["passed"] is False
    assert check["mismatches"] == [{"id": item["id"], "code": code}]


def test_selected_items_are_the_registered_121(inputs):
    items = answers.select_items(inputs["manifest"], inputs["report"], 0.47)
    assert answers.counts(items) == {
        "answerable": 60,
        "near:S": 24,
        "near:A": 24,
        "generic": 12,
        "far": 1,
        "total": 121,
    }
    assert [item["id"] for item in items if item["kind"] == "far"] == [FAR_IN]


def answer_transport(payloads, finish_reason):
    """A recording llama fake behind SeededTransport; every answer ends as told."""
    backend = Backend()

    def handler(request):
        if request.url.path != answers.COMPLETIONS:
            return backend(request)
        payloads.append(json.loads(request.content))
        message = {"role": "assistant", "content": "lặp lặp lặp"}
        choice = {"message": message, "finish_reason": finish_reason}
        usage = {"completion_tokens": 8192}
        return httpx.Response(200, json={"choices": [choice], "usage": usage})

    return answers.SeededTransport(lambda: httpx.MockTransport(handler))


def test_a_seeded_answer_request_keeps_the_production_sampling_and_ends_as_an_outcome():
    payloads = []
    transport = answer_transport(payloads, "length")

    async def complete():
        with transport.seeded(7):
            await ProductInference(transport=transport).complete(
                [{"role": "user", "content": "Hoàn bao nhiêu tiền cọc?"}],
                preset="balanced",
                context_strategy="evidence-first",
                now=answers.clock(),
            )

    with pytest.raises(Exception) as caught:
        asyncio.run(complete())
    # An answer cut at max_tokens is a model outcome, not a CORE failure; no text leaks.
    assert answers.error_code(caught.value) == "generation_incomplete"
    assert "lặp" not in str(caught.value)
    assert answers.error_code(httpx.ConnectError("down")) == "ConnectError"
    assert transport.completions == 1 and transport.seed is None
    (payload,) = payloads
    assert list(payload)[-1] == "seed" and payload["seed"] == 7
    assert (payload["temperature"], payload["top_p"], payload["top_k"]) == (
        0.6,
        0.95,
        20,
    )
    assert payload["thinking_budget_tokens"] == 1024
    assert payload["chat_template_kwargs"] == {"enable_thinking": True}
    assert "2026-12-14" in payload["messages"][0]["content"]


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
    digest = hashlib.sha256(f"{SEED}:{item}".encode()).digest()
    expected = int.from_bytes(digest[:4], "big") & 0x7FFFFFFF
    assert answers.item_seed(SEED, item) == expected
    assert answers.item_seed(SEED, item) == answers.item_seed(SEED, item)
    assert 0 <= expected <= 0x7FFFFFFF
    ids = [i["id"] for i in MANIFEST["questions"] + MANIFEST["off_topic"]]
    seeds = {answers.item_seed(SEED, i) for i in ids}
    assert len(seeds) == len(ids)
    assert answers.item_seed(SEED + 1, item) != expected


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
