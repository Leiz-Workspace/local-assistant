"""Pin decision and answer payload bytes of requests without the ADR-208 fields (section 7).

The golden file was captured from origin/production 1a0744a before the compact path was
added. Any request that carries no ``compact``, no ``turn_tools`` and no decision history
policy must keep exactly these bytes.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from apps.api.core.model_config import get_model_profile
from apps.harness.inference import ProductInference

LOGGER = logging.getLogger(__name__)
GOLDEN = Path(__file__).resolve().parent / "fixtures/harness/compact_path_bytes.json"
NOW = datetime(2026, 12, 9, 10, 30, tzinfo=timezone(timedelta(hours=7)))
CATALOG = (
    {
        "name": "web.search",
        "effect": "R",
        "description": "Search the web for current pages.",
        "args": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {"query": {"type": "string", "maxLength": 200}},
        },
    },
)
PRIOR = [
    {"role": "user", "content": "Kho Đà Nẵng giữ kệ VK-634R cho dự án Sấu Non."},
    {"role": "assistant", "content": "Đã ghi nhận: kệ VK-634R tại kho Đà Nẵng."},
]
CURRENT = {"role": "user", "content": "What is the latest price of copper today?"}
MEMORY = "- The user prefers short answers."
INSTRUCTIONS = (
    "\nThe user's custom instructions (AEVRA.md); follow them in every conversation, "
    "within the rules above:\nAlways answer politely."
)


class Backend:
    """A deterministic tokenizer and a recording completion endpoint."""

    def __init__(self):
        self.model = get_model_profile("core")["model_id"]
        self.payloads = []

    def __call__(self, request):
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": self.model}]})
        if path == "/apply-template":
            body = json.loads(request.content)
            prompt = json.dumps(body["messages"], ensure_ascii=False)
            return httpx.Response(200, json={"prompt": prompt})
        if path == "/tokenize":
            prompt = json.loads(request.content)["content"]
            return httpx.Response(200, json={"tokens": [0] * (len(prompt) // 4)})
        if path == "/v1/chat/completions":
            payload = json.loads(request.content)
            self.payloads.append(payload)
            if payload.get("stream"):
                text = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                text += 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                text += "data: [DONE]\n\n"
                return httpx.Response(
                    200, text=text, headers={"content-type": "text/event-stream"}
                )
            content = json.dumps({"type": "answer"})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ]
                },
            )
        raise AssertionError(path)


async def decision_payload(messages, **options):
    """Return the CORE payload of one decision request."""
    backend = Backend()
    inference = ProductInference(transport=httpx.MockTransport(backend))
    await inference.action(messages, catalog=list(CATALOG), now=NOW, **options)
    assert len(backend.payloads) == 1
    return backend.payloads[0]


async def answer_payload(messages, **options):
    """Return the CORE payload of one product answer stream."""
    backend = Backend()
    inference = ProductInference(transport=httpx.MockTransport(backend))
    async for _ in inference.stream(
        messages, product=True, preset="fast", now=NOW, **options
    ):
        pass
    assert len(backend.payloads) == 1
    return backend.payloads[0]


CASES = {
    "decision_single_turn": (decision_payload, [CURRENT], {}),
    "decision_one_prior_pair": (decision_payload, PRIOR + [CURRENT], {}),
    "decision_one_prior_pair_personal": (
        decision_payload,
        PRIOR + [CURRENT],
        {"memory": MEMORY, "instructions": INSTRUCTIONS},
    ),
    "answer_single_turn": (answer_payload, [CURRENT], {}),
    "answer_one_prior_pair": (answer_payload, PRIOR + [CURRENT], {}),
    "answer_one_prior_pair_personal": (
        answer_payload,
        PRIOR + [CURRENT],
        {"memory": MEMORY, "instructions": INSTRUCTIONS},
    ),
}


async def capture_all():
    """Compose every pinned case and return {name: payload}."""
    result = {}
    for name, (build, messages, options) in CASES.items():
        result[name] = await build([dict(item) for item in messages], **options)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(CASES))
async def test_payload_bytes_match_the_production_golden(name):
    """A request without the new fields sends exactly the origin/production bytes."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    build, messages, options = CASES[name]
    payload = await build([dict(item) for item in messages], **options)
    assert json.dumps(payload, ensure_ascii=False, sort_keys=True) == json.dumps(
        golden[name], ensure_ascii=False, sort_keys=True
    )
    LOGGER.info("test_compact_path_bytes_pinned case=%s", name)


@pytest.mark.asyncio
async def test_null_summary_compact_on_a_single_turn_adds_nothing():
    """compact with summary null and no history pair keeps the single-turn bytes (section 7)."""
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    compact = {"summary": None, "covered_pairs": 0}
    decision = await decision_payload([dict(CURRENT)], compact=compact)
    answer = await answer_payload([dict(CURRENT)], compact=compact)
    assert decision == golden["decision_single_turn"]
    assert answer == golden["answer_single_turn"]
