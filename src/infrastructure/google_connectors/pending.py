"""Keep pending Google logins in process memory: one-time state, PKCE verifier, owner and redirect URI.

The state is the callback's only authentication (it may arrive without the UI session cookie), so it
is 256 bits from secrets, lives at most ten minutes, is consumed exactly once and is compared in
constant time. At most eight logins wait at once; a new one evicts the oldest.
"""

import hmac
import secrets
import time
from dataclasses import dataclass
from uuid import UUID

from src.infrastructure.google_connectors.oauth import pkce_pair

PENDING_SECONDS = 600
PENDING_CAPACITY = 8
MAX_STATE_CHARS = 128


@dataclass(frozen=True, slots=True, repr=False)
class PendingLogin:
    """One started login; repr and str never show the state or the verifier."""

    state: str
    verifier: str
    challenge: str
    owner: UUID
    redirect_uri: str
    created: float

    def __repr__(self):
        """Show nothing secret."""
        return "PendingLogin(<redacted>)"

    __str__ = __repr__

    def __reduce__(self):
        """Refuse pickling so the verifier cannot be serialized by accident."""
        raise TypeError("PendingLogin is not serializable")


class PendingLogins:
    """A bounded, expiring, one-time table of started logins for this process only."""

    def __init__(
        self, *, clock=time.monotonic, ttl=PENDING_SECONDS, capacity=PENDING_CAPACITY
    ):
        """Start empty; nothing persists across restarts."""
        self._clock = clock
        self._ttl = ttl
        self._capacity = capacity
        self._entries = []

    def __len__(self):
        """Count logins that have not expired."""
        self._prune()
        return len(self._entries)

    def _prune(self):
        """Forget logins whose lifetime has ended; the lifetime never extends."""
        now = self._clock()
        self._entries = [
            entry for entry in self._entries if now - entry.created < self._ttl
        ]

    def start(self, owner, redirect_uri):
        """Record a new login for an owner and return it; the oldest is evicted at capacity."""
        if not isinstance(owner, UUID):
            owner = UUID(str(owner))
        self._prune()
        while len(self._entries) >= self._capacity:
            self._entries.pop(0)
        verifier, challenge = pkce_pair()
        entry = PendingLogin(
            state=secrets.token_urlsafe(32),
            verifier=verifier,
            challenge=challenge,
            owner=owner,
            redirect_uri=redirect_uri,
            created=self._clock(),
        )
        self._entries.append(entry)
        return entry

    def consume(self, state):
        """Remove and return the login whose state matches exactly, or None; every entry is compared."""
        self._prune()
        if (
            type(state) is not str
            or not 1 <= len(state) <= MAX_STATE_CHARS
            or not state.isascii()
        ):
            return None
        presented = state.encode("ascii")
        found = None
        for index, entry in enumerate(self._entries):
            if hmac.compare_digest(entry.state.encode("ascii"), presented):
                found = index
        if found is None:
            return None
        return self._entries.pop(found)
