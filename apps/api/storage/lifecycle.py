"""Own optional local resources and reviewed coding workflows with dependency-ordered joined shutdown."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from apps.api.services.conversations import ConversationService
from apps.api.storage.approvals import initialize_approval_store
from apps.api.storage.checks import initialize_check_service
from apps.api.storage.coding_workflows import initialize_coding_workflow_service
from apps.api.storage.files import initialize_file_service
from apps.api.storage.grounded import initialize_grounded_service
from apps.api.storage.ingestion import initialize_ingestion_service
from apps.api.storage.memory import initialize_memory_service
from apps.api.storage.patches import initialize_patch_service
from apps.api.storage.retrieval import initialize_retrieval_service
from apps.api.storage.web_search import initialize_web_search_service
from apps.api.storage.workspace_diagnoses import initialize_workspace_diagnoses
from apps.api.storage.workspace_explanations import initialize_workspace_explanations
from apps.api.storage.workspaces import initialize_workspace_service
from src.application.services import switches
from src.infrastructure.database.connection import (
    create_database_engine,
    create_session_factory,
)
from src.infrastructure.database.pool_telemetry import PoolTelemetry
from src.infrastructure.repositories.template_store import TemplateStore

logger = logging.getLogger(__name__)


def check_removed_switches(environ=None):
    """Name old switch lines once; stop when one asks for something the app no longer does.

    aevra-stack applies the same table before it stops anything and leaves the names out of the
    app's environment, so this speaks only when the app runs without it.
    """
    without_effect, refused = switches.removed_lines(environ)
    if refused:
        logger.error("removed_switch_unsafe keys=%s", ",".join(refused))
        raise RuntimeError("removed_switch_unsafe")
    if without_effect:
        logger.warning("switches_without_effect keys=%s", ",".join(without_effect))


@asynccontextmanager
async def conversation_lifespan(app: FastAPI):
    """Create one pool per process and dispose it without logging credentials."""
    check_removed_switches()
    engine = None
    telemetry = None
    sampler = None
    app.state.pool_telemetry = None
    app.state.conversation_service = None
    app.state.file_service = None
    app.state.ingestion_service = None
    app.state.retrieval_service = None
    app.state.grounded_service = None
    app.state.memory_service = None
    app.state.template_store = None
    app.state.workspace_service = None
    app.state.workspace_explanation_service = None
    app.state.workspace_diagnosis_service = None
    app.state.approval_store = None
    app.state.patch_service = None
    app.state.check_service = None
    app.state.coding_workflow_service = None
    app.state.web_search_service = None
    try:
        app.state.web_search_service = await initialize_web_search_service()
        app.state.workspace_service = await initialize_workspace_service()
        app.state.workspace_explanation_service = (
            await initialize_workspace_explanations(app.state.workspace_service)
        )
        app.state.workspace_diagnosis_service = await initialize_workspace_diagnoses(
            app.state.workspace_service
        )
        app.state.approval_store = await initialize_approval_store(
            app.state.workspace_service
        )
        app.state.patch_service = await initialize_patch_service(
            app.state.workspace_service, app.state.approval_store
        )
        app.state.check_service = await initialize_check_service(
            app.state.workspace_service,
            app.state.approval_store,
            app.state.patch_service,
        )
        app.state.coding_workflow_service = await initialize_coding_workflow_service(
            app.state.workspace_service,
            app.state.approval_store,
            app.state.patch_service,
            app.state.check_service,
        )
        if os.environ.get("DATABASE_URL"):
            try:
                engine = create_database_engine()
                app.state.conversation_service = ConversationService(
                    create_session_factory(engine)
                )
                app.state.file_service = await initialize_file_service(
                    create_session_factory(engine)
                )
                app.state.ingestion_service = await initialize_ingestion_service(
                    app.state.file_service
                )
                app.state.retrieval_service = await initialize_retrieval_service(
                    app.state.ingestion_service
                )
                app.state.grounded_service = await initialize_grounded_service(
                    app.state.retrieval_service
                )
                app.state.memory_service = await initialize_memory_service(
                    create_session_factory(engine)
                )
                # Never stops the app: the templates are in configs/ too (ADR-239).
                app.state.template_store = TemplateStore(create_session_factory(engine))
                await app.state.template_store.start()
                telemetry = PoolTelemetry(engine)
                app.state.pool_telemetry = telemetry
                sampler = asyncio.create_task(telemetry.sample())
                logger.info("conversation_storage_initialized")
            except Exception:
                logger.error("conversation_storage_initialization_failed")
                raise RuntimeError(
                    "Conversation storage initialization failed; verify runtime configuration."
                ) from None
        else:
            logger.warning("conversation_storage_disabled reason=missing_database_url")
        yield
    finally:
        if app.state.web_search_service is not None:
            await app.state.web_search_service.shutdown()
            app.state.web_search_service = None
        if app.state.coding_workflow_service is not None:
            await app.state.coding_workflow_service.shutdown()
            app.state.coding_workflow_service = None
        if app.state.check_service is not None:
            await app.state.check_service.shutdown()
            app.state.check_service = None
        if app.state.patch_service is not None:
            await app.state.patch_service.shutdown()
            app.state.patch_service = None
        if app.state.approval_store is not None:
            app.state.approval_store.close()
            app.state.approval_store = None
        if app.state.workspace_diagnosis_service is not None:
            await app.state.workspace_diagnosis_service.shutdown()
            app.state.workspace_diagnosis_service = None
        if app.state.workspace_explanation_service is not None:
            await app.state.workspace_explanation_service.shutdown()
            app.state.workspace_explanation_service = None
        if app.state.workspace_service is not None:
            await app.state.workspace_service.shutdown()
            app.state.workspace_service = None
        if app.state.memory_service is not None:
            await app.state.memory_service.shutdown()
            app.state.memory_service = None
        if app.state.grounded_service is not None:
            await app.state.grounded_service.shutdown()
            app.state.grounded_service = None
        if app.state.retrieval_service is not None:
            await app.state.retrieval_service.shutdown()
            app.state.retrieval_service = None
        if app.state.ingestion_service is not None:
            await app.state.ingestion_service.shutdown()
            app.state.ingestion_service = None
        if app.state.file_service is not None:
            await app.state.file_service.shutdown()
            app.state.file_service = None
        app.state.conversation_service = None
        if sampler is not None:
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        if telemetry is not None:
            telemetry.close()
        app.state.pool_telemetry = None
        if engine is not None:
            await engine.dispose()
            logger.info("conversation_storage_disposed")
