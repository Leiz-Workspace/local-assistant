"""Initialize default-off approved patches, always with a private checkpoint of the replaced bytes."""

import logging
import os

from apps.api.services.checkpoint_patches import CheckpointPatchService
from apps.api.services.files import file_io
from apps.api.storage.coding_switch import coding_enabled
from src.infrastructure.checkpoints import CheckpointStore

logger = logging.getLogger(__name__)


async def initialize_patch_service(workspace, approvals):
    """Require the switch, a checkpoint root and live scope/approval services before exposing local edits."""
    root = os.environ.get("ASSISTANT_CHECKPOINT_ROOT")
    if not coding_enabled() or not root:
        logger.info("patch_disabled")
        return None
    if workspace is None or workspace.closing or approvals is None or approvals.closing:
        raise RuntimeError(
            "Approved patches require live workspace and approval services"
        )
    store = await file_io(CheckpointStore, root, workspace.catalog, close_result=True)
    try:
        service = CheckpointPatchService(workspace, approvals, store)
    except BaseException:
        await file_io(store.close)
        raise
    logger.info("patch_initialized")
    return service
