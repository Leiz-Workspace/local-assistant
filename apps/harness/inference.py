"""Reuse approved llama.cpp profiles and exact preset budgets for product chat and streaming."""

import asyncio
import contextlib
import functools
import itertools
import json
import logging
import math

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
from apps.harness import turn_clock
from apps.harness.compact import CompactSummarizer
from apps.harness.core_pool import working
from apps.harness.recall import is_recalled
from apps.harness.summarizer import GatewaySummarizer
from src.application.services import capabilities, compact_summary
from src.application.services.context_files import is_file
from src.application.services.context_composer import compose_context
from src.application.services.context_usage import (
    account,
    budget_view,
    build_usage,
    category_tokens,
)
from src.application.services.context_inspection import inspect_context
from src.application.services.earlier_files import (
    is_earlier_files,
    names_only,
    shown_parts,
)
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


class KeptReply(httpx.AsyncBaseTransport):
    """Pass requests on and keep the last reply, a completion: the gateway drops a cut one."""

    def __init__(self, inner):
        """Send through ``inner``, or as a client without a transport does."""
        self.inner = inner or httpx.AsyncHTTPTransport(trust_env=False)
        self.reply = None

    async def handle_async_request(self, request):
        """Pass one request on."""
        self.reply = await self.inner.handle_async_request(request)
        await self.reply.aread()
        return self.reply

    async def aclose(self):
        """Close what sends."""
        await self.inner.aclose()

    def cut_text(self):
        """The text of a completion that reached its output limit, or None."""
        try:
            (choice,) = self.reply.json()["choices"]
            text = choice["message"]["content"]
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        return text if choice.get("finish_reason") == "length" else None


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


# The levels that think before the final answer (ADR-250). Deep needs far more free room than
# Balanced, so a long conversation it cannot hold is thought about at the smaller budget.
THINKING_LEVELS = {"balanced": ("balanced",), "deep": ("deep", "balanced")}
# The levels an agent turn's answer may go down to when the asked one leaves too little room.
ANSWER_LEVELS = {
    "deep": ("deep", "balanced", "fast"),
    "balanced": ("balanced", "fast"),
    "auto": ("auto", "fast"),
}
# Stands in an agent step for evidence that has no room even without the earlier pairs.
UNREAD_TEXT = (
    "[text left out here: it does not fit beside this request, so you have not read it. Do not "
    "guess what it says. Read the part you need with a file tool when one is offered; "
    "otherwise tell the user it was not read.]"
)
# Closes an answer written without the text of the turn's latest tool result.
RESULT_LEFT_OUT_ANSWER = (
    "\n\n**Lưu ý:** tin nhắn này quá dài, không còn chỗ cho kết quả công cụ mới nhất, nên câu "
    "trả lời trên không dựa vào kết quả đó."
)
# How often one step whose call was cut by the window is sent again with more room.
CUT_CALL_RESENDS = 2
# Room taken from this turn's files each time CORE refuses a step that holds them.
SQUEEZE_TOKENS = 2048
# How many tokens CORE names for each place of an answer whose likelihood is asked for.
TOP_TOKENS = 12
# The chat template's own words around a tool list (configs/chat_templates), rounded up.
TOOL_TEXT_BYTES = 1100
# Thinking within this share of its budget counts as cut: the size is an estimate.
BUDGET_USED_SHARE = 0.95


def holds_less(report, before):
    """Whether a request left out messages or evidence that the one ``before`` it held."""

    earlier = (before.get("earlier_files") or {}).get("index")

    def texts(rows):
        """The digests of the evidence that reached a request, earlier files apart."""
        return {
            row["sha256"]
            for row in rows["included_evidence"]
            if row["index"] != earlier
        }

    return (
        report["retained_messages"] < before["retained_messages"]
        or report["trimmed_messages"] > before["trimmed_messages"]
        or not texts(before) <= texts(report)
    )


def lost_evidence(report):
    """The indices of the evidence whose text is nowhere in the request.

    A duplicate is left out because the same bytes are already in the context, but only if its
    first copy was actually included: the composer marks a later copy a duplicate even when
    the first copy was itself omitted (token or byte limit).
    """
    present = {entry["sha256"] for entry in report.get("included_evidence", [])}
    return {
        entry["index"]
        for entry in report.get("omitted_evidence", [])
        if entry.get("reason") != "duplicate_evidence"
        or entry.get("sha256") not in present
    }


