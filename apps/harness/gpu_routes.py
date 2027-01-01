"""Routes for exclusive GPU jobs and the CORE-paused banner (ADR-228 §5, INFRA-4).

``GET /gpu/state`` feeds the web banner and answers ``{"enabled": false}`` while
video and music are both off. The job routes answer 503 gpu_exclusive_disabled then. A job
starts only through ``POST /gpu/jobs/{id}/decision`` with the owner's exact review digest and
nonce from ``GET /gpu/jobs/{id}/review``: the decision is the approval card of approvals.py, and
an approval is consumed there and then. Every job route is loopback-only (tailnet.py), like the
stack switch, because a job pauses CORE on the host.
"""

import logging
import re
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import Field

from apps.harness.routes import (
    ApprovalDecisionInput,
    Contract,
    HarnessRoute,
    owner_service,
)
from apps.harness.service import HarnessError

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)
# Equal to gpu_admission.MAX_EXCLUSIVE_SECONDS (a test pins it); importing that module here would
# load the GPU admission with every flag off.
MAX_EXCLUSIVE_SECONDS = 2700
JOB_ID = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"


class GpuJobInput(Contract):
    """One exclusive job request: a kind from the allowlist and its bound; nothing else.

    Video is named but refused by the route: it starts only through POST /generations, which
    writes the worker's inputs; a card without inputs would pause CORE for nothing.
    """

    job_kind: Literal["image", "image_edit", "video"]
    eta_seconds: int = Field(ge=1, le=MAX_EXCLUSIVE_SECONDS)


class GpuDecisionInput(ApprovalDecisionInput):
    """The decision on a card, and whether the job begins now or once nobody uses Aevra."""

    when: Literal["now", "quiet"] = "now"


def gpu_jobs(request):
    """The composed job service, or 503 gpu_exclusive_disabled while video and music are off."""
    service = getattr(request.app.state, "gpu_jobs", None)
    if service is None:
        raise HarnessError("gpu_exclusive_disabled", 503)
    return service


def job_id(value):
    """Accept only a canonical UUID4 text; anything else reads as an unknown job."""
    if not isinstance(value, str) or not re.fullmatch(JOB_ID, value):
        raise HarnessError("gpu_job_not_found", 404)
    return value


@router.get("/gpu/state")
async def gpu_state(request: Request):
    """The banner state; only {"enabled": false} while exclusive jobs are off."""
    owner, _ = await owner_service(request)
    service = getattr(request.app.state, "gpu_jobs", None)
    if service is None:
        return {"enabled": False}
    return service.status(owner)


@router.get("/gpu/jobs")
async def list_gpu_jobs(request: Request):
    owner, _ = await owner_service(request)
    return {"jobs": gpu_jobs(request).list(owner)}


@router.post("/gpu/jobs")
async def propose_gpu_job(body: GpuJobInput, request: Request):
    """Create a job awaiting the owner's approval card; nothing pauses before the decision."""
    owner, _ = await owner_service(request)
    service = gpu_jobs(request)
    if body.job_kind == "video":
        raise HarnessError("gpu_job_request_invalid", 422)
    return service.propose(owner, body.job_kind, body.eta_seconds)


@router.get("/gpu/jobs/{identifier}")
async def get_gpu_job(identifier: str, request: Request):
    owner, _ = await owner_service(request)
    return gpu_jobs(request).get(owner, job_id(identifier))


@router.get("/gpu/jobs/{identifier}/review")
async def review_gpu_job(identifier: str, request: Request):
    """The exact approval card: text, digest, one-shot nonce and expiry."""
    owner, _ = await owner_service(request)
    return gpu_jobs(request).review(owner, job_id(identifier))


@router.post("/gpu/jobs/{identifier}/decision")
async def decide_gpu_job(identifier: str, body: GpuDecisionInput, request: Request):
    """Approve (queue the job at once) or reject the card the owner reviewed."""
    owner, _ = await owner_service(request)
    return gpu_jobs(request).decide(
        owner,
        job_id(identifier),
        body.decision,
        body.scope_digest,
        body.review_nonce,
        body.when,
    )


@router.post("/gpu/jobs/{identifier}/start")
async def start_gpu_job(identifier: str, request: Request):
    """Begin a job now that the owner approved for a quiet time."""
    owner, _ = await owner_service(request)
    return gpu_jobs(request).start_now(owner, job_id(identifier))


@router.post("/gpu/jobs/{identifier}/cancel")
async def cancel_gpu_job(identifier: str, request: Request):
    """Withdraw a card, drop a queued job or stop a running one; CORE still resumes."""
    owner, _ = await owner_service(request)
    return await gpu_jobs(request).cancel(owner, job_id(identifier))
