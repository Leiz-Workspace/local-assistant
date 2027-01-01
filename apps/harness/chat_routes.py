"""Routes by which a page keeps its conversations on the server and in step with it (ADR-255).

Every route resolves the owner from the browser session or bearer principal, so an account only
ever reaches its own store. Audit lines hold ids and counts, never a word of a conversation.
"""

import logging
import re
from typing import Annotated, Any

from fastapi import APIRouter, Request
from pydantic import (
    AfterValidator,
    Field,
    StrictBool,
    StringConstraints,
    model_validator,
)

from apps.api.services.files import file_io
from apps.harness.routes import Contract, HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.infrastructure.chat_store import MAX_CHATS, MAX_TIME, ChatStoreError

LOGGER = logging.getLogger(__name__)
MAX_MESSAGES = 20_000
ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
Identifier = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Time = Annotated[int, Field(ge=0, lt=MAX_TIME)]


def message_row(row):
    """Require the fields of a message that the store relies on."""
    identifier = row.get("id")
    if (
        not isinstance(row.get("role"), str)
        or not isinstance(identifier, str)
        or re.match(ID_PATTERN, identifier) is None
    ):
        raise ValueError("message_fields")
    return row


MessageRow = Annotated[dict[str, Any], AfterValidator(message_row)]


class ChatRoute(HarnessRoute):
    """The guard of the product API with room for the rows of a conversation."""

    request_limit = 2_000_000


router = APIRouter(prefix="/api/v1/harness/chats", route_class=ChatRoute)


class ListInput(Contract):
    """``start`` is true only when the user turns saving on."""

    start: StrictBool = False


class OwnedInput(Contract):
    """Names the account the page works for, as ``/list`` gave it: a login may have changed since."""

    owner: Annotated[str, StringConstraints(min_length=1, max_length=64)]


class MergeInput(OwnedInput):
    """One conversation as the page has it: its row and the stamps of its messages."""

    id: Identifier
    back: StrictBool = False
    chat: dict[str, Any] | None = None
    have: list[tuple[Identifier, Time]] = Field(
        default_factory=list, max_length=MAX_MESSAGES
    )
    gone: list[Identifier] = Field(default_factory=list, max_length=MAX_MESSAGES)

    @model_validator(mode="after")
    def same_chat(self):
        """Refuse the row of another conversation."""
        if self.chat is not None and self.chat.get("id") != self.id:
            raise ValueError("chat_id")
        return self


class MessagesInput(OwnedInput):
    """Messages the store asked for, after the revision ``base``."""

    id: Identifier
    base: int = Field(ge=0, lt=MAX_TIME)
    messages: list[MessageRow] = Field(min_length=1, max_length=MAX_MESSAGES)

    @model_validator(mode="after")
    def same_chat(self):
        """Refuse messages of another conversation."""
        if any(row.get("convId") != self.id for row in self.messages):
            raise ValueError("chat_id")
        return self


class DeleteInput(OwnedInput):
    """Conversations, each with the revision the page last had, or the store itself."""

    chats: list[tuple[Identifier, Time]] | None = Field(
        default=None, min_length=1, max_length=MAX_CHATS
    )
    store: StrictBool = False

    @model_validator(mode="after")
    def one_wish(self):
        """Require exactly one wish."""
        if (self.chats is not None) == self.store:
            raise ValueError("one_wish")
        return self


async def stored(request, body, name, *arguments, **options):
    """Run one call of the chat store for the caller's account; return (owner, answer).

    A request the page made for another account is refused: in a browser two people share, the
    second may log in while a round of the first one runs.
    """
    owner, _ = await owner_service(request)
    if getattr(body, "owner", str(owner)) != str(owner):
        LOGGER.warning("chat_account_changed owner_id=%s", owner)
        raise HarnessError("chat_account_changed", 409)
    store = getattr(request.app.state, "chat_store", None)
    if store is None:
        raise HarnessError("chat_store_unavailable", 503)
    try:
        return owner, await file_io(getattr(store, name), owner, *arguments, **options)
    except ChatStoreError as error:
        raise HarnessError(error.code, error.status) from None


@router.post("/list")
async def list_chats(body: ListInput, request: Request):
    """Every conversation of the account with its revision; ``start`` begins to keep them.

    ``on`` is None where this stack keeps no conversations or cannot open them: the page still
    learns who is logged in, and nobody takes the store for deleted.
    """
    if body.start:
        owner, _ = await stored(request, body, "open", create=True)
        LOGGER.info("chat_store_started owner_id=%s", owner)
    try:
        return (await stored(request, body, "listing"))[1]
    except HarnessError as error:
        if error.code != "chat_store_unavailable":
            raise
    owner, _ = await owner_service(request)
    return dict(owner=str(owner), on=None, store=None, chats=[])


@router.post("/merge")
async def merge_chat(body: MergeInput, request: Request):
    """Bring one conversation together with the page's copy of it."""
    owner, answer = await stored(
        request,
        body,
        "merge",
        body.id,
        row=body.chat,
        have=body.have,
        gone=body.gone,
        back=body.back,
    )
    LOGGER.info(
        "chat_merged owner_id=%s chat_id=%s sent=%d wanted=%d gone=%d done=%s",
        owner,
        body.id,
        len(answer["messages"]),
        len(answer["want"]),
        len(body.gone),
        answer["done"],
    )
    return answer


@router.post("/messages")
async def add_messages(body: MessagesInput, request: Request):
    """Take the messages the store asked for."""
    owner, answer = await stored(
        request, body, "add_messages", body.id, body.base, body.messages
    )
    LOGGER.info(
        "chat_messages_kept owner_id=%s chat_id=%s messages=%d same=%s",
        owner,
        body.id,
        len(body.messages),
        answer["same"],
    )
    return answer


async def end_turns(request, owner, deleted):
    """Drop the answers kept for deleted conversations (ADR-259); one the store held back goes on.

    Removing only the store ends none: the devices keep their conversations and wait for them.
    The conversations are gone by now, so a fault here does not fail their deletion; an answer
    that could not be deleted is tried again by ``Turns.tidy``.
    """
    if (turns := getattr(request.app.state, "turns", None)) is None:
        return
    try:
        there = await file_io(request.app.state.chat_store.standing, owner, deleted)
        gone = [item for item in deleted if item not in there]
        count = await turns.forget(owner, gone)
    except Exception as error:
        code = getattr(error, "code", None) or type(error).__name__
        LOGGER.error("turns_not_forgotten owner_id=%s code=%s", owner, code)
        return
    if count:
        LOGGER.info("turns_forgotten owner_id=%s count=%d", owner, count)


@router.post("/delete")
async def delete_chats(body: DeleteInput, request: Request):
    """Delete conversations on every device, or only the store, which no device follows."""
    if body.store:
        owner, count = await stored(request, body, "drop")
    else:
        owner, count = await stored(request, body, "delete", body.chats)
        await end_turns(request, owner, [identifier for identifier, _ in body.chats])
    LOGGER.info(
        "chats_deleted owner_id=%s kind=%s asked=%d count=%d",
        owner,
        "store" if body.store else "chats",
        len(body.chats or ()),
        count,
    )
    return {"deleted": int(count)}
