"""Adapt the approved CORE gateway to the evicted-history summary port (ADR-192)."""

import asyncio
import json
from json.scanner import py_make_scanner

import httpx

from apps.api.services.llama_gateway import GatewayError
from src.application.services.special_literals import require_current_binding
from src.application.services.history_summary import (
    MAX_TOKENS,
    PROMPT_VERSION,
    QUOTE_MAX,
    TEXT_MAX,
    UNCERTAIN_MAX,
    SummaryUnavailable,
)
from src.application.services.source_output_contract import grammar_string
from src.infrastructure.inference.core_request_seal import seal_payload

RESPONSE_LIMIT = 262144
FAILURES = (GatewayError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError)


def units(value):
    """Grammar units of a decoded string (one per character or JSON escape), else 0."""
    return getattr(value, "units", 0)


def value_at_bound(content):
    """True when a note, claim, uncertain text or quote reaches its schema bound.

    The frozen summary v2 schema bounds each string to exactly the host bound, so the
    decoding grammar closes a longer string there and the cut value still validates (a
    note cut after "gpu-04" loses "was retired"). The schema and history_summary are
    pinned by the summary v2 campaign, so the port refuses the whole output instead:
    an item could be dropped alone only by renumbering the superseded_by indices.
    Recorded v2 runs had 0 of 429 texts and 1 of 350 quotes at a bound. Only a v2
    output is checked: the v1 control arm of the summary campaign shares this port and
    keeps its recorded behavior.
    """
    decoder = json.JSONDecoder()
    decoder.parse_string = grammar_string
    decoder.scan_once = py_make_scanner(decoder)
    try:
        data = decoder.decode(content)
    except (ValueError, RecursionError):
        return False
    if not isinstance(data, dict) or data.get("version") != PROMPT_VERSION:
        return False

    def cut(item, limit):
        if not isinstance(item, dict):
            return False
        quotes = item.get("quotes")
        return units(item.get("text")) >= limit or (
            isinstance(quotes, list) and any(units(q) >= QUOTE_MAX for q in quotes)
        )

    notes = data.get("notes")
    slots = notes.values() if isinstance(notes, dict) else ()
    items = [note for slot in slots if isinstance(slot, list) for note in slot]
    claims = data.get("assistant_claims")
    uncertain = data.get("uncertain")
    return (
        any(cut(item, TEXT_MAX) for item in items)
        or (isinstance(claims, list) and any(cut(item, TEXT_MAX) for item in claims))
        or (
            isinstance(uncertain, list)
            and any(cut(item, UNCERTAIN_MAX) for item in uncertain)
        )
    )


class GatewaySummarizer:
    """Count and generate through the caller's open client with thinking off, temperature 0 and a JSON schema."""

    def __init__(self, gateway, client, *, deadline, cache=None, clock=None):
        """Bind the verified gateway, its client, the request deadline and an optional owner-bound cache."""
        self.gateway, self.client = gateway, client
        self.deadline = deadline
        self.model_id = gateway.model_id
        self.clock = clock or asyncio.get_running_loop().time
        self.cache = cache

    async def count(self, messages):
        """Count summarizer input with the native template, thinking off."""
        try:
            return await self.gateway._count_input_tokens(
                self.client, messages, thinking=False
            )
        except FAILURES:
            raise SummaryUnavailable("gateway_error") from None

    async def generate(self, messages, schema):
        """Run one non-streaming schema-constrained completion and return content, finish reason and usage."""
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
        # Sealed outside FAILURES: a refusal must not read as a gateway error.
        # history_summary records pre-seal digests (source_sha256, pair_sha256);
        # its file hash is frozen by the summary v2 campaign, so the label lives here.
        payload, _ = seal_payload(payload, "summarizer")
        try:
            response = await self.client.post("/v1/chat/completions", json=payload)
            response.raise_for_status()
            if len(response.content) > RESPONSE_LIMIT:
                raise SummaryUnavailable("invalid_output")
            data = response.json()
            choice = data["choices"][0]
            if isinstance(choice["message"]["content"], str) and value_at_bound(
                choice["message"]["content"]
            ):
                raise SummaryUnavailable("invalid_output")
            return (
                choice["message"]["content"],
                choice.get("finish_reason"),
                data.get("usage") or {},
            )
        except FAILURES:
            raise SummaryUnavailable("gateway_error") from None

    def cache_get(self, key):
        """Read a cached raw output, or None without a cache."""
        return None if self.cache is None else self.cache.get(key)

    def cache_put(self, key, value):
        """Store a successful raw output when a cache is bound."""
        if self.cache is not None:
            self.cache.put(key, value)
