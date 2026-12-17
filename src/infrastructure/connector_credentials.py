"""Store per-owner Google connector credentials in Vault KV v2 under a least-privilege AppRole.

Every operation logs in with the AppRole file, performs exactly one KV call and revokes its token in
a finally block, including on cancellation. Nothing here is wired at startup.
"""

import asyncio
import logging
import re
from uuid import UUID

from src.application.ports.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentials,
    ConnectorStatus,
)
from src.infrastructure.vault_kv import MOUNT_PATTERN, read_approle_file

logger = logging.getLogger(__name__)

PREFIX_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,62}(/[a-z][a-z0-9_-]{0,62}){0,7}$")
RECORD_KEYS = frozenset(
    {
        "schema",
        "refresh_token",
        "client_id",
        "client_secret",
        "granted_scopes",
        "obtained_at",
    }
)
_background = set()


def owner_path(prefix, owner):
    """Build the record path from the fixed prefix and the canonical UUID text only."""
    if isinstance(owner, UUID):
        canonical = str(owner)
    elif type(owner) is str:
        try:
            canonical = str(UUID(owner))
        except ValueError:
            raise ValueError("owner must be a UUID") from None
    else:
        raise ValueError("owner must be a UUID")
    return f"{prefix}/{canonical}"


def record_to_credentials(data):
    """Decode a stored payload into ConnectorCredentials or raise connector_record_invalid."""
    if type(data) is not dict or set(data) != RECORD_KEYS:
        raise ConnectorCredentialError("connector_record_invalid")
    scopes = data["granted_scopes"]
    if type(scopes) is not list:
        raise ConnectorCredentialError("connector_record_invalid")
    return ConnectorCredentials(
        refresh_token=data["refresh_token"],
        client_id=data["client_id"],
        client_secret=data["client_secret"],
        granted_scopes=tuple(scopes),
        obtained_at=data["obtained_at"],
        schema=data["schema"],
    )


def credentials_to_record(credentials):
    """Encode ConnectorCredentials into the closed stored payload."""
    if type(credentials) is not ConnectorCredentials:
        raise ConnectorCredentialError("connector_record_invalid")
    return {
        "schema": credentials.schema,
        "refresh_token": credentials.refresh_token,
        "client_id": credentials.client_id,
        "client_secret": credentials.client_secret,
        "granted_scopes": list(credentials.granted_scopes),
        "obtained_at": credentials.obtained_at,
    }


def _keep(task):
    """Hold a strong reference to a background task until it finishes."""
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _revoke_quietly(kv, token, stage):
    """Revoke a token and log only the outcome; the short token TTL bounds any failure."""
    try:
        await kv.revoke_self(token)
    except asyncio.CancelledError:
        logger.warning("connector_vault_revoke_cancelled stage=%s", stage)
        raise
    except Exception:
        logger.warning("connector_vault_revoke_failed stage=%s", stage)


def _revoke_after_login(kv, login_task):
    """Revoke the token of a login whose caller was cancelled, once that login completes."""

    def done(task):
        if task.cancelled() or task.exception() is not None:
            return
        _keep(
            asyncio.ensure_future(_revoke_quietly(kv, task.result(), "cancelled_login"))
        )

    login_task.add_done_callback(done)


class VaultConnectorCredentialStore:
    """Implement ConnectorCredentialStore on Vault KV v2 with one short-lived AppRole token per operation."""

    def __init__(
        self, approle_file, kv, mount="secret", prefix="aevra/connector/google"
    ):
        """Bind configuration only; no file, network or Vault access happens here."""
        if type(mount) is not str or not MOUNT_PATTERN.fullmatch(mount):
            raise ConnectorCredentialError("vault_config_invalid")
        if type(prefix) is not str or not PREFIX_PATTERN.fullmatch(prefix):
            raise ConnectorCredentialError("vault_config_invalid")
        self._approle_file = approle_file
        self._kv = kv
        self._mount = mount
        self._prefix = prefix

    async def _login(self):
        """Log in with the AppRole file; a cancelled caller still gets the issued token revoked."""
        role = read_approle_file(self._approle_file)
        login_task = asyncio.ensure_future(
            self._kv.approle_login(role.role_id, role.secret_id)
        )
        try:
            return await asyncio.shield(login_task)
        except asyncio.CancelledError:
            # The event loop keeps only weak references to tasks; hold this one until it finishes.
            _keep(login_task)
            _revoke_after_login(self._kv, login_task)
            raise

    async def _run(self, operation, action):
        """Run login, one KV action and revoke-self in finally; log only the operation and outcome.

        An unexpected exception becomes vault_unavailable raised outside the except block, so the
        original exception (which may hold request headers or secret values) is not chained.
        """
        unexpected = False
        try:
            token = await self._login()
            try:
                result = await action(token)
            finally:
                revoke = asyncio.ensure_future(
                    _revoke_quietly(self._kv, token, operation)
                )
                _keep(revoke)
                await asyncio.shield(revoke)
        except asyncio.CancelledError:
            logger.info("connector_credentials op=%s outcome=cancelled", operation)
            raise
        except ConnectorCredentialError as error:
            logger.info("connector_credentials op=%s outcome=%s", operation, error.code)
            raise
        except Exception:
            unexpected = True
        if unexpected:
            logger.info(
                "connector_credentials op=%s outcome=vault_unavailable", operation
            )
            raise ConnectorCredentialError("vault_unavailable")
        logger.info("connector_credentials op=%s outcome=ok", operation)
        return result

    async def load(self, owner):
        """Return the owner's current credentials or raise connector_not_connected."""
        path = owner_path(self._prefix, owner)

        async def action(token):
            record = await self._kv.read(token, self._mount, path)
            return record_to_credentials(record.data)

        return await self._run("load", action)

    async def save(self, owner, credentials, *, expected_version):
        """Write a new version guarded by check-and-set; return the new version number."""
        path = owner_path(self._prefix, owner)
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer")
        payload = credentials_to_record(credentials)

        async def action(token):
            return await self._kv.write_cas(
                token, self._mount, path, payload, expected_version
            )

        return await self._run("save", action)

    async def delete(self, owner):
        """Remove every version and the metadata of the owner's record."""
        path = owner_path(self._prefix, owner)

        async def action(token):
            await self._kv.delete_metadata(token, self._mount, path)

        await self._run("delete", action)

    async def status(self, owner):
        """Return metadata only; an absent record reports connected=False with version 0."""
        path = owner_path(self._prefix, owner)

        async def action(token):
            try:
                metadata = await self._kv.read_metadata(token, self._mount, path)
            except ConnectorCredentialError as error:
                if error.code == "connector_not_connected":
                    return ConnectorStatus(False, 0, None)
                raise
            return ConnectorStatus(
                metadata.current_live and metadata.current_version > 0,
                metadata.current_version,
                metadata.updated_time,
            )

        return await self._run("status", action)
