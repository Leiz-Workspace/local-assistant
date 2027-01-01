"""Own bounded authenticated search requests and joined pipeline tasks through response completion."""

import asyncio
import logging
from contextlib import asynccontextmanager
from uuid import UUID

from apps.api.services.files import finish_task
from src.application.services.search_pipeline import SearchPipelineError
from src.application.services.web_search_policy import (
    WebSearchError,
    WebSearchQuota,
    normalize_query,
)

logger = logging.getLogger(__name__)
create_task = asyncio.create_task
# How long a chat search or an outside app's search waits for the one slot (ADR-229 appendix 6).
# Chat searches stand in their own line before that (ChatTools.web_searches).
SLOT_WAIT_SECONDS = 5


class WebSearchService:
    """Retain one nonqueued request until its provider/model work and final HTTP delivery have finished."""

    def __init__(self, pipeline, *, clock=None):
        """Bind the accepted pipeline and finite quota without endpoint, credential or model startup."""
        self.pipeline = pipeline
        self.quota = WebSearchQuota(**({"clock": clock} if clock is not None else {}))
        self.admission = asyncio.Lock()
        self.operations = set()
        self.closing = False
        logger.info("web_search_service_initialized")

    @asynccontextmanager
    async def operation(self, owner, query, *, model=True, wait=0):
        """Charge one admitted explicit query and retain its slot until the response closes its context.

        ``model=False`` runs only the provider stage and yields validated snippets (ADR-202 chat tools).
        ``wait`` is how many seconds to wait for a held slot; 0 refuses at once.
        """
        if not isinstance(owner, UUID):
            raise WebSearchError("web_search_owner_invalid")
        normalized = normalize_query(query)
        if self.closing:
            raise WebSearchError("web_search_unavailable")
        if self.admission.locked() and wait <= 0:
            raise WebSearchError("web_search_busy", retry_after=1)
        try:
            async with asyncio.timeout(wait if wait > 0 else None):
                await self.admission.acquire()
        except TimeoutError:
            raise WebSearchError("web_search_busy", retry_after=1) from None
        caller, work = asyncio.current_task(), None
        try:
            if self.closing:
                raise WebSearchError("web_search_unavailable")
            self.quota.charge(owner)
            self.operations.add(caller)
            pending = (
                self.pipeline.run(normalized)
                if model
                else self.pipeline.sources(normalized)
            )
            try:
                work = create_task(pending)
            except BaseException:
                pending.close()
                raise
            try:
                payload = await asyncio.shield(work)
            except asyncio.CancelledError:
                work.cancel()
                try:
                    await finish_task(work)
                except BaseException:
                    logger.info("web_search_cancelled_child_joined")
                raise
            except SearchPipelineError as error:
                if error.code in {"search_provider_timeout", "search_model_timeout"}:
                    raise WebSearchError("web_search_timeout") from None
                if error.code in {
                    "search_provider_failed",
                    "search_provider_unconfigured",
                }:
                    raise WebSearchError("web_search_provider_unavailable") from None
                if error.code == "search_model_failed":
                    raise WebSearchError("web_search_model_unavailable") from None
                raise WebSearchError("web_search_pipeline_invalid") from None
            result = dict(
                payload, query=normalized, normalization_applied=normalized != query
            )
            logger.info("web_search_response_prepared")
            yield result
        finally:
            if work is not None and not work.done():
                work.cancel()
                try:
                    await finish_task(work)
                except BaseException:
                    logger.info("web_search_owned_child_joined")
            self.operations.discard(caller)
            self.admission.release()
            logger.info("web_search_operation_closed")

    async def snippets(self, owner, query, *, wait=0):
        """Return validated provider snippets for one charged query, releasing the slot on return."""
        async with self.operation(owner, query, model=False, wait=wait) as result:
            return result

    async def shutdown(self):
        """Reject new requests and cancel/join only owned callers before application resource teardown."""
        self.closing = True
        tasks = [task for task in self.operations if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await finish_task(task)
            except BaseException:
                logger.info("web_search_shutdown_request_joined")
        logger.info("web_search_shutdown_complete")
