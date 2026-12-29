"""Compose the explicitly enabled product harness and pinned UI without modifying the default API."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, HTTPException
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from apps.api.core.deployment import verify_deployment
from apps.harness.artifact_preview import router as preview_router
from apps.harness.artifacts import router as artifact_router
from apps.harness.attachments import router as attachment_router
from apps.harness.attachments import upload_slot
from apps.harness.connector_routes import (
    actions_off_router as connector_actions_off_router,
    actions_router as connector_actions_router,
    build_google_connector,
    callback_router as connector_callback_router,
    connector_actions_requested,
    connector_destructive_requested,
    connector_google_requested,
    off_router as connector_off_router,
    router as connector_router,
)
from apps.harness.context_routes import router as context_router
from apps.harness.chat_tools import ChatTools
from apps.harness.clip_effects import ClipEffects
from apps.harness.clip_music import ClipMusic
from apps.harness.dialogue_writer import DialogueWriter
from apps.harness.inference import ProductInference
from apps.harness.generation import GenerationJobs
from apps.harness.memory_events import router as memory_events_router
from apps.harness.memory_jobs import MemoryJobs
from apps.harness.index_jobs import IndexJobs
from apps.harness.memory_routes import router as memory_router
from apps.harness.route_hints import router as route_hint_router
from apps.harness import assistant_flags, media_flags, media_prompt, search_topics
from apps.harness.media_review import build_media_review, media_label_mode
from apps.harness.routes import router, skill_error_reply
from apps.harness.skill_routes import router as skill_router
from apps.harness.service import HarnessError, ProductHarness
from apps.harness.shot_writer import ShotWriter
from src.application.services.skill_contract import SkillError
from src.application.services.context_reduction import ContextError
from src.application.services.file_storage_policy import DOCUMENT_REASONS
from src.infrastructure.artifact_store import ArtifactStore, ArtifactStoreError
from src.infrastructure.google_connectors.runtime import GoogleConnectorRuntime
from src.application.services.connector_actions import ConnectorActions
from src.infrastructure.harness_history import HarnessHistoryStore
from src.infrastructure.skill_library import (
    SkillLibrary,
    default_claude_root,
    default_config_root,
)
from src.infrastructure.skill_store import SkillStore, SkillStoreError
from src.application.services.harness_memory import HarnessMemoryStore, MemoryError
from src.application.services.harness_instructions import (
    HarnessInstructionsStore,
    InstructionsError,
)
from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
    HarnessRetrievalService,
)
from src.application.services.approvals import ApprovalStore
from src.application.services.mcp_adapter import McpError
from src.application.services.mcp_runtime import build_registry, load_server_specs
from src.application.services.phase5_planning import PlanManager
from src.infrastructure.plan_checkpoints import PlanCheckpointStore, CheckpointError
from src.infrastructure.image_generation import create_image_backend
from src.infrastructure.music_generation import create_music_backend
from src.infrastructure.sound_effects import create_effects_backend
from src.infrastructure.gpu_pause_state import HostPauseState, exclusive_jobs_enabled
from apps.harness import gpu_broker
from apps.harness.gpu_routes import router as gpu_router
from src.infrastructure.dialogue_video import create_dialogue_backend
from src.infrastructure.talking_film import create_talking_film
from src.infrastructure.dialogue_voices import DialogueVoices
from src.infrastructure.expressive_voices import FLAG as EXPRESSIVE_VOICES_ENV
from src.infrastructure.expressive_voices import ExpressiveVoices
from src.infrastructure.long_video import LongVideoBackend
from src.infrastructure.speech_synthesis import create_speech_backend
from src.infrastructure.video_generation import create_video_backend
from src.application.services.document_chunks_v2 import CHUNKER_V2
from src.application.services.hybrid_rag import (
    HybridReindex,
    build_hybrid_service,
    hybrid_enabled,
)
from src.infrastructure.rag_deployment import create_harness_rag
from src.infrastructure.qwen_query_worker import prewarm_enabled
from src.infrastructure.qwen_token_preflight import preflight_plan_async

LOGGER = logging.getLogger(__name__)
DOCS = frozenset({"openapi", "swagger_ui_html", "swagger_ui_redirect", "redoc_html"})
VOICE_ENV = "ASSISTANT_VOICE_ENABLED"
AGENT_ENV = "ASSISTANT_AGENT_LOOP"
ENGINE_ENV = "ASSISTANT_AGENT_ENGINE"
TEXT_WITH_CALLS_ENV = "ASSISTANT_O3_TEXT_WITH_CALLS"
API_DOCS_ENV = "ASSISTANT_API_DOCS"


def agent_mode():
    value = os.environ.get(AGENT_ENV, "off")
    if value not in {"off", "propose", "auto"}:
        raise RuntimeError("agent_loop_flag_invalid")
    return value


def agent_engine():
    """Read the agent loop engine (ADR-212 D4): o3 only by explicit config, o2 otherwise."""
    value = os.environ.get(ENGINE_ENV, "o2")
    if value not in {"o2", "o3"}:
        raise RuntimeError("agent_engine_flag_invalid")
    return value


def agent_text_with_calls():
    """Read how O3 treats text beside calls (ADR-212 Amendment 1): answer unless set."""
    value = os.environ.get(TEXT_WITH_CALLS_ENV, "answer")
    if value not in {"answer", "continue"}:
        raise RuntimeError("o3_text_with_calls_flag_invalid")
    return value


def api_docs_requested():
    """Read the Swagger UI opt-in; unset, empty or 0 keeps /docs off, anything but 1 stops startup."""
    value = os.environ.get(API_DOCS_ENV, "0")
    if value not in {"", "0", "1"}:
        raise RuntimeError("api_docs_flag_invalid")
    return value == "1"


def voice_settings(voice):
    """Return a reader of the voice lane's loaded manifest (None until voice.start ran)."""
    return lambda: voice.settings


