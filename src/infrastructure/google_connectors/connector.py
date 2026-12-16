"""Coordinate the Google connect, callback, status and disconnect steps for each owner.

Order matters for safety: a replaced grant of another OAuth client is revoked only after the new one
is stored, and a disconnect revokes at Google before the Vault record is deleted, so a failed revoke
leaves the record in place for a retry.

A replaced refresh token of the same OAuth client is not revoked: Google revokes the whole grant of
a client and account, so when the owner reconnects with the same Google account that revoke would
also kill the refresh token just stored, and nothing in 8.3b would show it (ADR-213 section 16).
"""

import logging
import time
from datetime import UTC, datetime
from uuid import UUID

from src.application.ports.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentials,
)
from src.infrastructure.google_connectors import oauth
from src.infrastructure.google_connectors.oauth import (
    ISSUER,
    SCOPES,
    GoogleAuthError,
    origin_key,
)
from src.infrastructure.google_connectors.pending import PendingLogins
from src.infrastructure.google_connectors.tokens import GoogleTokenProvider

logger = logging.getLogger(__name__)


def _owner(value):
    """Normalize an owner to a UUID."""
    return value if isinstance(value, UUID) else UUID(str(value))


def _now_text():
    """The current UTC time as an ISO 8601 string with an offset."""
    return datetime.now(UTC).isoformat(timespec="seconds")


class GoogleConnector:
    """Run the OAuth web flow against a credential store; holds no token outside the providers' RAM."""

    def __init__(
        self,
        client,
        store,
        *,
        transport=None,
        clock=time.monotonic,
        now=_now_text,
        pending=None,
    ):
        """Bind configuration; no file, network or Vault access happens here."""
        self.client = client
        self.store = store
        self._transport = transport
        self._clock = clock
        self._now = now
        self.pending = pending if pending is not None else PendingLogins(clock=clock)
        self._providers = {}

    def provider(self, owner):
        """The owner's token provider, created on first use."""
        owner = _owner(owner)
        provider = self._providers.get(owner)
        if provider is None:
            provider = GoogleTokenProvider(
                self.store,
                owner,
                self.client,
                transport=self._transport,
                clock=self._clock,
            )
            self._providers[owner] = provider
        return provider

    def redirect_for(self, origin):
        """The single registered callback URI on the origin the browser used, else google_redirect_not_registered."""
        key = origin_key(origin)
        matches = [
            uri
            for uri in self.client.redirect_uris
            if key is not None and origin_key(uri) == key
        ]
        if len(matches) != 1:
            raise GoogleAuthError("google_redirect_not_registered")
        return matches[0]

    def start(self, owner, origin):
        """Record a pending login and return Google's consent URL for it."""
        owner = _owner(owner)
        redirect_uri = self.redirect_for(origin)
        entry = self.pending.start(owner, redirect_uri)
        logger.info("connector_google_start owner_id=%s", owner)
        return oauth.authorization_url(
            self.client, redirect_uri, SCOPES, entry.state, entry.challenge
        )

    async def complete(self, *, state, code, iss=None, error=None):
        """Finish a login from the callback values; returns the owner whose grant was stored.

        The one-time state is consumed first, so a replayed or failed callback can never be retried.
        """
        entry = self.pending.consume(state)
        if entry is None:
            raise GoogleAuthError("google_state_invalid")
        if error is not None:
            raise GoogleAuthError(
                "google_consent_denied"
                if error == "access_denied"
                else "google_token_failed"
            )
        if iss is not None and iss != ISSUER:
            raise GoogleAuthError("google_state_invalid")
        if code is None:
            raise GoogleAuthError("google_token_failed")
        grant = await oauth.exchange_code(
            self.client,
            code,
            entry.verifier,
            entry.redirect_uri,
            transport=self._transport,
        )
        if grant.refresh_token is None:
            raise GoogleAuthError("google_no_refresh_token")
        credentials = ConnectorCredentials(
            refresh_token=grant.refresh_token,
            client_id=self.client.client_id,
            client_secret=self.client.client_secret,
            granted_scopes=grant.scopes,
            obtained_at=self._now(),
        )
        await self._store_replacing(entry.owner, credentials)
        logger.info(
            "connector_google_connected owner_id=%s scopes=%d",
            entry.owner,
            len(grant.scopes),
        )
        return entry.owner

    async def _store_replacing(self, owner, credentials):
        """Save with check-and-set; then revoke a replaced token only when another client issued it."""
        status = await self.store.status(owner)
        previous = None
        if status.connected:
            try:
                previous = await self.store.load(owner)
            except ConnectorCredentialError as error:
                if error.code not in (
                    "connector_not_connected",
                    "connector_record_invalid",
                ):
                    raise
        await self.store.save(owner, credentials, expected_version=status.version)
        self.provider(owner).invalidate()
        if previous is None or previous.refresh_token == credentials.refresh_token:
            return
        if previous.client_id == credentials.client_id:
            # The same client may hold the same account's grant: revoking the old token would
            # revoke the new one too. A disconnect still revokes the grant and deletes every version.
            logger.info("connector_google_replace_revoke outcome=skipped_same_client")
            return
        try:
            await oauth.revoke(previous.refresh_token, transport=self._transport)
        except GoogleAuthError as error:
            # The new grant is stored; the old token stays valid at Google until it lapses.
            logger.warning("connector_google_replace_revoke outcome=%s", error.code)
            return
        logger.info("connector_google_replace_revoke outcome=ok")

    async def status(self, owner):
        """Report enabled, connected, granted scopes and a finite reason; never a token."""
        owner = _owner(owner)
        try:
            record = await self.store.load(owner)
        except ConnectorCredentialError as error:
            if error.code == "connector_not_connected":
                return dict(enabled=True, connected=False, scopes=[], reason=None)
            if error.code == "connector_record_invalid":
                return dict(
                    enabled=True, connected=True, scopes=[], reason="reauth_required"
                )
            return dict(enabled=True, connected=False, scopes=[], reason=error.code)
        reason = None
        if (
            self.provider(owner).state() == "reauth_required"
            or record.client_id != self.client.client_id
        ):
            reason = "reauth_required"
        return dict(
            enabled=True,
            connected=True,
            scopes=list(record.granted_scopes),
            reason=reason,
        )

    async def disconnect(self, owner):
        """Revoke at Google, then delete the Vault record; True if a record was removed."""
        owner = _owner(owner)
        try:
            record = await self.store.load(owner)
        except ConnectorCredentialError as error:
            if error.code == "connector_not_connected":
                self.provider(owner).invalidate(missing=True)
                return False
            if error.code != "connector_record_invalid":
                raise
            # An unreadable record has no token to revoke; deleting it is the only way out.
            record = None
        if record is not None:
            await oauth.revoke(record.refresh_token, transport=self._transport)
        await self.store.delete(owner)
        # No grant is stored now: the chat tools hide until the owner connects again.
        self.provider(owner).invalidate(missing=True)
        logger.info("connector_google_disconnected owner_id=%s", owner)
        return True
