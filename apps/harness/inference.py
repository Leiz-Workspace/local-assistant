"""Reuse approved llama.cpp profiles and exact preset budgets for product chat and streaming."""

import asyncio
import contextlib
import json
import logging

import httpx

from apps.api.core.deployment import active_profile
from apps.api.core.model_config import get_model_profile
from apps.api.runtime.presets import (
    ANSWER_RESERVE,
    CONTEXT_RESERVE,
    CONTEXT_SIZE,
    PresetError,
    RuntimePreset,
    build_generation_params,
    calculate_budget,
    classify_completion,
    get_preset,
)
from apps.api.services.llama_gateway import GatewayError, LlamaGateway
from apps.harness.compact import CompactSummarizer
from apps.harness.summarizer import GatewaySummarizer
from src.application.services import capabilities, compact_summary
from src.application.services.context_composer import compose_context
from src.application.services.context_usage import (
    account,
    budget_view,
    build_usage,
    category_tokens,
)
from src.application.services.context_inspection import inspect_context
from src.application.services.context_reduction import HistoryPolicy
from src.application.services.context_reduction import (
    input_limit as reduced_input_limit,
)
from src.application.services import review_output_contract as review_contract
from src.application.services.special_literals import require_current_binding
from src.application.services.source_output_contract import (
    NAME,
    SourceContractError,
    quote_catalog,
    response_schema,
    validate_completion,
    digest,
)
from src.application.ports.inference import InferenceFailure
from src.infrastructure.inference.core_request_seal import seal_payload

LOGGER = logging.getLogger(__name__)


class IncompleteCompletion(GatewayError):
    """Report a native stream that ended without a verified complete answer."""

    code = "incomplete_completion"

    def __init__(self, status, partial=None, capped=False):
        """Keep the finite completion classification.

        ``partial`` is the unfinished text of a structured plan, kept only so the host can
        classify its prefix; it is never logged. ``capped`` is True when a host output cap
        below the plan's own budget cut the reply.
        """
        super().__init__(self.code)
        self.status = status
        self.partial = partial if isinstance(partial, str) else None
        self.capped = capped is True


class ContextDoesNotFit(IncompleteCompletion):
    """The larger budget of a level would drop messages or evidence the first step had."""

    def __init__(self):
        super().__init__("CONTEXT")


# What a thinking answer must hold as the step before it did.
CONTEXT_KEPT = ("retained_messages", "trimmed_messages", "included_evidence")
# The levels that think before the final answer (ADR-250). Deep needs far more free room than
# Balanced, so a long conversation it cannot hold is thought about at the smaller budget.
THINKING_LEVELS = {"balanced": ("balanced",), "deep": ("deep", "balanced")}


def verify_stream_completion(finish_reason, parts):
    """Classify the streamed answer as the non-stream gateway does and refuse anything but PASS."""
    status = classify_completion(
        {
            "choices": [
                {
                    "finish_reason": finish_reason,
                    "message": {"content": "".join(parts)},
                }
            ]
        }
    )
    if status != "PASS":
        LOGGER.warning("product_stream_incomplete status=%s", status)
        raise IncompleteCompletion(status)


COMPAT_STREAM_BYTES = 262144
STREAM_BYTES_PER_TOKEN = 1024


def stream_limits(plan, product):
    """Return the SSE byte cap and timeout for one stream.

    The pinned-UI compatibility stream keeps its historical 256 KiB / 120 s bounds. The
    product stream scales with the granted output: llama.cpp spends about 250-300 bytes of
    SSE framing per generated token (reasoning included), so 1 KiB per granted token plus the
    historical base stays finite (about 33 MiB at the 32k context) without cutting long
    presets early. Its timeout is 60 s plus one second per 16 granted tokens, between 120 s
    and the gateway's 1200 s read timeout.
    """
    if not product:
        return COMPAT_STREAM_BYTES, 120.0
    seconds = min(1200.0, max(120.0, 60.0 + plan.max_tokens / 16))
    return COMPAT_STREAM_BYTES + plan.max_tokens * STREAM_BYTES_PER_TOKEN, seconds


def input_ceiling(preset, max_tokens, history_policy):
    """Return the input ceiling enforced for this request's composition path.

    The default path fits input while the output plan still has room for the answer reserve
    plus any finite reasoning budget (context_inspection._budget). The history-policy path
    reserves the full preset output first (context_reduction.input_limit).
    """
    if history_policy is not None:
        return reduced_input_limit(preset, max_tokens)
    config = get_preset(preset)
    finite = (
        config.thinking
        and config.reasoning_budget is not None
        and config.reasoning_budget >= 0
    )
    floor = ANSWER_RESERVE + (config.reasoning_budget if finite else 0)
    return CONTEXT_SIZE - CONTEXT_RESERVE - floor