def voice_idle(voice):
    """Return whether no voice group is resident or busy, so a speech job may load its reader."""

    def idle():
        """Read the voice admission without changing it."""
        admission = voice.admission
        return (
            admission.residency is None
            and not admission.calls
            and not admission.poisoned
        )

    return idle


def voice_requested():
    """Read the voice opt-in; unset or 0 keeps every voice module out of the process, anything but 1 fails."""
    value = os.environ.get(VOICE_ENV, "0")
    if value not in {"0", "1"}:
        raise RuntimeError("voice_flag_invalid")
    return value == "1"


def gpu_admission_for(voice, profile, environ=None):
    """Return the GPU admission image jobs lease from, configured for ADR-228 when enabled.

    With ASSISTANT_GPU_EXCLUSIVE_JOBS off this is exactly the ADR-204 choice: the voice admission
    when voice is composed, else None. With it on, a standalone admission stands in when voice
    is off, and the admission reads the guard's CORE pause state for this profile.
    """
    if not exclusive_jobs_enabled(environ):
        return None if voice is None else voice.admission
    if voice is not None:
        admission = voice.admission
    else:
        from apps.harness.voice import HarnessGPUAdmission

        admission = HarnessGPUAdmission()
    admission.configure_exclusive(
        host_pause=HostPauseState.from_environ(profile, environ)
    )
    return admission


def open_state_stores(state_dir):
    """Open the artifact and skill stores beside run history; a failure leaves that store off."""
    if state_dir is None:
        return None, None, None
    artifacts = skills = memory = None
    try:
        artifacts = ArtifactStore(state_dir)
    except ArtifactStoreError:
        LOGGER.error("product_artifact_store_disabled")
    try:
        skills = SkillStore(state_dir)
    except SkillStoreError:
        LOGGER.error("product_skill_store_disabled")
    try:
        memory = HarnessMemoryStore(state_dir)
    except (OSError, MemoryError):
        LOGGER.error("product_memory_store_disabled")
    return artifacts, skills, memory


def open_instructions_store(state_dir):
    """Open the owners' global AEVRA.md store beside the memory store; None without state."""
    if state_dir is None:
        return None
    try:
        return HarnessInstructionsStore(state_dir)
    except (OSError, InstructionsError):
        LOGGER.error("product_instructions_store_disabled")
        return None


CODE_RUN_ENV = "ASSISTANT_CODE_RUN"
CODE_VENV_ENV = "ASSISTANT_CODE_VENV"


def code_run_requested():
    """Read the code.run opt-in; only the exact value 1 enables it (ADR-209 §7.7)."""
    return os.environ.get(CODE_RUN_ENV, "0") == "1"


def start_code_runner():
    """Build the code runner and start its probe in the background, or return (None, None)."""
    if not code_run_requested():
        return None, None
    import asyncio

    from src.infrastructure.code_sandbox import DEFAULT_VENV, CodeRunner

    runner = CodeRunner(os.environ.get(CODE_VENV_ENV) or DEFAULT_VENV)
    probe = asyncio.create_task(runner.probe())
    probe.add_done_callback(lambda task: None if task.cancelled() else task.exception())
    return runner, probe


async def stop_code_runner(runner, probe):
    """Refuse new runs and join a probe still in flight."""
    import asyncio

    await runner.close()
    if probe is not None and not probe.done():
        probe.cancel()
        try:
            await probe
        except (asyncio.CancelledError, Exception):
            pass


async def share_query_encoder(base_retrieval, index_service):
    """Serve the base API retrieval from the harness's resident query worker when models match.

    The base lifespan's RetrievalService (ASSISTANT_RETRIEVAL_ENABLED, also used by grounded
    answers) would otherwise start a second resident worker in the same process.  Its own
    encoder has served no request yet, so closing it never kills a process.
    """
    shared = index_service.query_encoder()
    own = getattr(base_retrieval, "encoder", None)
    if own is shared or getattr(own, "model", None) != shared.model:
        return False
    base_retrieval.encoder = shared
    close = getattr(own, "close", None)
    if close is not None:
        await close()
    return True


