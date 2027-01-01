"""Initialize optional source-backed manual diagnosis without model loading or execution capability."""

import logging

from apps.api.core.deployment import active_profile
from apps.api.services.workspace_diagnoses import WorkspaceDiagnosisService
from apps.api.storage.coding_switch import coding_enabled
from src.application.services.main_profiles import main_profile

logger = logging.getLogger(__name__)


async def initialize_workspace_diagnoses(workspace):
    """Require explicit enablement and a live authorized workspace before creating the inert diagnosis service."""
    if not coding_enabled():
        logger.info("workspace_diagnosis_disabled")
        return None
    if workspace is None or workspace.closing:
        raise RuntimeError("Workspace diagnosis requires enabled workspace reads")
    profile = active_profile()
    if not main_profile(profile):
        # ADR-260: workspace sources go only to a main model; otherwise routes answer 503.
        logger.warning(
            "workspace_diagnosis_refused profile=%s code=profile_not_supported", profile
        )
        return None
    logger.info("workspace_diagnosis_initialized")
    return WorkspaceDiagnosisService(workspace, profile=profile)
