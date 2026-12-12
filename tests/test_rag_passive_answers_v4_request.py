"""ADR-217 §5.5: the v4 answer-tier arms send the production /chat bytes (and v3's for A1-v3).

The /chat route runs with a fixed host clock, a fake retrieval and a real ProductInference
against the recording llama fake of tests/test_compact_path_bytes.py; nothing contacts a
service. A1-v4 must equal /chat with ASSISTANT_RAG_PASSIVE=1 (hits chosen so that the
selection is the same at the production floor 0.5 and at τ 0.47) and A0 /chat with the flag
off. A1-v3 must reproduce, byte for byte, the body the frozen v3 runner sent at 2daafc0
(golden digests computed there twice by the orchestrator with the v3 code, ADR-217 §13.4).
"""

import asyncio
import hashlib
import json

import httpx
import pytest

from apps.harness.inference import ProductInference
from benchmarks import rag_passive_answers as v3run
from benchmarks import rag_passive_answers_v4 as runner
from src.application.services import passive_retrieval as pr
from tests.test_compact_path_bytes import Backend
from tests import test_rag_passive_answer_request as v3req
from tests.test_product_harness import product_client  # noqa: F401
from tests.test_rag_passive_answer_request import (
    HITS,
    ITEM,
    NAMES,
    QUESTION,
    chat_payload,
)

# Raw /v1/chat/completions bodies of the v3 runner at 2daafc0 on QUESTION, HITS, NAMES,
# τ 0.47 and its clock; "seeded" uses the v3 seed of ITEM under the v3 SEED 20261211.
V3_SEED = 20261211
GOLDEN = {
    ("A1", False): (
        1505,
        "7588ad93248ec7323bab02ffeaef0d0b4d6e66d99452f8fab31102748cff9ec0",
    ),
    ("A1", True): (
        1522,
        "f9e747cd0a07eaf7804110bed8bcb45dc5592be582c5e3b22696f89d65f42639",
    ),
    ("A0", False): (
        835,
        "9ae48dacd08f34ebae99dcd2507dfa66a595235cf44123d6cc035600523fc0b1",
    ),
    ("A0", True): (
        852,
        "9ce82286729e7b6dbe31b1195637faaa5548bf23f68d6087fa2b89bc075c6eb6",
    ),
}


def v3_seed():
    seed = runner.seed_of(f"{V3_SEED}:{ITEM}")
    assert seed == v3run.item_seed(V3_SEED, ITEM)
    return seed


async def wire(arm, seed=None, swap=None, hits=HITS):
    """(llama payload, raw completion body) the v4 runner sends for one natural arm."""
    messages, turn = runner.arm_request(
        QUESTION, arm, [dict(hit) for hit in hits], NAMES, runner.clock()
    )
    if swap is None:
        swap = arm == runner.ARM_V3
    backend = Backend()
    bodies = []

    def recording(request):
        if request.url.path == runner.COMPLETIONS:
            bodies.append(request.content)
        return backend(request)

    transport = runner.V4Transport(
        lambda: httpx.MockTransport(recording), allow_unseeded=True
    )
    with transport.armed(seed, swap):
        await ProductInference(transport=transport).complete(messages, **turn)
    assert transport.call is None and transport.completions == 1
    assert transport.swaps == int(swap)
    (payload,) = backend.payloads
    (body,) = bodies
    return payload, body


def digest(body):
    return len(body), hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize("seeded", [False, True])
def test_a1_v3_reproduces_the_v3_runner_body_byte_for_byte(seeded):
    seed = v3_seed() if seeded else None
    payload, body = asyncio.run(wire(runner.ARM_V3, seed))
    assert digest(body) == GOLDEN[("A1", seeded)]
    content = payload["messages"][-1]["content"]
    assert content.endswith("\n" + pr.PASSIVE_NOTE_V3)
    assert pr.PASSIVE_NOTE not in json.dumps(payload, ensure_ascii=False)
    # v3 block: no closing "[/Rn]" lines.
    assert "[/R1]" not in content and pr.HEADER in content


