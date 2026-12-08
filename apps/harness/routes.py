"""Expose authenticated local run, context and exact-hash skill management contracts."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
from typing import Annotated, Literal
from uuid import UUID, uuid4

import anyio
import httpx
from fastapi import APIRouter, Request, Response, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from apps.api.core.conversation_auth import authenticate_principal
from apps.api.core.model_config import ModelConfigError, get_model_catalog
from apps.api.services.llama_gateway import GatewayError
from apps.harness import chat_tools, stack_switch
from apps.harness.inference import EVIDENCE_SLOTS, IncompleteCompletion
from apps.api.routes.conversations import require_local_client
from apps.api.routes.chat import PRIVATE_HEADERS
from apps.harness.service import HarnessError
from src.application.services.agent_loop import (
    AgentError,
    AgentLoop,
    ToolObservation,
)
from src.application.services.phase5_planning import (
    Phase5Error,
    image_generation_capability,
    planning_capability,
)
from src.application.ports.plan_checkpoint import (
    CheckpointError,
    parse_checkpoint,
    serialize_checkpoint,
)
from src.application.services.tool_registry import (
    CreationFlags,
    ToolRegistry,
    creation_seconds,
)
from src.application.services.creation_intent import (
    compute_intent,
    memory_fact,
    memory_intent,
)
from src.application.services.arithmetic_intent import arithmetic_expression
from src.application.services.harness_index import HarnessIndexError
from src.application.services.harness_memory import MAX_MEMORY_BYTES, MemoryError
from src.application.services import host_clock
from src.application.services.skill_contract import SkillError
from src.application.services.approvals import ApprovalError
from src.application.services.context_reduction import ContextError, HistoryPolicy
from src.application.services.special_literals import (
    SpecialLiteralsStale,
    require_current_binding,
)
from src.application.ports.inference import InferenceFailure
from src.infrastructure.summary_cache import BoundSummaryCache
from src.application.services.review_output_contract import (
    NAME as REVIEW_NAME,
    validate_target,
    QUOTE_FIRST_NAME,
)
from src.application.ports.media_generation import GenerationRequest
from src.application.services.workspace_tool_contracts import (
    TOOL_REGISTRY,
    ToolEnvelope,
)

LOGGER = logging.getLogger(__name__)
REQUEST_LIMIT = 262144
# Attachments are measured as the evidence bytes the composer receives, the same unit as its
# 64 KiB per-source cap, so nothing the API accepts is later dropped as source_byte_limit.
ATTACHMENT_BYTES = 65536
ATTACHMENTS_TOTAL_BYTES = 196608
# Routes whose bodies carry conversation text, and the stack switch request, answer validation
# failures with a finite code instead of FastAPI's default detail, which echoes the input.
PRIVATE_VALIDATION = {
    "/api/v1/harness/chat": "invalid_context_request",
    "/api/v1/harness/chat/stream": "invalid_context_request",
    "/api/v1/harness/stack/switch": "invalid_switch_request",
}


def json_media(request):
    """Report whether the declared request media type is JSON."""
    media = request.headers.get("content-type", "").split(";", 1)[0]
    return media.strip().lower() == "application/json"


class HarnessRoute(APIRoute):
    """Authenticate, bound and audit product API requests without logging query strings, payloads or credentials."""

    def guarded_handler(self):
        """Wrap the endpoint with the direct-local principal policy and a bounded JSON body replay."""
        original = super().get_route_handler()

        async def guarded(request: Request):
            """Reject non-local, unauthenticated, oversized or non-JSON bodies; bodiless requests need no media type."""
            # Browser sessions were already checked for loopback, same-origin and CSRF.
            if getattr(request.state, "ui_owner", None) is None:
                await require_local_client(request)
                await authenticate_principal(request)
            chunks, length = [], 0
            async for chunk in request.stream():
                length += len(chunk)
                if length > REQUEST_LIMIT:
                    LOGGER.warning("product_api_request_bytes_rejected")
                    raise HTTPException(
                        413, detail=dict(code="request_limit"), headers=PRIVATE_HEADERS
                    )
                chunks.append(chunk)
            body = b"".join(chunks)
            if body and not json_media(request):
                LOGGER.warning("product_api_media_rejected")
                raise HTTPException(
                    415, detail=dict(code="json_required"), headers=PRIVATE_HEADERS
                )

            async def replay():
                """Replay only the bounded authenticated complete body to schema validation."""
                return dict(type="http.request", body=body, more_body=False)

            try:
                response = await original(Request(request.scope, receive=replay))
            except RequestValidationError as error:
                code = PRIVATE_VALIDATION.get(self.path)
                if code is None:
                    raise
                if any(
                    "attachment_too_large" in str(item.get("msg", ""))
                    for item in error.errors()
                ):
                    code = "attachment_too_large"
                LOGGER.warning("product_api_validation_failed code=%s", code)
                raise ContextError(code) from None
            response.headers.update(PRIVATE_HEADERS)
            return response

        return guarded

    def get_route_handler(self):
        """Wrap the authentication/body guard with a host-generated request identifier."""
        guarded = self.guarded_handler()

        async def audited(request: Request):
            """Log every completed or rejected product operation while preserving its original exception."""
            identifier, status_code = str(uuid4()), 500
            try:
                response = await guarded(request)
                status_code = response.status_code
                response.headers["X-Request-ID"] = identifier
                return response
            except HTTPException as error:
                status_code = error.status_code
                raise
            except (HarnessError, ContextError, HarnessIndexError) as error:
                status_code = error.status
                raise
            except SpecialLiteralsStale:
                status_code = 503
                raise
            except SkillError as error:
                status_code = skill_error_reply(error)[1]
                raise
            except RequestValidationError:
                status_code = 422
                raise
            finally:
                LOGGER.info(
                    "product_api_request request_id=%s method=%s route=%s status=%d",
                    identifier,
                    request.method,
                    self.path,
                    status_code,
                )

        return audited


router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)


class Contract(BaseModel):
    """Reject unknown fields instead of silently accepting host-authority overrides."""

    model_config = ConfigDict(extra="forbid")


class RunInput(Contract):
    """Accept one bounded CORE task and optional existing read-only evidence calls."""

    workspace_id: UUID
    task: str = Field(min_length=1, max_length=24000)
    skill: UUID | None = None
    preset: Literal["fast", "balanced", "deep", "auto", "unlimited"] = "fast"
    max_tokens: int | None = Field(default=None, ge=512, le=32768)
    output_contract: Literal[
        "text", "source-value-quote-v1", "review-line-quote-v1", "review-quote-line-v1"
    ] = "text"
    review_target: str | None = Field(default=None, min_length=1, max_length=4096)
    tools: list[ToolEnvelope] = Field(default_factory=list, max_length=4)
    context_strategy: Literal["evidence-first", "recent-turns", "strict"] = (
        "evidence-first"
    )

    @model_validator(mode="after")
    def validate_tools(self):
        """Require host-registered read-only schemas before admitting any background operation."""
        if not self.task.strip():
            raise ValueError("empty_task")
        validate_target(self.output_contract, self.review_target)
        for tool in self.tools:
            if tool.name not in TOOL_REGISTRY:
                raise ValueError("readonly_tools_only")
            TOOL_REGISTRY[tool.name][1].model_validate(tool.arguments)
        if self.output_contract != "text" and (
            not self.tools or any(tool.name != "workspace.read" for tool in self.tools)
        ):
            raise ValueError("source_contract_requires_read_evidence")
        if self.output_contract in {REVIEW_NAME, QUOTE_FIRST_NAME} and not any(
            tool.arguments.get("path") == self.review_target for tool in self.tools
        ):
            raise ValueError("review_target_requires_explicit_read")
        return self


class ReviewInput(Contract):
    """Carry unchanged manifest bytes as UTF-8 text without accepting trust flags."""

    workspace_id: UUID
    manifest: str = Field(min_length=1, max_length=32768)


class InstallInput(Contract):
    """Require an exact owner-reviewed digest and an existing unconsumed review identifier."""

    workspace_id: UUID
    review_id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class LoadSkillInput(Contract):
    """Select one exact installed skill for bounded explicit disclosure."""

    workspace_id: UUID
    installation_id: UUID


class IndexInput(Contract):
    """Request owner-scoped indexing of one ArtifactStore file."""

    file_id: UUID
    wait: bool = True


class MemoryInput(Contract):
    """Require a one-time host approval for persisting owner memory."""

    workspace_id: UUID
    text: str = Field(min_length=1, max_length=32768)
    approval_id: UUID


class MemoryApprovalInput(Contract):
    """Request a review for one exact memory payload without accepting action authority."""

    workspace_id: UUID
    text: str = Field(min_length=1, max_length=32768)


class ApprovalDecisionInput(Contract):
    """Carry only the exact displayed approval digest and one-time review nonce."""

    decision: Literal["approve", "reject"]
    scope_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    review_nonce: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class CheckpointReference(Contract):
    """Identify one exact signed checkpoint without exposing its private state."""

    run_id: UUID
    revision: int = Field(ge=1, le=32)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class PlanStepInput(Contract):
    """Carry one bounded host-catalogued step and typed arguments."""

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    tool: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    arguments: dict[str, object]


class PlanDocument(Contract):
    """Carry only the versioned finite step list; scope and budgets stay host-owned."""

    version: Literal[1]
    steps: list[PlanStepInput] = Field(min_length=1, max_length=6)


PlanStepId = Annotated[
    str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
]


class PlanInput(Contract):
    """Carry a bounded owner-started plan; no model or caller authority fields are accepted.

    `approvals` names owner-decided approval requests for write steps only; each must match the
    exact owner, workspace, plan and step or the plan is refused before any checkpoint.
    """

    workspace_id: UUID
    plan: PlanDocument
    explicit_start: Literal[True] = True
    approvals: dict[PlanStepId, UUID] = Field(default_factory=dict, max_length=6)


class PlanResumeInput(Contract):
    """Carry the exact public checkpoint identity and unchanged bounded plan envelope."""

    workspace_id: UUID
    plan: PlanDocument
    checkpoint: CheckpointReference
    explicit_resume: Literal[True] = True
    approvals: dict[PlanStepId, UUID] = Field(default_factory=dict, max_length=6)


class PlanApprovalInput(Contract):
    """Request an owner review for one exact write step; this grants nothing by itself."""

    workspace_id: UUID
    plan: PlanDocument
    step_id: PlanStepId


class PlanningCapabilityResponse(Contract):
    """Describe the finite planner capability boundary without exposing run state."""

    enabled: bool
    reason: Literal[
        "not_wired",
        "planning_disabled",
        "workspace_unavailable",
        "checkpoint_unavailable",
        "enabled",
    ]
    start: bool
    resume: bool
    status: bool
    pause: bool
    max_steps: int
    max_subagents: int
    approval_required_for_writes: bool


class PlanStatusResponse(Contract):
    """Define the future status shape while this deployment remains fail-closed."""

    run_id: UUID
    status: Literal[
        "ready", "inflight", "failed", "cancelled", "uncertain_write", "complete"
    ]
    completed_steps: int
    total_steps: int
    attempts: int
    checkpoint: dict[str, object]


class ChatMessage(Contract):
    """Accept one text turn in the closed role set the shared context composer admits."""

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=REQUEST_LIMIT)

    @model_validator(mode="after")
    def require_text(self):
        """Reject whitespace-only turns, which the context composer refuses."""
        if not self.content.strip():
            raise ValueError("empty_message")
        return self


class ChatAttachment(Contract):
    """Carry one user-supplied text file that the composer treats as untrusted evidence."""

    name: str = Field(min_length=1, max_length=256)
    content: str = Field(min_length=1, max_length=65536)
    # The kept upload the extraction route returned, so tools open exactly this file.
    file_id: UUID | None = None


class ChatSkill(Contract):
    """Name one exact owner-reviewed skill installation to apply to this chat turn."""

    installation_id: UUID
    workspace_id: UUID


class ChatInput(Contract):
    """Accept bounded CLI conversation turns using the shared context composer."""

    messages: list[ChatMessage] = Field(min_length=1, max_length=256)
    # Balanced (thinking on) when a client sends no preset, matching the web default (QĐ-1).
    preset: Literal["fast", "balanced", "deep", "auto", "unlimited"] = "balanced"
    context_strategy: Literal["evidence-first", "recent-turns", "strict"] = (
        "evidence-first"
    )
    history_policy: HistoryPolicy | None = None
    attachments: list[ChatAttachment] = Field(default_factory=list, max_length=4)
    skill: ChatSkill | None = None

    @model_validator(mode="after")
    def bound_attachments(self):
        """Refuse attachments the composer would otherwise drop silently for size."""
        sizes = [len(attachment_evidence(item)) for item in self.attachments]
        if any(size > ATTACHMENT_BYTES for size in sizes) or (
            sum(sizes) > ATTACHMENTS_TOTAL_BYTES
        ):
            raise ValueError("attachment_too_large")
        return self


async def owner_service(request):
    """Resolve the authenticated owner and the optional product coordinator."""
    owner = getattr(request.state, "ui_owner", None)
    if owner is None:
        owner = await authenticate_principal(request)
    service = getattr(request.app.state, "product_harness", None)
    if service is None:
        raise HarnessError("harness_unavailable", 503)
    return owner, service


# Reasons aevra-stack may give for starting a stack without voice (ADR-201 S7, section 5).
VOICE_OFF_REASONS = frozenset({"vram_low", "operator_disabled", "gpu_unknown"})


def voice_capabilities(app):
    """Report the composed voice modes, or that voice is not part of this process and why."""
    voice = getattr(app.state, "harness_voice", None)
    if voice is None:
        reason = os.environ.get("ASSISTANT_VOICE_OFF_REASON") or None
        return dict(
            enabled=False,
            dictation=False,
            read_aloud=False,
            conversation=False,
            reason=reason if reason in VOICE_OFF_REASONS else None,
        )
    return voice.capabilities()


# Backend services /status reports (QW4): opt-in flag and the app.state attribute the
# base lifespan sets (apps/api/storage/lifecycle.py), and whether startup also needs Postgres.
SERVICE_CAPABILITIES = {
    "web_search": ("ASSISTANT_WEB_SEARCH_ENABLED", "web_search_service", False),
    "retrieval": ("ASSISTANT_RETRIEVAL_ENABLED", "retrieval_service", True),
    "ingestion": ("ASSISTANT_INGESTION_ENABLED", "ingestion_service", True),
    "files": ("ASSISTANT_FILES_ENABLED", "file_service", True),
    "memory": ("ASSISTANT_MEMORY_ENABLED", "memory_service", True),
}
CAPABILITY_REASONS = frozenset(
    {"not_configured", "missing_service", "not_wired", "adr_pending", "explicit_tool"}
)
# Services a chat turn reaches through an explicit host tool (ADR-202 D8).
CHAT_TOOL_SERVICES = frozenset({"web_search"})


def service_capability(app, flag, attribute, needs_database, chat_tool=False):
    """Say whether one backend service runs in this process and whether chat can use it.

    Only web search is reachable from chat, through the explicit /search tool of the core
    profile (chat True, reason explicit_tool). Otherwise chat is False and a reason is always
    given: not_wired when the service runs, not_configured when its flag is off,
    missing_service when the flag is on but startup left it out (no DATABASE_URL).
    """
    running = getattr(app.state, attribute, None) is not None
    if running and chat_tool:
        return dict(enabled=True, chat=True, reason="explicit_tool")
    if running:
        reason = "not_wired"
    elif os.environ.get(flag, "0") != "1":
        reason = "not_configured"
    else:
        reason = "missing_service"
    capability = dict(enabled=running, chat=False, reason=reason)
    if reason == "missing_service":
        capability["missing"] = (
            "database"
            if needs_database and not os.environ.get("DATABASE_URL")
            else "startup"
        )
    return capability


def service_capabilities(app, tools_authorized=False):
    """Report web search, retrieval, ingestion, files, memory and MCP with finite reasons."""
    wired = tools_authorized and getattr(app.state, "chat_tools", None) is not None
    report = {
        name: service_capability(
            app, *spec, chat_tool=wired and name in CHAT_TOOL_SERVICES
        )
        for name, spec in SERVICE_CAPABILITIES.items()
    }
    report["mcp"] = dict(enabled=False, chat=False, reason="adr_pending")
    mcp = getattr(app.state, "mcp_registry", None)
    if mcp is not None:
        report["mcp"] = dict(
            enabled=True,
            chat=tools_authorized and bool(mcp.catalog()),
            reason="explicit_tool"
            if tools_authorized and bool(mcp.catalog())
            else "not_wired",
            servers=len(tuple(mcp.adapter.servers)),
            tools=len(mcp.bindings),
        )
    return report


def tool_capabilities(app, service):
    """Report the explicit chat tools and whether the CORE slot is held, and by what."""
    tools = getattr(app.state, "chat_tools", None)
    if tools is None:
        report = dict(
            enabled=False,
            tools={name: False for name in chat_tools.TOOLS},
            max_evidence_bytes=chat_tools.TOOL_EVIDENCE_BYTES,
            running=None,
        )
    else:
        report = tools.capabilities(service.tools_authorized)
    busy = dict(admission=service.admission.locked(), tool=report["running"])
    return report, busy


def image_capability(app, generation, tools):
    """Report the image backend from its startup readiness; /image needs the chat tool too."""
    enabled = "image" in generation.backends
    readiness = getattr(app.state, "image_readiness", None)
    reason = getattr(readiness, "reason", None)
    if not isinstance(reason, str) or not reason:
        reason = None
    return image_generation_capability(
        enabled=enabled,
        reason="configured" if enabled else reason,
        chat=tools["enabled"] and tools["tools"].get("image") is True,
    )


def artifact_capabilities(app):
    """Report whether the disk artifact store is open and its per-owner limits (ADR-202)."""
    from src.infrastructure import artifact_store

    store = getattr(app.state, "artifact_store", None)
    return dict(
        enabled=store is not None,
        quota_bytes=artifact_store.QUOTA_BYTES,
        max_item_bytes=artifact_store.MAX_ITEM_BYTES,
        max_per_run=artifact_store.MAX_RUN_ARTIFACTS,
    )


def rag_capability(app):
    """Report harness RAG readiness with only the bounded operator refusal codes."""
    readiness = getattr(app.state, "rag_readiness", None)
    if readiness is None:
        return dict(ready=False, reasons=["not_wired"], indexing=False, search=False)
    index = getattr(app.state, "index_service", None)
    return dict(
        ready=bool(readiness.ready),
        reasons=[str(reason) for reason in readiness.reasons][:16],
        indexing=index is not None,
        search=getattr(app.state, "retrieval_service", None) is not None,
    )


def planning_not_wired():
    """Keep the Phase 5 primitive out of the product data plane until trusted wiring exists."""
    raise HarnessError("plan_not_wired", 503)


def plan_manager(request, owner, workspace_id):
    """Resolve only an explicitly composed owner/workspace manager; never infer or create storage."""
    managers = getattr(request.app.state, "plan_managers", {})
    manager = managers.get((owner, workspace_id))
    if manager is None:
        raise HarnessError("plan_not_wired", 503)
    return manager


def plan_bytes(body):
    """Encode only the strict public plan document for the host parser."""
    return json.dumps(body.plan.model_dump(mode="json"), separators=(",", ":")).encode()


@router.post("/plans")
async def start_plan(body: PlanInput, request: Request):
    """Start only through an explicit owner request and an already composed manager."""
    owner, _ = await owner_service(request)
    manager = plan_manager(request, owner, body.workspace_id)
    try:
        return await manager.start(plan_bytes(body), approvals=dict(body.approvals))
    except Phase5Error as error:
        raise HarnessError(error.code, error.status) from None


@router.post("/plans/approvals")
async def request_plan_approval(body: PlanApprovalInput, request: Request):
    """Create a pending owner review for one write step; deciding it uses /approvals."""
    owner, _ = await owner_service(request)
    manager = plan_manager(request, owner, body.workspace_id)
    try:
        return manager.request_approval(plan_bytes(body), body.step_id)
    except Phase5Error as error:
        raise HarnessError(error.code, error.status) from None


@router.post("/plans/{identifier}/resume")
async def resume_plan(identifier: UUID, body: PlanResumeInput, request: Request):
    """Resume only the exact owner-bound signed checkpoint supplied by the owner."""
    owner, _ = await owner_service(request)
    if identifier != body.checkpoint.run_id:
        raise HarnessError("stale", 409)
    manager = plan_manager(request, owner, body.workspace_id)
    try:
        return await manager.resume(
            plan_bytes(body),
            parse_checkpoint(body.checkpoint.model_dump(mode="json")),
            approvals=dict(body.approvals),
        )
    except (Phase5Error, CheckpointError) as error:
        raise HarnessError(
            getattr(error, "code", "invalid"), getattr(error, "status", 409)
        ) from None


@router.get("/plans/{identifier}/status")
async def plan_status(identifier: UUID, request: Request):
    """Return status only from the authenticated owner's composed managers.

    Signed checkpoints are read from disk, so a run started before a restart is reported too.
    """
    owner, _ = await owner_service(request)
    managers = [
        value
        for (manager_owner, _), value in getattr(
            request.app.state, "plan_managers", {}
        ).items()
        if manager_owner == owner
    ]
    if not managers:
        raise HarnessError("plan_not_wired", 503)
    for manager in managers:
        try:
            result = manager.status(identifier)
        except Phase5Error as error:
            if error.code == "not_found":
                continue
            raise HarnessError(error.code, error.status) from None
        result["checkpoint"] = serialize_checkpoint(result["checkpoint"])
        return result
    raise HarnessError("not_found", 404)


@router.post("/plans/{identifier}/pause")
async def pause_plan(identifier: UUID, request: Request):
    """Request a checkpoint-safe pause for the authenticated owner's active run."""
    owner, _ = await owner_service(request)
    manager = next(
        (
            value
            for (manager_owner, _), value in getattr(
                request.app.state, "plan_managers", {}
            ).items()
            if manager_owner == owner
            and value.runner is not None
            and value.runner.run_id == identifier
        ),
        None,
    )
    if manager is None:
        raise HarnessError("plan_not_wired", 503)
    try:
        return manager.pause(identifier)
    except Phase5Error as error:
        raise HarnessError(error.code, error.status) from None


