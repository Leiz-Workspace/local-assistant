"""Pending connector actions waiting for the owner's one-click approval card (P8 8.5, ADR-213 §18).

When the agent loop stops on a connector A, W or X call, the host records the call here: a random
id, the owner, the conversation and turn, the tool name, the arguments the host validated (kept
as exact canonical JSON), a host-rendered plain-text preview, whether the turn had read network
content before the call and, for W/X (ADR-213 §19), the guard digest of the target state the
preview showed. The record lives in process memory for ACTION_SECONDS and can be
decided once: approve hands back exactly the stored call, reject discards it. Nothing in a
later request can change the stored arguments.

Errors are finite codes. A record of another owner reads as not found (its existence is never
confirmed); an id already decided reads as used while its tombstone lasts.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any
from uuid import UUID

ACTION_SECONDS = 15 * 60
MAX_PER_OWNER = 4
MAX_OWNERS = 16
MAX_PREVIEW_CHARS = 2400
# Decided or evicted ids are remembered for one lifetime so a second click is "used" or
# "expired" instead of "not found".
MAX_TOMBSTONES = 64
GUARD = re.compile(r"[0-9a-f]{64}")

ERROR_STATUS = {
    "connector_action_not_found": 404,
    "connector_action_expired": 410,
    "connector_action_used": 409,
    "connector_action_conversation_mismatch": 409,
    "connector_action_unavailable": 503,
}


class ConnectorActionError(RuntimeError):
    """A finite pending-action failure; unknown codes read as connector_action_unavailable."""

    def __init__(self, code):
        self.code = code if code in ERROR_STATUS else "connector_action_unavailable"
        self.status = ERROR_STATUS[self.code]
        super().__init__(self.code)


def canonical_arguments(arguments: dict[str, Any]) -> str:
    """The exact JSON text of validated arguments: sorted keys, no spaces, UTF-8 kept."""
    if not isinstance(arguments, dict):
        raise ConnectorActionError("connector_action_unavailable")
    try:
        return json.dumps(
            arguments,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        raise ConnectorActionError("connector_action_unavailable") from None


def _identifier(value):
    """A UUID as its canonical string, None for None; anything else is refused."""
    if value is None:
        return None
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        raise ConnectorActionError("connector_action_unavailable") from None


@dataclass(frozen=True, slots=True, repr=False)
class PendingConnectorAction:
    """One recorded call; repr is suppressed because arguments and preview are owner content."""

    id: str
    owner: str
    conversation_id: str | None
    turn_id: str | None
    tool: str
    arguments: str
    preview: str
    tainted: bool
    created: float
    expires: float
    # SHA-256 of the W/X target state the preview showed; None for an A call.
    guard: str | None = None

    def card(self) -> dict[str, Any]:
        """The host fields of the stopped step: never the arguments, only the host preview."""
        return {
            "request_id": self.id,
            "kind": "connector_action",
            "tool": self.tool,
            "preview": self.preview,
            "tainted": self.tainted,
        }

    def call_arguments(self) -> dict[str, Any]:
        """A fresh copy of the stored arguments, parsed from the canonical JSON."""
        return json.loads(self.arguments)


class ConnectorActions:
    """The in-memory table of pending connector actions, at most MAX_PER_OWNER per owner."""

    def __init__(
        self,
        *,
        clock=time.monotonic,
        ttl=ACTION_SECONDS,
        per_owner=MAX_PER_OWNER,
    ):
        if not callable(clock) or ttl <= 0 or per_owner < 1:
            raise ValueError("invalid_connector_actions")
        self._clock = clock
        self._ttl = ttl
        self._per_owner = per_owner
        self._pending: OrderedDict[str, PendingConnectorAction] = OrderedDict()
        # id -> (owner, outcome, until): outcome is "used" or "expired".
        self._tombstones: OrderedDict[str, tuple[str, str, float]] = OrderedDict()

    def __len__(self):
        return len(self._pending)

    def _bury(self, action, outcome, now):
        self._tombstones[action.id] = (action.owner, outcome, now + self._ttl)
        while len(self._tombstones) > MAX_TOMBSTONES:
            self._tombstones.popitem(last=False)

    def _sweep(self, now):
        for key, action in tuple(self._pending.items()):
            if now >= action.expires:
                del self._pending[key]
                self._bury(action, "expired", now)
        for key, (_, _, until) in tuple(self._tombstones.items()):
            if now >= until:
                del self._tombstones[key]

    def record(
        self,
        owner,
        conversation_id,
        turn_id,
        tool,
        arguments,
        preview,
        *,
        tainted=False,
        guard=None,
    ) -> PendingConnectorAction:
        """Store one validated call and return it; the oldest of a full owner is evicted."""
        owner_id = _identifier(owner)
        if owner_id is None or type(tool) is not str or not tool:
            raise ConnectorActionError("connector_action_unavailable")
        if guard is not None and (
            type(guard) is not str or GUARD.fullmatch(guard) is None
        ):
            raise ConnectorActionError("connector_action_unavailable")
        if type(preview) is not str or not preview.strip():
            raise ConnectorActionError("connector_action_unavailable")
        if len(preview) > MAX_PREVIEW_CHARS:
            preview = preview[: MAX_PREVIEW_CHARS - 1].rstrip() + "…"
        now = self._clock()
        self._sweep(now)
        mine = [item for item in self._pending.values() if item.owner == owner_id]
        while len(mine) >= self._per_owner:
            oldest = mine.pop(0)
            del self._pending[oldest.id]
            self._bury(oldest, "expired", now)
        owners = {item.owner for item in self._pending.values()}
        if owner_id not in owners and len(owners) >= MAX_OWNERS:
            raise ConnectorActionError("connector_action_unavailable")
        action = PendingConnectorAction(
            id=str(UUID(bytes=secrets.token_bytes(16), version=4)),
            owner=owner_id,
            conversation_id=_identifier(conversation_id),
            turn_id=_identifier(turn_id),
            tool=tool,
            arguments=canonical_arguments(arguments),
            preview=preview,
            tainted=tainted is True,
            created=now,
            expires=now + self._ttl,
            guard=guard,
        )
        self._pending[action.id] = action
        return action

    def _find(self, owner, action_id, conversation_id):
        """The live record of this owner and conversation, else a finite error."""
        try:
            owner_id = _identifier(owner)
            key = _identifier(action_id)
            conversation = _identifier(conversation_id)
        except ConnectorActionError:
            raise ConnectorActionError("connector_action_not_found") from None
        if owner_id is None or key is None:
            raise ConnectorActionError("connector_action_not_found")
        now = self._clock()
        self._sweep(now)
        action = self._pending.get(key)
        if action is None:
            buried = self._tombstones.get(key)
            if buried is not None and buried[0] == owner_id:
                code = (
                    "connector_action_used"
                    if buried[1] == "used"
                    else "connector_action_expired"
                )
                raise ConnectorActionError(code)
            raise ConnectorActionError("connector_action_not_found")
        if action.owner != owner_id:
            raise ConnectorActionError("connector_action_not_found")
        if action.conversation_id != conversation:
            raise ConnectorActionError("connector_action_conversation_mismatch")
        return action, now

    def take(self, owner, action_id, conversation_id) -> PendingConnectorAction:
        """Consume a record for approval: it can never be taken or rejected again."""
        action, now = self._find(owner, action_id, conversation_id)
        del self._pending[action.id]
        self._bury(action, "used", now)
        return action

    def discard(self, owner, action_id, conversation_id) -> PendingConnectorAction:
        """Reject a record: it is dropped and never runs."""
        action, now = self._find(owner, action_id, conversation_id)
        del self._pending[action.id]
        self._bury(action, "used", now)
        return action

    def clear(self):
        """Drop every record (shutdown)."""
        self._pending.clear()
        self._tombstones.clear()
