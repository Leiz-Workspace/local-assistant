"""Routes by which a page finds, follows and ends the answers that go on without it (ADR-259).

Only a page with its own session may use them. Each call but the list names the account the page
works for (``Aevra-Turn``): in a browser two people share the login may have changed since.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Request
from pydantic import Field, StrictBool, StringConstraints, model_validator

from apps.harness.routes import Contract, HarnessRoute, event_stream, owner_service
from apps.harness.service import HarnessError
from apps.harness.turn_runs import browser_session, check_account, not_found

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/harness/turns", route_class=HarnessRoute)
Conversation = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class ForgetInput(Contract):
    """The conversations that were deleted, or all of the account."""

    conversation_ids: list[Conversation] | None = Field(default=None, max_length=5000)
    all: StrictBool = False

    @model_validator(mode="after")
    def one_wish(self):
        """Require exactly one wish."""
        if (self.conversation_ids is not None) == self.all:
            raise ValueError("one_wish")
        return self


async def session(request, named=True):
    """(owner, the kept turns or None) for a page with its own session."""
    owner, _ = await owner_service(request)
    if not browser_session(request):
        raise HarnessError("turn_session_required", 403)
    if named:
        check_account(request, owner)
    return owner, getattr(request.app.state, "turns", None)


@router.get("")
async def list_turns(request: Request):
    """The answers this account has here; asking for them counts as watching them."""
    owner, turns = await session(request, named=False)
    rows = [] if turns is None else turns.listed(owner)
    return {"account": str(owner), "turns": rows}


@router.get("/{turn_id}/stream")
async def follow_turn(turn_id: str, request: Request):
    """All frames of an answer from its first one, then the new ones; a parked one goes on."""
    owner, turns = await session(request)
    if turns is None:
        raise not_found()
    return event_stream(await turns.follow(turns.find(owner, turn_id)))


@router.post("/{turn_id}/stop")
async def stop_turn(turn_id: str, request: Request):
    """End an answer for good and delete what is kept of it."""
    owner, turns = await session(request)
    if turns is None:
        raise not_found()
    await turns.stop(owner, turn_id)
    return {"stopped": True}


@router.post("/{turn_id}/received")
async def turn_received(turn_id: str, request: Request):
    """The page has stored the finished answer."""
    owner, turns = await session(request)
    if turns is None:
        raise not_found()
    await turns.received(turns.find(owner, turn_id))
    return {"received": True}


@router.post("/forget")
async def forget_turns(body: ForgetInput, request: Request):
    """Delete all that is kept of these conversations, whatever their state."""
    owner, turns = await session(request)
    ids = None if body.all else body.conversation_ids
    count = 0 if turns is None else await turns.forget(owner, ids)
    LOGGER.info("turns_forgotten owner_id=%s count=%d", owner, count)
    return {"forgotten": count}