@pytest.mark.parametrize("seeded", [False, True])
def test_a0_body_is_the_v3_a0_body(seeded):
    seed = v3_seed() if seeded else None
    payload, body = asyncio.run(wire(runner.ARM_A0, seed))
    assert digest(body) == GOLDEN[("A0", seeded)]
    text = json.dumps(payload, ensure_ascii=False)
    assert pr.HEADER not in text and pr.PASSIVE_NOTE_V3 not in text


@pytest.mark.parametrize(("arm", "flag"), [("A1-v4", "1"), ("A0", "0")])
def test_arm_payload_is_the_chat_payload(
    product_client,  # noqa: F811
    monkeypatch,
    arm,
    flag,
):
    production = chat_payload(product_client, monkeypatch, flag)
    # Same selection at the production floor and at τ: the test hits are 0.81, 0.76, 0.33.
    assert [h["chunk_id"] for h in pr.floor_hits(HITS).hits] == [
        h["chunk_id"] for h in pr.floor_hits(HITS, runner.TAU).hits
    ]
    seed = runner.item_seed(ITEM)
    exact, exact_body = asyncio.run(wire(arm))
    seeded, seeded_body = asyncio.run(wire(arm, seed))
    assert json.dumps(exact, ensure_ascii=False) == json.dumps(
        production, ensure_ascii=False
    )
    assert list(seeded) == list(production) + ["seed"]
    assert {k: v for k, v in seeded.items() if k != "seed"} == production
    assert seeded_body == exact_body[:-1] + b',"seed":' + str(seed).encode() + b"}"
    sampling = runner.production_sampling()
    for key in runner.SAMPLING_KEYS:
        assert seeded[key] == sampling[key]
    text = json.dumps(production, ensure_ascii=False)
    if arm == runner.ARM_V4:
        assert production["messages"][-1]["content"].endswith("\n" + pr.PASSIVE_NOTE)
        assert text.count(pr.PASSIVE_NOTE) == 1
        assert pr.PASSIVE_NOTE_V3 not in text
        assert "[/R1]" in text and "[/R2]" in text
        assert "Giờ nhận phòng" not in text
    else:
        assert pr.HEADER not in text and pr.PASSIVE_NOTE not in text


# Four hits inside RELATIVE_WIDTH of the top score: TOP_K of them selected, at the
# production floor and at τ alike (TEST-ONLY texts).
FOUR_HITS = [
    {"file_id": a, "chunk_id": c, "score": s, "text": t}
    for a, c, s, t in (
        (v3req.FIRST, "c3", 0.81, "Hoàn 50% tiền cọc."),
        (v3req.SECOND, "c1", 0.80, "Deposit of 25%."),
        (v3req.FIRST, "c4", 0.79, "TEST-ONLY: phí trễ hạn 9 xu."),
        (v3req.SECOND, "c2", 0.78, "TEST-ONLY: late pickup costs 3 coins."),
    )
]


def test_a1_v4_payload_with_every_selected_hit_is_the_chat_payload(
    product_client,  # noqa: F811
    monkeypatch,
):
    assert len(FOUR_HITS) == pr.TOP_K
    selected = [h["chunk_id"] for h in pr.floor_hits(FOUR_HITS, runner.TAU).hits]
    assert selected == [h["chunk_id"] for h in pr.floor_hits(FOUR_HITS).hits]
    assert len(selected) == 4
    monkeypatch.setattr(v3req, "HITS", FOUR_HITS)
    production = chat_payload(product_client, monkeypatch, "1")
    exact, _ = asyncio.run(wire(runner.ARM_V4, hits=FOUR_HITS))
    assert json.dumps(exact, ensure_ascii=False) == json.dumps(
        production, ensure_ascii=False
    )
    text = json.dumps(production, ensure_ascii=False)
    for number in range(1, 5):
        assert f"[/R{number}]" in text
    assert "late pickup costs 3 coins" in text


