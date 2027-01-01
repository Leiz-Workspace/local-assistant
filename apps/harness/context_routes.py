"""Context usage and conversation compaction routes (ADR-208 §4.4).

``POST /context/usage`` accounts a draft request per category without admission,
generation or any write; a kept file nobody examined for scans is only queued for that.
``POST /context/compact`` streams one foreground summary v3 compaction on CORE:
it holds the CORE slot (so it preempts background work like any chat), is cancelled
by a client disconnect and ends within COMPACT_SECONDS. Audit logs carry ids and counts
only, never message or summary text.
"""

import asyncio
import contextlib
import hashlib
import logging
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import Field, model_validator

from apps.api.runtime.presets import RuntimePreset, classify_simple_request
from apps.api.services.llama_gateway import GatewayError
from apps.harness import chat_tools
from apps.harness.context_catalog import context_catalog
from apps.harness.routes import (
    ADMISSION_SECONDS,
    TOOL_STUB_NAMES,
    ChatInput,
    ChatMessage,
    ClosingStreamingResponse,
    never_silent,
    Contract,
    HarnessRoute,
    TurnTools,
    chat_options,
    error_frame,
    owner_service,
    ready_files,
    slot_frames,
    stub_rows,
    with_host_clock,
)
from apps.harness.service import CorePausedError, HarnessError
from src.application.ports.inference import InferenceFailure
from src.application.services.compact_summary import CompactError, SummaryV3
from src.application.services.context_reduction import ContextError
from src.application.services.context_stubs import StubError, filter_rows
from src.application.services.main_profiles import main_profile
from src.application.services.special_literals import (
    SpecialLiteralsStale,
    require_current_binding,
)

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)
# The fixed probe user message accounted when a draft ends with an assistant reply.
PROBE_TEXT = "…"
# Deadline of one compaction, from the moment it holds the CORE slot.
COMPACT_SECONDS = 90
STREAM_HEADERS = {"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"}


class UsageInput(ChatInput):
    """A chat draft to account; ``detail`` lists the history pairs one by one.

    ``probe`` says that the last user message only stands in for one not written yet (a new
    chat); ``catalog`` adds the tools, skills and instruction files a turn could carry.
    """

    detail: bool = False
    probe: bool = False
    catalog: bool = False


class CompactInput(Contract):
    """Complete pairs after the browser's boundary, the previous summary and their stubs."""

    messages: list[ChatMessage] = Field(min_length=2, max_length=254)
    previous: SummaryV3 | None = None
    turn_tools: list[TurnTools] = Field(default_factory=list, max_length=127)
    preset: Literal["fast", "balanced", "deep", "auto", "unlimited"] = "auto"
    keep_recent: Literal["auto"] | int = "auto"
    mode: Literal["manual", "auto"] = "manual"
    conversation_id: UUID | None = None

    @model_validator(mode="after")
    def complete_pairs(self):
        """Only user/assistant pairs, oldest first; stubs name user rows; tools are known."""
        if len(self.messages) % 2 or any(
            row.role != ("user" if index % 2 == 0 else "assistant")
            for index, row in enumerate(self.messages)
        ):
            raise ValueError("compact_input_invalid")
        if isinstance(self.keep_recent, int) and not 0 <= self.keep_recent <= 8:
            raise ValueError("compact_input_invalid")
        seen = set()
        for row in self.turn_tools:
            if (
                row.message % 2
                or row.message >= len(self.messages)
                or row.message in seen
            ):
                raise ValueError("turn_tools_invalid")
            seen.add(row.message)
        if self.previous is not None and any(
            row.tool not in TOOL_STUB_NAMES for row in self.previous.artifacts
        ):
            raise ValueError("compact_invalid")
        return self


def resolve_preset(preset, messages):
    """Resolve auto without the model classifier: the pure shortcut, else deep (assumed)."""
    if preset != RuntimePreset.AUTO.value:
        return preset, False
    decision = classify_simple_request(messages)
    if decision is not None:
        return RuntimePreset(decision.preset).value, False
    return RuntimePreset.DEEP.value, True


def inflight(request):
    """The running usage computation of each owner (one per owner)."""
    tasks = getattr(request.app.state, "context_usage_tasks", None)
    if tasks is None:
        tasks = {}
        request.app.state.context_usage_tasks = tasks
    return tasks


def usage_options(options):
    """Composer options for a measurement: no archive write and no summary cache.

    A count must have no side effects, so an extractive-compact history policy gets a dry
    archive that returns the digest the real archive would bind, without storing anything.
    """
    options = {
        key: value
        for key, value in options.items()
        if key not in {"archive", "summary_cache"}
    }
    if "history_policy" in options:
        options["archive"] = dry_archive
    return options