@router.get("/plans/status")
async def planning_status(request: Request):
    """Return the authenticated capability boundary without exposing plan data."""
    await owner_service(request)
    return planning_capability(
        enabled=bool(getattr(request.app.state, "plan_managers", None)),
        reason=getattr(request.app.state, "planning_reason", None),
    )


@router.post("/index")
async def index_file(body: IndexInput, request: Request):
    owner, _ = await owner_service(request)
    service = getattr(request.app.state, "index_service", None)
    if service is None:
        raise HarnessIndexError("index_not_ready", 503)
    return await service.index(owner, body.file_id, wait=body.wait)


@router.get("/index/status")
async def index_status(request: Request):
    owner, _ = await owner_service(request)
    service = getattr(request.app.state, "index_service", None)
    if service is None:
        return {
            "enabled": False,
            "ready": False,
            "state": "not_ready",
            "database": False,
        }
    return service.status(owner)


@router.get("/index/status/{file_id}")
async def file_index_status(file_id: UUID, request: Request):
    owner, _ = await owner_service(request)
    service = getattr(request.app.state, "index_service", None)
    if service is None:
        raise HarnessIndexError("index_not_ready", 503)
    return await service.get_status(owner, file_id)


@router.get("/approvals")
async def harness_approvals(request: Request):
    """List safe owner-scoped approval cards for the web panel."""
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        return {"approvals": [], "enabled": False}
    return {"approvals": store.list(owner), "enabled": True}


