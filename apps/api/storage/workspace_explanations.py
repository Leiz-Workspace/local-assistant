"""Initialize optional source-selected CORE explanations only after explicitly enabled workspace capability."""

import logging
import os

from apps.api.core.deployment import active_profile
from apps.api.services.workspace_explanations import WorkspaceExplanationService

logger = logging.getLogger(__name__)


async def initialize_workspace_explanations(workspace):
    """Keep default startup inert and require the existing configured workspace service without loading a model."""
    if os.environ.get("ASSISTANT_WORKSPACE_EXPLAIN_ENABLED", "0") != "1":
        logger.info("workspace_explanation_disabled")
        return None
    if workspace is None or workspace.closing:
        raise RuntimeError("Workspace explanations require enabled workspace reads")
    profile = active_profile()
    if profile != "core":
        # ADR-201 2.6: workspace explanations stay on the reviewed CORE profile; routes answer 503.
        logger.warning(
            "workspace_explanation_refused profile=%s code=profile_not_supported",
            profile,
        )
        return None
    logger.info("workspace_explanation_initialized")
    return WorkspaceExplanationService(workspace, profile=profile)
