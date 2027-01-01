"""Memory change feed, undo, proposal and summary routes (ADR-207 §6.2).

Every route resolves the owner from the browser session or bearer principal, so the feed,
undo and proposals are per owner; writes are CSRF-checked at the browser boundary. Only these
owner routes accept a proposal: no model, tool or extractor can reach them.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from apps.harness.routes import HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.application.services.main_profiles import main_profile
from src.application.services.memory_extractor import event_ops
from src.application.services.memory_policy import MemoryError

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)
MAX_WAIT = 25


def memory_store(request):
    store = getattr(request.app.state, "memory_store", None)
    if store is None:
        raise HarnessError("memory_unavailable", 503)
    return store


def memory_jobs(request):
    return getattr(request.app.state, "memory_jobs", None)


def memory_call(function, *arguments, **options):
    try:
        return function(*arguments, **options)
    except MemoryError as error:
        raise HarnessError(error.code, error.status) from None


def publish(request, owner, event):
    jobs = memory_jobs(request)
    if jobs is not None:
        jobs.publish(owner, event)


@router.get("/memory/changes")
async def memory_changes(
    request: Request,
    after: int = Query(default=0, ge=0, le=2**53),
    wait: int = Query(default=0, ge=0, le=MAX_WAIT),
    epoch: UUID | None = None,
):
    """Long-poll the owner's memory events after a cursor (ring of the last 128 events)."""
    owner, _ = await owner_service(request)
    jobs = memory_jobs(request)
    if jobs is None:
        raise HarnessError("memory_unavailable", 503)
    return await jobs.changes(
        owner, after, wait, str(epoch) if epoch is not None else None
    )


@router.post("/memory/changes/{change_id}/undo")
async def undo_memory_change(change_id: UUID, request: Request):
    """Revert one saved change if its entries are unchanged since."""
    owner, _ = await owner_service(request)
    store = memory_store(request)
    record = memory_call(store.undo, owner, change_id)
    publish(
        request,
        owner,
        {
            "type": "undone",
            "conversation_id": record.get("conversation_id"),
            "turn_id": record.get("turn_id"),
            "change_id": str(change_id),
            "ops": event_ops(record["ops"]),
        },
    )
    view = memory_call(store.view, owner)
    return {"undone": True, "revision": view.revision}


def pending(store, owner, proposal_id):
    view = memory_call(store.view, owner)
    for proposal in view.proposals:
        if proposal["id"] == str(proposal_id):
            return proposal, view
    return None, view


@router.post("/memory/proposals/{proposal_id}/accept")
async def accept_memory_proposal(proposal_id: UUID, request: Request):
    """Apply a pending proposal the owner reviewed on its card."""
    owner, _ = await owner_service(request)
    store = memory_store(request)
    proposal, _ = pending(store, owner, proposal_id)
    change = memory_call(store.accept, owner, proposal_id)
    publish(
        request,
        owner,
        {
            "type": "accepted",
            "conversation_id": change.get("conversation_id"),
            "turn_id": change.get("turn_id"),
            "change_id": change["id"],
            "proposal_id": str(proposal_id),
            "origin": (proposal or {}).get("origin"),
            "ops": event_ops(change["ops"]),
        },
    )
    view = memory_call(store.view, owner)
    entries = [op["after"] for op in change["ops"] if isinstance(op.get("after"), dict)]
    return {"change_id": change["id"], "entries": entries, "revision": view.revision}


@router.post("/memory/proposals/{proposal_id}/reject")
async def reject_memory_proposal(proposal_id: UUID, request: Request):
    """Drop a pending proposal; nothing is saved."""
    owner, _ = await owner_service(request)
    store = memory_store(request)
    proposal, view = pending(store, owner, proposal_id)
    memory_call(store.reject, owner, proposal_id)
    if proposal is not None:
        publish(
            request,
            owner,
            {
                "type": "rejected",
                "conversation_id": proposal.get("conversation_id"),
                "turn_id": proposal.get("turn_id"),
                "proposal_id": proposal["id"],
                "origin": proposal.get("origin"),
                "ops": event_ops(proposal.get("ops") or (), view.entries),
            },
        )
    return {"rejected": True}


@router.post("/memory/summary/regenerate")
async def regenerate_memory_summary(request: Request):
    """Queue a summary regeneration; it runs when the CORE slot is idle."""
    owner, service = await owner_service(request)
    memory_store(request)
    jobs = memory_jobs(request)
    if jobs is None or not main_profile(service.profile):
        raise HarnessError("memory_summary_unavailable", 409)
    jobs.request_summary(owner)
    LOGGER.info("memory_summary_requested owner_id=%s", owner)
    return JSONResponse({"state": "queued"}, status_code=202)