@router.get("/approvals/{request_id}")
async def harness_approval_review(request_id: UUID, request: Request):
    """Return the exact private review needed to render and decide one card."""
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        raise HarnessError("approval_unavailable", 503)
    try:
        return store.review(owner, request_id)
    except ApprovalError as error:
        raise HarnessError(error.code, error.status_code) from None


@router.get("/approvals/{request_id}/events")
async def harness_approval_events(request_id: UUID, request: Request):
    """Return bounded transition metadata without artifact or nonce values."""
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        raise HarnessError("approval_unavailable", 503)
    try:
        return {"events": store.events(owner, request_id)}
    except ApprovalError as error:
        raise HarnessError(error.code, error.status_code) from None


@router.post("/approvals/{request_id}/expire")
async def harness_approval_expire(request_id: UUID, request: Request):
    """Apply the monotonic expiry fence for an interactive card."""
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        raise HarnessError("approval_unavailable", 503)
    try:
        return store.expire(owner, request_id)
    except ApprovalError as error:
        raise HarnessError(error.code, error.status_code) from None


@router.post("/approvals/{request_id}/decision")
async def harness_approval_decision(
    request_id: UUID, body: ApprovalDecisionInput, request: Request
):
    """Record one owner decision; this route never executes the proposed action."""
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        raise HarnessError("approval_unavailable", 503)
    try:
        return store.decide(
            owner, request_id, body.decision, body.scope_digest, body.review_nonce
        )
    except ApprovalError as error:
        raise HarnessError(error.code, error.status_code) from None


@router.post("/memory/reviews")
async def memory_review(body: MemoryApprovalInput, request: Request):
    """Create a review-bound memory approval without writing memory."""
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "approval_store", None)
    if store is None:
        raise HarnessError("approval_unavailable", 503)
    try:
        request_id = store.create(
            owner, body.workspace_id, "memory_remember", body.text.encode()
        )
    except ApprovalError as error:
        raise HarnessError(error.code, error.status_code) from None
    return {"request_id": str(request_id), "state": "pending"}


@router.get("/memory")
async def memory_status(request: Request):
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "memory_store", None)
    if store is None:
        return {"enabled": False, "present": False}
    value = load_memory(store, owner)
    return {
        "enabled": True,
        "present": bool(value),
        "bytes": len(value.encode()),
        "evidence_only": True,
    }


@router.post("/memory/remember")
async def remember(body: MemoryInput, request: Request):
    owner, _ = await owner_service(request)
    store = getattr(request.app.state, "memory_store", None)
    if store is None:
        raise HarnessError("memory_unavailable", 503)
    try:
        approval = (
            store.approval_store
            if False
            else getattr(request.app.state, "approval_store", None)
        )
        if approval is None:
            raise MemoryError("approval_unavailable", 503)
        # A chat proposal was reviewed as "current memory + the new fact"; it may only
        # replace the memory it was built on, never a newer one (ADR-203 §16).
        base = memory_base(request.app, body.approval_id, owner)
        if base is not None and memory_digest(store.load(owner)) != base:
            raise MemoryError("memory_changed", 409)
        approval.consume(
            owner,
            body.approval_id,
            body.workspace_id,
            "memory_remember",
            body.text.encode(),
        )
        result = store.remember(owner, body.text, approved=True)
        forget_memory_base(request.app, body.approval_id)
    except ApprovalError as error:
        raise HarnessError(error.code, error.status_code) from None
    except MemoryError as error:
        raise HarnessError(error.code, error.status) from None
    return {"status": result, "evidence_only": True}


@router.get("/status")
async def status(request: Request):
    """Publish actual implemented capabilities without claiming model or quality readiness."""
    from apps.harness.attachments import capabilities

    owner, service = await owner_service(request)
    LOGGER.info("product_status_read owner_id=%s", owner)
    generation = request.app.state.generation_jobs
    tools, busy = tool_capabilities(request.app, service)
    return dict(
        schema_version=1,
        product="Aevra",
        profile=service.profile,
        model_status=service.model_status,
        tools_authorized=service.tools_authorized,
        grounded_extract=service.profile == "core",
        coding_reasoning=service.profile == "core",
        persistence="metadata-only" if service.history is not None else "process-local",
        history_healthy=not service.history_broken,
        raw_results_persisted=False,
        skills_persistent=service.skill_store is not None,
        artifacts=artifact_capabilities(request.app),
        readonly_runs=True,
        skills=True,
        context="whole-turn-evidence-v1",
        context_policies=["sliding-window", "extractive-compact", "token-budget"],
        context_archive="owner-private-process-memory-1800s",
        context_working_state="opt-in-user-marked-lines-client-carried",
        context_evicted_summary="opt-in-experimental-v2-measured-gain",
        workspace_tools=service.workspace is not None and service.tools_authorized,
        image_generation="image" in generation.backends,
        video_generation="video" in generation.backends,
        image_capability=image_capability(request.app, generation, tools),
        attachments=capabilities(service.profile),
        voice=voice_capabilities(request.app),
        autonomous_tool_selection=agent_mode(service) != "off",
        agent_loop=agent_mode(service),
        chat_tools=tools,
        busy=busy,
        durable_resume=False,
        rag=rag_capability(request.app),
        planning=planning_capability(
            enabled=bool(getattr(request.app.state, "plan_managers", None)),
            reason=getattr(request.app.state, "planning_reason", None),
        ),
        **service_capabilities(request.app, service.tools_authorized),
    )


@router.post("/runs")
async def start_run(body: RunInput, request: Request):
    """Start one admitted readonly task under the current bearer principal."""
    owner, service = await owner_service(request)
    return service.start(owner, body)