def product_choices(event):
    """Keep only text, reasoning and finish fields from one upstream SSE event."""
    choices = []
    for choice in event.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta") or {}
        kept = {
            key: delta[key]
            for key in ("content", "reasoning_content")
            if isinstance(delta.get(key), str) and delta[key]
        }
        item = {"delta": kept} if kept else {}
        if isinstance(choice.get("finish_reason"), str):
            item["finish_reason"] = choice["finish_reason"]
        if item:
            choices.append(item)
    return choices


def product_usage(event):
    """Return the final usage counters, if this upstream event carries them."""
    usage = event.get("usage")
    if not isinstance(usage, dict):
        return None
    counters = {
        key: usage[key]
        for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        if type(usage.get(key)) is int
    }
    return counters or None


def sse(value, event=None):
    """Encode one JSON SSE frame."""
    head = f"event: {event}\n" if event else ""
    return (head + "data: " + json.dumps(value, ensure_ascii=False) + "\n\n").encode()


MAX_SSE_LINE_BYTES = 262144


async def sse_lines(response, deadline, byte_limit):
    """Yield upstream SSE lines split only on LF (CR stripped), so U+2028/U+0085 stay inside a frame.

    Each read is bounded by the absolute deadline; the bound never spans a consumer yield.
    """
    chunks = response.aiter_bytes()
    buffer, total = b"", 0
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                chunk = await anext(chunks, None)
        except TimeoutError:
            raise GatewayError("stream_timeout") from None
        if chunk is None:
            break
        total += len(chunk)
        if total > byte_limit:
            raise GatewayError("stream_limit")
        buffer += chunk
        while (index := buffer.find(b"\n")) != -1:
            line, buffer = buffer[:index], buffer[index + 1 :]
            yield decode_sse_line(line)
        if len(buffer) > MAX_SSE_LINE_BYTES:
            raise GatewayError("stream_limit")
    if buffer:
        yield decode_sse_line(buffer)


def decode_sse_line(line):
    """Decode one LF-terminated upstream line; malformed bytes are an upstream fault."""
    if line.endswith(b"\r"):
        line = line[:-1]
    if len(line) > MAX_SSE_LINE_BYTES:
        raise GatewayError("stream_limit")
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        raise GatewayError("invalid_stream") from None


def upstream_event(value):
    """Parse one upstream data payload; malformed JSON is a gateway fault, never a client error."""
    try:
        event = json.loads(value)
    except ValueError:
        raise GatewayError("invalid_stream") from None
    if not isinstance(event, dict):
        raise GatewayError("invalid_stream")
    return event


# Read only by the registered runner benchmarks/scripts/file_code_r1.py, whose bytes and
# recorded digest of this text are evidence (ADR-222 §8); no request carries it.
FILE_CODE_POLICY_LINE = (
    "- The user's files are in code.run's working directory: to answer from their exact "
    "content or to change or add to one, call code.run (inspect, save an edited copy, which "
    "the host names, check), again with a different program when needed; the original is "
    "never changed. Other file writes or deletions cannot be done: call no tool for them.\n"
)
# The creation tools that write a document; an image or a song carries no sourced facts.
DOCUMENT_CREATE_TOOLS = frozenset(
    capabilities.names(group="document", order=capabilities.CREATE_ORDER)
)


# The context composer accepts at most four evidence blocks per request.
EVIDENCE_SLOTS = 4


def timings_fields(timings):
    """Integer llama.cpp prompt-cache timings for the audit log; missing fields are -1."""
    timings = timings if isinstance(timings, dict) else {}

    def number(key):
        value = timings.get(key)
        return value if isinstance(value, (int, float)) and value >= 0 else -1

    return (
        int(number("prompt_n")),
        int(number("cache_n")),
        float(number("prompt_ms")),
        int(number("predicted_n")),
    )


def compact_frame(report):
    """The context frame's ``compact`` object, or None without a compact context."""
    compact = report.get("compact")
    if not isinstance(compact, dict):
        return None
    return {
        "applied": compact.get("summary_sha256") is not None,
        "summary_tokens": compact.get("summary_tokens"),
        "covered_pairs": compact.get("covered_pairs", 0),
    }


