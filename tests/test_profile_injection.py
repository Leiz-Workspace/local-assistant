"""Verify composition roots inject the deployment profile into model-calling services (ADR-201 S1)."""

import asyncio
from types import SimpleNamespace

import pytest
from test_search_pipeline import FixtureCore, FixtureSearch

from apps.api.core import deployment
from src.application.ports.inference import CompletionResult, InferenceFailure
from src.application.services.search_pipeline import SearchPipeline, SearchPipelineError


def deployed(monkeypatch, profile):
    """Select one deployment profile and forget the cached selection."""
    monkeypatch.setenv("AEVRA_PROFILE", profile)
    monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    deployment.reset_for_tests()


class Recorder:
    """Record completion options and return one fixed complete fast result."""

    def __init__(self, *, block=False):
        """Optionally block until cancelled so joined cleanup can be observed."""
        self.calls, self.block, self.cleaned = [], block, False
        self.started = asyncio.Event()

    async def complete(self, **options):
        """Record the call and return a complete result unless blocked."""
        self.calls.append(options)
        self.started.set()
        try:
            if self.block:
                await asyncio.Event().wait()
            return CompletionResult("{}", "fixture", "fast", "stop")
        finally:
            self.cleaned = True


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["core", "unrestricted"])
async def test_search_pipeline_sends_the_injected_profile(profile):
    """The pipeline sends its bound profile; the default stays core."""
    core = FixtureCore()
    options = {} if profile == "core" else {"profile": profile}
    service = SearchPipeline(
        provider_id="fixture", provider=FixtureSearch(), inference=core, **options
    )
    await service.run("atlas")
    assert core.calls[0]["profile"] == profile


@pytest.mark.parametrize("profile", [None, "", "CORE", "core ", 1])
def test_search_pipeline_refuses_an_invalid_profile(profile):
    """A malformed profile is a finite construction error."""
    with pytest.raises(SearchPipelineError, match="search_profile_invalid"):
        SearchPipeline(
            provider_id="fixture",
            provider=FixtureSearch(),
            inference=FixtureCore(),
            profile=profile,
        )


@pytest.mark.asyncio
async def test_search_pipeline_cancellation_is_unchanged_under_unrestricted():
    """Cancelling during the model call still joins model cleanup and releases admission."""
    core = FixtureCore()
    core.release = asyncio.Event()
    service = SearchPipeline(
        provider_id="fixture",
        provider=FixtureSearch(),
        inference=core,
        profile="unrestricted",
    )
    task = asyncio.create_task(service.run("atlas"))
    await core.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert core.cleaned and not service.admission.locked()
    assert core.calls[0]["profile"] == "unrestricted"


@pytest.mark.asyncio
async def test_web_search_root_injects_the_active_profile(monkeypatch):
    """The web search composition root binds AEVRA_PROFILE without contacting the provider."""
    from apps.api.storage.web_search import initialize_web_search_service

    deployed(monkeypatch, "unrestricted")
    monkeypatch.setenv("ASSISTANT_WEB_SEARCH_ENABLED", "1")
    service = await initialize_web_search_service()
    assert service.pipeline.profile == "unrestricted"


@pytest.mark.asyncio
async def test_grounded_and_explanation_roots_inject_the_active_profile(monkeypatch):
    """The grounded root binds AEVRA_PROFILE; the explanation root refuses unrestricted."""
    from apps.api.storage.grounded import initialize_grounded_service
    from apps.api.storage.workspace_explanations import (
        initialize_workspace_explanations,
    )

    deployed(monkeypatch, "unrestricted")
    monkeypatch.setenv("ASSISTANT_GROUNDED_ENABLED", "1")
    monkeypatch.setenv("ASSISTANT_WORKSPACE_EXPLAIN_ENABLED", "1")
    live = SimpleNamespace(closing=False)
    assert (await initialize_grounded_service(live)).profile == "unrestricted"
    # ADR-201 2.6: workspace explanations are refused outside core.
    assert await initialize_workspace_explanations(live) is None