def skill_error_reply(error):
    """Return the public code and status for a skill registry rejection; a missing or expired review asks for a new one."""
    if error.code in {"review_required", "review_expired"}:
        return "review_required", 404
    return "skill_operation_denied", 409


def attachment_evidence(attachment):
    """Encode one attachment as raw evidence bytes; the composer wraps and neutralizes it as untrusted."""
    return f"Attached file: {attachment.name}\n\n{attachment.content}".encode("utf-8")


KEPT_TEXT_SHORTENED = (
    "\n[attachment text shortened here to fit with its file_id; read the rest with "
    "file.read_range or file.grep on this file_id]"
)


def agent_attachment_evidence(attachment):
    """Encode one attachment for an O2 action request, naming its kept file_id when there is one.

    The id lets the model call file.* on exactly this upload. The size check and the final
    answer keep ``attachment_evidence``; an attachment at the byte cap is shortened here with
    an explicit marker (the id reaches the rest), never dropped silently by the composer.
    """
    if attachment.file_id is None:
        return attachment_evidence(attachment)
    head = f"Attached file: {attachment.name} (file_id={attachment.file_id})\n\n"
    raw = (head + attachment.content).encode("utf-8")
    if len(raw) <= ATTACHMENT_BYTES:
        return raw
    marker = KEPT_TEXT_SHORTENED.encode("utf-8")
    room = ATTACHMENT_BYTES - len(marker)
    return raw[:room].decode("utf-8", "ignore").encode("utf-8") + marker


def chat_options(body, owner, service, request=None):
    """Build composer options shared by /chat and /chat/stream, resolving an exact skill grant.

    The time is not set here: each route reads the server clock once it holds admission
    (QW2, ``with_host_clock``). ChatInput forbids unknown fields, so a client cannot supply it.
    """
    options = dict(preset=body.preset, context_strategy=body.context_strategy)
    if body.history_policy is not None:

        def archive(raw):
            """Bind all raw history writes to the authenticated caller, never a client-supplied owner."""
            return service.context_archive.put(owner, raw)

        def recall(identifier):
            """Resolve explicit cache handles under the same authenticated principal."""
            return service.context_archive.get(owner, identifier)

        options.update(
            history_policy=body.history_policy, archive=archive, recall=recall
        )
        if body.history_policy.evicted_summary:
            # The deadline is set when the answer is composed (``with_summary_deadline``).
            options.update(
                summary_cache=BoundSummaryCache(service.summary_cache, owner),
            )
    if body.attachments:
        options["evidence"] = [attachment_evidence(item) for item in body.attachments]
    memory_store = (
        getattr(request.app.state, "memory_store", None)
        if request is not None
        else None
    )
    if memory_store is not None:
        options["memory"] = load_memory(memory_store, owner)
    installed = None
    if body.skill is not None:
        installed = service.installed(
            owner, body.skill.workspace_id, body.skill.installation_id
        )
        options["skill"] = installed.manifest
    return options, installed


def load_memory(store, owner):
    """Read the owner's memory file; an oversized or unreadable file is a finite refusal."""
    try:
        return store.load(owner)
    except MemoryError as error:
        LOGGER.warning("product_memory_load_failed code=%s", error.code)
        raise HarnessError(error.code, error.status) from None


# The evicted-turn summary shares the answer's own 120 s (ADR-192 §2).
SUMMARY_SECONDS = 120


def with_summary_deadline(options, bound=None):
    """Start the evicted-summary deadline when the answer is composed, not at arrival.

    A turn's answer budget starts once it holds the CORE slot, and an O2 turn composes its
    answer only after the loop. ``bound`` is the route's own absolute deadline, if any; the
    summary never runs past it.
    """
    if "summary_cache" not in options:
        return options
    deadline = asyncio.get_running_loop().time() + SUMMARY_SECONDS
    if bound is not None:
        deadline = min(deadline, bound)
    return {**options, "summary_deadline": deadline}


def with_host_clock(options):
    """Add the server clock (QW2) once admission is held, so a turn that waited up to
    ADMISSION_SECONDS behind another answer is not stamped with the minute it arrived.

    The composer turns it into the date line, and into the minute only for a time question
    (ADR-206)."""
    return {**options, "now": host_clock.host_now()}


def agent_mode(service):
    """Return the validated process-local loop mode.

    A profile without tool authority never runs the loop: its turns take the normal answer
    path, even when the shared stack config turns the loop on.
    """
    value = getattr(service, "agent_loop", "off")
    if value not in {"off", "propose", "auto"}:
        return "off"
    return value if getattr(service, "tools_authorized", False) is True else "off"


def agent_turn(service, body, call):
    """Return whether this turn runs the O2 loop.

    An explicit /tool turn never does. Nor does a turn whose attachments fill all four
    evidence slots: no tool result could reach the decision or the answer, so it answers on
    the normal path, as an explicit /tool turn with four attachments is refused.
    """
    return (
        call is None
        and agent_mode(service) != "off"
        and len(body.attachments) < EVIDENCE_SLOTS
    )


# The O2 loop's own budget for model steps and read tools; a catalog with creation tools adds
# the longest creation bound so a document plan or an image is not cut by the loop deadline.
AGENT_SECONDS = 300
# /chat bounds an O2 turn, once it holds the CORE slot, by the loop budget plus this slack for
# the reply; the wait for the slot has its own ADMISSION_SECONDS bound before it.
AGENT_SLACK_SECONDS = 15


def creation_flags():
    """Read the owner's opt-in for model-selected creation tools (ADR-203 §13); default off."""
    return CreationFlags.from_environ(os.environ)


def agent_seconds(service):
    """Return /chat's outer bound for an O2 turn: the loop budget plus a small slack."""
    return (
        AGENT_SECONDS
        + creation_seconds(getattr(service, "chat_tools", None), creation_flags())
        + AGENT_SLACK_SECONDS
    )


def agent_call(payload):
    """Return the closed client record of an O2 tool call: no arguments, prompts or results."""
    index = payload.get("index")
    return {
        "call_id": str(index),
        "index": index,
        "tool": payload.get("tool"),
        "effect": payload.get("effect"),
        "approval": payload.get("approval", "none"),
    }


def previous_offer(messages):
    """Return the assistant turn right before the final user turn, or None.

    Only that turn can make a short agreeing reply ("Có, làm đi") ask for a creation.
    """
    if (
        len(messages) >= 2
        and messages[-1].get("role") == "user"
        and messages[-2].get("role") == "assistant"
    ):
        return messages[-2].get("content")
    return None


def latest_user_text(messages):
    """Return the final turn's text when the user wrote it, else an empty string."""
    if messages and messages[-1].get("role") == "user":
        content = messages[-1].get("content")
        return content if isinstance(content, str) else ""
    return ""


def memory_approval_workspace(store, owner):
    """Return the workspace a chat memory approval is bound to, or None.

    Memory is owner-wide (one file per owner) and a chat turn has no workspace of its own,
    but the approval store binds every request to an exact configured (owner, workspace)
    pair. A chat proposal therefore uses the owner's first workspace in catalog order, the
    same pair POST /memory/reviews accepts for that owner; the review reports it and POST
    /memory/remember must name it again to consume the grant (ADR-203 §16).
    """
    catalog = getattr(store, "catalog", None)
    for spec in getattr(catalog, "specifications", ()) or ():
        if getattr(spec, "owner_id", None) == owner:
            return spec.workspace_id
    return None


# How long the host remembers which memory a chat proposal was built on: longer than the
# approval's own interactive lifetime (300 s), after which the request cannot be consumed.
MEMORY_BASE_SECONDS = 360
MAX_MEMORY_BASES = 256


def memory_clock():
    """Monotonic seconds for the chat proposal bases (patched in tests)."""
    return time.monotonic()


