"""ADR-216 §9.6: the answer-tier arms send the production non-agent /chat answer bytes.

The /chat route runs with a fixed host clock, a fake retrieval and a real ProductInference
against a recording llama fake. The benchmark builds the same turn with
``rag_passive_answers.arm_request``: A1 must equal /chat with ASSISTANT_RAG_PASSIVE=1 and
A0 /chat with the flag off, byte for byte; on the wire SeededTransport only appends the
item's ``seed`` (production sampling unchanged).

Since ADR-217 /chat renders the guarded block (``guarded_block``) while the frozen v3 runner
renders the v3 ``passive_block``; the A1 check swaps only that renderer, so every other byte
of the runner's request still equals /chat.

Known gap: the composer now closes the turn with the ADR-217 PASSIVE_NOTE, so an unpatched
re-run of the frozen v3 runner would send the v3 block followed by the new note, which is
neither the v3 nor the v4 request. No test pins v3 request bytes until the ADR says how v3
is reproduced (the v4 A1-v3 arm, or a v3 runner that refuses a note other than
PASSIVE_NOTE_V3).
"""

import asyncio
import contextlib
import json
from uuid import UUID

import httpx
import pytest

from apps.harness import routes
from apps.harness.inference import ProductInference
from benchmarks import rag_passive_answers as answers
from src.application.services import host_clock
from src.application.services import passive_retrieval as pr
from tests.test_compact_path_bytes import Backend
from tests.test_product_harness import PREFIX, bearer, product_client  # noqa: F401

FIRST = "00000000-0000-4000-8000-0000000000a1"
SECOND = "00000000-0000-4000-8000-0000000000a2"
NAMES = {
    FIRST: "homestay_thong_reo_dieu_khoan_dat_phong.txt",
    SECOND: "moss_and_pine_pet_lodge_boarding_terms.md",
}
QUESTION = "Nếu hủy phòng trước 5 ngày thì homestay hoàn bao nhiêu phần trăm tiền cọc?"
# Same selection at the production floor 0.5 and at τ 0.47: 0.81 and 0.76 kept, 0.33 not.
HITS = [
    {"file_id": FIRST, "chunk_id": "c3", "score": 0.81, "text": "Hoàn 50% tiền cọc."},
    {"file_id": SECOND, "chunk_id": "c1", "score": 0.76, "text": "Deposit of 25%."},
    {
        "file_id": FIRST,
        "chunk_id": "c9",
        "score": 0.33,
        "text": "Giờ nhận phòng 14:00.",
    },
]


class Retrieval:
    def __init__(self):
        self.calls = 0

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None):
        self.calls += 1
        yield {"hits": [dict(hit) for hit in HITS], "content_trust": "untrusted"}, ()

    async def shutdown(self):
        return None


class Store:
    def owned(self, owner, kind, file_id):
        return {"name": NAMES[str(file_id)]}


def chat_payload(product_client, monkeypatch, flag):  # noqa: F811
    """The llama answer payload of one non-agent /chat turn."""
    client, inference, settings, _ = product_client
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", flag)
    monkeypatch.setattr(host_clock, "host_now", answers.clock)
    monkeypatch.setattr(
        routes, "rag_scope", lambda request, owner, body: (UUID(FIRST), UUID(SECOND))
    )
    backend = Backend()
    product = ProductInference(transport=httpx.MockTransport(backend))
    monkeypatch.setattr(inference, "complete", product.complete)
    retrieval = Retrieval()
    client.app.state.retrieval_service = retrieval
    client.app.state.artifact_store = Store()
    body = {
        "messages": [{"role": "user", "content": QUESTION}],
        "preset": answers.PRESET,
        "rag_file_ids": [FIRST, SECOND],
    }
    response = client.post(PREFIX + "/chat", headers=bearer(settings), json=body)
    assert response.status_code == 200, response.text
    assert retrieval.calls == (1 if flag == "1" else 0)
    (payload,) = [p for p in backend.payloads if not p.get("stream")]
    return payload


ITEM = "q-heldout-vi-001"


async def arm_payload(arm, seed=None):
    """The llama payload the benchmark sends for one arm (and the raw body bytes)."""
    hits = [{**hit, "file_key": NAMES[hit["file_id"]]} for hit in HITS]
    messages, turn = answers.arm_request(
        QUESTION, arm, hits, NAMES, answers.REGISTERED_TAU, answers.clock()
    )
    backend = Backend()
    bodies = []

    def recording(request):
        if request.url.path == answers.COMPLETIONS:
            bodies.append(request.content)
        return backend(request)

    if seed is None:
        await ProductInference(transport=httpx.MockTransport(recording)).complete(
            messages, **turn
        )
    else:
        transport = answers.SeededTransport(lambda: httpx.MockTransport(recording))
        with transport.seeded(seed):
            await ProductInference(transport=transport).complete(messages, **turn)
        assert transport.seed is None and transport.completions == 1
    (payload,) = backend.payloads
    (body,) = bodies
    return payload, body