def test_the_three_arms_of_an_item_share_the_seed():
    seed = runner.item_seed(ITEM)
    payloads = [asyncio.run(wire(arm, seed))[0] for arm in runner.NATURAL_ARMS]
    assert {p["seed"] for p in payloads} == {seed}
    assert seed == runner.seed_of(f"{runner.SEED}:{ITEM}")
    assert runner.SEED == 20261212


def user_payload(content, extra=None):
    payload = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "system text"},
            {"role": "user", "content": content},
        ],
        "temperature": 0.6,
    }
    payload.update(extra or {})
    return payload


@pytest.mark.parametrize(
    ("content", "extra", "code"),
    [
        ("question", None, "note_swap_absent"),
        (
            "q\n" + pr.PASSIVE_NOTE + "\n" + pr.PASSIVE_NOTE,
            None,
            "note_swap_doubled",
        ),
        ("q\n" + pr.PASSIVE_NOTE + " more", None, "note_swap_not_at_end"),
        ("q " + pr.PASSIVE_NOTE, None, "note_swap_not_at_end"),
        (
            "q\n" + pr.PASSIVE_NOTE,
            {"note": pr.PASSIVE_NOTE},
            "note_swap_elsewhere",
        ),
        (
            pr.PASSIVE_NOTE_V3 + "\n" + pr.PASSIVE_NOTE,
            None,
            "note_swap_v3_present",
        ),
    ],
)
def test_swap_refuses_an_absent_doubled_or_misplaced_suffix(content, extra, code):
    with pytest.raises(runner.NoteSwapError) as caught:
        runner.swap_note(user_payload(content, extra))
    assert caught.value.code == code


def test_swap_refuses_a_note_in_another_message():
    payload = user_payload("q\n" + pr.PASSIVE_NOTE)
    payload["messages"][0]["content"] = pr.PASSIVE_NOTE
    with pytest.raises(runner.NoteSwapError, match="note_swap_elsewhere"):
        runner.swap_note(payload)
    payload = user_payload("q\n" + pr.PASSIVE_NOTE)
    payload["messages"].append({"role": "assistant", "content": "a"})
    with pytest.raises(runner.NoteSwapError, match="note_swap_last_not_user_text"):
        runner.swap_note(payload)


def test_swap_keeps_every_other_byte_and_key_order():
    payload = user_payload("q\n" + pr.PASSIVE_NOTE, {"top_k": 20})
    swapped = runner.swap_note(payload)
    assert list(swapped) == list(payload)
    assert swapped["messages"][-1]["content"] == "q\n" + pr.PASSIVE_NOTE_V3
    assert swapped["messages"][0] == payload["messages"][0]
    assert payload["messages"][-1]["content"].endswith(pr.PASSIVE_NOTE)


def test_a_swap_on_a_request_without_the_note_fails_the_call_before_sending():
    """A0 bytes sent with swap=True (e.g. a block the composer dropped) never go out."""
    with pytest.raises(Exception) as caught:
        asyncio.run(wire(runner.ARM_A0, 7, swap=True))
    assert runner.v3run.error_code(caught.value) == "note_swap_absent"


def test_transport_refuses_unarmed_completions_and_present_seeds():
    transport = runner.V4Transport(lambda: httpx.MockTransport(Backend()))
    request = httpx.Request(
        "POST",
        "http://llama" + runner.COMPLETIONS,
        json=user_payload("q"),
    )
    with pytest.raises(RuntimeError, match="call_not_armed"):
        asyncio.run(transport.handle_async_request(request))
    seeded = httpx.Request(
        "POST", "http://llama" + runner.COMPLETIONS, json=user_payload("q", {"seed": 1})
    )
    with transport.armed(5):
        with pytest.raises(ValueError, match="seed_already_in_body"):
            asyncio.run(transport.handle_async_request(seeded))
    with pytest.raises(ValueError, match="seed_required"):
        with transport.armed(None):
            pass
    with pytest.raises(ValueError, match="seed_out_of_range"):
        with transport.armed(runner.SEED_MASK + 1):
            pass
    with transport.armed(1):
        with pytest.raises(RuntimeError, match="call_already_armed"):
            with transport.armed(2):
                pass
    assert transport.call is None and transport.completions == 0