def memory_digest(text):
    """Digest of the owner's memory content a chat proposal was merged into."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def memory_bases(app):
    """Request id -> (owner, base digest, created) of live chat proposals, oldest first."""
    bases = getattr(app.state, "memory_approval_bases", None)
    if not isinstance(bases, dict):
        bases = {}
        app.state.memory_approval_bases = bases
    now = memory_clock()
    for key in [
        key
        for key, (_, _, created) in bases.items()
        if now - created > MEMORY_BASE_SECONDS
    ]:
        del bases[key]
    return bases, now


def memory_base(app, request_id, owner):
    """The base digest a chat proposal of this owner was built on, or None for other requests."""
    bases, _ = memory_bases(app)
    entry = bases.get(str(request_id))
    if entry is None or entry[0] != owner:
        return None
    return entry[1]


def forget_memory_base(app, request_id):
    bases, _ = memory_bases(app)
    bases.pop(str(request_id), None)


def merged_memory(base, text):
    """The whole memory after saving: the current content, then the new fact on its own line."""
    if not base:
        return text
    return base + ("" if base.endswith("\n") else "\n") + text


def propose_memory_approval(request, owner, args):
    """Create the pending memory_remember approval for the memory the proposal would write.

    Host-side only: the model's call can at most propose (its grammar admits approved=false
    only), and this creates the same review-bound one-time request as POST /memory/reviews.
    POST /memory/remember replaces the owner's whole memory, so the reviewed artifact is the
    current memory plus the proposed fact; the host records the current memory's digest and
    refuses to consume the request once memory has changed. Returns the host fields reported
    on the stopped step; every failure is a finite AgentError.
    """
    if (
        not isinstance(args, dict)
        or set(args) != {"text", "approved"}
        or args["approved"] is not False
        or not isinstance(args["text"], str)
    ):
        raise AgentError("invalid_tool_args", 422)
    text = args["text"]
    try:
        raw = text.encode("utf-8")
    except UnicodeError:
        raise AgentError("memory_input_invalid", 422) from None
    if not text.strip() or len(raw) > MAX_MEMORY_BYTES:
        raise AgentError("memory_input_invalid", 422)
    store = (
        getattr(request.app.state, "approval_store", None)
        if request is not None
        else None
    )
    if store is None:
        raise AgentError("approval_unavailable", 503)
    workspace = memory_approval_workspace(store, owner)
    if workspace is None:
        raise AgentError("approval_workspace_not_found", 404)
    memory = getattr(request.app.state, "memory_store", None)
    if memory is None:
        raise AgentError("memory_unavailable", 503)
    try:
        base = memory.load(owner)
    except MemoryError as error:
        raise AgentError(error.code, error.status) from None
    content = merged_memory(base, text)
    artifact = content.encode("utf-8")
    if len(artifact) > MAX_MEMORY_BYTES:
        raise AgentError("memory_too_large", 413)
    bases, now = memory_bases(request.app)
    if len(bases) >= MAX_MEMORY_BASES:
        raise AgentError("approval_capacity", 429)
    try:
        identifier = store.create(owner, workspace, "memory_remember", artifact)
    except ApprovalError as error:
        raise AgentError(error.code, error.status_code) from None
    bases[str(identifier)] = (owner, memory_digest(base), now)
    # Audit: identifiers and sizes only, never the memory text.
    LOGGER.info(
        "product_agent_memory_approval_created owner_id=%s request_id=%s bytes=%d total_bytes=%d",
        owner,
        identifier,
        len(raw),
        len(artifact),
    )
    return {
        "request_id": str(identifier),
        "kind": "memory_remember",
        "text": text,
        "content": content,
    }


def agent_approval_reply(error, stored=None):
    """Build the 409-style body of a turn stopped for approval, with its steps (ADR-203 §16)."""
    detail = {"code": error.code, "agent_steps": list(error.agent_steps)}
    if stored:
        detail["artifacts"] = stored
    LOGGER.warning("product_operation_denied code=%s", error.code)
    return JSONResponse({"detail": detail}, status_code=error.status)


async def run_agent(
    body, owner, service, options, *, request=None, installed=None, on_event=None
):
    """Run O2 with a per-turn immutable registry; observations remain evidence."""
    if not service.tools_authorized:
        raise HarnessError("tools_not_authorized_for_profile", 403)
    mode = agent_mode(service)
    if mode == "off":
        return None
    if (
        not hasattr(service.inference, "action")
        or getattr(service, "chat_tools", None) is None
    ):
        raise HarnessError("agent_unavailable", 503)
    retrieval = getattr(service, "retrieval_service", None)
    if retrieval is None and request is not None:
        retrieval = getattr(request.app.state, "retrieval_service", None)
    memory_store = (
        getattr(request.app.state, "memory_store", None)
        if request is not None
        else None
    )
    artifact_store = (
        getattr(request.app.state, "artifact_store", None)
        if request is not None
        else None
    )
    mcp = getattr(service, "mcp_registry", None)
    if mcp is not None:
        await mcp.discover(owner)
    messages = [message.model_dump() for message in body.messages]
    registry = ToolRegistry(
        service.chat_tools,
        owner,
        retrieval=retrieval,
        store=artifact_store,
        memory=memory_store,
        mcp=getattr(service, "mcp_registry", None),
        skill_registry=service.skills,
        installed_skill=installed,
        conversation=messages[:-1],
        evidence=options.get("evidence") or (),
        # Creation tools are offered only for the kinds the user's own message asks for, or,
        # for a short agreeing reply, the kinds the assistant turn right before it offered.
        creation=creation_flags().for_request(
            messages[-1]["content"] if messages else "",
            previous_offer(messages),
        ),
        # memory.remember gains a place beyond the measured cap only when the user's own
        # latest message asks to remember something (ADR-203 §16); it stays effect W.
        memory_requested=memory_intent(latest_user_text(messages)),
        memory_fact=memory_fact(latest_user_text(messages)),
        # calc may follow a completed read only when that message asks to compute.
        calc_requested=compute_intent(latest_user_text(messages)),
        # A message that is only an expression: calc is proposed if the model answers it.
        calc_expression=arithmetic_expression(latest_user_text(messages)),
    )
    # The selected skill (options["skill"]) stays: the action request composes it as a chat
    # turn does. The skill catalog hint is shown only on steps that offer skill.load.
    options = {
        **options,
        "attachments": [agent_attachment_evidence(item) for item in body.attachments],
        "skill_catalog": service.skills.catalog_for(owner),
    }

    # The loop only decides (ADR-203 §15): the reply is written afterwards on the normal
    # answer path, so any answer variant means "no tool", and a decision call that did not
    # finish falls back to that answer path with the results gathered so far.
    async def request_approval(tool, args):
        """Create the pending owner approval for a stopped memory.remember; other tools: none."""
        if tool != "memory.remember":
            return None
        return propose_memory_approval(request, owner, args)

    loop = AgentLoop(
        service.inference,
        registry,
        mode=mode,
        timeout=AGENT_SECONDS + registry.creation_seconds(),
        decision_only=True,
        incomplete=(IncompleteCompletion,),
        approval=request_approval,
    )
    # Artifacts stored by completed steps; /chat reports them even when a later step fails.
    created = []
    if request is not None:
        request.state.tool_artifacts = created

    async def publish_event(kind, payload):
        """Publish bounded O2 events and a safe plan card without exposing prompt/result bodies."""
        if kind == "artifact":
            created.append(payload["row"])
            if on_event is not None:
                await on_event(
                    kind, chat_tools.agent_artifact(payload["call_id"], payload["row"])
                )
            return
        if on_event is None:
            return
        if isinstance(payload, ToolObservation):
            # Clients get the closed result record; the observation text stays host-side.
            payload = payload.public()
        elif kind == "tool_call":
            # The step's call_id matches its tool_result and artifact frames (ADR-203 §8).
            payload = agent_call(payload)
        await on_event(kind, payload)
        if kind in {"tool_call", "tool_result"}:
            index = payload.get("index", payload.get("call_id", 0))
            if not isinstance(index, int):
                try:
                    index = int(index)
                except (TypeError, ValueError):
                    index = 0
            state = (
                payload.get("state", "running")
                if isinstance(payload, dict)
                else getattr(payload, "state", "running")
            )
            await on_event(
                "plan.update",
                {
                    "run_id": None,
                    "state": state,
                    "step": min(index + 1, 6),
                    "total": 6,
                    "completed": min(index + (1 if state == "completed" else 0), 6),
                },
            )

    try:
        return await loop.run(messages, on_event=publish_event, **options)
    except AgentError as error:
        failure = HarnessError(error.code, error.status)
        steps = getattr(error, "steps", None)
        if steps:
            # A step stopped for approval: /chat reports it, with any pending request.
            failure.agent_steps = steps
        raise failure from None


# Results of executed steps the final answer may read (a rejected repeat is not a result).
ANSWER_STATES = frozenset({"completed", "failed"})


def observation_evidence(observation):
    """Encode one executed step for the final answer: host-derived tool and state, then its text.

    The composer wraps it in a <tool_result> data block (ADR-206).
    """
    return (
        f"Tool result: {observation.tool} ({observation.state}):\n" + observation.text
    ).encode("utf-8")


def agent_answer_options(turn, agent):
    """Return the normal answer options for the final reply of an O2 turn.

    A loop that executed no tool only decided 'no tool', so the turn answers exactly as a
    non-agent turn. Otherwise, as on an explicit /tool turn (``with_tool_evidence``), the
    latest executed result takes the first slot as required evidence, then the attachments,
    then older results in the slots left. The composer fits blocks in list order, so large
    attachments can never push out the latest result; if it does not fit at all composition
    fails with tool_evidence_omitted, and with no slot left the turn is refused
    (tool_evidence_full).
    """
    if not agent.steps:
        return turn
    attachments = list(turn.get("evidence") or ())
    results = [item for item in agent.observations if item.state in ANSWER_STATES]
    if not results:
        return turn
    room = EVIDENCE_SLOTS - len(attachments)
    if room < 1:
        raise HarnessError("tool_evidence_full", 409)
    kept = results[-room:]
    evidence = [
        observation_evidence(kept[-1]),
        *attachments,
        *(observation_evidence(item) for item in kept[:-1]),
    ]
    return {**turn, "evidence": evidence, "required_evidence": (0,)}


def tool_turn(body, request, service):
    """Parse an explicit /tool turn and check before admission that it may run (ADR-202 D8).

    Returns (None, None) for an ordinary turn. The tool takes one of the composer's four
    evidence slots, so a turn that already carries four attachments is refused.
    """
    try:
        call = chat_tools.parse_command(body.messages)
    except chat_tools.ToolFailure as error:
        LOGGER.warning("product_chat_tool_refused code=%s", error.code)
        raise HarnessError(error.code, error.status) from None
    if call is None:
        return None, None
    tools = getattr(request.app.state, "chat_tools", None)
    if tools is None:
        raise HarnessError("chat_tools_unavailable", 503)
    if not service.tools_authorized:
        LOGGER.warning(
            "product_chat_tool_refused profile=%s code=tools_not_authorized_for_profile",
            service.profile,
        )
        raise HarnessError("tools_not_authorized_for_profile", 403)
    if len(body.attachments) >= 4:
        raise HarnessError("tool_evidence_full", 409)
    # The creation tools write their plan from the same attachments the answer will see.
    call.evidence = tuple(attachment_evidence(item) for item in body.attachments)
    call.attachments = tuple(item.name for item in body.attachments)
    call.attachment_ids = tuple(item.file_id for item in body.attachments)
    return call, tools


def with_tool_evidence(options, outcome):
    """Put the tool result in the first evidence slot, ahead of the turn's attachments.

    The answer must see it, so composition fails with tool_evidence_omitted rather than drop it.
    """
    return {
        **options,
        "evidence": [outcome.evidence, *options.get("evidence", [])],
        "required_evidence": (0,),
    }


def admission_holder(request):
    """Name what holds the CORE slot for the waiting status frame."""
    tools = getattr(request.app.state, "chat_tools", None)
    return "tool" if tools is not None and tools.current else "inference"


def authorize_skill(service, owner, body, installed):
    """Re-check the exact grant around inference, as runs do, so a revoked skill fails closed."""
    if installed is not None:
        service.skills.authorize(
            owner,
            body.skill.workspace_id,
            installed,
            installed.manifest.permissions[0],
        )


@router.post("/chat")
async def chat(body: ChatInput, request: Request):
    """Complete CLI chat under the same CORE admission and context policy as specialist runs."""
    owner, service = await owner_service(request)
    require_current_binding()
    options, installed = chat_options(body, owner, service, request)
    call, tools = tool_turn(body, request, service)
    # A tool turn keeps the answer's 120 s and adds the tool's own bound; an O2 turn gets the
    # loop's own budget (with the longest enabled creation bound) plus a small slack.
    if call is not None:
        seconds = 120 + chat_tools.TOOLS[call.name].seconds
    elif agent_turn(service, body, call):
        seconds = agent_seconds(service)
    else:
        seconds = 120
    try:
        return await answer_chat(
            body, request, owner, service, options, installed, call, tools, seconds
        )
    except (ContextError, HarnessError, SkillError) as error:
        stored = getattr(request.state, "tool_artifacts", None)
        if stored:
            # The tool already stored new files; the failed answer must not hide them.
            error.artifacts = stored
            LOGGER.warning(
                "product_cli_chat_failed_after_tool code=%s artifacts=%d",
                getattr(error, "code", "skill_operation_denied"),
                len(stored),
            )
        if isinstance(error, HarnessError) and getattr(error, "agent_steps", None):
            # Same status and code as before; the body also lists the stopped step and
            # the pending approval request the host created for it (ADR-203 §16).
            return agent_approval_reply(error, stored)
        raise


async def answer_chat(
    body, request, owner, service, options, installed, call, tools, seconds
):
    """Run the tool, then the answer, for /chat; failures carry finite codes.

    The wait for the CORE slot has its own ADMISSION_SECONDS bound and ends as
    inference_busy, as on /chat/stream; the turn's ``seconds`` start once the slot is held,
    so a long wait never eats the answer's time. The CLI waits for ADMISSION_SECONDS plus
    that bound plus its slack (apps/cli/tools.py).
    """
    outcome = None
    try:
        async with asyncio.timeout(ADMISSION_SECONDS):
            await service.admission.acquire()
    except TimeoutError:
        LOGGER.warning("product_operation_denied code=inference_busy")
        raise HarnessError("inference_busy", 503) from None
    try:
        async with asyncio.timeout(seconds) as bound:
            try:
                turn = with_host_clock(options)
                if agent_turn(service, body, call):
                    authorize_skill(service, owner, body, installed)
                    agent = await run_agent(
                        body, owner, service, turn, request=request, installed=installed
                    )
                    # The user-visible answer comes from the normal answer path with the
                    # user's preset; the loop's results are its evidence (ADR-203 §14).
                    final = with_summary_deadline(
                        agent_answer_options(turn, agent), bound.when()
                    )
                    authorize_skill(service, owner, body, installed)
                    result, context = await service.inference.complete(
                        [message.model_dump() for message in body.messages], **final
                    )
                    authorize_skill(service, owner, body, installed)
                    LOGGER.info(
                        "product_cli_chat_completed owner_id=%s attachments=%d skill=%s agent_steps=%d agent_decision=%s",
                        owner,
                        len(body.attachments),
                        installed is not None,
                        len(agent.steps),
                        agent.decision,
                    )
                    context = {**(context or {}), "agent_steps": agent.steps}
                    if agent.decision != "answer":
                        # Visible, not silent: the loop stopped without a finished decision.
                        context["agent_decision"] = agent.decision
                    reply = dict(
                        result=result,
                        context=context,
                        agent_steps=agent.steps,
                    )
                    if agent.artifacts:
                        reply["artifacts"] = list(agent.artifacts)
                    return reply
                if call is not None:
                    outcome = await tools.run(owner, call, run_id=uuid4())
                    if outcome.failed:
                        raise HarnessError(outcome.code, outcome.status)
                    request.state.tool_artifacts = list(outcome.artifacts)
                    turn = with_tool_evidence(turn, outcome)
                turn = with_summary_deadline(turn, bound.when())
                authorize_skill(service, owner, body, installed)
                result, context = await service.inference.complete(
                    [message.model_dump() for message in body.messages],
                    **turn,
                )
                authorize_skill(service, owner, body, installed)
            finally:
                service.admission.release()
    except (ContextError, SpecialLiteralsStale, SkillError, HarnessError):
        raise
    except TimeoutError:
        if agent_turn(service, body, call):
            # The O2 turn's outer bound expired: a finite timeout, not an inference fault.
            raise HarnessError("agent_timeout", 504) from None
        raise HarnessError("inference_unavailable", 502) from None
    except InferenceFailure as error:
        if error.code == "tool_evidence_omitted":
            raise HarnessError(error.code, error.status_code) from None
        if body.history_policy is not None:
            raise ContextError(error.code, error.status_code) from None
        raise HarnessError("inference_unavailable", 502) from None
    except json.JSONDecodeError:
        # A non-JSON answer from CORE is a CORE fault, never the client's history policy.
        raise HarnessError("inference_unavailable", 502) from None
    except ValueError:
        if body.history_policy is not None:
            raise ContextError("invalid_context_request") from None
        raise HarnessError("inference_unavailable", 502) from None
    except Exception:
        raise HarnessError("inference_unavailable", 502) from None
    LOGGER.info(
        "product_cli_chat_completed owner_id=%s attachments=%d skill=%s tool=%s",
        owner,
        len(body.attachments),
        installed is not None,
        None if call is None else call.name,
    )
    reply = dict(result=result, context=context)
    if outcome is not None:
        reply["tools"] = [outcome.public(0)]
        if outcome.artifacts:
            reply["artifacts"] = outcome.artifacts
    return reply


ADMISSION_SECONDS = 120
STREAM_MESSAGES = {
    "inference_unavailable": "Local inference could not complete.",
    "context_overflow": "The input does not fit the model context.",
    "incomplete_completion": "The answer stopped before it was complete.",
    "special_literals_stale": "Local inference is refused for this model.",
    "stream_limit": "The answer exceeded the stream size limit.",
    "skill_operation_denied": "The skill is no longer authorized.",
    "inference_busy": "Another request is still using the local model.",
    "stream_timeout": "The answer took too long and was stopped.",
    "tool_timeout": "The tool took too long and was stopped.",
    "tool_busy": "The tool is busy or rate limited; try again shortly.",
    "tool_unavailable": "The tool is not available in this process.",
    "tool_failed": "The tool could not complete.",
    "tool_evidence_omitted": "The tool result does not fit the model context.",
    "tool_evidence_full": "Four attachments leave no room for the tool result.",
    "agent_answer_invalid": "The model returned an empty answer.",
}


class ClosingStreamingResponse(StreamingResponse):
    """Close the body iterator however the response ends, so admission and upstream never wait for GC."""

    async def __call__(self, scope, receive, send):
        """Run the normal response, then close the generator even after a cancelled send."""
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self.body_iterator.aclose()


AGENT_STREAM_CODES = frozenset(
    {
        "agent_timeout",
        "agent_budget_exhausted",
        "agent_repeat",
        "agent_unknown_tool",
        "agent_invalid_action",
        "agent_answer_invalid",
        "agent_policy_denied",
        "agent_cancelled",
        "approval_required",
        "agent_unavailable",
        "tools_not_authorized_for_profile",
        "tool_evidence_full",
        # A memory.remember proposal whose pending approval could not be created.
        "approval_unavailable",
        "approval_workspace_not_found",
        "approval_capacity",
        "approval_artifact_invalid",
        "approval_scope_invalid",
        "memory_input_invalid",
        "memory_unavailable",
        "memory_too_large",
        "invalid_tool_args",
    }
)


def stream_error_code(error, policy, started=False):
    """Map a stream failure to the same finite codes /chat uses, plus the stream-only ones.

    Only failures before the first stream frame (composition and validation) can be the
    client's history-policy fault; later faults come from CORE or the transport.
    """
    if isinstance(error, ContextError):
        return error.code
    if isinstance(error, SpecialLiteralsStale):
        return "special_literals_stale"
    if isinstance(error, SkillError):
        return "skill_operation_denied"
    if isinstance(error, IncompleteCompletion):
        return "incomplete_completion"
    if isinstance(error, GatewayError):
        reason = str(error)
        if reason in {"stream_limit", "stream_timeout"}:
            return reason
        if reason == "incomplete_stream":
            return "incomplete_completion"
        return "inference_unavailable"
    if isinstance(error, HarnessError) and error.code in AGENT_STREAM_CODES:
        # Agent loop outcomes keep their own code on the stream, as on /chat.
        return error.code
    if isinstance(error, TimeoutError):
        return "stream_timeout"
    if isinstance(error, InferenceFailure):
        if policy or error.code == "tool_evidence_omitted":
            return error.code
        return (
            "context_overflow"
            if error.code == "context_overflow"
            else "inference_unavailable"
        )
    if isinstance(error, ValueError) and str(error) == "strict_context_would_trim":
        return "strict_context_would_trim"
    # A non-JSON answer from CORE is a CORE fault, never the client's history policy.
    if isinstance(error, json.JSONDecodeError):
        return "inference_unavailable"
    if isinstance(error, ValueError) and policy and not started:
        return "invalid_context_request"
    return "inference_unavailable"


# Marks the end of the O2 event queue; the loop task has finished when it arrives.
AGENT_EVENTS_END = object()


CONTEXT_FRAME = b"event: context\ndata: "


def with_agent_decision(chunk, decision):
    """Add ``agent_decision`` to the product stream's context frame; other frames pass unchanged."""
    if not isinstance(chunk, bytes) or not chunk.startswith(CONTEXT_FRAME):
        return chunk
    try:
        payload = json.loads(chunk[len(CONTEXT_FRAME) :].strip())
    except (ValueError, UnicodeError):
        return chunk
    if not isinstance(payload, dict):
        return chunk
    return chat_tools.sse({**payload, "agent_decision": decision}, event="context")


