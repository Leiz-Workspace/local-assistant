"""Compose the explicitly enabled product harness and pinned UI without modifying the default API."""

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request, HTTPException
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from apps.api.core.deployment import verify_deployment, vision_allowed
from apps.api.core.model_config import ModelConfigError, get_model_profile
from apps.api.services.vision_ocr import PAGE_MAX_TOKENS, PROMPT
from apps.harness.artifact_preview import router as preview_router
from apps.harness.artifacts import router as artifact_router
from apps.harness.attachments import router as attachment_router
from apps.harness.attachments import upload_slot
from apps.harness.connector_routes import (
    actions_router as connector_actions_router,
    build_google_connector,
    callback_router as connector_callback_router,
    connector_destructive_requested,
    connector_google_requested,
    off_router as connector_off_router,
    router as connector_router,
)
from apps.harness.context_routes import router as context_router
from apps.harness.chat_records import ChatRecords
from apps.harness.chat_routes import router as chat_store_router
from apps.harness.chat_title import ChatTitles, router as title_router
from apps.harness.chat_tools import ChatTools
from apps.harness.clip_effects import ClipEffects
from apps.harness.clip_music import ClipMusic
from apps.harness.dialogue_writer import DialogueWriter
from apps.harness.core_pool import shared_memory
from apps.harness.inference import ProductInference
from apps.harness.generation import GenerationJobs
from apps.harness.gpu_turn import InTurn, gpu_turn
from apps.harness.memory_events import router as memory_events_router
from apps.harness.memory_jobs import MemoryJobs
from apps.harness.index_jobs import IndexJobs
from apps.harness.page_jobs import PageJobs
from apps.harness.picture_description import QUESTION
from apps.harness.memory_routes import router as memory_router
from apps.harness.recording_jobs import RecordingJobs
from apps.harness.route_hints import router as route_hint_router
from apps.harness.settings_routes import router as settings_router
from apps.harness import api_keys, media_flags, media_prompt, search_topics
from apps.harness.media_review import build_media_review
from apps.harness.routes import router, skill_error_reply
from apps.harness.skill_routes import router as skill_router
from apps.harness.turn_routes import router as turn_router
from apps.harness.turn_runs import Turns
from apps.harness.service import HarnessError, ProductHarness
from apps.harness.uploads import open_uploads, router as uploads_router
from apps.harness.shot_writer import ShotWriter
from src.application.services import switches
from src.application.services.turn_record import clean_at_start
from src.application.services.skill_contract import SkillError
from src.application.services.context_reduction import ContextError
from src.application.services.file_storage_policy import DOCUMENT_REASONS
from src.infrastructure.artifact_store import ArtifactStore, ArtifactStoreError
from src.infrastructure.chat_store import ChatStore, ChatStoreError
from src.infrastructure.google_connectors.runtime import GoogleConnectorRuntime
from src.application.services.connector_actions import ConnectorActions
from src.infrastructure.harness_history import HarnessHistoryStore
from src.infrastructure.skill_library import (
    SkillLibrary,
    default_config_root,
)
from src.infrastructure.skill_store import SkillStore, SkillStoreError
from src.infrastructure.turn_store import TurnStore, TurnStoreError
from src.application.services.harness_memory import HarnessMemoryStore, MemoryError
from src.application.services.harness_instructions import (
    HarnessInstructionsStore,
    InstructionsError,
)
from src.application.services.harness_settings import (
    INTERNET_OFF_CODES,
    INTERNET_OFF_TEXT,
    HarnessSettingsStore,
)
from src.application.services.harness_index import (
    HarnessIndexError,
    HarnessIndexService,
    HarnessRetrievalService,
)
from src.application.services.approvals import ApprovalStore
from src.application.services.main_profiles import main_profile
from src.application.services.mcp_adapter import McpError
from src.application.services.mcp_runtime import build_registry, load_server_specs
from src.application.services.ocr_contract import vision_response_schema
from src.application.services.phase5_planning import PlanManager
from src.infrastructure.page_draft import draft_pages
from src.infrastructure.page_store import PageStore, PageStoreError, reader_version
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
from src.infrastructure.expressive_voices import ExpressiveVoices
from src.infrastructure.long_video import LongVideoBackend
from src.infrastructure.video_generation import create_video_backend
from src.infrastructure.rag_deployment import create_harness_rag
from src.infrastructure.qwen_query_worker import prewarm_enabled
from src.infrastructure.qwen_token_preflight import preflight_plan_async

