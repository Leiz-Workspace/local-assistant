"""Verify inert search initialization and joined cleanup on later application startup failures."""

import pytest

from apps.api.storage.web_search import initialize_web_search_service


@pytest.mark.asyncio
async def test_the_initializer_is_inert_and_uses_only_selected_fixed_dependencies(
    monkeypatch,
):
    """Construct the owned-instance/original-CORE pipeline without making a request, loading a model or using a workspace."""
    import httpx

    def forbidden(*args, **kwargs):
        """Reject any accidental client construction during service initialization."""
        raise AssertionError("network_at_startup")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    current = await initialize_web_search_service()
    assert (
        current.pipeline.provider_id == "searxng"
        and current.quota.total == 0
        and not current.operations
    )
    await current.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, "", "0", "yes", "1"])
async def test_only_1_searches_by_topic(flag, monkeypatch):
    """ADR-246: any other value keeps the SearXNG search, and one search passes the pipeline."""
    from apps.harness import search_topics
    from src.application.ports.search import SearchBatch, SearchHit
    from src.infrastructure import source_search
    from src.infrastructure.searxng_search import SearxNGSearchAdapter

    monkeypatch.delenv("ASSISTANT_SEARCH_OPEN_SOURCES", raising=False)
    if flag is not None:
        monkeypatch.setenv("ASSISTANT_SEARCH_OPEN_SOURCES", flag)
    service = await initialize_web_search_service()
    provider = service.pipeline.provider
    search_topics.attach(service, "core")
    if flag != "1":
        assert isinstance(provider, SearxNGSearchAdapter)
        assert service.pipeline.provider_id == "searxng"
        return
    assert isinstance(provider, source_search.SourceSearch)
    assert provider.read_topic.inference == "core"

    async def answer(query, engine, *, topic, limit):
        return (SearchHit("Atlas", "https://example.org/a", "atlas"),)

    async def no_topic(query):
        return source_search.Topic()

    monkeypatch.setattr(provider.engines, "ask", answer)
    provider.read_topic = no_topic
    assert (await service.pipeline.sources("atlas"))["hits"] == SearchBatch(
        "x", await answer("", "", topic="", limit=1)
    ).hits


def test_later_startup_failure_drains_actual_search_service(monkeypatch):
    """Close the real optional service when a later workspace initializer fails before lifespan yields."""
    from fastapi.testclient import TestClient

    from apps.api.main import app
    from apps.api.storage import lifecycle

    created = []
    original = lifecycle.initialize_web_search_service

    async def tracked():
        """Retain the actual initialized service to verify its cleanup state after failure."""
        result = await original()
        created.append(result)
        return result

    async def fail_workspace():
        """Raise a later controlled startup fault without touching a real workspace or database."""
        raise RuntimeError("controlled-later-startup")

    monkeypatch.setattr(lifecycle, "initialize_web_search_service", tracked)
    monkeypatch.setattr(lifecycle, "initialize_workspace_service", fail_workspace)
    with pytest.raises(RuntimeError, match="controlled-later-startup"):
        with TestClient(app):
            pytest.fail("failed startup yielded")
    assert len(created) == 1 and created[0].closing and not created[0].operations
    assert app.state.web_search_service is None