async def agent_frames(body, owner, service, turn, request, installed):
    """Yield each closed O2 event as an SSE frame as soon as the loop emits it, then the answer.

    The loop runs in its own task and hands frames to this generator through a queue, so a
    15-20 s image or a multi-step search shows its steps while they run. The queue is unbounded
    but small: the loop emits a fixed handful of frames per step and runs at most eight steps.
    Frames keep the loop's order (ADR-203 §8). A loop failure is raised after every frame it
    emitted; closing or cancelling this generator cancels the loop and joins it before returning.
    The answer is then streamed token by token by the normal product stream with the user's
    preset, the attachments and the loop's results as evidence (ADR-203 §14); closing the
    generator closes that stream too.
    """
    queue = asyncio.Queue()

    async def forward(kind, payload):
        """Encode one closed event; never blocks the loop."""
        queue.put_nowait(chat_tools.sse(payload, event=kind))

    task = asyncio.create_task(
        run_agent(
            body,
            owner,
            service,
            turn,
            request=request,
            installed=installed,
            on_event=forward,
        )
    )
    # Scheduled after the task ends, so every frame it queued is read before this marker.
    task.add_done_callback(lambda _: queue.put_nowait(AGENT_EVENTS_END))
    try:
        while (frame := await queue.get()) is not AGENT_EVENTS_END:
            yield frame
        agent = task.result()
        final = with_summary_deadline(agent_answer_options(turn, agent))
        authorize_skill(service, owner, body, installed)
        async with contextlib.aclosing(
            service.inference.stream(
                [message.model_dump() for message in body.messages],
                product=True,
                **final,
            )
        ) as chunks:
            async for chunk in chunks:
                if agent.decision != "answer":
                    # Same marker as /chat: the loop stopped without a finished decision.
                    chunk = with_agent_decision(chunk, agent.decision)
                if chunk == b"data: [DONE]\n\n":
                    authorize_skill(service, owner, body, installed)
                    LOGGER.info(
                        "product_chat_stream_completed owner_id=%s attachments=%d skill=%s agent_steps=%d agent_decision=%s",
                        owner,
                        len(body.attachments),
                        installed is not None,
                        len(agent.steps),
                        agent.decision,
                    )
                yield chunk
    finally:
        if not task.done():
            task.cancel()
            # Join the loop (and its in-flight tool) even while this generator is being cancelled.
            with anyio.CancelScope(shield=True):
                await asyncio.wait({task})
        if not task.cancelled():
            # Mark a failure as retrieved; when it matters it was already raised above.
            task.exception()


