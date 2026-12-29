"""The decision and plan call logs counts and timings only, never prompt or skill text (ADR-210 S15)."""

import asyncio
import logging
from types import SimpleNamespace

import httpx

from apps.harness import inference as inference_module

SECRET_TEXT = "SECRET-USER-TEXT-7f3a"
SECRET_REPLY = "SECRET-REPLY-4b1d"


def test_the_plan_call_logs_only_timings(caplog, monkeypatch):
    monkeypatch.setattr(inference_module, "require_current_binding", lambda: None)

    async def prepare(self, messages, **options):
        gateway = SimpleNamespace(
            base_url="http://core.test", model_id="core", _timeout=lambda: 5.0
        )
        return gateway, messages, {"preset_selected": "fast", "input_tokens": 300}

    monkeypatch.setattr(inference_module.ProductInference, "prepare", prepare)
    sent = []

    def handler(request):
        sent.append(request.content)
        message = {"role": "assistant", "content": f'{{"text":"{SECRET_REPLY}"}}'}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": message}],
                "timings": {
                    "prompt_n": 210,
                    "cache_n": 4096,
                    "prompt_ms": 30.0,
                    "predicted_n": 9,
                },
            },
        )

    product = inference_module.ProductInference(transport=httpx.MockTransport(handler))
    with caplog.at_level(logging.DEBUG):
        text, _ = asyncio.run(
            product.plan(
                [{"role": "user", "content": SECRET_TEXT}], schema={"type": "object"}
            )
        )
    assert SECRET_REPLY in text
    # The request itself carries the text (it is the model input); the logs never do.
    assert SECRET_TEXT.encode() in sent[0]
    logs = "\n".join(
        record.getMessage() + " " + repr(record.args) for record in caplog.records
    )
    assert "product_plan_timings prompt_n=210 cache_n=4096" in logs
    assert SECRET_TEXT not in logs and SECRET_REPLY not in logs
