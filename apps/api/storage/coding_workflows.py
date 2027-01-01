"""Initialize default-off finite coding workflows only with matching live checkpoint/check/approval/workspace dependencies."""

import logging

from apps.api.core.deployment import active_profile
from apps.api.services.checkpoint_patches import CheckpointPatchService
from apps.api.services.checks import CheckService
from apps.api.services.controlled_coding_workflows import (
    ControlledCodingWorkflowService,
)
from apps.api.storage.coding_switch import coding_enabled
from src.application.services.main_profiles import main_profile

logger = logging.getLogger(__name__)


async def initialize_coding_workflow_service(workspace, approvals, patches, checks):
    """Bind the established CORE adapter and existing native services without opening roots, loading a model or creating approvals."""
    if not coding_enabled() or checks is None:
        logger.info("coding_workflow_disabled")
        return None
    if (
        workspace is None
        or approvals is None
        or not isinstance(patches, CheckpointPatchService)
        or not isinstance(checks, CheckService)
    ):
        raise RuntimeError(
            "Coding workflows require live durable patch/check/approval/workspace services"
        )
    if (
        any(value.closing for value in (workspace, approvals, patches, checks))
        or patches.workspace is not workspace
        or checks.workspace is not workspace
        or patches.approvals is not approvals
        or checks.approvals is not approvals
        or patches.checkpoint_store.storage.closing
        or checks.store.closing
    ):
        raise RuntimeError("Coding workflows require matching live composition")
    profile = active_profile()
    if not main_profile(profile):
        # ADR-260: workspace sources go only to a main model; otherwise routes answer 503.
        logger.warning(
            "coding_workflow_refused profile=%s code=profile_not_supported", profile
        )
        return None
    service = ControlledCodingWorkflowService(
        workspace, approvals, patches, checks, profile=profile
    )
    logger.info("coding_workflow_initialized")
    return service