class ProductInference:
    """Own finite requests to the active profile without changing the established gateway or model configuration."""

    def __init__(self, *, transport=None, profile=None):
        """Allow isolated HTTP transports for tests; profile None means the deployment profile."""
        self.transport, self.profile = transport, profile

    async def prepare(
        self,
        messages,
        *,
        preset="fast",
        max_tokens=None,
        skill=None,
        evidence=(),
        context_strategy="evidence-first",
        output_contract="text",
        review_target=None,
        history_policy=None,
        archive=None,
        recall=None,
        summary_deadline=None,
        summary_cache=None,
        summary_debug=False,
        inspect_layers=False,
        now=None,
        memory=None,
        required_evidence=(),
        answer_language=False,
        clock_time=None,
        calendar=None,
        identity=False,
        instructions=None,
        compact=None,
        turn_tools=(),
        auto_compact=None,
        usage=None,
        files_note=False,
        host_outline=None,
        host_note=None,
    ):
        """Verify the loaded model and fit actual templated input to one resolved preset.

        ``required_evidence`` lists evidence indices (a tool result) the answer must not lose;
        if the context leaves one out, the turn fails instead of answering without it.
        ``identity`` is true only for a user-visible text answer (complete, product stream
        with the text contract): it sends the Aevra answer policy; every decision, plan or
        structured-contract request keeps the measured policy bytes (ADR-206).
        ``instructions`` is the rendered AEVRA.md block; empty adds nothing (ADR-207).
        ``compact`` and ``turn_tools`` select the ADR-208 compact path and host stubs.
        ``usage`` ({"request", "detail", "probe", "preset_assumed"}) adds the per-category
        accounting as ``report["usage"]`` (``auto_compact`` sets its threshold); an answer
        request reports ``None`` when accounting fails, a draft request raises.
        ``files_note`` and ``host_outline`` (ADR-222 §12.6, §12.7) reach the composer only
        when set, on files-layout agent steps, and so does ``host_note`` (ADR-248 §6).
        """
        config = get_model_profile(self.profile or active_profile())
        gateway = LlamaGateway(config["base_url"], config["model_id"], self.transport)
        async with httpx.AsyncClient(
            base_url=gateway.base_url,
            transport=self.transport,
            timeout=gateway._timeout(),
            trust_env=False,
        ) as client:
            await gateway._verify_model(client)
            selected = RuntimePreset(preset)
            if selected == RuntimePreset.AUTO:
                selected = (await gateway._select_auto_preset(client, messages)).preset

            async def count(candidate):
                """Count the exact approved backend template with the resolved thinking mode."""
                return await gateway._count_input_tokens(
                    client, candidate, thinking=get_preset(selected).thinking
                )

            summarizer = None
            if (
                history_policy is not None
                and summary_deadline is not None
                and HistoryPolicy.model_validate(history_policy).evicted_summary
            ):
                summarizer = GatewaySummarizer(
                    gateway, client, deadline=summary_deadline, cache=summary_cache
                )
            extra = {}
            if compact is not None:
                extra["compact"] = compact
            if turn_tools:
                extra["turn_tools"] = turn_tools
            if usage is not None:
                extra["layout"] = True
            if files_note is True:
                extra["files_note"] = True
            if host_outline is not None:
                extra["host_outline"] = host_outline
            if host_note:
                extra["host_note"] = host_note
            fitted, report = await compose_context(
                messages,
                count_tokens=count,
                preset=selected,
                max_tokens=max_tokens,
                skill=skill,
                evidence=evidence,
                strategy=context_strategy,
                output_contract=output_contract,
                review_target=review_target,
                history_policy=history_policy,
                archive=archive,
                recall=recall,
                summarizer=summarizer,
                summary_debug=summary_debug,
                now=now,
                memory=memory,
                answer_language=answer_language,
                clock_time=clock_time,
                calendar=calendar,
                identity=identity,
                instructions=instructions,
                **extra,
            )
            layout = report.pop("usage_layout", None)
            if usage is not None:
                report["usage"] = await self.account_usage(
                    fitted,
                    report,
                    layout,
                    count,
                    usage=usage,
                    preset=selected.value,
                    max_tokens=max_tokens,
                    history_policy=history_policy,
                    auto_compact=auto_compact,
                )
            if inspect_layers:
                report["inspection"] = await inspect_context(
                    messages,
                    fitted,
                    report,
                    count_tokens=count,
                    preset=selected,
                    max_tokens=max_tokens,
                    skill=skill,
                    evidence=evidence,
                    output_contract=output_contract,
                    identity=identity,
                    instructions=instructions,
                    memory=memory,
                    host_note=host_note,
                )
        # A duplicate is left out because the same bytes are already in the context, but
        # only if its first copy was actually included: the composer marks a later copy a
        # duplicate even when the first copy was itself omitted (token or byte limit).
        present = {entry["sha256"] for entry in report.get("included_evidence", [])}
        omitted = {
            entry["index"]
            for entry in report.get("omitted_evidence", [])
            if entry.get("reason") != "duplicate_evidence"
            or entry.get("sha256") not in present
        }
        if omitted & set(required_evidence):
            LOGGER.warning(
                "product_required_evidence_omitted preset=%s", selected.value
            )
            raise InferenceFailure(
                "Required tool evidence does not fit the model context.",
                code="tool_evidence_omitted",
                status_code=422,
            )
        report["preset_selected"] = selected.value
        report["model_id"] = config["model_id"]
        return gateway, fitted, report

    async def account_usage(
        self,
        fitted,
        report,
        layout,
        count,
        *,
        usage,
        preset,
        max_tokens,
        history_policy,
        auto_compact,
    ):
        """Build the schema-1 usage object of one composed request (ADR-208 §4.1)."""
        started = asyncio.get_running_loop().time()
        draft = usage.get("request") == "draft"
        try:
            accounted = await account(
                fitted,
                layout,
                count,
                input_tokens=report["input_tokens"],
                detail=usage.get("detail") is True,
            )
            untrimmed = report["input_tokens"]
            calls = accounted["calls"]
            if layout and layout.get("untrimmed"):
                untrimmed = await count(layout["untrimmed"])
                calls += 1
            report["usage_calls"] = calls
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if draft:
                raise
            LOGGER.warning("context_usage_failed error=%s", type(error).__name__)
            return None
        trimmed_pairs = (
            layout.get("trimmed_pairs", 0)
            if layout
            else (report.get("trimmed_messages") or 0) // 2
        )
        budget = budget_view(
            input_limit=input_ceiling(preset, max_tokens, history_policy),
            preset=preset,
            max_tokens=max_tokens,
            input_tokens=report["input_tokens"],
            auto_compact=auto_compact,
        )
        result = build_usage(
            request="draft" if draft else "answer",
            accounted=accounted,
            budget=budget,
            preset=preset,
            input_tokens=report["input_tokens"],
            untrimmed_tokens=untrimmed,
            trimmed_pairs=trimmed_pairs,
            fallback="fallback_dropped_pairs" in report
            and report["fallback_dropped_pairs"] > 0,
            probe=usage.get("probe") is True,
            preset_assumed=usage.get("preset_assumed") is True,
        )
        if isinstance(report.get("compact"), dict) and accounted["exact"]:
            summary = category_tokens(result, "summary")
            if report["compact"]["covered_pairs"] and summary:
                report["compact"]["summary_tokens"] = summary
        LOGGER.info(
            "context_usage_accounted request=%s tokens=%d calls=%d exact=%s ms=%d",
            result["request"],
            report["input_tokens"],
            calls,
            accounted["exact"],
            round(1000 * (asyncio.get_running_loop().time() - started)),
        )
        return result

    async def usage(
        self, messages, *, detail=False, probe=False, preset_assumed=False, **options
    ):
        """Account a draft request exactly as the answer stream would compose it.

        No generation and no admission: llama-server answers /apply-template and
        /tokenize on its HTTP threads. Returns (usage, count calls). Counter failures
        propagate.
        """
        require_current_binding()
        _, _, report = await self.prepare(
            messages,
            answer_language=True,
            identity=options.get("output_contract", "text") == "text",
            usage={
                "request": "draft",
                "detail": detail,
                "probe": probe,
                "preset_assumed": preset_assumed,
            },
            **options,
        )
        return report["usage"], report.get("usage_calls", 0)

    async def compact_candidates(self, pairs, *, keep_recent, preset):
        """Count the oldest pairs a compaction could cover, before it takes admission.

        Tokenizer calls only (like ``usage``), so a compaction that has nothing to cover is
        refused without preempting background work (ADR-208 §4.4.3).
        """
        require_current_binding()
        config = get_model_profile(self.profile or active_profile())
        gateway = LlamaGateway(config["base_url"], config["model_id"], self.transport)
        async with httpx.AsyncClient(
            base_url=gateway.base_url,
            transport=self.transport,
            timeout=gateway._timeout(),
            trust_env=False,
        ) as client:
            await gateway._verify_model(client)
            port = CompactSummarizer(gateway, client)
            kept = await compact_summary.split_recent(
                pairs, keep_recent, input_ceiling(preset, None, None), port.count
            )
            return len(pairs) - kept

    async def compact(
        self, pairs, *, offset, previous, turn_tools, keep_recent, preset, deadline
    ):
        """Run one summary v3 compaction on CORE (thinking off); return (summary, report)."""
        require_current_binding()
        config = get_model_profile(self.profile or active_profile())
        gateway = LlamaGateway(config["base_url"], config["model_id"], self.transport)
        loop = asyncio.get_running_loop()
        async with httpx.AsyncClient(
            base_url=gateway.base_url,
            transport=self.transport,
            timeout=gateway._timeout(),
            trust_env=False,
        ) as client:
            await gateway._verify_model(client)
            port = CompactSummarizer(
                gateway, client, deadline=deadline, clock=loop.time
            )
            return await compact_summary.compact(
                pairs,
                offset=offset,
                previous=previous,
                turn_tools=turn_tools,
                keep_recent=keep_recent,
                input_limit=input_ceiling(preset, None, None),
                port=port,
                clock=loop.time,
                deadline=deadline,
            )

    async def complete(self, messages, **options):
        """Return one verified gateway completion together with a redacted context report."""
        require_current_binding()
        contract_name = options.get("output_contract", "text")
        # Only a text answer carries the Aevra identity; the structured source and review
        # contracts were measured (HAR-008) with the decision policy and keep its bytes.
        gateway, fitted, report = await self.prepare(
            messages,
            answer_language=True,
            identity=contract_name == "text",
            **options,
        )
        review_mode = contract_name in {
            review_contract.NAME,
            review_contract.QUOTE_FIRST_NAME,
        }
        if contract_name == NAME or review_mode:
            catalog = quote_catalog(
                options.get("evidence", ()), report["included_evidence"]
            )
            if review_mode:
                catalog = review_contract.target_catalog(
                    catalog, options.get("review_target")
                )
                schema = review_contract.response_schema(
                    catalog,
                    quote_first=contract_name == review_contract.QUOTE_FIRST_NAME,
                )
            else:
                schema = response_schema(catalog)
            plan = calculate_budget(
                preset=report["preset_selected"],
                input_tokens=report["input_tokens"],
                requested_max_tokens=options.get("max_tokens"),
            )
            payload = build_generation_params(plan)
            payload.update(
                model=gateway.model_id,
                messages=fitted,
                # A thinking preset keeps its own sampling (THINKING_SAMPLING).
                temperature=payload.get("temperature", 0.7),
                stream=False,
                response_format={
                    "type": "json_schema",
                    "json_schema": {"schema": schema},
                },
            )
            payload, _ = seal_payload(payload, "harness_structured")
            async with httpx.AsyncClient(
                base_url=gateway.base_url,
                transport=self.transport,
                timeout=gateway._timeout(),
                trust_env=False,
            ) as client:
                response = await client.post("/v1/chat/completions", json=payload)
                response.raise_for_status()
                if len(response.content) > 262144:
                    raise SourceContractError("source_contract_invalid")
                try:
                    result = response.json()
                except ValueError:
                    raise SourceContractError("source_contract_invalid") from None
            contract = (
                review_contract.validate_review(
                    result,
                    catalog,
                    options["review_target"],
                    contract_name=contract_name,
                )
                if review_mode
                else validate_completion(result, catalog)
            )
            contract["schema_sha256"] = digest(schema)
            report["output_contract"] = contract
            result["local_assistant"] = dict(
                preset=report["preset_selected"],
                thinking_requested=plan.thinking,
                reasoning_budget_requested=plan.reasoning_budget,
                max_tokens_requested=plan.max_tokens,
                input_tokens_counted=plan.input_tokens,
                context_size=plan.context_size,
                status="PASS",
                output_contract=contract_name,
            )
            LOGGER.info(
                "product_structured_inference_completed preset=%s",
                report["preset_selected"],
            )
            return result, report
        result = await gateway.complete(
            fitted,
            preset=report["preset_selected"],
            max_tokens=options.get("max_tokens"),
        )
        LOGGER.info("product_inference_completed preset=%s", report["preset_selected"])
        return result, report

    async def agent_call(
        self,
        messages,
        *,
        tools,
        thinking,
        evidence=(),
        now=None,
        memory=None,
        skill=None,
        required_evidence=(),
        clock_time=False,
        instructions=None,
        compact=None,
        turn_tools=(),
        max_output_tokens=None,
        files_note=False,
        host_outline=None,
        host_note=None,
        preset="unlimited",
        same_as=None,
        **_,
    ):
        """One agent step at the harness_agent seal site (ADR-212 §5.1).

        The host-built catalog becomes the native ``tools`` array; the model answers with
        native tool calls, plain text (the final answer) or both. ``thinking`` picks the
        plan: a call step sends preset fast, a thinking step sends ``preset``. With
        ``same_as``, the report of an earlier step over the same messages, a request that
        would hold less than that one is refused before the model runs. Returns
        ``(text, tool_calls, report)`` where ``tool_calls`` is the host's parsed list of
        ``{"name", "arguments"}`` dicts (possibly empty) and ``text`` the plain content
        (possibly empty). The template renders tool results sent back as role ``tool``
        inside <tool_response> tags; the host frames them with data_block before the seal
        ever sees the message (ADR-212 §3.2).
        """
        require_current_binding()
        extra = {}
        if compact is not None:
            extra["compact"] = compact
        if turn_tools:
            extra["turn_tools"] = turn_tools
        # ADR-222 §12.6/§12.7: the files task note and the host outline, only when given.
        if files_note is True:
            extra["files_note"] = True
        if host_outline is not None:
            extra["host_outline"] = host_outline
        # A call step keeps the measured fast plan (thinking off, bounded output). Both plans
        # keep the decision policy bytes (identity False, ADR-206).
        gateway, fitted, report = await self.prepare(
            messages,
            preset=preset if thinking else "fast",
            evidence=evidence,
            now=now,
            memory=memory,
            skill=skill,
            required_evidence=required_evidence,
            clock_time=clock_time,
            calendar=True,
            instructions=instructions,
            host_note=host_note,
            identity=False,
            **extra,
        )
        if same_as is not None and any(
            report.get(key) != same_as.get(key) for key in CONTEXT_KEPT
        ):
            raise ContextDoesNotFit()
        plan = calculate_budget(
            preset=report["preset_selected"],
            input_tokens=report["input_tokens"],
        )
        payload = build_generation_params(plan)
        if max_output_tokens is not None and max_output_tokens < payload["max_tokens"]:
            payload["max_tokens"] = max_output_tokens
        payload.update(
            model=gateway.model_id,
            messages=fitted,
            tools=tools,
            tool_choice="auto",
            stream=False,
        )
        payload, counts = seal_payload(payload, "harness_agent")
        async with httpx.AsyncClient(
            base_url=gateway.base_url,
            transport=self.transport,
            timeout=gateway._timeout(),
            trust_env=False,
        ) as client:
            response = await client.post("/v1/chat/completions", json=payload)
            response.raise_for_status()
            if len(response.content) > 262144:
                raise GatewayError("plan_too_large")
            try:
                result = response.json()
            except ValueError:
                raise GatewayError("invalid_response") from None
        status = classify_completion(result) if isinstance(result, dict) else "ERROR"
        # A tool-call reply carries its calls outside `content`, so an empty content with
        # calls is PASS, not INCOMPLETE; the gateway verifier never sees this site.
        # classify_completion is text-only (ADR-203 answer path): a finish reason other
        # than stop/length lands in UNVERIFIED. Live llama.cpp ends a call step with
        # finish_reason "tool_calls", so any choice carrying tool calls is a completed
        # agent step (ADR-212 §5.1).
        message = (
            result["choices"][0].get("message", {})
            if status != "ERROR" and result.get("choices")
            else {}
        )
        if (
            status in {"INCOMPLETE", "UNVERIFIED"}
            and isinstance(message, dict)
            and message.get("tool_calls")
        ):
            status = "PASS"
        if status == "INCOMPLETE":
            choice = result["choices"][0]
            raise IncompleteCompletion(
                status,
                choice.get("message", {}).get("content"),
                capped=choice.get("finish_reason") == "length",
            )
        if status != "PASS":
            LOGGER.warning("product_agent_call_incomplete status=%s", status)
            raise IncompleteCompletion(status, None)
        text = message.get("content") or ""
        calls = []
        for call in message.get("tool_calls") or ():
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                raise GatewayError("invalid_response")
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                # A native call whose arguments are not JSON is one invalid call: the
                # loop reports it as invalid_tool_args and the model sees the rejection.
                arguments = None
            calls.append({"name": function.get("name"), "arguments": arguments})
        timings = timings_fields(result.get("timings"))
        LOGGER.info(
            "product_agent_call_timings prompt_n=%d cache_n=%d prompt_ms=%.0f predicted_n=%d",
            *timings,
        )
        LOGGER.info(
            "product_agent_call_completed preset=%s calls=%d text=%d",
            report["preset_selected"],
            len(calls),
            len(text),
        )
        return text, calls, report

    async def think_answer(self, messages, *, preset, report, **options):
        """The final answer written again with thinking, or "" when the level gives none.

        ``messages`` and ``options`` are those of the step that wrote the first answer and
        ``report`` is its report. No tool is offered (ADR-250). A level that would drop part
        of that context is passed over for the next smaller one.
        """
        for level in THINKING_LEVELS.get(preset, ()):
            try:
                text, _, _ = await self.agent_call(
                    messages,
                    tools=[],
                    thinking=True,
                    preset=level,
                    same_as=report,
                    **options,
                )
                return text
            except ContextDoesNotFit:
                reason = "trimmed"
            except InferenceFailure as error:
                if error.code != "context_overflow":
                    raise
                reason = error.code
            LOGGER.info(
                "product_thinking_answer_no_room preset=%s reason=%s", level, reason
            )
        return ""

    async def plan(
        self,
        messages,
        *,
        schema,
        evidence=(),
        now=None,
        memory=None,
        skill=None,
        required_evidence=(),
        max_output_tokens=None,
        clock_time=False,
        instructions=None,
        compact=None,
        turn_tools=(),
        temperature=0,
        **_,
    ):
        """Ask CORE for one typed JSON plan under a response_format schema (ADR-202 D9).

        Preset fast (thinking off), temperature 0, non-stream, sealed at the existing
        ``harness_structured`` site; no tools key. Returns the raw JSON text of the single
        answer after checking that it finished; the caller validates it without repair.
        ``memory`` and ``skill`` go to the composer as on a chat turn;
        ``required_evidence`` names evidence the decision must not lose (the latest result).
        The content of a plan is host-built, so the clock minute is added only when the
        caller read a time question from the user's words (``clock_time``).
        ``compact`` and ``turn_tools`` reach the composer only when given (ADR-208 §4.5).
        ``temperature`` is above zero only for a story or a poem, whose wording is the
        model's own (ADR-238).
        """
        require_current_binding()
        extra = {}
        if compact is not None:
            extra["compact"] = compact
        if turn_tools:
            extra["turn_tools"] = turn_tools
        gateway, fitted, report = await self.prepare(
            messages,
            preset="fast",
            evidence=evidence,
            now=now,
            memory=memory,
            skill=skill,
            required_evidence=required_evidence,
            clock_time=clock_time,
            instructions=instructions,
            **extra,
        )
        try:
            budget = calculate_budget(
                preset=report["preset_selected"], input_tokens=report["input_tokens"]
            )
        except PresetError:
            raise InferenceFailure(
                "Input exceeds the preset capacity.",
                code="context_overflow",
                status_code=422,
            ) from None
        payload = build_generation_params(budget)
        capped = (
            max_output_tokens is not None and max_output_tokens < payload["max_tokens"]
        )
        if capped:
            # A shorter cap only; an unfinished reply raises IncompleteCompletion as usual.
            payload["max_tokens"] = max_output_tokens
        payload.update(
            model=gateway.model_id,
            messages=fitted,
            temperature=temperature,
            stream=False,
            response_format={"type": "json_schema", "json_schema": {"schema": schema}},
        )
        payload, _ = seal_payload(payload, "harness_structured")
        async with httpx.AsyncClient(
            base_url=gateway.base_url,
            transport=self.transport,
            timeout=gateway._timeout(),
            trust_env=False,
        ) as client:
            response = await client.post("/v1/chat/completions", json=payload)
            response.raise_for_status()
            if len(response.content) > 262144:
                raise GatewayError("plan_too_large")
            try:
                result = response.json()
            except ValueError:
                raise GatewayError("invalid_response") from None
        status = classify_completion(result) if isinstance(result, dict) else "ERROR"
        if status != "PASS":
            LOGGER.warning("product_plan_incomplete status=%s", status)
            partial, length = None, False
            if status == "INCOMPLETE":
                # classify_completion already checked choices[0] is a dict.
                choice = result["choices"][0]
                length = choice.get("finish_reason") == "length"
                message = choice.get("message")
                if isinstance(message, dict):
                    partial = message.get("content")
            raise IncompleteCompletion(status, partial, capped=capped and length)
        message = result["choices"][0]["message"]
        if message.get("tool_calls"):
            raise GatewayError("unexpected_tool_call")
        LOGGER.info(
            "product_plan_timings prompt_n=%d cache_n=%d prompt_ms=%.0f predicted_n=%d",
            *timings_fields(result.get("timings")),
        )
        LOGGER.info(
            "product_plan_completed preset=%s input_tokens=%d",
            report["preset_selected"],
            report["input_tokens"],
        )
        return message["content"], report

    async def stream(
        self, messages, *, max_tokens=None, product=False, deadline=None, **options
    ):
        """Stream bounded native SSE and close the upstream request on cancellation or timeout.

        Without ``product`` this is the pinned-UI compatibility stream: preset fast unless
        given, upstream events forwarded unchanged. With ``product`` it honours the chat
        options, emits a context event first, forwards only text/reasoning/finish fields and
        the final usage, and scales its limits with the granted output. ``deadline`` (loop
        time) bounds the whole request; otherwise preparation gets 120 s and the upstream
        stream its preset-scaled time. No timeout scope ever spans a yield.
        """
        require_current_binding()
        options.setdefault("preset", "fast")
        if product:
            # Per-category accounting of the exact answer request (ADR-208 §4.4.4).
            options["usage"] = {"request": "answer"}
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout_at(deadline or loop.time() + 120):
                gateway, fitted, report = await self.prepare(
                    messages,
                    max_tokens=max_tokens,
                    answer_language=True,
                    identity=options.get("output_contract", "text") == "text",
                    **options,
                )
        except TimeoutError:
            raise GatewayError("stream_timeout") from None
        try:
            plan = calculate_budget(
                preset=report["preset_selected"],
                input_tokens=report["input_tokens"],
                requested_max_tokens=max_tokens,
            )
        except PresetError:
            raise InferenceFailure(
                "Input exceeds the preset capacity.",
                code="context_overflow",
                status_code=422,
            ) from None
        byte_limit, seconds = stream_limits(plan, product)
        if deadline is None:
            deadline = loop.time() + seconds
        payload = build_generation_params(plan)
        payload.update(model=gateway.model_id, messages=fitted, stream=True)
        if product:
            payload["stream_options"] = {"include_usage": True}
            receipt = report.get("history_policy") or {}
            yield sse(
                dict(
                    input_tokens=report["input_tokens"],
                    input_limit=input_ceiling(
                        report["preset_selected"],
                        max_tokens,
                        options.get("history_policy"),
                    ),
                    context_size=plan.context_size,
                    preset_selected=report["preset_selected"],
                    max_tokens=plan.max_tokens,
                    thinking=plan.thinking,
                    retained_messages=report.get("retained_messages"),
                    trimmed_messages=report.get("trimmed_messages"),
                    included_evidence=[
                        entry["index"] for entry in report.get("included_evidence", [])
                    ],
                    omitted_evidence=[
                        dict(index=entry["index"], reason=entry["reason"])
                        for entry in report.get("omitted_evidence", [])
                    ],
                    skill_sha256=report.get("skill_sha256"),
                    archive_id=(receipt.get("archive") or {}).get("id"),
                    usage=report.get("usage"),
                    compact=compact_frame(report),
                    fallback_dropped_pairs=report.get("fallback_dropped_pairs", 0),
                ),
                event="context",
            )
        payload, _ = seal_payload(payload, "harness_stream")
        finished, total = False, 0
        async with contextlib.AsyncExitStack() as stack:
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=gateway.base_url,
                    transport=self.transport,
                    timeout=gateway._timeout(),
                    trust_env=False,
                )
            )
            try:
                async with asyncio.timeout_at(deadline):
                    response = await stack.enter_async_context(
                        client.stream("POST", "/v1/chat/completions", json=payload)
                    )
            except TimeoutError:
                raise GatewayError("stream_timeout") from None
            response.raise_for_status()
            finish, parts, timings = None, [], None
            lines = await stack.enter_async_context(
                contextlib.aclosing(sse_lines(response, deadline, byte_limit))
            )
            async for line in lines:
                total += len(line.encode()) + 1
                if not line.startswith("data: "):
                    continue
                value = line[6:]
                if value == "[DONE]":
                    verify_stream_completion(finish, parts)
                    finished = True
                    yield b"data: [DONE]\n\n"
                    break
                event = upstream_event(value)
                if isinstance(event.get("timings"), dict):
                    timings = event["timings"]
                for choice in event.get("choices") or []:
                    if not isinstance(choice, dict):
                        raise GatewayError("invalid_stream")
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, dict):
                        raise GatewayError("invalid_stream")
                    if delta.get("tool_calls"):
                        raise GatewayError("unexpected_tool_call")
                    content = delta.get("content")
                    if isinstance(content, str):
                        parts.append(content)
                    if choice.get("finish_reason") is not None:
                        finish = choice["finish_reason"]
                if not product:
                    yield ("data: " + json.dumps(event) + "\n\n").encode()
                    continue
                choices = product_choices(event)
                if choices:
                    yield sse({"choices": choices})
                usage = product_usage(event)
                if usage is not None:
                    yield sse({"usage": usage})
        if not finished:
            raise GatewayError("incomplete_stream")
        LOGGER.info(
            "product_stream_timings prompt_n=%d cache_n=%d prompt_ms=%.0f predicted_n=%d",
            *timings_fields(timings),
        )
        LOGGER.info(
            "product_stream_completed bytes=%d product=%s preset=%s",
            total,
            product,
            report["preset_selected"],
        )