@pytest.mark.parametrize(("arm", "flag"), [("A1", "1"), ("A0", "0")])
def test_arm_payload_is_the_chat_payload(
    product_client,  # noqa: F811
    monkeypatch,
    arm,
    flag,
):
    production = chat_payload(product_client, monkeypatch, flag)
    if arm == "A1":
        monkeypatch.setattr(
            answers.pr,
            "passive_block",
            lambda hits, names=None: pr.guarded_block(hits, names)[0],
        )
    seed = answers.item_seed(answers.SEED, ITEM)
    exact, exact_body = asyncio.run(arm_payload(arm))
    seeded, seeded_body = asyncio.run(arm_payload(arm, seed))
    assert json.dumps(exact, ensure_ascii=False) == json.dumps(
        production, ensure_ascii=False
    )
    # Balanced keeps thinking, its budget and THINKING_SAMPLING as production sends them.
    assert "seed" not in production
    assert production["temperature"] == 0.6
    assert production["top_p"] == 0.95 and production["top_k"] == 20
    assert production["thinking_budget_tokens"] == 1024
    assert production["chat_template_kwargs"] == {"enable_thinking": True}
    # The seeded payload is the production payload plus "seed" as the last key, nothing
    # else: same keys in the same order, same values, same bytes before the seed.
    assert list(seeded) == list(production) + ["seed"]
    assert seeded["seed"] == seed
    assert {k: v for k, v in seeded.items() if k != "seed"} == production
    assert seeded_body == exact_body[:-1] + b',"seed":' + str(seed).encode() + b"}"
    sampling = answers.production_sampling()
    for key in answers.SAMPLING_KEYS:
        assert seeded[key] == sampling[key]
    assert (
        seeded["chat_template_kwargs"]["enable_thinking"] is sampling["enable_thinking"]
    )
    text = json.dumps(production, ensure_ascii=False)
    if arm == "A1":
        assert pr.HEADER in text and pr.PASSIVE_NOTE in text
        assert pr.PASSIVE_NOTE_V3 not in text
        assert "[/R1]" in text and "[/R2]" in text
        assert NAMES[FIRST] in text and "Hoàn 50% tiền cọc." in text
        assert "Giờ nhận phòng" not in text and "score=" not in text
    else:
        assert pr.HEADER not in text and pr.PASSIVE_NOTE not in text
    # The fixed clock reached the system prompt.
    assert "2026-12-14" in production["messages"][0]["content"]


def test_both_arms_of_an_item_carry_the_same_seed():
    seed = answers.item_seed(answers.SEED, ITEM)
    a1, _ = asyncio.run(arm_payload("A1", seed))
    a0, _ = asyncio.run(arm_payload("A0", seed))
    assert a1["seed"] == a0["seed"] == seed


def test_runner_clock_is_what_with_host_clock_adds(monkeypatch):
    monkeypatch.setattr(host_clock, "host_now", answers.clock)
    options, _ = routes.chat_options(
        answers.chat_body(QUESTION), answers.bench.BENCHMARK_OWNER, None, None
    )
    _, turn = answers.arm_request(
        QUESTION, "A0", [], NAMES, answers.REGISTERED_TAU, answers.clock()
    )
    assert turn == routes.with_host_clock(options)
    assert turn == {
        "preset": "balanced",
        "context_strategy": "evidence-first",
        "now": answers.clock(),
    }


class LengthBackend(Backend):
    """The recording backend, but every answer is cut at max_tokens."""

    def __call__(self, request):
        if request.url.path != "/v1/chat/completions":
            return super().__call__(request)
        self.payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "lặp lặp lặp"},
                        "finish_reason": "length",
                    }
                ],
                "usage": {"completion_tokens": 8192},
            },
        )


def test_a_length_cut_answer_is_a_generation_outcome():
    messages, turn = answers.arm_request(
        QUESTION, "A0", [], NAMES, answers.REGISTERED_TAU, answers.clock()
    )
    backend = LengthBackend()
    transport = answers.SeededTransport(lambda: httpx.MockTransport(backend))

    async def complete():
        with transport.seeded(7):
            await ProductInference(transport=transport).complete(messages, **turn)

    with pytest.raises(Exception) as caught:
        asyncio.run(complete())
    assert answers.error_code(caught.value) == "generation_incomplete"
    assert "lặp" not in str(caught.value)
    assert transport.completions == 1 and transport.seed is None
    assert backend.payloads[0]["seed"] == 7
    assert backend.payloads[0]["temperature"] == 0.6
