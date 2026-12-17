"""Hand out a Google access token for one owner, refreshed from the Vault-stored grant only when needed.

The access token lives only in this object's memory and is renewed 60 seconds before it expires.
Concurrent callers share one refresh under an asyncio.Lock, and callers that waited for a refresh
that failed get that same failure instead of starting one refresh each. An invalid_grant answer
flips the state to reauth_required and no further refresh is attempted until invalidate() (after a
reconnect); any other Google failure leaves the state refresh_failed and the next call tries again.
"""

import asyncio
import logging
import time
from uuid import UUID

from src.application.ports.connector_credentials import ConnectorCredentialError
from src.infrastructure.google_connectors import oauth
from src.infrastructure.google_connectors.oauth import GoogleAuthError

logger = logging.getLogger(__name__)

REFRESH_MARGIN_SECONDS = 60
STATES = frozenset(
    {"ready", "reauth_required", "vault_unavailable", "refresh_failed", "unknown"}
)


class GoogleTokenProvider:
    """Serve one owner's access token from RAM, refreshing it with single-flight semantics."""

    def __init__(self, store, owner, client, *, transport=None, clock=time.monotonic):
        """Bind the credential store, owner and OAuth client; no I/O happens here."""
        self._store = store
        self._owner = owner if isinstance(owner, UUID) else UUID(str(owner))
        self._client = client
        self._transport = transport
        self._clock = clock
        self._lock = asyncio.Lock()
        self._token = None
        self._expires_at = 0.0
        self._state = "unknown"
        # True when the last load found no stored grant; cleared by invalidate() or a refresh.
        self._missing = False
        # How many refreshes finished, and the (error class, code) of the last one when it failed.
        self._finished = 0
        self._failure = None

    def __repr__(self):
        """Show the state only, never the token."""
        return f"GoogleTokenProvider(state={self._state!r})"

    __str__ = __repr__

    def state(self):
        """Report the last refresh (ready, reauth_required, vault_unavailable, refresh_failed) or unknown; no I/O."""
        return self._state

    def missing(self):
        """Whether the last load found no stored grant (since the last invalidate); no I/O."""
        return self._missing

    def invalidate(self, *, missing=False):
        """Forget the cached token and any reauth verdict; the next call loads the stored grant again.

        ``missing=True`` (after a disconnect deleted the grant) records that no grant is stored,
        so ``missing()`` is true at once instead of after the next failed load.
        """
        self._token = None
        self._expires_at = 0.0
        self._state = "unknown"
        self._failure = None
        self._missing = missing is True

    def _fresh(self):
        """Whether the cached token is still usable with the refresh margin."""
        return (
            self._token is not None
            and self._clock() < self._expires_at - REFRESH_MARGIN_SECONDS
        )

    async def access_token(self):
        """Return a usable access token, refreshing at most once for all concurrent callers."""
        if self._fresh():
            return self._token
        seen = self._finished
        async with self._lock:
            if self._fresh():
                return self._token
            if self._state == "reauth_required":
                raise GoogleAuthError("google_reauth_required")
            if self._finished != seen and self._failure is not None:
                # A refresh finished and failed while this caller waited: share its outcome.
                kind, code = self._failure
                raise kind(code)
            try:
                return await self._refresh()
            finally:
                self._finished += 1

    async def _refresh(self):
        """Load the stored grant and exchange its refresh token; the caller holds the lock."""
        self._token = None
        self._failure = None
        try:
            credentials = await self._store.load(self._owner)
        except ConnectorCredentialError as error:
            if error.code == "connector_record_invalid":
                self._state = "reauth_required"
            elif error.code == "connector_not_connected":
                self._state = "unknown"
                self._missing = True
            else:
                self._state = "vault_unavailable"
            self._failure = (ConnectorCredentialError, error.code)
            logger.info("connector_google_token outcome=%s", error.code)
            raise
        self._missing = False
        if credentials.client_id != self._client.client_id:
            # The grant belongs to another OAuth client; only a new login can fix it.
            self._state = "reauth_required"
            self._failure = (GoogleAuthError, "google_reauth_required")
            logger.info("connector_google_token outcome=client_mismatch")
            raise GoogleAuthError("google_reauth_required")
        started = self._clock()
        try:
            grant = await oauth.refresh(
                self._client,
                credentials.refresh_token,
                transport=self._transport,
                allowed=credentials.granted_scopes,
            )
        except GoogleAuthError as error:
            self._state = (
                "reauth_required"
                if error.code == "google_reauth_required"
                else "refresh_failed"
            )
            self._failure = (GoogleAuthError, error.code)
            logger.info("connector_google_token outcome=%s", error.code)
            raise
        self._token = grant.access_token
        self._expires_at = started + grant.expires_in
        self._state = "ready"
        logger.info("connector_google_token outcome=refreshed")
        return self._token
