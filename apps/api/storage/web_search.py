"""Initialize the fixed owned SearXNG and original CORE search service without network startup."""

import logging

from apps.api.core.deployment import active_profile
from apps.api.services.web_search import WebSearchService
from src.application.services import switches
from src.application.services.search_pipeline import SearchPipeline
from src.infrastructure.inference.llama_adapter import LlamaInferenceAdapter
from src.infrastructure.searxng_search import SearxNGSearchAdapter
from src.infrastructure.source_search import PROVIDER_ID, SourceSearch

logger = logging.getLogger(__name__)


async def initialize_web_search_service():
    """Build the inert service; startup never loads or downloads a model or queries the provider."""
    provider_id, provider = "searxng", SearxNGSearchAdapter(instance_reviewed=True)
    # Topic sites before search engines (ADR-246), off unless asked for.
    if switches.enabled(switches.OPEN_SOURCES):
        provider_id, provider = PROVIDER_ID, SourceSearch(provider)
    pipeline = SearchPipeline(
        provider_id=provider_id,
        provider=provider,
        inference=LlamaInferenceAdapter(),
        profile=active_profile(),
    )
    logger.info("web_search_initialized")
    return WebSearchService(pipeline)