def compose(
    base,
    *,
    inference=None,
    asset_root=None,
    history_dir=None,
    voice_runtime=None,
    mcp_registry=None,
    skill_roots=None,
    google_connector=None,
    connector_runtime=None,
):
    """Own an opt-in coordinator and browser boundary around the unchanged base lifespan and routes.

    ``skill_roots`` is the (config, claude) pair of SKILL.md roots; ``create_app`` passes the
    real ones, and without it the library has no filesystem root (tests, fixtures).
    ``google_connector`` injects a built connector (tests); otherwise the Google connector
    routes exist only with ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1 and the connector is built
    from its configuration files at startup.
    """
    from apps.harness.browser import SECURITY, register_browser

    voice = None
    # A bad flag value stops startup like ASSISTANT_VOICE_ENABLED; off, only a hidden 404 route
    # (outside the OpenAPI schema) answers the connector paths.
    google_enabled = connector_google_requested() or google_connector is not None
    # P8 8.5 (ADR-213 §18): the approval cards of connector A tools, only with the Google
    # connector; a bad value stops startup even while the connector is off.
    actions_enabled = connector_actions_requested() and google_enabled
    # ADR-213 §19: the X tools need their own opt-in on top of the approval cards; a bad
    # value stops startup even while either is off.
    destructive_enabled = connector_destructive_requested() and actions_enabled

    @asynccontextmanager
    async def lifespan(app):
        """Close product tasks before the original workspace and database resources are released."""
        deployment = verify_deployment()
        # A bad ADR-210 flag value stops startup, like ASSISTANT_AGENT_LOOP (ADR-210 §5.9).
        assistant_flags.read_all()
        # ADR-227 §7 (O5): ASSISTANT_MEDIA_AI_LABEL is off|metadata|visible (unset: off); any
        # other value, or a label without ASSISTANT_MEDIA_SAFETY=1, stops startup here.
        label_mode = media_label_mode()
        # ADR-211 §10.2: the decision layer loads in the background only with its flag on;
        # off, nothing is imported or read and /status reports "off".
        decision = None
        if assistant_flags.decision_layer():
            from apps.harness.decision_runtime import DecisionRuntime

            decision = DecisionRuntime()
            decision.start()
        app.state.decision_runtime = decision
        async with base.router.lifespan_context(app):
            # The base lifespan owns this service; the harness replaces it on app.state while
            # it runs and hands it back so the base finally still shuts it down.
            base_retrieval = getattr(app.state, "retrieval_service", None)
            history = (
                HarnessHistoryStore(history_dir) if history_dir is not None else None
            )
            product, jobs, voice_started = None, None, False
            gpu_jobs = None
            memory_jobs = index_jobs = None
            query_prewarm = None
            code_runner = code_probe = None
            artifacts = skills = tools = None
            plan_store = None
            plan_managers = {}
            # A registry built here from the MCP config file; an injected one stays the caller's.
            owned_mcp = None
            # A Google runtime built here (P8 8.4b); an injected one stays the caller's.
            owned_connectors = None
            app.state.plan_managers = {}
            app.state.planning_reason = "not_wired"
            app.state.rag_deployment = None
            app.state.image_backend = None
            app.state.image_readiness = None
            app.state.music_backend = None
            app.state.music_readiness = None
            app.state.gpu_admission = None
            app.state.gpu_jobs = None
            app.state.video_readiness = None
            app.state.speech_readiness = None
            app.state.media_prompt = None
            app.state.media_review = None
            app.state.code_runner = None
            app.state.google_connector = None
            app.state.connector_actions = None
            try:
                if google_enabled:
                    # Google connector (ADR-213 section 16): local files only, no Vault or Google
                    # request at startup; a refused configuration keeps the app up and the
                    # connector routes answer 503 connector_disabled.
                    if google_connector is not None:
                        app.state.google_connector = google_connector
                    else:
                        built, code = build_google_connector()
                        if built is None:
                            LOGGER.error("product_connector_disabled code=%s", code)
                        else:
                            LOGGER.info("product_connector_enabled connector=google")
                        app.state.google_connector = built
                artifacts, skills, memory = open_state_stores(history_dir)
                app.state.artifact_store = artifacts
                app.state.memory_store = memory
                app.state.instructions_store = open_instructions_store(history_dir)
                app.state.memory_jobs = None
                app.state.index_jobs = None
                # Harness approvals are process-local and use the same owner/workspace catalog.
                app.state.approval_store = (
                    ApprovalStore(getattr(app.state, "workspace_service", None).catalog)
                    if os.environ.get("ASSISTANT_APPROVAL_ENABLED", "0") == "1"
                    and getattr(app.state, "workspace_service", None) is not None
                    else None
                )
                # Phase 5 is explicitly opt-in and remains disabled when either trusted prerequisite is absent.
                workspace = getattr(app.state, "workspace_service", None)
                # Pinned MCP servers (P8 8.2, ADR-213 §7): built once from the private config
                # file unless the caller injected a registry. An A binding stops the chat
                # loop for approval (host_effect W) and, with no approval callback here,
                # never runs until the approval card lands (ADR-213 rollout 8.5).
                active_mcp = mcp_registry
                if active_mcp is None:
                    try:
                        mcp_specs = load_server_specs()
                        owners = (
                            tuple(workspace.catalog.specifications)
                            if workspace is not None
                            else ()
                        )
                        if mcp_specs and owners:
                            # The servers bind to the single owner of this local product.
                            owned_mcp = build_registry(
                                owners[0].owner_id,
                                mcp_specs,
                                approval=None,
                            )
                        elif mcp_specs:
                            LOGGER.error("product_mcp_disabled code=no_workspace_owner")
                    except McpError as error:
                        LOGGER.error("product_mcp_disabled code=%s", error.code)
                        owned_mcp = None
                    active_mcp = owned_mcp
                planning_enabled = (
                    os.environ.get("ASSISTANT_PLANNING_ENABLED", "0") == "1"
                )
                if not planning_enabled:
                    app.state.planning_reason = "planning_disabled"
                elif history_dir is None:
                    app.state.planning_reason = "checkpoint_unavailable"
                elif workspace is None:
                    app.state.planning_reason = "workspace_unavailable"
                else:
                    try:
                        plan_store = PlanCheckpointStore(
                            os.path.join(history_dir, "plans")
                        )
                        # Write steps need the process-local approval store; without it they are refused.
                        plan_managers = {
                            (spec.owner_id, spec.workspace_id): PlanManager(
                                spec.owner_id,
                                spec.workspace_id,
                                store=plan_store,
                                catalog=workspace.catalog,
                                approval=app.state.approval_store,
                                admission=getattr(workspace, "admission", None),
                            )
                            for spec in workspace.catalog.specifications
                        }
                        if plan_managers:
                            app.state.plan_managers = plan_managers
                            app.state.planning_reason = "enabled"
                        else:
                            plan_store.close()
                            plan_store = None
                            app.state.planning_reason = "workspace_unavailable"
                        LOGGER.info(
                            "product_plan_managers count=%d approval=%s",
                            len(plan_managers),
                            app.state.approval_store is not None,
                        )
                    except (CheckpointError, OSError, TypeError, ValueError):
                        LOGGER.error(
                            "product_plan_disabled reason=checkpoint_unavailable"
                        )
                        app.state.planning_reason = "checkpoint_unavailable"
                ingestion = getattr(app.state, "ingestion_service", None)
                rag_deployment, readiness = create_harness_rag(artifacts, history_dir)
                app.state.rag_deployment = rag_deployment
                if rag_deployment is not None:
                    ingestion = rag_deployment
                app.state.rag_readiness = readiness
                LOGGER.info(
                    "harness_rag_readiness ready=%s reasons=%s",
                    readiness.ready,
                    ",".join(readiness.reasons) or "ready",
                )
                app.state.index_service = (
                    HarnessIndexService(
                        artifacts,
                        history_dir,
                        selection=getattr(ingestion, "selection", None),
                        encoder=getattr(ingestion, "encoder", None),
                        vectors=getattr(ingestion, "vectors", None),
                        namespace_id=readiness.namespace_id,
                        # Sandboxed PDF/Office extraction shares /read's single slot.
                        slot=upload_slot(app),
                        # Exact token count before queueing picks a chunk size the
                        # 512-token encoder accepts (chunk-size ladder).
                        preflight=preflight_plan_async,
                    )
                    if readiness.ready
                    else None
                )
                app.state.retrieval_service = (
                    HarnessRetrievalService(app.state.index_service)
                    if app.state.index_service is not None
                    and app.state.index_service.ready
                    else None
                )
                # Hybrid `_v2` (ADR-221 PR 5c-2): off by default; nothing below runs and
                # every path above keeps its pre-hybrid shape. On, the second service
                # indexes into `la_chunks_<model>_v2` (chunker v2, dense + BM25) and
                # retrieval goes through it; `_v1` keeps its rows and its collection.
                app.state.hybrid_service = None
                if (
                    hybrid_enabled()
                    and app.state.index_service is not None
                    and app.state.index_service.ready
                ):
                    app.state.hybrid_service = build_hybrid_service(
                        app.state.index_service, readiness.namespace_id
                    )
                    if app.state.hybrid_service is not None:
                        app.state.retrieval_service = HarnessRetrievalService(
                            app.state.hybrid_service
                        )
                        LOGGER.info("hybrid_service_enabled chunker=%s", CHUNKER_V2)
                    else:
                        LOGGER.warning("hybrid_service_refused")
                if (
                    base_retrieval is not None
                    and app.state.index_service is not None
                    and await share_query_encoder(
                        base_retrieval, app.state.index_service
                    )
                ):
                    LOGGER.info("harness_query_encoder_shared")
                if app.state.retrieval_service is not None and prewarm_enabled():
                    # Load the resident query worker in the background so the first chat
                    # turn is not cold; a failed start only logs a finite code.
                    query_prewarm = asyncio.create_task(
                        app.state.index_service.query_encoder().prewarm()
                    )
                tools = app.state.chat_tools = ChatTools(app)
                app.state.mcp_registry = active_mcp
                # P8 8.4b (ADR-213 §17): an injected runtime wins; otherwise a built Google
                # connector serves the chat tools of the single workspace owner. Flag off or
                # a refused configuration leaves no runtime and the catalog unchanged.
                active_connectors = connector_runtime
                if active_connectors is None and app.state.google_connector is not None:
                    owners = (
                        tuple(workspace.catalog.specifications)
                        if workspace is not None
                        else ()
                    )
                    if owners:
                        # A and W tools are offered only with the approval path (ADR-213
                        # §18, §19); X tools also need the destructive opt-in.
                        owned_connectors = GoogleConnectorRuntime(
                            app.state.google_connector,
                            owners[0].owner_id,
                            allow_actions=actions_enabled,
                            allow_destructive=destructive_enabled,
                        )
                        active_connectors = owned_connectors
                        LOGGER.info(
                            "product_connector_tools_enabled connector=google tools=%d",
                            len(owned_connectors.manifest.tools),
                        )
                    else:
                        LOGGER.error(
                            "product_connector_tools_disabled code=no_workspace_owner"
                        )
                app.state.connector_runtime = active_connectors
                if actions_enabled:
                    # Pending approval cards live in this process only (15 minutes each).
                    app.state.connector_actions = ConnectorActions()
                config_root, claude_root = skill_roots or (None, None)
                workspace_service = getattr(app.state, "workspace_service", None)
                product = ProductHarness(
                    inference or ProductInference(profile=deployment["profile"]),
                    workspace_service,
                    history=history,
                    skill_store=skills,
                    profile=deployment["profile"],
                    model_status=deployment["status"],
                    agent_loop=agent_mode(),
                    agent_engine=agent_engine(),
                    agent_text_with_calls=agent_text_with_calls(),
                    mcp_registry=active_mcp,
                    connector_runtime=active_connectors,
                    # SKILL.md skills (ADR-210 §5.8): no state of its own, read per request.
                    skill_library=SkillLibrary(
                        config_root=config_root,
                        claude_root=claude_root,
                        workspace_catalog=getattr(workspace_service, "catalog", None),
                    ),
                )
                app.state.product_harness = product
                product.chat_tools = tools
                if memory is not None:
                    # Post-turn extraction and the debounced summary (ADR-207 §7.2).
                    memory_jobs = MemoryJobs(product, memory)
                    memory.on_change = memory_jobs.entries_changed
                    app.state.memory_jobs = memory_jobs
                if app.state.index_service is not None:
                    # Kept uploads are indexed in the background of the CORE slot, after
                    # memory jobs (ADR-209 §10.1).
                    index_jobs = IndexJobs(
                        app.state.index_service,
                        product.admission,
                        memory_jobs=memory_jobs,
                    )
                    app.state.index_jobs = index_jobs
                    # With ASSISTANT_RAG_AUTO_INDEX=1 the worker starts now, so rows an
                    # earlier process left deferred are retried while CORE is idle
                    # (ADR-221 §4.3); with the switch off this does nothing.
                    index_jobs.start()
                # The `_v2` fill worker (ADR-221 PR 5c-2): walks files active under `_v1`
                # and indexes them into `_v2` while the CORE slot is idle. With the hybrid
                # flag off there is no `_v2` service and nothing starts.
                if app.state.hybrid_service is not None:
                    app.state.hybrid_reindex = HybridReindex(
                        app.state.index_service,
                        app.state.hybrid_service,
                        product.admission,
                    )
                    app.state.hybrid_reindex.start()
                # Image generation stays off unless ASSISTANT_IMAGE_GENERATION_ENABLED=1 and the
                # pinned weights, worker lock and uv are present (ADR-204); nothing loads here.
                # With voice composed, image GPU jobs take a lease from the voice admission;
                # without voice the backend is built exactly as before (no coordinator). With
                # ASSISTANT_GPU_EXCLUSIVE_JOBS=1 (ADR-228) the admission also gates CORE pauses.
                gpu_admission = gpu_admission_for(voice, deployment["profile"])
                image_backend, app.state.image_readiness = (
                    create_image_backend()
                    if gpu_admission is None
                    else create_image_backend(gpu_coordinator=gpu_admission)
                )
                if gpu_admission is not None and gpu_admission.exclusive_jobs:
                    # Chat, streams, OCR and generation fail fast with core_paused (503)
                    # instead of queueing behind a paused CORE.
                    product.admission.pause_gate = gpu_admission.core_paused
                app.state.gpu_admission = gpu_admission
                app.state.image_backend = image_backend
                # Songs (ADR-234) stay off unless ASSISTANT_MUSIC_GENERATION_ENABLED=1 and the
                # pinned weights and audio.cpp build are present; a job shares the image lease.
                app.state.music_backend, app.state.music_readiness = (
                    create_music_backend(
                        gpu_coordinator=gpu_admission, label=label_mode != "off"
                    )
                )
                # Background sounds of clips (ADR-241), off unless ASSISTANT_SOUND_EFFECTS_ENABLED=1.
                effects_backend, _ = create_effects_backend(
                    gpu_coordinator=gpu_admission
                )
                search_topics.attach(
                    getattr(app.state, "web_search_service", None), product.inference
                )
                # ADR-224 §9: a reranker with ASSISTANT_RAG_RERANK_DEVICE=gpu-lease takes its
                # short lease from this admission; with the rerank flag off nothing reads it.
                if getattr(app.state, "index_service", None) is not None:
                    app.state.index_service.gpu_coordinator = gpu_admission
                # Port v2 kinds (image_edit, video, speech) are admitted only when
                # their flag is 1 and a backend is wired (ADR-227); none is wired yet.
                # Prompt translation + L0 (ASSISTANT_MEDIA_PROMPT_TRANSLATE) and the output
                # safety substitute (ASSISTANT_MEDIA_SAFETY) are off by default; then both
                # are None and the job manager and /image behave exactly as before.
                media_translator = media_prompt.build_translator(product.inference)
                # Real people in edits (ASSISTANT_IMAGE_EDIT_PEOPLE): "consent" by default.
                edit_people = media_flags.edit_people()
                media_safety = build_media_review(edit_people=edit_people)
                app.state.media_prompt = media_translator
                app.state.media_review = media_safety
                # With the safety substitute on and translation off, generation jobs still
                # get the L0 screen (verdict only, prompt unchanged); /image is unaffected.
                # Without any L0, image_edit, video and speech stay unavailable.
                media_checker = (
                    media_translator
                    if media_translator is not None or media_safety is None
                    else media_prompt.build_screen(product.inference)
                )
                media_backends = (
                    {} if image_backend is None else {"image": image_backend}
                )
                enabled_kinds = media_flags.enabled_kinds()
                # Image edit (ADR-227 WP14) uses the same FLUX backend, only with
                # ASSISTANT_IMAGE_EDIT=1; SD 1.5 cannot edit, so the kind stays unavailable.
                if "image_edit" in enabled_kinds and "image_edit" in getattr(
                    image_backend, "kinds", ()
                ):
                    media_backends["image_edit"] = image_backend
                # Video (ADR-227 WP15) stays off unless ASSISTANT_VIDEO_GENERATION_ENABLED=1
                # and the pinned Wan2.2 files, worker lock, uv and the FFmpeg sandbox are all
                # present; with the flag off only the flag is read and nothing is wired.
                # A video runs only as an approved exclusive job (ADR-227 §17): the host broker
                # holds the GPU, so the backend needs no lease of its own.
                video_backend, app.state.video_readiness = create_video_backend(
                    image_backend=image_backend,
                    label=label_mode == "visible",
                )
                if video_backend is not None:
                    media_backends["video"] = video_backend
                if video_backend is not None and "image_edit" in media_backends:
                    # Silent clips over 5 seconds: several shots of one place, whose opening
                    # pictures are edits of the first one (ADR-227 §17).
                    media_backends["video"] = LongVideoBackend(
                        video_backend,
                        media_backends["image_edit"],
                        ShotWriter(product.inference),
                    )
                # Spoken clips (ADR-235) stay off unless ASSISTANT_DIALOGUE_VIDEO_ENABLED=1.
                # They need the video backend, picture edits and the voice lane's manifest.
                # ADR-245: with ASSISTANT_TALKING_FILM_ENABLED=1 the mouths follow the voices;
                # without it, or with a part of it missing, the clips are filmed as before.
                talking_film, app.state.talking_film_readiness = create_talking_film(
                    label=label_mode == "visible"
                )
                dialogue_backend, app.state.dialogue_readiness = (
                    create_dialogue_backend(
                        None
                        if video_backend is None
                        else talking_film or video_backend,
                        media_backends.get("image_edit"),
                        DialogueWriter(
                            product.inference,
                            delivery=os.environ.get(EXPRESSIVE_VOICES_ENV) == "1",
                        ),
                        None
                        if voice is None
                        # ADR-244: with ASSISTANT_EXPRESSIVE_VOICES_ENABLED=1 every line is said
                        # again with feeling; without it the reading stays as it was.
                        else ExpressiveVoices(
                            DialogueVoices(
                                voice_settings(voice), idle=voice_idle(voice)
                            )
                        ),
                        # Wan2.2 also films the talks that are too long for the talking film.
                        longer=None if talking_film is None else video_backend,
                    )
                )
                if dialogue_backend is not None:
                    media_backends["dialogue"] = dialogue_backend
                # Speech (ADR-227 WP16) needs the voice lane's held manifest and stays off
                # unless ASSISTANT_SPEECH_SYNTHESIS_ENABLED=1; off, only the flag is read.
                speech_backend, app.state.speech_readiness = create_speech_backend(
                    settings=None if voice is None else voice_settings(voice),
                    voice_idle=None if voice is None else voice_idle(voice),
                )
                if speech_backend is not None:
                    media_backends["speech"] = speech_backend
                if gpu_admission is not None and gpu_admission.exclusive_jobs:
                    # ADR-228 §5: owner-approved exclusive jobs through the host broker; with
                    # the flag off nothing here exists and the /gpu/jobs routes answer 503.
                    from apps.harness.gpu_jobs import ExclusiveGpuJobs

                    workspace_service = getattr(app.state, "workspace_service", None)
                    gpu_jobs = ExclusiveGpuJobs(
                        product.admission,
                        gpu_admission,
                        stack=deployment["profile"],
                        catalog=getattr(workspace_service, "catalog", None),
                        directory=gpu_broker.broker_directory(),
                        root=gpu_broker.job_root(),
                        measurement_root=gpu_broker.measurement_root(history_dir),
                    )
                    app.state.gpu_jobs = gpu_jobs
                jobs = GenerationJobs(
                    product.admission,
                    backends=media_backends or None,
                    enabled_kinds=enabled_kinds,
                    store=app.state.artifact_store,
                    prepare=None
                    if media_translator is None and media_safety is None
                    else media_prompt.generation_prepare(
                        media_checker,
                        media_backends,
                        screen=None
                        if media_safety is None
                        else media_safety.screen_inputs,
                        edit_people=edit_people,
                    ),
                    review=None if media_safety is None else media_safety.review,
                    exclusive_jobs=gpu_jobs,
                    music=None
                    if app.state.music_backend is None
                    else ClipMusic(product.inference, app.state.music_backend),
                    effects=None
                    if effects_backend is None
                    else ClipEffects(product.inference, effects_backend),
                    screen=None if media_safety is None else media_safety.screen_inputs,
                )
                app.state.generation_jobs = jobs
                # code.run stays off unless ASSISTANT_CODE_RUN=1 (ADR-209 §7.7); the probe
                # runs in the background and never blocks startup.
                code_runner, code_probe = start_code_runner()
                app.state.code_runner = code_runner
                if voice is not None:
                    voice_started = True
                    await voice.start()
                yield
            finally:
                try:
                    # Voice joins its workers before the chat coordinator closes (ADR-201 S4).
                    if voice_started:
                        await voice.close()
                finally:
                    try:
                        if code_runner is not None:
                            # Before the artifact store closes (ADR-209 §7.7).
                            await stop_code_runner(code_runner, code_probe)
                        app.state.code_runner = None
                        if tools is not None:
                            await tools.close()
                        if gpu_jobs is not None:
                            # Before the CORE slot closes; a running job's host handler
                            # still stops its worker and resumes CORE (ADR-228 §5).
                            await gpu_jobs.close()
                        app.state.gpu_jobs = None
                        if jobs is not None:
                            await jobs.close()
                        if memory_jobs is not None:
                            # Cancel any extraction before the coordinator closes.
                            await memory_jobs.close()
                        if index_jobs is not None:
                            # Before the index service and the coordinator close.
                            await index_jobs.close()
                        app.state.index_jobs = None
                        if product is not None:
                            await product.close()
                        retrieval_service = getattr(
                            app.state, "retrieval_service", None
                        )
                        if retrieval_service is not None:
                            await retrieval_service.shutdown()
                        if query_prewarm is not None:
                            query_prewarm.cancel()
                            await asyncio.wait([query_prewarm])
                        index_service = getattr(app.state, "index_service", None)
                        if index_service is not None:
                            await index_service.close()
                        rag_deployment = getattr(app.state, "rag_deployment", None)
                        if rag_deployment is not None:
                            await rag_deployment.shutdown()
                    finally:
                        if plan_managers:
                            for manager in plan_managers.values():
                                await manager.close()
                        if plan_store is not None:
                            plan_store.close()
                        app.state.plan_managers = {}
                        app.state.planning_reason = "not_wired"
                        if owned_mcp is not None:
                            await owned_mcp.close()
                        app.state.mcp_registry = None
                        app.state.connector_runtime = None
                        if app.state.connector_actions is not None:
                            app.state.connector_actions.clear()
                        app.state.connector_actions = None
                        if owned_connectors is not None:
                            await owned_connectors.aclose()
                        app.state.google_connector = None
                        app.state.chat_tools = None
                        app.state.artifact_store = None
                        app.state.memory_store = None
                        app.state.memory_jobs = None
                        app.state.instructions_store = None
                        app.state.index_service = None
                        app.state.retrieval_service = base_retrieval
                        app.state.rag_deployment = None
                        app.state.image_backend = None
                        app.state.music_backend = None
                        app.state.gpu_admission = None
                        app.state.media_prompt = None
                        app.state.media_review = None
                        approval_store = getattr(app.state, "approval_store", None)
                        if approval_store is not None:
                            approval_store.close()
                        app.state.approval_store = None
                        for store in (artifacts, skills, history):
                            if store is not None:
                                store.close()
                        if decision is not None:
                            decision.close()
                        app.state.decision_runtime = None

    app = FastAPI(
        title="Aevra",
        version="1.0.1",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    app.include_router(
        APIRouter(
            routes=[
                route
                for route in base.router.routes
                if getattr(route, "name", None) not in DOCS
            ]
        )
    )
    app.dependency_overrides.update(base.dependency_overrides)
    app.exception_handlers.update(base.exception_handlers)
    app.include_router(router)
    # After the legacy /skills/installations* routes, which share the /skills prefix.
    app.include_router(skill_router)
    app.include_router(memory_router)
    app.include_router(context_router)
    app.include_router(memory_events_router)
    app.include_router(attachment_router)
    app.include_router(artifact_router)
    app.include_router(preview_router)
    app.include_router(route_hint_router)
    app.include_router(gpu_router)
    if google_enabled:
        app.include_router(connector_router)
        app.include_router(connector_callback_router)
        if actions_enabled:
            app.include_router(connector_actions_router)
        else:
            app.include_router(connector_actions_off_router)
    else:
        app.include_router(connector_off_router)
    if voice_requested():
        from apps.harness.voice import compose_voice

        voice = compose_voice(app, runtime_factory=voice_runtime)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, error):
        """Keep existing API errors and expose readable OpenAI-shaped errors for the upstream UI."""
        if request.url.path.startswith("/api/"):
            return await http_exception_handler(request, error)
        code = (
            error.detail.get("code", "request_denied")
            if isinstance(error.detail, dict)
            else "request_denied"
        )
        LOGGER.warning("product_browser_request_denied code=%s", code)
        return JSONResponse(
            {
                "error": {
                    "message": code,
                    "code": code,
                    "type": "server_error"
                    if error.status_code >= 500
                    else "invalid_request_error",
                }
            },
            status_code=error.status_code,
        )

    if api_docs_requested():
        # Registered before the browser asset catch-all, which would otherwise answer /docs.
        from apps.harness.api_docs import docs_page

        @app.api_route("/docs", methods=["GET", "HEAD"], include_in_schema=False)
        async def api_docs():
            """Serve the read-only Swagger UI for this app's own schema."""
            # The browser boundary skips /docs, so the page carries the product headers itself.
            return docs_page(app.openapi(), SECURITY)

        LOGGER.info("product_api_docs_enabled")

    if asset_root is None:
        register_browser(app)
    else:
        register_browser(app, asset_root=asset_root)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error):
        """Keep the default 422 reply; one that cannot be encoded (a lone surrogate in the
        echoed input) becomes a finite code instead of a 500 (audit 2026-12-04)."""
        try:
            return await request_validation_exception_handler(request, error)
        except UnicodeEncodeError:
            LOGGER.warning("product_validation_reply_unencodable")
            return JSONResponse(
                {"detail": {"code": "invalid_request"}}, status_code=422
            )

    @app.exception_handler(ContextError)
    @app.exception_handler(HarnessError)
    @app.exception_handler(HarnessIndexError)
    async def harness_error(request: Request, error):
        """Return finite safe operation errors without exposing inputs or internal exception strings."""
        LOGGER.warning("product_operation_denied code=%s", error.code)
        retry = getattr(error, "retry_after", None)
        headers = {"Retry-After": str(retry)} if type(retry) is int else None
        return JSONResponse(
            error_detail(error.code, error), status_code=error.status, headers=headers
        )

    @app.exception_handler(SkillError)
    async def skill_error(request: Request, error):
        """Map skill registry rejections to bounded codes; a missing or expired review asks for a new review."""
        LOGGER.warning("product_skill_operation_denied code=%s", error.code)
        code, status = skill_error_reply(error)
        return JSONResponse(error_detail(code, error), status_code=status)

    LOGGER.info("product_harness_composed")
    return app


