"""
Local Assistant — FastAPI Entry Point.

Responsibilities:
    - Initialize the FastAPI application.
    - Register API routers.
    - Own optional conversation storage resources through application lifespan.
    - Expose OpenAPI documentation.

Runtime presets are handled by the chat router
and the model gateway, not directly in main.py.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from apps.api.core.deployment import verify_deployment
from apps.api.core.logging_config import configure_application_logging
from apps.api.core.model_config import bind_special_literals
from apps.api.routes.approvals import router as approval_router
from apps.api.routes.chat import PRIVATE_HEADERS, router as chat_router
from apps.api.routes.checkpoints import router as checkpoint_router
from apps.api.routes.checks import router as check_router
from apps.api.routes.chunks import router as chunk_router
from apps.api.routes.coding_workflows import router as coding_workflow_router
from apps.api.routes.conversations import router as conversation_router
from apps.api.routes.files import router as file_router
from apps.api.routes.grounded import router as grounded_router
from apps.api.routes.health import router as health_router
from apps.api.routes.ingestion import router as ingestion_router
from apps.api.routes.memory import router as memory_router
from apps.api.routes.ocr import router as ocr_router
from apps.api.routes.patches import router as patch_router
from apps.api.routes.retrieval import router as retrieval_router
from apps.api.routes.web_search import router as web_search_router
from apps.api.routes.workflow_controls import router as workflow_control_router
from apps.api.routes.workspace_diagnoses import router as workspace_diagnosis_router
from apps.api.routes.workspace_explanations import (
    router as workspace_explanation_router,
)
from apps.api.routes.workspaces import router as workspace_router
from apps.api.routes.xlsx import router as xlsx_router
from apps.api.storage.lifecycle import conversation_lifespan
from src.application.services.special_literals import SpecialLiteralsStale

configure_application_logging()
LOGGER = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Record the special-literal model binding and verify the deployment profile, then own the original resources."""
    bind_special_literals()
    verify_deployment()
    async with conversation_lifespan(app):
        yield


app = FastAPI(
    lifespan=lifespan,
    title="Local Assistant",
    version="0.1.0",
    description="Local-first Personal AI Backend",
    docs_url="/docs",
    redoc_url=None,
)

app.include_router(
    health_router,
    prefix="/api/v1",
)

app.include_router(
    chat_router,
    prefix="/api/v1",
)

app.include_router(conversation_router, prefix="/api/v1")
app.include_router(check_router, prefix="/api/v1")
app.include_router(coding_workflow_router, prefix="/api/v1")
app.include_router(workflow_control_router, prefix="/api/v1")
app.include_router(file_router, prefix="/api/v1")
app.include_router(xlsx_router, prefix="/api/v1")
app.include_router(ocr_router, prefix="/api/v1")
app.include_router(chunk_router, prefix="/api/v1")
app.include_router(ingestion_router, prefix="/api/v1")
app.include_router(retrieval_router, prefix="/api/v1")
app.include_router(web_search_router, prefix="/api/v1")
app.include_router(grounded_router, prefix="/api/v1")
app.include_router(memory_router, prefix="/api/v1")
app.include_router(workspace_router, prefix="/api/v1")
app.include_router(workspace_explanation_router, prefix="/api/v1")
app.include_router(workspace_diagnosis_router, prefix="/api/v1")
app.include_router(approval_router, prefix="/api/v1")
app.include_router(patch_router, prefix="/api/v1")
app.include_router(checkpoint_router, prefix="/api/v1")


@app.exception_handler(SpecialLiteralsStale)
async def special_literals_stale(request: Request, error: SpecialLiteralsStale):
    """Refuse CORE work while the configured model differs from the pinned special-token list."""
    LOGGER.error(
        "special_literals_refused code=%s roles=%s", error.code, ",".join(error.roles)
    )
    return JSONResponse(
        {"detail": {"code": error.code}},
        status_code=503,
        headers=PRIVATE_HEADERS,
    )


LOGGER.info("api_routers_registered")