def tool_tokens(tools):
    """A high guess of what a tool list adds to the prompt; /apply-template does not count it."""
    if not tools:
        return 0
    size = len(json.dumps(tools, ensure_ascii=False).encode("utf-8", "replace"))
    return math.ceil((size + TOOL_TEXT_BYTES) / 3)


def unread_item(raw):
    """One piece of evidence without its text: what it is, and that it was not read."""
    head = raw.split(b"\n", 1)[0][:512].decode("utf-8", "ignore")
    return (head + "\n\n" + UNREAD_TEXT).encode("utf-8")


def cut_by_window(reply, allowed, wanted):
    """Whether a tool call was cut although the level's own output limit was not reached.

    ``allowed`` is the output sent, ``wanted`` the level's limit (None: no limit). CORE also
    stops at the end of the window, because the tool list is in no count of the host.
    """
    try:
        choice = reply["choices"][0]
        if choice["finish_reason"] != "length" or not choice["message"]["tool_calls"]:
            return False
    except (KeyError, IndexError, TypeError):
        return False
    made = (reply.get("usage") or {}).get("completion_tokens")
    stopped = isinstance(made, int) and 0 < made < allowed
    return stopped or (wanted is not None and allowed < wanted)


def over_context(response):
    """Whether CORE refused a prompt longer than its window (llama.cpp's own error type)."""
    if response.status_code != 400:
        return False
    try:
        error = response.json()["error"]
        return error["type"] == "exceed_context_size_error"
    except (ValueError, KeyError, TypeError):
        return False


def log_thinking(message, timings, plan):
    """Log how much of a finite thinking budget was used; True when all of it was.

    Sizes only, never the text.
    CORE reports only the whole output (``predicted_n``), so the thinking gets the share its
    text has. Without that text or that number there is nothing to estimate and no line.
    """
    thought = message.get("reasoning_content") if isinstance(message, dict) else None
    total, budget = timings_fields(timings)[3], plan.reasoning_budget
    if not plan.thinking or not budget or budget < 0 or total <= 0:
        return False
    if not isinstance(thought, str) or not thought:
        return False
    size = len(thought.encode("utf-8", "replace"))
    rest = len(str(message.get("content") or "").encode("utf-8", "replace"))
    used = round(total * size / (size + rest))
    cut = used >= budget * BUDGET_USED_SHARE
    LOGGER.info(
        "product_agent_call_thinking preset=%s estimated_tokens=%d budget=%d used_up=%d",
        plan.preset.value,
        used,
        budget,
        cut,
    )
    return cut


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


# The user's files one message may carry; the composer's own default stays four blocks.
MAX_ATTACHMENTS = 10
# Tool results and earlier pictures always have these places beside the files.
RESULT_SLOTS = 4
# Evidence blocks of one request: the files, those places, the exact words of earlier turns or
# conversations (ADR-255) and the block of earlier files.
EVIDENCE_SLOTS = MAX_ATTACHMENTS + RESULT_SLOTS + 2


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