@pytest.mark.asyncio
async def test_roots_fail_closed_on_an_invalid_profile(monkeypatch):
    """A refused AEVRA_PROFILE stops the enabled composition roots."""
    from apps.api.core.model_config import ModelConfigError
    from apps.api.storage.grounded import initialize_grounded_service

    monkeypatch.setenv("AEVRA_PROFILE", "Core")
    deployment.reset_for_tests()
    monkeypatch.setenv("ASSISTANT_GROUNDED_ENABLED", "1")
    with pytest.raises(ModelConfigError, match="invalid_deployment_profile"):
        await initialize_grounded_service(SimpleNamespace(closing=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["core", "unrestricted"])
async def test_workspace_explanations_send_the_injected_profile(profile):
    """Explanations use the bound profile with unchanged preset and budget."""
    from apps.api.services.workspace_explanations import WorkspaceExplanationService

    inference = Recorder()
    service = WorkspaceExplanationService(
        object(), inference=inference, profile=profile
    )
    await service.complete([{"role": "user", "content": "x"}])
    call = inference.calls[0]
    assert (call["profile"], call["preset"], call["max_tokens"]) == (
        profile,
        "fast",
        768,
    )


@pytest.mark.asyncio
async def test_workspace_explanation_cancellation_joins_the_model():
    """Cancellation still joins the owned model task under a non-core profile."""
    from apps.api.services.workspace_explanations import WorkspaceExplanationService

    inference = Recorder(block=True)
    service = WorkspaceExplanationService(
        object(), inference=inference, profile="unrestricted"
    )
    task = asyncio.create_task(service.complete([{"role": "user", "content": "x"}]))
    await inference.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inference.cleaned


@pytest.mark.asyncio
async def test_memory_extractor_sends_the_injected_profile(monkeypatch):
    """Memory selection uses the bound profile; the default stays core."""
    from apps.api.services import memory_extraction

    monkeypatch.setattr(
        memory_extraction,
        "selection_messages",
        lambda kind, source: [{"role": "user", "content": "x"}],
    )
    for options, expected in (
        ({}, "core"),
        ({"profile": "unrestricted"}, "unrestricted"),
    ):
        inference = Recorder()
        extractor = memory_extraction.MemoryExtractor(
            object(), inference=inference, **options
        )
        await extractor.complete("preference", object())
        assert inference.calls[0]["profile"] == expected


@pytest.mark.parametrize(
    "factory",
    [
        lambda profile: __import__(
            "apps.api.services.memory_extraction", fromlist=["MemoryExtractor"]
        ).MemoryExtractor(object(), inference=object(), profile=profile),
        lambda profile: __import__(
            "apps.api.services.workspace_explanations",
            fromlist=["WorkspaceExplanationService"],
        ).WorkspaceExplanationService(object(), inference=object(), profile=profile),
    ],
)
@pytest.mark.parametrize("profile", [None, "", 3])
def test_services_refuse_an_invalid_profile(factory, profile):
    """A missing or non-string profile cannot be bound."""
    with pytest.raises(ValueError):
        factory(profile)


def test_coding_workflow_services_forward_the_profile():
    """Every coding workflow variant keeps the injected model profile; the default stays core."""
    from apps.api.services.coding_workflows import CodingWorkflowService
    from apps.api.services.controlled_coding_workflows import (
        ControlledCodingWorkflowService,
    )
    from apps.api.services.feedback_coding_workflows import (
        FeedbackCodingWorkflowService,
    )
    from apps.api.services.reasoning_coding_workflows import (
        ReasoningCodingV2WorkflowService,
        ReasoningCodingWorkflowService,
    )

    for kind in (
        CodingWorkflowService,
        ControlledCodingWorkflowService,
        FeedbackCodingWorkflowService,
        ReasoningCodingWorkflowService,
        ReasoningCodingV2WorkflowService,
    ):
        default = kind(None, None, None, None, inference=object())
        assert default.model_profile == "core"
        bound = kind(None, None, None, None, inference=object(), profile="unrestricted")
        assert bound.model_profile == "unrestricted"
    with pytest.raises(ValueError, match="workflow_profile_invalid"):
        CodingWorkflowService(None, None, None, None, inference=object(), profile="")


@pytest.mark.asyncio
async def test_coding_reasoning_stays_core_only():
    """The coding preset fails closed for any non-core profile before building a request."""
    from src.infrastructure.inference.coding_reasoning import (
        MODE,
        CodingReasoningAdapter,
    )

    adapter = CodingReasoningAdapter(endpoint="http://127.0.0.1:1")
    with pytest.raises(InferenceFailure) as error:
        await adapter.complete(
            profile="unrestricted",
            messages=[],
            preset=MODE,
            temperature=0,
            max_tokens=2048,
        )
    assert error.value.code == "coding_reasoning_scope"
    assert adapter.last_attempt is None


def test_research_services_bind_and_validate_the_profile():
    """Research, claim, source and discovery services keep core by default and refuse malformed profiles."""
    from src.application.services.claim_validation import (
        ClaimValidationError,
        ClaimValidationService,
    )
    from src.application.services.research import ResearchError, ResearchService
    from src.application.services.research_report import ResearchReportService
    from src.application.services.source_reconciliation import (
        SourceComparisonError,
        SourceReconciliationService,
    )

    common = dict(inference=object(), expected_model="qwen3.5-9b-unrestricted")
    research = dict(provider_id="fixture", provider=object(), **common)
    claims = dict(evidence=object(), **common)
    assert ResearchService(**research).profile == "core"
    assert ResearchService(**research, profile="unrestricted").profile == "unrestricted"
    assert ClaimValidationService(**claims, profile="unrestricted").profile == (
        "unrestricted"
    )
    report = ResearchReportService(**claims, profile="unrestricted")
    assert report.validator.profile == "unrestricted"
    assert SourceReconciliationService(**claims, profile="unrestricted").profile == (
        "unrestricted"
    )
    for bad in (None, "", "CORE", "core ", 1):
        with pytest.raises(ResearchError):
            ResearchService(**research, profile=bad)
        with pytest.raises(ClaimValidationError):
            ClaimValidationService(**claims, profile=bad)
        with pytest.raises(SourceComparisonError):
            SourceReconciliationService(**claims, profile=bad)
