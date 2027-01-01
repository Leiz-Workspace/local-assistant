"""Offer an explicit same-CORE coding mode with bounded native reasoning and structural JSON, preserving first replies and existing approval boundaries."""

import json
import logging

import httpx

from apps.api.services.llama_gateway import LlamaGateway
from src.application.services.main_profiles import main_profile
from src.application.ports.inference import CompletionResult, InferenceFailure
from src.application.services.coding_workflow import SYSTEM, resolve_candidate
from src.infrastructure.inference.reasoning_profile import ReasoningProfileAdapter
from src.infrastructure.inference.structured_profile import StructuredProfileError

logger = logging.getLogger(__name__)
MODE = "coding_reasoning_v1"
V2_MODE = "coding_reasoning_v2"
FOCUS = " Use private reasoning to trace the selected visible tests and derive a general algorithm, including applicable boundary cases. Spend reasoning on utility behavior rather than enumerating these administrative constraints. Never hardcode example outputs or input values. Return only the final JSON; you have executed nothing."
CONTRACT = " Preserve the exact existing imports, logger binding, public function signatures and initial audit calls. Derive edge behavior from the supplied issue and selected tests. Check the proposed logic against that specification before returning; add no helpers, imports or default arguments."
PLAN_STEPS, PLAN_STEP_CHARS, REPLACEMENT_CHARS = 5, 512, 4096
# Host schema: the bounds the host accepts, checked on the decoded value.
SCHEMA = dict(
    type="object",
    properties=dict(
        plan=dict(
            type="array",
            items=dict(type="string", maxLength=PLAN_STEP_CHARS),
            maxItems=PLAN_STEPS,
        ),
        replacement=dict(type="string", maxLength=REPLACEMENT_CHARS),
    ),
    required=["plan", "replacement"],
    additionalProperties=False,
)


def grammar_schema(schema_bytes):
    """Return the sent decoding schema with every bound one past the host bound.

    llama.cpp compiles maxLength/maxItems into the grammar, so a value that reaches
    the grammar bound is closed there and still parses. With the grammar one past
    the host bound, any value the grammar had to close exceeds the host bound and
    is refused instead of being used as a complete (cut) file.
    """
    value = json.loads(schema_bytes)
    fields = value["properties"]
    fields["plan"]["maxItems"] = PLAN_STEPS + 1
    fields["plan"]["items"]["maxLength"] = PLAN_STEP_CHARS + 1
    fields["replacement"]["maxLength"] = REPLACEMENT_CHARS + 1
    return value


def grammar_chars(text):
    """Count characters as the grammar may: an escaped astral character is two units."""
    return len(text.encode("utf-16-le")) // 2


def within_host_bounds(value):
    """Refuse plan or replacement values over the host bounds, on the raw decoded strings."""
    return (
        type(value) is dict
        and type(value.get("plan")) is list
        and len(value["plan"]) <= PLAN_STEPS
        and all(
            type(step) is str and grammar_chars(step) <= PLAN_STEP_CHARS
            for step in value["plan"]
        )
        and type(value.get("replacement")) is str
        and grammar_chars(value["replacement"]) <= REPLACEMENT_CHARS
    )


def target_too_long(content):
    """Detect a workflow target source that no in-bound full-file replacement could hold."""
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return False
    rows = value.get("sources") if type(value) is dict else None
    return type(rows) is list and any(
        type(row) is dict
        and row.get("role") == "target"
        and type(row.get("source")) is str
        and grammar_chars(row["source"]) > REPLACEMENT_CHARS
        for row in rows
    )


