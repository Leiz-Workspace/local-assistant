"""Adapt the approved CORE gateway to the summary v3 compaction port (ADR-208 §4.3.5).

It mirrors ``GatewaySummarizer`` (thinking off, temperature 0, JSON schema, the existing
"summarizer" seal site) without its cache and without the v2 whole-output bound refusal:
v3 drops an item at its bound alone.
"""

import asyncio

import httpx

from apps.api.services.llama_gateway import GatewayError
from src.application.services.compact_summary import MAX_TOKENS
from src.application.services.history_summary import SummaryUnavailable
from src.application.services.special_literals import require_current_binding
from src.infrastructure.inference.core_request_seal import seal_payload

RESPONSE_LIMIT = 262144
FAILURES = (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError)


class CompactSummarizer:
    """Count and generate through the caller's open client with thinking off."""

    def __init__(self, gateway, client, *, deadline=None, clock=None):
        """Bind the verified gateway, its client and the request deadline (loop time)."""
        self.gateway, self.client = gateway, client
        self.deadline = deadline
        self.model_id = gateway.model_id
        self.clock = clock or asyncio.get_running_loop().time

    async def count(self, messages):
        """Count input with the native template, thinking off."""
        try:
            return await self.gateway._count_input_tokens(
                self.client, messages, thinking=False
            )
        except FAILURES:
            raise SummaryUnavailable("gateway_error") from None

    async def generate(self, messages, schema):
        """Run one non-streaming schema-constrained completion; return content, finish and usage."""
        require_current_binding()
        payload = dict(
            model=self.model_id,
            messages=messages,
            temperature=0,
            max_tokens=MAX_TOKENS,
            stream=False,
            chat_template_kwargs={"enable_thinking": False},
            response_format={"type": "json_schema", "json_schema": {"schema": schema}},
        )
        # The existing summarizer seal site, so the seal SITES list is unchanged.
        payload, _ = seal_payload(payload, "summarizer")
        try:
            response = await self.client.post("/v1/chat/completions", json=payload)
            response.raise_for_status()
            if len(response.content) > RESPONSE_LIMIT:
                raise SummaryUnavailable("invalid_output")
            data = response.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
            return (
                content if isinstance(content, str) else None,
                choice.get("finish_reason"),
                data.get("usage") or {},
            )
        except FAILURES:
            raise SummaryUnavailable("gateway_error") from None
