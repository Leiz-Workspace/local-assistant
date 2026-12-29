"""Initialize ephemeral approval state without database, model, Vault or execution permissions."""

import logging

from src.application.services.approvals import ApprovalStore

logger = logging.getLogger(__name__)


async def initialize_approval_store(workspace):
    """Require the accepted owner/workspace catalog before storing review requests; None without workspaces."""
    if workspace is None:
        logger.info("approval_unavailable reason=no_workspace")
        return None
    if workspace.closing:
        raise RuntimeError("Approval review requires live workspace reads")
    logger.info("approval_initialized")
    return ApprovalStore(workspace.catalog)