class CodingRequest(ReasoningProfileAdapter):
    """Reuse spent-request, native identity, exact-content and joined HTTP ownership for one trusted utility-repair message snapshot."""

    def __init__(self, messages, *, profile="core", endpoint=None, transport=None):
        """Snapshot only the established two-message coding contract and reject caller-added roles or oversized inputs."""
        if (
            type(messages) is not list
            or len(messages) != 2
            or any(
                type(row) is not dict
                or set(row) != {"role", "content"}
                or type(row["content"]) is not str
                for row in messages
            )
            or messages[0] != dict(role="system", content=SYSTEM)
            or messages[1]["role"] != "user"
            or not messages[1]["content"].strip()
            or sum(len(row["content"].encode()) for row in messages) > 32768
        ):
            raise StructuredProfileError("input")
        if target_too_long(messages[1]["content"]):
            logger.warning("coding_reasoning_target_over_replacement_bound")
            raise StructuredProfileError("input")
        self.messages = json.loads(json.dumps(messages))
        self.messages[0]["content"] += CONTRACT
        super().__init__(
            profile=profile,
            schema=SCHEMA,
            endpoint=endpoint,
            transport=transport,
            timeout=55,
        )
        logger.info("coding_reasoning_request_bound mode=%s", MODE)

    def payload(self, text, images, stream):
        """Keep the complete original source-only conversation and structural shape without answer enums or hidden-test data."""
        if text != self.messages[1]["content"] or images or stream:
            raise StructuredProfileError("input")
        value = super().payload(text, images, stream)
        value["messages"] = json.loads(json.dumps(self.messages))
        value["response_format"]["schema"] = grammar_schema(self.schema_bytes)
        return value


class CodingReasoningAdapter:
    """Implement only the named coding mode; never impersonate fast, select a model or activate an API route."""

    _mode = MODE
    _request_class = CodingRequest

    def __init__(self, *, endpoint=None, transport=None):
        """Bind trusted native test seams without network activity, configuration writes or model loading."""
        self.endpoint, self.transport = endpoint, transport
        self.last_attempt = None
        logger.info("coding_reasoning_adapter_initialized mode=%s", self._mode)

    async def complete(self, *, profile, messages, preset, temperature, max_tokens):
        """Count the exact thinking prompt, make one native request and preserve its original complete JSON without repair or retry."""
        if (
            not main_profile(profile)
            or preset != self._mode
            or type(temperature) not in (int, float)
            or temperature != 0
            or type(max_tokens) is not int
            or max_tokens != 2048
        ):
            raise InferenceFailure(
                "Unsupported coding mode.", code="coding_reasoning_scope"
            )
        try:
            attempt = self._request_class(
                messages,
                profile=profile,
                endpoint=self.endpoint,
                transport=self.transport,
            )
            self.last_attempt = attempt
            gateway = LlamaGateway(
                attempt.endpoint, attempt.model, transport=self.transport
            )
            async with httpx.AsyncClient(
                base_url=attempt.endpoint,
                transport=self.transport,
                trust_env=False,
                timeout=10,
            ) as client:
                count = await gateway._count_input_tokens(
                    client, attempt.messages, thinking=True
                )
            if count + attempt.max_tokens + 256 > 32768:
                raise StructuredProfileError("input")
            result = await attempt.complete(attempt.messages[1]["content"])
            if not within_host_bounds(result.value):
                logger.warning("coding_reasoning_value_over_host_bound")
                raise StructuredProfileError("content")
            resolve_candidate(result.content)
        except (
            StructuredProfileError,
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            logger.warning("coding_reasoning_failed kind=%s", type(exc).__name__)
            raise InferenceFailure(
                "Coding reasoning request rejected.", code="coding_reasoning_failed"
            ) from None
        logger.info(
            "coding_reasoning_completed input_tokens=%d output_tokens=%d",
            result.input_tokens,
            result.output_tokens,
        )
        return CompletionResult(
            result.content,
            result.model_id,
            self._mode,
            "stop",
            result.input_tokens,
            result.output_tokens,
            latency_ms=int(result.wall_seconds * 1000),
        )


class CodingRequestV2(CodingRequest):
    """Preserve the first-mode contract while explicitly reserving1536reasoning tokens within the original2048token workflow upper bound."""

    def __init__(self, messages, *, profile="core", endpoint=None, transport=None):
        """Bind a separately named bounded hypothesis without mutating first-mode schemas, source messages or default configuration."""
        super().__init__(
            messages, profile=profile, endpoint=endpoint, transport=transport
        )
        self.messages[0]["content"] += FOCUS
        self.max_tokens = 2048
        logger.info("coding_reasoning_v2_request_bound total=2048 reasoning=1536")

    def payload(self, text, images, stream):
        """Set only the preregistered reasoning budget while keeping exact source roles, structural shape and unchanged final values."""
        value = super().payload(text, images, stream)
        value["reasoning_budget_tokens"] = 1536
        return value


class CodingReasoningV2Adapter(CodingReasoningAdapter):
    """Expose the larger bounded mode only through its distinct host-selected identity and fresh source/oracle qualification."""

    _mode = V2_MODE
    _request_class = CodingRequestV2