def error_detail(code, error):
    """Build the finite error body; a /chat answer that failed after a tool keeps its new artifacts."""
    detail = {"code": code}
    reason = getattr(error, "reason", None)
    if code == "document_too_large" and reason in DOCUMENT_REASONS:
        # Which bound a long document crossed, so the client can say what to do.
        detail["reason"] = reason
    artifacts = getattr(error, "artifacts", None)
    if artifacts:
        detail["artifacts"] = artifacts
    retry = getattr(error, "retry_after", None)
    if code == "core_paused" and type(retry) is int:
        # ADR-228: when CORE is expected back, so the UI can say so.
        detail["retry_after"] = retry
    return {"detail": detail}


def create_app():
    """Keep the exact default application unless an explicit product entrypoint flag is enabled."""
    from apps.api.main import app as base

    value = os.environ.get("ASSISTANT_HARNESS_ENABLED", "0")
    if value == "0":
        return base
    if value != "1" or not os.environ.get("ASSISTANT_AUTH_FILE"):
        raise RuntimeError("harness_requires_explicit_flag_and_auth_file")
    return compose(
        base,
        history_dir=os.environ.get("ASSISTANT_HARNESS_STATE_DIR"),
        skill_roots=skill_roots(),
    )


def skill_roots(environ=None):
    """The SKILL.md roots: ~/.config/aevra/skills, and ~/.claude/skills only when opted in."""
    claude = assistant_flags.skills_claude_dir(environ)
    return (
        default_config_root(environ),
        default_claude_root(environ) if claude else None,
    )