@router.post("/chat/stream")
async def chat_stream(body: ChatInput, request: Request):
    """Stream one chat turn with the /chat options; [DONE] only after a verified complete answer."""
    owner, service = await owner_service(request)
    require_current_binding()
    options, installed = chat_options(body, owner, service, request)
    call, tools = tool_turn(body, request, service)
    messages = [message.model_dump() for message in body.messages]
    policy = body.history_policy is not None

    async def events():
        """Hold admission for the tool and the whole stream; a disconnect cancels and releases it.

        A turn that must wait for the CORE slot first gets ``event: status`` (waiting, and
        whether a tool or an answer holds the slot). A /tool turn then gets ``event: tool``
        frames (running, then done or failed), ``event: artifact`` for anything the tool
        stored, and only then the model stream; a failed tool ends with the closed error event.
        An O2 turn gets each ``tool_call``, ``tool_result``, ``plan.update`` and ``artifact``
        frame while the loop runs (``agent_frames``), then the answer and [DONE].
        """
        acquired = started = False
        try:
            if service.admission.locked():
                yield chat_tools.status_frame(admission_holder(request))
            try:
                async with asyncio.timeout(ADMISSION_SECONDS):
                    await service.admission.acquire()
            except TimeoutError:
                code = "inference_busy"
                LOGGER.warning("product_chat_stream_failed code=%s", code)
                yield error_frame(code)
                return
            acquired = True
            turn = with_host_clock(options)
            if call is not None:
                yield chat_tools.tool_frame(call, "running")
                outcome = await tools.run(owner, call, run_id=uuid4())
                yield chat_tools.tool_frame(
                    call, outcome.state, outcome, None if outcome.failed else 0
                )
                for row in outcome.artifacts:
                    yield chat_tools.artifact_frame(row)
                if outcome.failed:
                    code = chat_tools.stream_code(outcome.code)
                    LOGGER.warning("product_chat_stream_failed code=%s", code)
                    yield error_frame(code)
                    return
                turn = with_tool_evidence(turn, outcome)
            authorize_skill(service, owner, body, installed)
            if agent_turn(service, body, call):
                # Each step's frames reach the client as the loop closes them; a loop failure
                # propagates after them to the single error frame below.
                async with contextlib.aclosing(
                    agent_frames(body, owner, service, turn, request, installed)
                ) as frames:
                    async for frame in frames:
                        yield frame
                return
            async with contextlib.aclosing(
                service.inference.stream(
                    messages, product=True, **with_summary_deadline(turn)
                )
            ) as chunks:
                async for chunk in chunks:
                    started = True
                    if chunk == b"data: [DONE]\n\n":
                        authorize_skill(service, owner, body, installed)
                        LOGGER.info(
                            "product_chat_stream_completed owner_id=%s attachments=%d skill=%s tool=%s",
                            owner,
                            len(body.attachments),
                            installed is not None,
                            None if call is None else call.name,
                        )
                    yield chunk
        except (asyncio.CancelledError, GeneratorExit):
            LOGGER.info("product_chat_stream_cancelled owner_id=%s", owner)
            raise
        except Exception as error:
            code = stream_error_code(error, policy, started)
            LOGGER.warning("product_chat_stream_failed code=%s", code)
            yield error_frame(code)
        finally:
            if acquired:
                service.admission.release()

    return ClosingStreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
    )


def error_frame(code):
    """Encode the closed error event; a failed stream never sends [DONE] after it."""
    message = STREAM_MESSAGES.get(code, "The request could not complete.")
    return (
        "event: error\ndata: " + json.dumps({"code": code, "message": message}) + "\n\n"
    ).encode()


MODELS_PROBE_SECONDS = 1.5
MODELS_RESPONSE_BYTES = 65536
MODEL_REASONS = {
    "core": "Approved CORE profile used by Aevra.",
    "unrestricted": "Testing profile active in this stack; it has no tool authority.",
    "other": "Switching profiles stops this stack and starts the other one; the owner requests it through the aevra-shell switcher or aevra stack switch.",
}


