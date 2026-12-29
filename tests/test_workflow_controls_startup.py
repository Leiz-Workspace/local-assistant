"""Verify controller construction and actual matching-dependency/lifecycle behavior without loading models or changing runtime configuration."""

import pytest
from test_check_jobs import job_store as job_store
from test_coding_workflow_service import workflow_service as workflow_service
from test_coding_workflow_startup import (
    test_later_lifespan_failure_drains_actual_controller_before_native_authorities as run_later_failure,
)

from apps.api.services.controlled_coding_workflows import (
    ControlledCodingWorkflowService,
)
from apps.api.storage import coding_workflows as module


@pytest.mark.asyncio
async def test_the_workflow_service_always_carries_its_controls(
    workflow_service, monkeypatch
):
    """Build the controlled service on matching live dependencies and drain it before them."""
    original = workflow_service[0]
    monkeypatch.setenv("ASSISTANT_WORKSPACE_CODING", "1")
    service = await module.initialize_coding_workflow_service(
        original.workspace, original.approvals, original.patches, original.checks
    )
    assert type(service) is ControlledCodingWorkflowService
    assert not service.records and not original.approvals._records
    await service.shutdown()
    assert not original.workspace.closing and not original.checks.closing


@pytest.mark.asyncio
async def test_enabled_controller_cannot_accept_draining_dependencies(
    workflow_service, monkeypatch
):
    """Retain the existing live-composition fence before selecting or constructing any controller."""
    service = workflow_service[0]
    monkeypatch.setenv("ASSISTANT_WORKSPACE_CODING", "1")
    monkeypatch.setattr(service.checks, "closing", True)
    with pytest.raises(RuntimeError, match="matching live"):
        await module.initialize_coding_workflow_service(
            service.workspace, service.approvals, service.patches, service.checks
        )


def test_actual_later_startup_failure_drains_controlled_service_before_native_dependencies(
    job_store, tmp_path, monkeypatch
):
    """Exercise actual application startup with the selected subclass and preserve workflow-first teardown when a later initializer fails."""
    run_later_failure(job_store, tmp_path, monkeypatch)