LOGGER = logging.getLogger(__name__)
DOCS = frozenset({"openapi", "swagger_ui_html", "swagger_ui_redirect", "redoc_html"})
VOICE_ENV = "ASSISTANT_VOICE_ENABLED"
# How ocr_worker renders a page; part of what names the reader of saved pages.
PAGE_RASTER = "150dpi-2000px"


def voice_settings(voice):
    """Return a reader of the voice lane's loaded manifest (None until voice.start ran)."""
    return lambda: voice.settings


def voice_paths(voice):
    """Return a reader of the places of the voice lane's models (None until voice.start ran)."""
    return lambda: getattr(voice.settings, "paths", None)


def voice_idle(voice):
    """Return whether no voice group is resident or busy, so a clip may load its reader."""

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
    return switches.enabled(VOICE_ENV)


def gpu_admission_for(voice, profile, environ=None):
    """Return the GPU admission image jobs lease from, configured for ADR-228 when enabled.

    With video and music both off this is exactly the ADR-204 choice: the voice admission when
    voice is composed, else None. With either on, a standalone admission stands in when voice is
    off, and the admission reads the guard's CORE pause state for this profile.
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


def open_page_store(artifacts, state_dir, profile):
    """Open the text read from scanned pages beside the state directory; None leaves it off.

    Records of files that are no longer kept are removed, but only when the file store could read
    all its entries: the pages of a file it cannot see would be lost.
    """
    if artifacts is None:
        return None
    path = Path(state_dir)
    try:
        reader = reader_version(
            PROMPT,
            vision_response_schema(),
            PAGE_MAX_TOKENS,
            QUESTION,
            PAGE_RASTER,
            get_model_profile(profile)["model_id"],
        )
        pages = PageStore(path.with_name(path.name + "-pages"), reader)
    except (PageStoreError, ModelConfigError, ValueError) as error:
        LOGGER.error(
            "product_page_store_disabled code=%s",
            getattr(error, "code", type(error).__name__),
        )
        return None
    artifacts.pages = pages
    if artifacts.invalid == 0:
        try:
            pages.sweep(
                {(row["owner_id"], row["sha256"]) for row in artifacts.items.values()}
            )
        except (OSError, PageStoreError) as error:
            LOGGER.error("product_page_sweep_failed error=%s", type(error).__name__)
    return pages


def open_recording_jobs(product, artifacts, pages, voice, state_dir):
    """What hears recordings and videos with the models of the voice lane (ADR-257), or None."""
    if pages is None or voice is None:
        return None
    return RecordingJobs(
        pages,
        artifacts,
        media_root(state_dir),
        admission=product.admission,
        gpu=voice.admission,
        voice_paths=voice_paths(voice),
        measurement_root=gpu_broker.measurement_root(state_dir),
    )


def media_root(state_dir):
    """Where the working files of uploads and recordings are, beside the state directory."""
    path = Path(state_dir)
    return path.with_name(path.name + "-media")


def open_chat_store(state_dir):
    """Open the conversations people keep here, beside the state directory (ADR-255); None is off."""
    if state_dir is None:
        return None
    path = Path(state_dir)
    try:
        return ChatStore(path.with_name(path.name + "-chats"))
    except (ChatStoreError, ValueError):
        LOGGER.error("product_chat_store_disabled")
        return None


def open_turn_store(state_dir, artifacts):
    """Open what unfinished answers got so far, beside the state directory (ADR-259); None is off.

    What a step that broke off left in the file store is removed here, before anybody is served.
    """
    if state_dir is None:
        return None
    path = Path(state_dir)
    try:
        store = TurnStore(path.with_name(path.name + "-turns"))
    except TurnStoreError as error:
        LOGGER.error("product_turn_store_disabled code=%s", error.code)
        return None
    clean_at_start(store, artifacts)
    return store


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
    return switches.enabled(CODE_RUN_ENV)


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

    The base lifespan's RetrievalService (on with the ingestion configuration, also used by grounded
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
    skill_root=None,
    google_connector=None,
    connector_runtime=None,
):
    """Own an opt-in coordinator and browser boundary around the unchanged base lifespan and routes.

    ``skill_root`` is the owner's SKILL.md folder; ``create_app`` passes the real one, and
    without it the library has no filesystem root (tests, fixtures).
    ``google_connector`` injects a built connector (tests); otherwise the Google connector
    routes exist only with ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1 and the connector is built
    from its configuration files at startup.
    """
    from apps.harness.browser import SECURITY, register_browser

    voice = None
    # A bad flag value stops startup like ASSISTANT_VOICE_ENABLED; off, only a hidden 404 route
    # (outside the OpenAPI schema) answers the connector paths.
    google_enabled = connector_google_requested() or google_connector is not None
    # ADR-213 §18, §19: the approval cards of the A and W tools come with the Google connector;
    # the X tools need their own opt-in, whose bad value stops startup even without Google.
    destructive_enabled = connector_destructive_requested() and google_enabled

    @asynccontextmanager
    async def lifespan(app):
        """Close product tasks before the original workspace and database resources are released."""
        deployment = verify_deployment()
        # Around the voice, which binds some of the same names and gives them back first.
        async with shared_memory() as pool, base.router.lifespan_context(app):
            # The base lifespan owns this service; the harness replaces it on app.state while
            # it runs and hands it back so the base finally still shuts it down.
            base_retrieval = getattr(app.state, "retrieval_service", None)
            history = (
                HarnessHistoryStore(history_dir) if history_dir is not None else None
            )
            product, jobs, voice_started = None, None, False
            gpu_jobs = None
            memory_jobs = index_jobs = page_jobs = page_store = None
            chat_store = chat_records = recording_jobs = None
            turns = turn_store = None
            query_prewarm = None
            code_runner = code_probe = None
            artifacts = skills = tools = None
            plan_store = None
            plan_managers = {}
            # The base lifespan owns its approval store; one made here is closed here.
            shared_approvals = getattr(app.state, "approval_store", None)
            own_approvals = None
            # A registry built here from the MCP config file; an injected one stays the caller's.
            owned_mcp = None
            # A Google runtime built here (P8 8.4b); an injected one stays the caller's.
            owned_connectors = None
            app.state.plan_managers = {}
            app.state.planning_reason = "not_wired"
            app.state.turns = None
            app.state.rag_deployment = None
            app.state.image_backend = None
            app.state.image_readiness = None
            app.state.music_backend = None
            app.state.music_readiness = None
            app.state.gpu_admission = None
            app.state.gpu_jobs = None
            app.state.uploads = None
            app.state.recording_jobs = None
            app.state.video_readiness = None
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
                page_store = open_page_store(
                    artifacts, history_dir, deployment["profile"]
                )
                turn_store = await asyncio.to_thread(
                    open_turn_store, history_dir, artifacts
                )
                # The main models share one state directory, so they keep one set of chats.
                # A second store elsewhere would look to every page as if this one was deleted.
                app.state.chat_store = chat_store = (
                    open_chat_store(history_dir)
                    if main_profile(deployment["profile"])
                    else None
                )
                app.state.artifact_store = artifacts
                if artifacts is not None:
                    app.state.uploads = open_uploads(history_dir)
                app.state.memory_store = memory
                app.state.instructions_store = open_instructions_store(history_dir)
                app.state.user_settings = (
                    HarnessSettingsStore(settings_root(history_dir))
                    if history_dir is not None
                    else None
                )
                app.state.memory_jobs = None
                app.state.index_jobs = None
                app.state.page_jobs = None
                # Planning stays off when the state directory or the workspace configuration is absent.
                workspace = getattr(app.state, "workspace_service", None)
                # One process-local store: the base patch, check and workflow services file their
                # requests in the same store the approval routes and the plans read.
                if shared_approvals is None and workspace is not None:
                    own_approvals = ApprovalStore(workspace.catalog)
                app.state.approval_store = (
                    own_approvals if shared_approvals is None else shared_approvals
                )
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
                if history_dir is None:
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
                        # Sandboxed PDF/Office extraction shares the slots of /read.
                        slot=upload_slot(app),
                        # Exact token count before queueing picks a chunk size the
                        # 512-token encoder accepts (chunk-size ladder).
                        preflight=preflight_plan_async,
                    )
                    if readiness.ready
                    else None
                )
                # It searches for one caller at a time; two turns take turns on it.
                app.state.retrieval_service = (
                    InTurn(HarnessRetrievalService(app.state.index_service))
                    if app.state.index_service is not None
                    and app.state.index_service.ready
                    else None
                )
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
                            allow_actions=True,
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
                if google_enabled:
                    # Pending approval cards live in this process only (15 minutes each).
                    app.state.connector_actions = ConnectorActions()
                workspace_service = getattr(app.state, "workspace_service", None)
                product = ProductHarness(
                    inference
                    or ProductInference(transport=pool, profile=deployment["profile"]),
                    workspace_service,
                    history=history,
                    skill_store=skills,
                    profile=deployment["profile"],
                    model_status=deployment["status"],
                    mcp_registry=active_mcp,
                    connector_runtime=active_connectors,
                    # SKILL.md skills (ADR-210 §5.8): no state of its own, read per request.
                    skill_library=SkillLibrary(
                        config_root=skill_root,
                        workspace_catalog=getattr(workspace_service, "catalog", None),
                    ),
                )
                app.state.product_harness = product
                product.chat_tools = tools
                if pool is not None:
                    product.admission.join(pool)
                # Before the jobs that use the GPU, which ask it to give way (ADR-257).
                recording_jobs = open_recording_jobs(
                    product, artifacts, page_store, voice, history_dir
                )
                app.state.recording_jobs = recording_jobs
                give_way = (
                    contextlib.nullcontext
                    if recording_jobs is None
                    else recording_jobs.give_way
                )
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
                # Image generation stays off unless ASSISTANT_IMAGE_GENERATION_ENABLED=1 and the
                # pinned weights, worker lock and uv are present (ADR-204); nothing loads here.
                # With voice composed, image GPU jobs take a lease from the voice admission;
                # without voice the backend is built exactly as before (no coordinator). With
                # video or music on (ADR-228) the admission also gates CORE pauses.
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
                    create_music_backend(gpu_coordinator=gpu_admission)
                )
                search_topics.attach(
                    getattr(app.state, "web_search_service", None), product.inference
                )
                # Every media request passes the L0 prompt screen and every result the output
                # review (ADR-227 WP5, WP12). Without a CORE that answers the screen there is no
                # translator, and pictures, edits and clips are all refused.
                media_translator = media_prompt.build_translator(product.inference)
                # Real people in edits (ASSISTANT_IMAGE_EDIT_PEOPLE): "consent" by default.
                edit_people = media_flags.edit_people()
                media_safety = build_media_review(edit_people=edit_people)
                app.state.media_prompt = media_translator
                app.state.media_review = media_safety
                media_backends = (
                    {} if image_backend is None else {"image": image_backend}
                )
                enabled_kinds = media_flags.enabled_kinds()
                # Edits (ADR-227 WP14) use the same FLUX backend; SD 1.5 cannot edit, so with it
                # the kind stays unavailable.
                if "image_edit" in getattr(image_backend, "kinds", ()):
                    media_backends["image_edit"] = image_backend
                # Video (ADR-227 WP15) stays off unless ASSISTANT_VIDEO_GENERATION_ENABLED=1
                # and the pinned Wan2.2 files, worker lock, uv and the FFmpeg sandbox are all
                # present; with the flag off only the flag is read and nothing is wired.
                # A video runs only as an approved exclusive job (ADR-227 §17): the host broker
                # holds the GPU, so the backend needs no lease of its own.
                video_backend, app.state.video_readiness = create_video_backend(
                    image_backend=image_backend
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
                # Background sounds of clips (ADR-241) and talking faces (ADR-245) come with the
                # clips; each reports its own missing part and the clips are then made without it.
                effects_backend = talking_film = app.state.talking_film_readiness = None
                if video_backend is not None:
                    effects_backend, _ = create_effects_backend(
                        gpu_coordinator=gpu_admission
                    )
                    talking_film, app.state.talking_film_readiness = (
                        create_talking_film()
                    )
                # Spoken clips (ADR-235) need the video backend, picture edits and the voice
                # lane's manifest.
                dialogue_backend, app.state.dialogue_readiness = (
                    create_dialogue_backend(
                        None
                        if video_backend is None
                        else talking_film or video_backend,
                        media_backends.get("image_edit"),
                        DialogueWriter(product.inference),
                        None
                        if voice is None
                        # ADR-244: every line is said again with feeling; when a part of that is
                        # missing the plain reading stays.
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
                if gpu_admission is not None and gpu_admission.exclusive_jobs:
                    # ADR-228 §5: owner-approved exclusive jobs through the host broker; with
                    # video and music off nothing here exists and /gpu/jobs answers 503.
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
                        give_way=give_way,
                    )
                    app.state.gpu_jobs = gpu_jobs
                jobs = GenerationJobs(
                    product.admission,
                    backends=media_backends or None,
                    enabled_kinds=enabled_kinds,
                    store=app.state.artifact_store,
                    prepare=media_prompt.generation_prepare(
                        media_translator,
                        media_backends,
                        screen=media_safety.screen_inputs,
                        edit_people=edit_people,
                    ),
                    review=media_safety.review,
                    exclusive_jobs=gpu_jobs,
                    music=None
                    if app.state.music_backend is None
                    else ClipMusic(product.inference, app.state.music_backend),
                    effects=None
                    if effects_backend is None
                    else ClipEffects(product.inference, effects_backend),
                    screen=media_safety.screen_inputs,
                    give_way=give_way,
                    gpu_turn=partial(gpu_turn, app),
                )
                app.state.generation_jobs = jobs
                if page_store is not None and vision_allowed(deployment["profile"]):
                    # Scanned pages and pictures of kept files are read while CORE is free,
                    # after the pause gate is in place (ADR-254).
                    page_jobs = PageJobs(
                        page_store,
                        artifacts,
                        product,
                        upload_slot(app),
                        measurement_root=gpu_broker.measurement_root(history_dir),
                        media_root=media_root(history_dir),
                        draft_pages=draft_pages,
                    )
                    page_jobs.recordings = recording_jobs
                    app.state.page_jobs = page_jobs
                    page_jobs.start()
                if chat_store is not None:
                    chat_records = ChatRecords(
                        chat_store,
                        product,
                        measurement_root=gpu_broker.measurement_root(history_dir),
                    )
                    chat_records.start()
                app.state.chat_titles = ChatTitles(
                    product, measurement_root=gpu_broker.measurement_root(history_dir)
                )
                # code.run stays off unless ASSISTANT_CODE_RUN=1 (ADR-209 §7.7); the probe
                # runs in the background and never blocks startup.
                code_runner, code_probe = start_code_runner()
                app.state.code_runner = code_runner
                app.state.code_probe = code_probe
                if voice is not None:
                    voice_started = True
                    await voice.start()
                if recording_jobs is not None:
                    # The voice manifest, which says where the speech models are, is loaded now.
                    recording_jobs.page_jobs = page_jobs
                    recording_jobs.index_jobs = index_jobs
                    recording_jobs.gpu_jobs = gpu_jobs
                    recording_jobs.start()
                # Last: an answer that goes on uses everything above (ADR-259).
                turns = Turns(
                    app,
                    turn_store,
                    measurement_root=gpu_broker.measurement_root(history_dir),
                )
                await turns.start()
                app.state.turns = turns
                yield
            finally:
                try:
                    try:
                        if turns is not None:
                            # First: the answers stop and say so in their records while all
                            # that they use is still there.
                            await turns.close()
                        app.state.turns = None
                        if app.state.uploads is not None:
                            await app.state.uploads.close()
                        app.state.uploads = None
                        if recording_jobs is not None:
                            # Before voice gives back the manifest whose models it uses.
                            await recording_jobs.close()
                        app.state.recording_jobs = None
                    finally:
                        # Voice joins its workers before the chat coordinator closes (ADR-201 S4).
                        if voice_started:
                            await voice.close()
                finally:
                    try:
                        if code_runner is not None:
                            # Before the artifact store closes (ADR-209 §7.7).
                            await stop_code_runner(code_runner, code_probe)
                        app.state.code_runner = None
                        if page_jobs is not None:
                            # Before the coordinator and the file stores close; it uses both.
                            await page_jobs.close()
                        app.state.page_jobs = None
                        if chat_records is not None:
                            await chat_records.close()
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
                        app.state.chat_store = None
                        app.state.chat_titles = None
                        app.state.memory_store = None
                        app.state.memory_jobs = None
                        app.state.instructions_store = None
                        app.state.user_settings = None
                        app.state.index_service = None
                        app.state.retrieval_service = base_retrieval
                        app.state.rag_deployment = None
                        app.state.image_backend = None
                        app.state.music_backend = None
                        app.state.gpu_admission = None
                        app.state.media_prompt = None
                        app.state.media_review = None
                        if own_approvals is not None:
                            own_approvals.close()
                            app.state.approval_store = None
                        # The page store after the file store, whose deletions reach it.
                        for store in (
                            artifacts,
                            page_store,
                            chat_store,
                            turn_store,
                            skills,
                            history,
                        ):
                            if store is not None:
                                store.close()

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
    app.include_router(chat_store_router)
    app.include_router(title_router)
    app.include_router(turn_router)
    app.include_router(memory_events_router)
    app.include_router(attachment_router)
    app.include_router(uploads_router)
    app.include_router(artifact_router)
    app.include_router(preview_router)
    app.include_router(route_hint_router)
    app.include_router(settings_router)
    app.include_router(gpu_router)
    if google_enabled:
        app.include_router(connector_router)
        app.include_router(connector_callback_router)
        app.include_router(connector_actions_router)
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

    if api_keys.docs_requested():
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
    if code in INTERNET_OFF_CODES:
        # For an outside app, which has no table of texts for the codes.
        detail["message"] = INTERNET_OFF_TEXT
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


def settings_root(history_dir):
    """Where the owner's settings lie: one place for every stack of this machine.

    Under aevra-stack that is its state root, so switching stacks keeps the settings; an app
    started otherwise keeps them in its own harness state directory.
    """
    return gpu_broker.measurement_root(history_dir) or history_dir


def create_app():
    """Compose the product app; without a principals file it would have no authentication, so it stops."""
    from apps.api.main import app as base

    if not os.environ.get("ASSISTANT_AUTH_FILE"):
        raise RuntimeError("harness_requires_auth_file")
    return compose(
        base,
        history_dir=os.environ.get("ASSISTANT_HARNESS_STATE_DIR"),
        skill_root=default_config_root(),
    )
