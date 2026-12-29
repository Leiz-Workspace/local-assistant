"""Initialize read-only retrieval from existing approved ingestion resources."""

import logging

from apps.api.services.retrieval import RetrievalService

logger = logging.getLogger(__name__)


async def initialize_retrieval_service(ingestion):
    """Bind retrieval to live ingestion without creating collections or reading credentials."""
    if ingestion is None:
        logger.info("retrieval_unavailable reason=no_ingestion")
        return None
    if ingestion.closing:
        raise RuntimeError("Retrieval requires live ingestion")
    if await ingestion.vectors.owned() is None:
        raise RuntimeError("Retrieval requires the owned ingestion collection")
    logger.info("retrieval_initialized")
    return RetrievalService(ingestion)