def shortened_frame(report):
    """The context frame's files shown only by their start; nothing when all went whole."""
    places = {row["index"] for row in report.get("shortened") or ()}
    places.update(report.get("cut_evidence") or ())
    return (
        {"shortened": [dict(index=place) for place in sorted(places)]} if places else {}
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
        turn_rows=None,
        turn_only=False,
        dropped=False,
        reserved_tokens=0,
        attachments=(),
        shorten=True,
        shrink_earlier=True,
        spare_tokens=0,
        keep_sent=False,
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
        ``turn_rows`` is the length of an agent turn that holds a host reminder and
        ``turn_only`` leaves out every pair before the turn; ``dropped`` reports the pairs
        left out for lack of room also without ``compact``;
        ``reserved_tokens`` is added to every count, for prompt parts outside the messages.
        ``shorten`` sends the start of this turn's files when they do not fit together, with
        the file ids ``attachments`` (the same items as ``evidence``) name;
        ``shrink_earlier`` lets the block of earlier files give way and ``spare_tokens`` is
        room both leave free (ADR-252). ``keep_sent`` leaves the evidence as it was sent in
        ``report["sent_evidence"]``, for a second request over the same texts.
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
                return reserved_tokens + await gateway._count_input_tokens(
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
            extra = {"dropped": True} if dropped else {}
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
            if turn_rows is not None:
                extra["turn_rows"] = turn_rows
            if turn_only:
                extra["turn_only"] = True
            if len(evidence) > 4:
                extra["evidence_limit"] = EVIDENCE_SLOTS
            if shorten and any(is_file(raw) for raw in evidence):
                extra["shorten"] = True
                if len(attachments) == len(evidence):
                    extra["evidence_names"] = attachments
            if not shrink_earlier:
                extra["shrink_earlier"] = False
            if spare_tokens:
                extra["spare_tokens"] = spare_tokens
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
            sent = report.pop("sent_evidence", evidence)
            if keep_sent:
                report["sent_evidence"] = tuple(sent)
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
                    evidence=sent,
                    output_contract=output_contract,
                    identity=identity,
                    instructions=instructions,
                    memory=memory,
                    host_note=host_note,
                    **({"evidence_limit": EVIDENCE_SLOTS} if len(sent) > 4 else {}),
                )
        if lost_evidence(report) & set(required_evidence):
            LOGGER.warning(
                "product_required_evidence_omitted preset=%s", selected.value
            )
            raise InferenceFailure(
                "Required tool evidence does not fit the model context.",
                code="tool_evidence_omitted",
                status_code=422,
            )
        if any(
            is_recalled(evidence[row["index"]]) for row in report["included_evidence"]
        ):
            # The route names these conversations under the answer (ADR-255).
            report["recalled"] = True
        report["preset_selected"] = selected.value
        report["model_id"] = config["model_id"]
        return gateway, fitted, report

    async def prepare_answer(self, messages, *, steps_down=None, **options):
        """``prepare`` for a visible answer; an agent turn's answer gives way step by step.

        ``steps_down`` (routes.agent_answer_options) comes with an agent turn whose own steps
        left little room. ``wanted``: evidence for which a smaller level is chosen before any
        of it is lost. ``shorter``: shorter forms of the first item, the latest result, the
        last one saying only that it was left out. ``note``: a host note given up last.
        Long files are cut to fit only after no level holds them whole (ADR-252).
        """
        if steps_down is None:
            return await self.prepare(messages, **options)
        evidence = list(options.pop("evidence", None) or ())
        required = options.pop("required_evidence", ())
        plain_note = options.pop("host_note", None)
        asked = options.pop("preset", "fast")
        levels = ANSWER_LEVELS.get(asked, (asked,))
        note = (plain_note or "") + steps_down.get("note", "") or None
        shorter = steps_down.get("shorter", ())
        forms = [evidence, *([item, *evidence[1:]] for item in shorter)]
        tries = [(level, evidence, steps_down["wanted"], note) for level in levels]
        whole = len(tries)
        # What fits at no level is no reason for a smaller one: a level is good enough when it
        # holds as much of the evidence as the smallest does.
        tries += [(level, evidence, None, note) for level in levels[:-1]]
        tries += [(levels[-1], form, required, note) for form in forms]
        if note != plain_note:
            tries.append((levels[-1], forms[-1], required, plain_note))
        failure = least = None
        for number, (level, items, needed, told) in enumerate(tries):
            shorten = number >= whole
            if needed is None:
                if least is None:
                    least = await self.lost_at_least(
                        messages,
                        preset=levels[-1],
                        evidence=evidence,
                        required_evidence=required,
                        host_note=note,
                        **options,
                    )
                needed = tuple(set(steps_down["wanted"]) - least)
            try:
                prepared = await self.prepare(
                    messages,
                    preset=level,
                    evidence=items,
                    required_evidence=needed,
                    host_note=told,
                    shorten=shorten,
                    **options,
                )
            except InferenceFailure as error:
                if error.code not in {"context_overflow", "tool_evidence_omitted"}:
                    raise
                failure = error
                continue
            lost = lost_evidence(prepared[2]) & set(steps_down["wanted"])
            if lost:
                prepared = await self.with_unread_named(
                    prepared,
                    lost,
                    messages,
                    preset=level,
                    evidence=items,
                    required_evidence=needed,
                    host_note=told,
                    shorten=shorten,
                    **options,
                )
            left_out = bool(shorter) and items is forms[-1]
            prepared[2]["result_left_out"] = left_out
            if failure is not None:
                LOGGER.info(
                    "product_answer_stepped_down preset=%s shorter=%d left_out=%d",
                    prepared[2]["preset_selected"],
                    items is not evidence,
                    left_out,
                )
            return prepared
        raise failure

    async def lost_at_least(self, messages, **options):
        """The evidence the smallest level loses; nothing when it cannot hold the turn."""
        try:
            return lost_evidence((await self.prepare(messages, **options))[2])
        except InferenceFailure as error:
            if error.code not in {"context_overflow", "tool_evidence_omitted"}:
                raise
            return set()

    async def with_unread_named(self, prepared, lost, messages, *, evidence, **options):
        """``prepared`` composed again with a line for each ``lost`` item of evidence.

        The model reads that it did not see them; the report still lists them as omitted.
        """
        named = [
            unread_item(raw) if index in lost else raw
            for index, raw in enumerate(evidence)
        ]
        try:
            again = await self.prepare(messages, evidence=named, **options)
        except InferenceFailure as error:
            if error.code not in {"context_overflow", "tool_evidence_omitted"}:
                raise
            return prepared
        report = again[2]
        if lost_evidence(report) - lost_evidence(prepared[2]):
            return prepared
        kept = {row["index"] for row in report["included_evidence"]} - lost
        report["included_evidence"] = [
            row for row in report["included_evidence"] if row["index"] in kept
        ]
        report["omitted_evidence"] = [
            row for row in prepared[2]["omitted_evidence"] if row["index"] not in kept
        ]
        return again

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

    async def count_texts(self, texts):
        """Count the tokens of plain texts (tool definitions) with CORE's own tokenizer.

        Like ``usage`` this takes no admission; /tokenize runs on llama-server's HTTP threads.
        """
        require_current_binding()
        config = get_model_profile(self.profile or active_profile())
        gateway = LlamaGateway(config["base_url"], config["model_id"], self.transport)
        counts = []
        async with httpx.AsyncClient(
            base_url=gateway.base_url,
            transport=self.transport,
            timeout=gateway._timeout(),
            trust_env=False,
        ) as client:
            for text in texts:
                response = await client.post(
                    "/tokenize", json={"content": text, "add_special": False}
                )
                response.raise_for_status()
                tokens = response.json().get("tokens")
                if not isinstance(tokens, list):
                    raise GatewayError("llama.cpp /tokenize returned no token list")
                counts.append(len(tokens))
        return counts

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
        turn_clock.stepped()
        contract_name = options.get("output_contract", "text")
        # Only a text answer carries the Aevra identity; the structured source and review
        # contracts were measured (HAR-008) with the decision policy and keep its bytes.
        gateway, fitted, report = await self.prepare_answer(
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
        kept = gateway.transport = KeptReply(gateway.transport)
        try:
            result = await gateway.complete(
                fitted,
                preset=report["preset_selected"],
                max_tokens=options.get("max_tokens"),
            )
        except GatewayError as error:
            if not (kept.cut_text() or "").strip():
                raise
            raise IncompleteCompletion("INCOMPLETE", kept.cut_text()) from error
        LOGGER.info("product_inference_completed preset=%s", report["preset_selected"])
        if report.get("result_left_out"):
            result["choices"][0]["message"]["content"] += RESULT_LEFT_OUT_ANSWER
        return result, report

    async def agent_call(
        self,
        messages,
        *,
        tools,
        thinking,
        evidence=(),
        attachments=(),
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
        less_earlier=False,
        earlier_seen=None,
        turn_rows=None,
        answer_tokens=None,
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
        (possibly empty). Arguments that are not JSON are None, and every call of a reply cut
        by its output limit also has ``"cut": True``. The template renders tool results sent
        back as role ``tool`` inside <tool_response> tags; the host frames them with
        data_block before the seal ever sees the message (ADR-212 §3.2).

        The tool list is not in any count, so a step is first fitted with a high guess of it.
        When that would cost the turn's own content, or CORE refuses, the turn is sent
        without the earlier pairs and without the guess: CORE decides. Evidence that has no
        room even then is replaced by a line that says so (``report["unread_evidence"]``),
        with its file id when ``attachments``, the same items as ``evidence``, names one.
        A call cut by the end of the window makes room in the same order and is asked again.
        A turn that still does not fit raises context_overflow.

        ADR-252: the block of earlier files gives way before any of that, and files of this
        turn that do not fit whole are sent by their start, listed in ``unread_evidence`` too.
        When not even the names have room the block is left out, before a file of this turn
        is. It is the last item of ``evidence`` and never one of ``unread_evidence``.
        ``same_as`` sends the very same texts; with ``less_earlier`` the block of earlier
        files may shrink further there. ``earlier_seen`` is a dict of the caller: a reply
        leaves in it how much of each earlier file it had to read ("shown") and whether it
        read the exact words of earlier conversations ("recalled").

        ``answer_tokens`` is the output limit of a level that has none of its own (Unlimited),
        in place of the call plan's.
        """
        require_current_binding()
        turn_clock.stepped()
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
        if turn_rows is not None:
            extra["turn_rows"] = turn_rows
        # A call step keeps the measured fast plan (thinking off, bounded output). Both plans
        # keep the decision policy bytes (identity False, ADR-206).
        prepare = functools.partial(
            self.prepare,
            messages,
            preset=preset if thinking else "fast",
            now=now,
            memory=memory,
            skill=skill,
            required_evidence=required_evidence,
            clock_time=clock_time,
            calendar=True,
            instructions=instructions,
            host_note=host_note,
            identity=False,
            dropped=True,
            keep_sent=True,
            **extra,
        )
        reserved = tool_tokens(tools)
        resends, kept = 0, None
        unread = (
            set(same_as.get("unread_evidence", ())) if same_as is not None else set()
        )
        names = list(attachments if len(attachments) == len(evidence) else evidence)
        # Without room for the block its files are known to the user only.
        unseen = [
            "none"
            for raw in evidence[-1:]
            if is_earlier_files(raw)
            for _ in shown_parts(raw)
        ]
        had_recalled = any(is_recalled(raw) for raw in evidence)
        if same_as is not None and "sent_evidence" in same_as:
            evidence, unread = same_as["sent_evidence"], set()
        evidence = list(evidence)
        earlier = None
        if evidence and is_earlier_files(evidence[-1]):
            earlier = len(evidence) - 1
        files = any(is_file(raw) for raw in evidence)
        rooms = [{"reserved_tokens": reserved, "shorten": False}]
        if same_as is None:
            # CORE decides without the guess, but a text the host cuts to size leaves it free.
            alone = {"turn_only": True, "spare_tokens": reserved}
            rooms.append({**alone, "shorten": False})
            if files:
                rooms.append({**alone, "shorten": True, "attachments": names})
        elif not less_earlier:
            rooms[0]["shrink_earlier"] = False
        squeezes = 0
        refused = sent = None

        def names_left():
            """Leave only the names of the earlier files; False when nothing more goes."""
            if earlier is None or same_as is not None:
                return False
            shorter = names_only(evidence[earlier])
            changed, evidence[earlier] = shorter != evidence[earlier], shorter
            return changed

        while sent is None:
            lost, again = set(), list(evidence)
            shown = [
                unread_item(names[index]) if index in unread else raw
                for index, raw in enumerate(evidence)
            ]
            overflow = False
            for room in rooms:
                lost = set()
                try:
                    gateway, fitted, report = await prepare(evidence=shown, **room)
                except InferenceFailure as error:
                    if error.code != "context_overflow" or same_as is not None:
                        raise
                    continue
                lost = lost_evidence(report)
                if same_as is not None and (lost or holds_less(report, same_as)):
                    raise ContextDoesNotFit()
                # The guess decides what fits; the reply gets the room there really is.
                report["input_tokens"] -= room.get("reserved_tokens", 0)
                if lost:
                    continue
                overflow = True
                if fitted == refused:
                    continue
                sent = await self.send_step(
                    gateway, fitted, report, tools, max_output_tokens, answer_tokens
                )
                if sent is None:
                    refused = fitted
                    if names_left():
                        break
                    continue
                if same_as is None and sent[2] and resends < CUT_CALL_RESENDS:
                    # A call cut by the window would be cut again: make more room, if any.
                    kept, refused = (sent, report, room), fitted
                    resends, sent = resends + 1, None
                    if names_left():
                        break
                    if "turn_only" in room and (room.get("shorten") or not files):
                        rooms = [room]
                    continue
                break
            if sent is None:
                if again != evidence:
                    # The earlier files gave way: the same rooms are tried again.
                    continue
                if earlier is not None:
                    # Not even their names have room: the turn goes on without them.
                    del evidence[earlier], names[earlier]
                    earlier = None
                    LOGGER.info("product_agent_call_earlier_files_left_out")
                    continue
                if same_as is None and evidence and is_recalled(evidence[-1]):
                    # So does it without the words of earlier conversations (ADR-255).
                    del evidence[-1], names[-1]
                    LOGGER.info("product_agent_call_recalled_left_out")
                    continue
                if not lost - unread and overflow and files and squeezes < 2:
                    # CORE has no room for so much of the files: a shorter start of each.
                    squeezes += 1
                    spare = reserved + squeezes * SQUEEZE_TOKENS
                    rooms = [
                        {
                            "turn_only": True,
                            "spare_tokens": spare,
                            "shorten": True,
                            "attachments": names,
                        }
                    ]
                    continue
                left = set(range(len(evidence))) - unread
                if not lost - unread and overflow and left:
                    # CORE has no room for the last file beside the others: name it instead.
                    lost = {max(left)}
                if not lost - unread and kept is not None:
                    sent, report, room = kept
                    break
                if not lost - unread:
                    raise InferenceFailure(
                        "The conversation and the tool list exceed context capacity.",
                        code="context_overflow",
                        status_code=422,
                    )
                unread |= lost
        result, plan, _ = sent
        cut_files = {row["index"] for row in report.get("shortened", ())}
        report["unread_evidence"] = sorted(unread | cut_files)
        if unread or "turn_only" in room:
            LOGGER.info(
                "product_agent_call_tight reserved_tokens=%d turn_only=%d unread=%d",
                reserved,
                "turn_only" in room,
                len(unread),
            )
        if cut_files or report.get("earlier_files"):
            LOGGER.info(
                "product_agent_call_files shortened=%d earlier_bytes=%d earlier_whole=%d",
                len(cut_files),
                (report.get("earlier_files") or {}).get("bytes", 0),
                bool((report.get("earlier_files") or {}).get("whole")),
            )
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
        report["thinking_cut"] = log_thinking(
            message, result.get("timings") if isinstance(result, dict) else None, plan
        )
        cut = False
        if (
            status in {"INCOMPLETE", "UNVERIFIED"}
            and isinstance(message, dict)
            and message.get("tool_calls")
        ):
            # The loop decides what may still run of a step cut by its output limit.
            cut = result["choices"][0].get("finish_reason") == "length"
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
                # Of a cut reply an empty text is a call cut right after its name.
                empty = "" if cut else "{}"
                arguments = json.loads(function.get("arguments") or empty)
            except ValueError:
                # A native call whose arguments are not JSON is one invalid call: the
                # loop reports it as invalid_tool_args and tells the model why.
                arguments = None
            calls.append(
                {
                    "name": function.get("name"),
                    "arguments": arguments,
                    **({"cut": True} if cut else {}),
                }
            )
        if cut:
            LOGGER.warning("product_agent_call_cut calls=%d", len(calls))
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
        if unseen and not report.get("earlier_shown"):
            # The block was left out: whoever reads the report must not think it was whole.
            report["earlier_shown"] = unseen
        if earlier_seen is not None and (text.strip() or calls):
            if unseen:
                earlier_seen["shown"] = report["earlier_shown"]
            if had_recalled:
                earlier_seen["recalled"] = "recalled" in report
        return text, calls, report

    async def send_step(
        self, gateway, fitted, report, tools, max_output_tokens, answer_tokens=None
    ):
        """Send one composed agent step; None when CORE says the prompt is too long.

        Returns (reply, plan, whether the window rather than a limit cut its tool call).
        """
        require_current_binding()
        plan = calculate_budget(
            preset=report["preset_selected"],
            input_tokens=report["input_tokens"],
        )
        payload = build_generation_params(plan)
        limits = (get_preset(plan.preset).max_output, max_output_tokens)
        if answer_tokens is not None:
            free = calculate_budget(
                preset="unlimited", input_tokens=report["input_tokens"]
            )
            room = min(answer_tokens, free.max_tokens)
            payload["max_tokens"] = max(payload["max_tokens"], room)
            limits = (max_output_tokens,)
        wanted = min((limit for limit in limits if limit is not None), default=None)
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
            if over_context(response):
                return None
            response.raise_for_status()
            if len(response.content) > 262144:
                raise GatewayError("plan_too_large")
            try:
                reply = response.json()
                return reply, plan, cut_by_window(reply, payload["max_tokens"], wanted)
            except ValueError:
                raise GatewayError("invalid_response") from None

    async def think_answer(self, messages, *, preset, report, **options):
        """(the final answer written again with thinking, whether its thought was cut).

        The answer is "" when the level gives none.
        ``messages`` and ``options`` are those of the step that wrote the first answer and
        ``report`` is its report. No tool is offered (ADR-250). A level that would drop part
        of that context is passed over for the next smaller one. The block of earlier files
        costs neither the thinking nor its level (ADR-252): at each level it first shrinks,
        and is left out when even its names have no room.
        """
        forms = [(report, False)]
        if (report.get("earlier_files") or {}).get("bytes"):
            without = {**report, "sent_evidence": report["sent_evidence"][:-1]}
            forms += [(report, True), (without, False)]
        tries = itertools.product(THINKING_LEVELS.get(preset, ()), forms)
        for level, (same_as, less_earlier) in tries:
            try:
                text, _, thought = await self.agent_call(
                    messages,
                    tools=[],
                    thinking=True,
                    preset=level,
                    same_as=same_as,
                    less_earlier=less_earlier,
                    **options,
                )
                return text, thought["thinking_cut"]
            except ContextDoesNotFit:
                reason = "trimmed"
            except InferenceFailure as error:
                if error.code != "context_overflow":
                    raise
                reason = error.code
            LOGGER.info(
                "product_thinking_answer_no_room preset=%s reason=%s", level, reason
            )
        return "", False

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
        likelihood=False,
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
        ``likelihood`` adds ``report["tokens"]``: each token of the answer with the likeliest
        ones in its place, for a caller that must know a close decision from a clear one.
        """
        require_current_binding()
        turn_clock.asked()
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
        if likelihood:
            payload.update(logprobs=True, top_logprobs=TOP_TOKENS)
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
        output = timings_fields(result.get("timings"))[3]
        report = {**report, "output_tokens": output}
        if likelihood:
            tokens = result["choices"][0].get("logprobs")
            report["tokens"] = (
                tokens.get("content") if isinstance(tokens, dict) else None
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
        stream its preset-scaled time, both without the wait for room in the memory of CORE.
        No timeout scope ever spans a yield.
        """
        require_current_binding()
        turn_clock.stepped()
        options.setdefault("preset", "fast")
        if product:
            # Per-category accounting of the exact answer request (ADR-208 §4.4.4).
            options["usage"] = {"request": "answer"}
            options["dropped"] = True

        def clock(seconds):
            """The bound of one part of the request."""
            if deadline is None:
                return working(seconds)
            return asyncio.timeout_at(deadline)

        try:
            async with clock(120):
                gateway, fitted, report = await self.prepare_answer(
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
                        # The client counts what is left out as files that were not read.
                        if not is_recalled(options["evidence"][entry["index"]])
                    ],
                    **shortened_frame(report),
                    # For the chat route, which tells the client in its own form.
                    **{
                        k: report[k]
                        for k in ("earlier_shown", "recalled")
                        if k in report
                    },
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
                async with clock(seconds) as bound:
                    response = await stack.enter_async_context(
                        client.stream("POST", "/v1/chat/completions", json=payload)
                    )
            except TimeoutError:
                raise GatewayError("stream_timeout") from None
            response.raise_for_status()
            finish, parts, timings = None, [], None
            lines = await stack.enter_async_context(
                contextlib.aclosing(sse_lines(response, bound.when(), byte_limit))
            )
            async for line in lines:
                total += len(line.encode()) + 1
                if not line.startswith("data: "):
                    continue
                value = line[6:]
                if value == "[DONE]":
                    verify_stream_completion(finish, parts)
                    finished = True
                    if product and report.get("result_left_out"):
                        told = {"delta": {"content": RESULT_LEFT_OUT_ANSWER}}
                        yield sse({"choices": [told]})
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
