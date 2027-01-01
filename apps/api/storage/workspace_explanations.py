"""Initialize optional source-selected CORE explanations only after explicitly enabled workspace capability."""

import logging

from apps.api.core.deployment import active_profile
from apps.api.services.workspace_explanations import WorkspaceExplanationService
from apps.api.storage.coding_switch import coding_enabled
from src.application.services.main_profiles import main_profile

logger = logging.getLogger(__name__)


async def initialize_workspace_explanations(workspace):
    """Keep default startup inert and require the existing configured workspace service without loading a model."""
    if not coding_enabled():
        logger.info("workspace_explanation_disabled")
        return None
    if workspace is None or workspace.closing:
        raise RuntimeError("Workspace explanations require enabled workspace reads")
    profile = active_profile()
    if not main_profile(profile):
        # ADR-260: workspace sources go only to a main model; otherwise routes answer 503.
        logger.warning(
            "workspace_explanation_refused profile=%s code=profile_not_supported",
            profile,
        )
        return None
    logger.info("workspace_explanation_initialized")
    return WorkspaceExplanationService(workspace, profile=profile)
