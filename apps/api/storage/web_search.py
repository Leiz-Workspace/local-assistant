"""Initialize the operator-enabled fixed owned SearXNG and original CORE search service without network startup."""

import logging
import os

from apps.api.core.deployment import active_profile
from apps.api.services.web_search import WebSearchService
from src.application.services.search_pipeline import SearchPipeline
from src.infrastructure.inference.llama_adapter import LlamaInferenceAdapter
from src.infrastructure.searxng_search import SearxNGSearchAdapter
from src.infrastructure.source_search import PROVIDER_ID, SourceSearch

logger = logging.getLogger(__name__)


async def initialize_web_search_service():
    """Keep startup inert unless explicitly enabled and never load/download a model or query the provider."""
    if os.environ.get("ASSISTANT_WEB_SEARCH_ENABLED", "0") != "1":
        logger.info("web_search_disabled")
        return None
    provider_id, provider = "searxng", SearxNGSearchAdapter(instance_reviewed=True)
    # Topic sites before search engines (ADR-246), off unless asked for.
    if os.environ.get("ASSISTANT_SEARCH_OPEN_SOURCES", "0") == "1":
        provider_id, provider = PROVIDER_ID, SourceSearch(provider)
    pipeline = SearchPipeline(
        provider_id=provider_id,
        provider=provider,
        inference=LlamaInferenceAdapter(),
        profile=active_profile(),
    )
    logger.info("web_search_initialized")
    return WebSearchService(pipeline)
