"""Initialize stateless grounded generation only on accepted dense retrieval."""

import logging

from apps.api.core.deployment import active_profile
from apps.api.services.grounded import GroundedService

logger = logging.getLogger(__name__)


async def initialize_grounded_service(retrieval):
    """Require live retrieval before creating generation admission; None without retrieval."""
    if retrieval is None:
        logger.info("grounded_unavailable reason=no_retrieval")
        return None
    if retrieval.closing:
        raise RuntimeError("Grounded generation requires live retrieval")
    logger.info("grounded_initialized")
    return GroundedService(retrieval, profile=active_profile())