def dry_archive(raw):
    """Stand in for ContextArchive.put during a measurement: metadata only, nothing kept."""
    return dict(
        id=None,
        sha256=hashlib.sha256(raw).hexdigest(),
        bytes=len(raw),
        expires_in_seconds=0,
        storage="none",
    )


async def account(body, owner, service, request):
    """Compose the draft exactly as the stream would and return (usage, count calls)."""
    usage, calls = await measured(body, owner, service, request)
    if body.catalog:
        try:
            catalog = await context_catalog(request, owner, service, body)
        except Exception as error:
            # The names are an extra of the measurement, never a reason to lose it.
            LOGGER.warning("context_catalog_failed error=%s", type(error).__name__)
        else:
            usage = {**usage, "catalog": catalog}
    return usage, calls


async def measured(body, owner, service, request):
    """The usage of the draft and how many counts it took."""
    body = await ready_files(request, owner, body)
    options, _ = chat_options(body, owner, service, request)
    messages = [message.model_dump() for message in body.messages]
    probe = body.probe
    if messages[-1]["role"] == "assistant":
        probe = True
        messages.append({"role": "user", "content": PROBE_TEXT})
    elif messages[-1]["role"] != "user":
        raise ContextError("invalid_context_request")
    preset, assumed = resolve_preset(body.preset, messages)
    options = {**with_host_clock(usage_options(options)), "preset": preset}
    try:
        return await service.inference.usage(
            messages,
            detail=body.detail,
            probe=probe,
            preset_assumed=assumed,
            **options,
        )
    except InferenceFailure as error:
        if error.code == "context_overflow":
            raise ContextError("context_overflow") from None
        raise ContextError(error.code, error.status_code) from None
    except (ContextError, HarnessError, SpecialLiteralsStale):
        raise
    except StubError as error:
        raise ContextError(error.code) from None
    except (GatewayError, OSError, KeyError, TypeError) as error:
        LOGGER.warning("context_usage_failed error=%s", type(error).__name__)
        raise HarnessError("inference_unavailable", 503) from None
    except ValueError:
        raise ContextError("invalid_context_request") from None
    except Exception as error:
        LOGGER.warning("context_usage_failed error=%s", type(error).__name__)
        raise HarnessError("inference_unavailable", 503) from None


@router.post("/context/usage")
async def context_usage(body: UsageInput, request: Request):
    """Account the exact request the stream would send for this draft (§4.4.2).

    One computation runs per owner. A newer call supersedes (cancels) the running one,
    which answers 409 ``context_usage_superseded``: a plain handler is not cancelled when
    its client goes away, so the latest measurement (the one a send waits for) wins.
    """
    owner, service = await owner_service(request)
    require_current_binding()
    if not hasattr(service.inference, "usage"):
        raise HarnessError("inference_unavailable", 503)
    tasks = inflight(request)
    previous = tasks.get(owner)
    if previous is not None and not previous.done():
        previous.cancel()
        LOGGER.info("context_usage_superseded owner_id=%s", owner)
    started = asyncio.get_running_loop().time()
    task = asyncio.create_task(account(body, owner, service, request))
    tasks[owner] = task
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        task.cancel()
        raise
    finally:
        if tasks.get(owner) is task:
            del tasks[owner]
    if task.cancelled():
        raise HarnessError("context_usage_superseded", 409)
    usage, calls = task.result()
    LOGGER.info(
        "context_usage_computed owner_id=%s request=draft tokens=%d calls=%d exact=%s ms=%d",
        owner,
        usage["input_tokens"],
        calls,
        usage["exact"],
        round(1000 * (asyncio.get_running_loop().time() - started)),
    )
    return usage


def compact_frame(summary, report):
    """Encode the ``event: compact`` result frame: the summary and counts only."""
    return chat_tools.sse(
        {
            "summary": summary.model_dump(mode="json"),
            "covered_messages": 2 * report["covered_pairs"],
            "summary_tokens": report["summary_tokens"],
            "status": report["status"],
            "report": report,
        },
        event="compact",
    )


def running_frame():
    """The status frame sent once the compaction holds the CORE slot."""
    return chat_tools.sse({"state": "running"}, event="status")


