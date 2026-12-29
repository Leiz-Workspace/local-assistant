"""The owner's installation-wide settings: internet access and keeping uploads.

Any signed-in browser may read them. Only a principal of the authentication file may change them:
a browser logged in with an `aevra-` key carries that key's own credential and is refused, and a
key itself never reaches this path (``api_keys.ALLOWED``).
"""

import logging
import os
from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import StrictBool, model_validator

from apps.api.core.conversation_auth import load_principals
from apps.harness.routes import Contract, HarnessRoute, owner_service
from apps.harness.service import HarnessError
from src.application.services.harness_settings import (
    SettingsError,
    current,
)

LOGGER = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/harness", route_class=HarnessRoute)


class SettingsInput(Contract):
    """The switch or switches to change; one left out keeps its value on the server.

    A page opened earlier may show an old value of the other switch, so it must not send it.
    """

    internet: StrictBool = None
    keep_uploads: StrictBool = None

    @model_validator(mode="after")
    def changes_something(self):
        """An empty request asks for nothing."""
        if not self.model_fields_set:
            raise ValueError("settings_empty")
        return self


def may_change(request, owner):
    """True for a credential of the authentication file, never for one of the key file."""
    try:
        principals = load_principals(Path(os.environ["ASSISTANT_AUTH_FILE"]))
    except (OSError, ValueError, KeyError, TypeError):
        LOGGER.error("harness_settings_principals_unavailable")
        return False
    actor = getattr(request.state, "ui_actor", None)
    if actor is not None:
        return principals.get(actor.credential) == actor.principal
    return owner in principals.values()


def settings_body(request, owner):
    """The settings now, and whether this caller may change them."""
    values = current(request.app)
    return {
        "internet": values.internet,
        "keep_uploads": values.keep_uploads,
        "editable": getattr(request.app.state, "user_settings", None) is not None
        and may_change(request, owner),
    }


@router.get("/settings")
async def read_settings(request: Request):
    """Return the two switches and whether this browser may change them."""
    owner, _ = await owner_service(request)
    return settings_body(request, owner)


@router.put("/settings")
async def change_settings(body: SettingsInput, request: Request):
    """Store the given switches; every later request, an outside app's included, obeys them."""
    owner, _ = await owner_service(request)
    if not may_change(request, owner):
        LOGGER.warning("harness_settings_change_refused principal_id=%s", owner)
        raise HarnessError("settings_owner_only", 403)
    store = getattr(request.app.state, "user_settings", None)
    if store is None:
        raise HarnessError("settings_unavailable", 503)
    try:
        store.change(**body.model_dump(exclude_unset=True))
    except SettingsError:
        LOGGER.error("harness_settings_write_failed")
        raise HarnessError("settings_unavailable", 503) from None
    return settings_body(request, owner)