@router.get("/models")
async def models(request: Request):
    """List configured profiles and which alias the active model reports, without loading or switching models."""
    owner, service = await owner_service(request)
    try:
        catalog = get_model_catalog()
    except ModelConfigError:
        raise HarnessError("model_config_unavailable", 503) from None
    active = next(
        (item for item in catalog if item["profile"] == service.profile), None
    )
    if active is None:
        raise HarnessError("model_config_unavailable", 503)
    online, loaded_ids = False, None
    try:
        # One bound for the whole probe: a slow-drip server cannot stretch it read by read.
        async with asyncio.timeout(MODELS_PROBE_SECONDS):
            async with httpx.AsyncClient(
                base_url=active["base_url"],
                transport=getattr(service.inference, "transport", None),
                timeout=MODELS_PROBE_SECONDS,
                trust_env=False,
            ) as client:
                async with client.stream("GET", "/v1/models") as response:
                    response.raise_for_status()
                    raw = bytearray()
                    async for part in response.aiter_bytes():
                        raw.extend(part)
                        if len(raw) > MODELS_RESPONSE_BYTES:
                            raise ValueError("models_response_too_large")
        data = json.loads(bytes(raw)).get("data")
        loaded_ids = {
            item["id"]
            for item in (data if isinstance(data, list) else [])
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        online = True
    except (
        httpx.HTTPError,
        ValueError,
        AttributeError,
        TypeError,
        TimeoutError,
        RecursionError,
    ):
        online, loaded_ids = False, None
    rows = []
    for item in catalog:
        selected = item["profile"] == service.profile
        rows.append(
            dict(
                profile=item["profile"],
                id=item["model_id"],
                status=item["status"],
                selectable=selected,
                loaded=None if loaded_ids is None else item["model_id"] in loaded_ids,
                online=online,
                reason=MODEL_REASONS.get(item["profile"], "Active profile.")
                if selected
                else MODEL_REASONS["other"],
            )
        )
    LOGGER.info(
        "product_models_read owner_id=%s active=%s online=%s active_loaded=%s",
        owner,
        service.profile,
        online,
        None if loaded_ids is None else active["model_id"] in loaded_ids,
    )
    return dict(active=service.profile, models=rows)


class StackSwitchInput(Contract):
    """Name only the target profile; the host switcher decides everything else."""

    profile: Literal["core", "unrestricted"]


def switch_state(directory):
    """Read the switcher's state.json for the UI; an unreadable or invalid file reads as idle."""
    try:
        return stack_switch.read_state(directory)
    except (ValueError, RecursionError):
        LOGGER.warning("harness_stack_switch_state_invalid")
        return None


def stack_switch_refused(code, target):
    """Log and raise one finite 409 refusal of a switch request."""
    LOGGER.warning("harness_stack_switch_refused code=%s to=%s", code, target)
    return HarnessError(code, 409)


@router.get("/stack/switch")
async def stack_switch_status(request: Request):
    """Report whether the host switcher is installed and the last switch's validated state."""
    owner, _ = await owner_service(request)
    directory = stack_switch.switch_directory()
    ready = stack_switch.available(directory)
    # Queued and pending first: once pending reads false, state.json already holds that
    # request's outcome. queued means a young request.json still waits for the host handler.
    # A request.json older than STALE_REQUEST_SECONDS is neither: its handler is not running,
    # so the UI offers the switch again and the next POST replaces it.
    request_status = stack_switch.request_status(directory) if ready else "absent"
    waiting_request = request_status == "queued"
    waiting = waiting_request or (ready and stack_switch.pending(directory))
    state = switch_state(directory) if ready else None
    stale = stack_switch.stale_running(state, waiting)
    LOGGER.info(
        "harness_stack_switch_read owner_id=%s available=%s state=%s queued=%s stale=%s"
        " stale_request=%s",
        owner,
        ready,
        state["state"] if state else "idle",
        waiting_request,
        stale,
        request_status == "stale",
    )
    return dict(
        available=ready,
        pending=waiting,
        queued=waiting_request,
        stale=stale,
        stale_request=request_status == "stale",
        **(state or dict(state="idle")),
    )


@router.post("/stack/switch")
async def request_stack_switch(body: StackSwitchInput, request: Request):
    """Drop one switch request for the host switcher (ADR-205); the app never stops a stack itself."""
    owner, service = await owner_service(request)
    directory = stack_switch.switch_directory()
    if not stack_switch.available(directory):
        raise stack_switch_refused("switch_unavailable", body.profile)
    if body.profile == service.profile:
        raise stack_switch_refused("profile_already_active", body.profile)
    if service.admission.locked():
        raise stack_switch_refused("stack_busy", body.profile)
    # A request.json the host handler left for over two minutes is removed first, so a
    # handler that was not running does not block every later request. pending() uses the
    # same age rule as the GET, so a stale request is never reported as switch_pending.
    try:
        stack_switch.remove_stale_request(directory)
    except OSError:
        LOGGER.warning("harness_stack_switch_stale_remove_failed to=%s", body.profile)
        raise HarnessError("switch_request_failed", 503) from None
    waiting = stack_switch.pending(directory)
    state = switch_state(directory)
    running = (
        state
        and state["state"] == "running"
        and not stack_switch.stale_running(state, waiting)
    )
    if waiting or running:
        raise stack_switch_refused("switch_pending", body.profile)
    try:
        identifier = stack_switch.write_request(directory, body.profile)
    except FileExistsError:
        raise stack_switch_refused("switch_pending", body.profile) from None
    except OSError:
        LOGGER.warning("harness_stack_switch_write_failed to=%s", body.profile)
        raise HarnessError("switch_request_failed", 503) from None
    LOGGER.info(
        "harness_stack_switch_requested id=%s from=%s to=%s owner_id=%s",
        identifier,
        service.profile,
        body.profile,
        owner,
    )
    return JSONResponse(
        dict(state="requested", id=identifier, profile=body.profile), status_code=202
    )


@router.get("/context/archives")
async def list_context_archives(request: Request):
    """List only the caller's live cache handles, never raw dialogue or another owner's identifiers."""
    owner, service = await owner_service(request)
    from fastapi.responses import JSONResponse

    return JSONResponse(
        service.context_archive.list_owned(owner),
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/context/archives/{identifier}")
async def recall_context(identifier: UUID, request: Request):
    """Return exact raw history only to its authenticated owner through an explicit no-store read."""
    owner, service = await owner_service(request)
    from fastapi.responses import JSONResponse

    return JSONResponse(
        service.context_archive.get(owner, identifier),
        headers={"Cache-Control": "private, no-store"},
    )


@router.delete("/context/archives/{identifier}")
async def forget_context(identifier: UUID, request: Request):
    """Delete only the owner's ephemeral cache copy without deleting authoritative conversation records."""
    owner, service = await owner_service(request)
    return service.context_archive.remove(owner, identifier)


@router.delete("/context/summaries")
async def purge_summaries(request: Request):
    """Delete only the caller's cached summary outputs from process memory."""
    owner, service = await owner_service(request)
    return dict(purged=service.summary_cache.purge(owner))


@router.get("/runs")
async def list_runs(request: Request):
    """List finite owner-visible runs without returning result bodies."""
    owner, service = await owner_service(request)
    return [
        {
            key: value
            for key, value in service.get(owner, identifier).items()
            if key not in {"result", "context"}
        }
        for identifier, row in service.runs.items()
        if row["owner"] == owner
    ]


@router.get("/runs/{identifier}")
async def get_run(identifier: UUID, request: Request):
    """Return a scoped result, metadata events and context receipt."""
    owner, service = await owner_service(request)
    return service.get(owner, identifier)


@router.post("/runs/{identifier}/cancel")
async def cancel_run(identifier: UUID, request: Request):
    """Join the exact owner run before acknowledging cancellation."""
    owner, service = await owner_service(request)
    return await service.cancel(owner, identifier)


@router.delete("/runs/{identifier}")
async def remove_run(identifier: UUID, request: Request):
    """Release only terminal run metadata and retained result capacity."""
    owner, service = await owner_service(request)
    return service.remove(owner, identifier)


@router.get("/skills")
async def list_skills(request: Request):
    """List this owner's process-local skill installations."""
    owner, service = await owner_service(request)
    return service.list_skills(owner)


@router.get("/skills/catalog")
async def list_skill_catalog(request: Request):
    """Return bounded name/description metadata for progressive skill disclosure."""
    owner, service = await owner_service(request)
    return list(service.skills.catalog_for(owner))


@router.post("/skills/reviews")
async def review_skill(body: ReviewInput, request: Request):
    """Create an existing expiring review and return all material needed for explicit inspection."""
    owner, service = await owner_service(request)
    return service.review(owner, body.workspace_id, body.manifest.encode())


@router.post("/skills/installations")
async def install_skill(body: InstallInput, request: Request):
    """Consume one explicit exact-hash installation request without granting side effects."""
    owner, service = await owner_service(request)
    return service.install(owner, body.workspace_id, body.review_id, body.sha256)


@router.delete("/skills/installations/{identifier}")
async def remove_skill(identifier: UUID, workspace_id: UUID, request: Request):
    """Revoke one scoped installation so subsequent calls and in-flight publication fail closed."""
    owner, service = await owner_service(request)
    installed = service.installed(owner, workspace_id, identifier)
    service.uninstall(owner, workspace_id, installed)
    return {"removed": True}


@router.get("/skills/installations/{identifier}")
async def show_skill(identifier: UUID, workspace_id: UUID, request: Request):
    """Show exact owner-reviewed installed instructions and permissions without logging their body."""
    owner, service = await owner_service(request)
    installed = service.installed(owner, workspace_id, identifier)
    LOGGER.info("product_skill_inspected install_id=%s", identifier)
    return {
        "name": installed.manifest.identifier,
        "description": installed.manifest.description,
        "version": installed.manifest.version,
        "installation_id": str(installed.identifier),
        "workspace_id": str(installed.workspace_id),
        "sha256": installed.manifest.raw_sha256,
        "instructions": installed.manifest.instructions,
        "permissions": installed.manifest.permissions,
    }


@router.post("/skills/load")
async def load_skill(body: LoadSkillInput, request: Request):
    """Explicitly load one bounded skill body; the response remains untrusted text."""
    owner, service = await owner_service(request)
    installed = service.installed(owner, body.workspace_id, body.installation_id)
    return service.skills.load_body(owner, body.workspace_id, installed)


@router.post("/generations")
async def start_generation(body: GenerationRequest, request: Request):
    """Admit generation only when the host explicitly supplied an approved backend."""
    owner, _ = await owner_service(request)
    return request.app.state.generation_jobs.start(owner, body)


@router.get("/generations")
async def list_generations(request: Request):
    """List owned generation metadata without returning prompts or artifact bytes."""
    owner, _ = await owner_service(request)
    jobs = request.app.state.generation_jobs
    return [
        jobs.get(owner, identifier)
        for identifier, row in jobs.jobs.items()
        if row["owner"] == owner
    ]


@router.get("/generations/{identifier}")
async def get_generation(identifier: UUID, request: Request):
    """Return one scoped generation status and provenance receipt."""
    owner, _ = await owner_service(request)
    return request.app.state.generation_jobs.get(owner, identifier)


@router.post("/generations/{identifier}/cancel")
async def cancel_generation(identifier: UUID, request: Request):
    """Cancel and join only the current owner's generation worker."""
    owner, _ = await owner_service(request)
    return await request.app.state.generation_jobs.cancel(owner, identifier)


@router.delete("/generations/{identifier}")
async def remove_generation(identifier: UUID, request: Request):
    """Release terminal owned generation metadata and artifact bytes."""
    owner, _ = await owner_service(request)
    return request.app.state.generation_jobs.remove(owner, identifier)


@router.get("/generations/{identifier}/artifact")
async def generation_artifact(identifier: UUID, request: Request):
    """Download an owned completed artifact without arbitrary paths or public sharing."""
    owner, _ = await owner_service(request)
    result = request.app.state.generation_jobs.artifact(owner, identifier)
    suffix = "png" if result.mime_type == "image/png" else "mp4"
    return Response(
        result.content,
        media_type=result.mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{identifier}.{suffix}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/ui-pairings")
async def ui_pairing(request: Request):
    """Mint a one-use browser pairing for the bearer principal without exposing the bearer to the UI."""
    owner = await authenticate_principal(request)
    sessions = getattr(request.app.state, "browser_sessions", None)
    if sessions is None:
        raise HarnessError("harness_unavailable", 503)
    digest = hashlib.sha256(
        request.headers["authorization"].partition(" ")[2].encode()
    ).hexdigest()
    return {"code": sessions.pairing(owner, digest), "expires_in_seconds": 60}