def pair_stubs(turn_tools):
    """Map local pair indices to admitted stub calls (message index // 2)."""
    rows, dropped = filter_rows(stub_rows(turn_tools), TOOL_STUB_NAMES)
    return {row["message"] // 2: row["calls"] for row in rows}, dropped


async def nothing_to_compact(inference, pairs, body, preset):
    """Whether only the kept recent pairs remain, checked with token counts before admission.

    A counter failure answers False: the compaction then runs and reports its own error.
    """
    if isinstance(body.keep_recent, int):
        return len(pairs) <= body.keep_recent
    if not hasattr(inference, "compact_candidates"):
        return False
    try:
        candidates = await inference.compact_candidates(
            pairs, keep_recent=body.keep_recent, preset=preset
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning("context_compact_precheck_failed error=%s", type(error).__name__)
        return False
    return candidates < 1


@router.post("/context/compact")
async def context_compact(body: CompactInput, request: Request):
    """Stream one foreground summary v3 compaction (§4.4.3)."""
    owner, service = await owner_service(request)
    require_current_binding()
    rows = [message.model_dump() for message in body.messages]
    pairs = [(rows[index], rows[index + 1]) for index in range(0, len(rows), 2)]
    stubs, dropped = pair_stubs(body.turn_tools)
    preset = (
        RuntimePreset.DEEP.value
        if body.preset == RuntimePreset.AUTO.value
        else body.preset
    )
    offset = body.previous.covered_pairs if body.previous is not None else 0

    async def events():
        """Wait for the slot, compact, emit the result; a disconnect cancels and releases."""
        acquired = False
        loop = asyncio.get_running_loop()
        try:
            if not main_profile(service.profile) or not hasattr(
                service.inference, "compact"
            ):
                code = "compact_unavailable_for_profile"
                LOGGER.warning(
                    "context_compact_failed owner_id=%s code=%s", owner, code
                )
                yield error_frame(code)
                return
            LOGGER.info(
                "context_compact_started owner_id=%s mode=%s pairs=%d stubs_dropped=%d",
                owner,
                body.mode,
                len(pairs),
                dropped,
            )
            if await nothing_to_compact(service.inference, pairs, body, preset):
                code = "compact_nothing"
                LOGGER.info("context_compact_failed owner_id=%s code=%s", owner, code)
                yield error_frame(code)
                return
            try:
                async with contextlib.aclosing(
                    slot_frames(request, service.admission, ADMISSION_SECONDS, owner)
                ) as waiting:
                    async for frame in waiting:
                        yield frame
            except TimeoutError:
                code = "inference_busy"
                LOGGER.warning(
                    "context_compact_failed owner_id=%s code=%s", owner, code
                )
                yield error_frame(code)
                return
            acquired = True
            yield running_frame()
            try:
                summary, report = await service.inference.compact(
                    pairs,
                    offset=offset,
                    previous=body.previous,
                    turn_tools=stubs,
                    keep_recent=body.keep_recent,
                    preset=preset,
                    deadline=loop.time() + COMPACT_SECONDS,
                )
            except CompactError as error:
                code = error.code
            except SpecialLiteralsStale:
                code = "special_literals_stale"
            except (GatewayError, InferenceFailure, OSError) as error:
                LOGGER.warning(
                    "context_compact_gateway_failed error=%s", type(error).__name__
                )
                code = "inference_unavailable"
            else:
                code = None
            if code is not None:
                LOGGER.warning(
                    "context_compact_failed owner_id=%s code=%s", owner, code
                )
                yield error_frame(code)
                return
            LOGGER.info(
                "context_compact_completed owner_id=%s status=%s covered=%d items=%d "
                "admitted=%d dropped=%d tokens=%d seconds=%.1f",
                owner,
                report["status"],
                report["covered_pairs"],
                report["items_returned"],
                report["items_admitted"],
                sum(report["dropped"].values()),
                report["summary_tokens"],
                report["seconds"],
            )
            yield compact_frame(summary, report)
        except (asyncio.CancelledError, GeneratorExit):
            LOGGER.info("context_compact_cancelled owner_id=%s", owner)
            raise
        except CorePausedError as error:
            LOGGER.warning(
                "context_compact_failed owner_id=%s code=%s", owner, error.code
            )
            yield error_frame(error.code)
        except Exception as error:
            LOGGER.warning(
                "context_compact_failed owner_id=%s code=inference_unavailable error=%s",
                owner,
                type(error).__name__,
            )
            yield error_frame("inference_unavailable")
        finally:
            if acquired:
                service.admission.release(owner)

    return ClosingStreamingResponse(
        never_silent(events(), service.admission),
        media_type="text/event-stream",
        headers=STREAM_HEADERS,
    )
