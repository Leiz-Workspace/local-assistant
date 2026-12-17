"""Describe per-owner connector credentials and the store port without exposing secret values."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

CONNECTOR_ERROR_CODES = frozenset(
    {
        "vault_unavailable",
        "vault_config_invalid",
        "vault_root_token_refused",
        "connector_not_connected",
        "connector_record_invalid",
        "vault_cas_conflict",
    }
)
RECORD_SCHEMA = 1
MAX_REFRESH_TOKEN_CHARS = 4096
MAX_CLIENT_FIELD_CHARS = 512
MAX_SCOPES = 16
MAX_SCOPE_CHARS = 256
MAX_TIMESTAMP_CHARS = 64


class ConnectorCredentialError(Exception):
    """Report one finite credential-store outcome that never carries secret material."""

    def __init__(self, code):
        """Restrict the public code to the closed set; unknown codes collapse to vault_unavailable."""
        if type(code) is not str or code not in CONNECTOR_ERROR_CODES:
            code = "vault_unavailable"
        super().__init__(code)
        self.code = code

    def __repr__(self):
        """Show only the finite code."""
        return f"ConnectorCredentialError({self.code!r})"


def _token_text(value, limit):
    """Accept printable ASCII without whitespace, bounded in length."""
    return (
        type(value) is str
        and 1 <= len(value) <= limit
        and all(33 <= ord(char) <= 126 for char in value)
    )


@dataclass(frozen=True, slots=True, repr=False)
class ConnectorCredentials:
    """Carry one owner's long-lived connector grant; validated on construction, redacted in repr and str."""

    refresh_token: str
    client_id: str
    client_secret: str
    granted_scopes: tuple[str, ...]
    obtained_at: str
    schema: int = RECORD_SCHEMA

    def __post_init__(self):
        """Refuse any field outside the closed record shape with connector_record_invalid."""
        if type(self.schema) is not int or self.schema != RECORD_SCHEMA:
            raise ConnectorCredentialError("connector_record_invalid")
        if not _token_text(self.refresh_token, MAX_REFRESH_TOKEN_CHARS):
            raise ConnectorCredentialError("connector_record_invalid")
        if not _token_text(self.client_id, MAX_CLIENT_FIELD_CHARS):
            raise ConnectorCredentialError("connector_record_invalid")
        if not _token_text(self.client_secret, MAX_CLIENT_FIELD_CHARS):
            raise ConnectorCredentialError("connector_record_invalid")
        scopes = self.granted_scopes
        # Item types are checked before set() so an unhashable entry cannot raise TypeError.
        if (
            type(scopes) is not tuple
            or not 1 <= len(scopes) <= MAX_SCOPES
            or not all(_token_text(scope, MAX_SCOPE_CHARS) for scope in scopes)
            or len(set(scopes)) != len(scopes)
        ):
            raise ConnectorCredentialError("connector_record_invalid")
        stamp = self.obtained_at
        if type(stamp) is not str or not 1 <= len(stamp) <= MAX_TIMESTAMP_CHARS:
            raise ConnectorCredentialError("connector_record_invalid")
        parsed = None
        try:
            parsed = datetime.fromisoformat(stamp)
        except ValueError:
            pass
        if parsed is None or parsed.tzinfo is None:
            raise ConnectorCredentialError("connector_record_invalid")

    def __repr__(self):
        """Show only non-secret shape facts."""
        return (
            f"ConnectorCredentials(schema={self.schema}, "
            f"scopes={len(self.granted_scopes)}, obtained_at={self.obtained_at!r}, "
            "refresh_token=<redacted>, client_id=<redacted>, client_secret=<redacted>)"
        )

    __str__ = __repr__


@dataclass(frozen=True, slots=True)
class ConnectorStatus:
    """Report record metadata only: whether a live version exists, its version and update time."""

    connected: bool
    version: int
    updated_at: str | None


class ConnectorCredentialStore(Protocol):
    """Persist one connector grant per owner; every failure is a ConnectorCredentialError."""

    async def load(self, owner: UUID) -> ConnectorCredentials:
        """Return the owner's current record or raise connector_not_connected."""
        ...

    async def save(
        self, owner: UUID, credentials: ConnectorCredentials, *, expected_version: int
    ) -> int:
        """Write a new version only if the current version equals expected_version (0 creates); return it."""
        ...

    async def delete(self, owner: UUID) -> None:
        """Remove every version and the metadata of the owner's record."""
        ...

    async def status(self, owner: UUID) -> ConnectorStatus:
        """Return metadata only; never reads the secret payload."""
        ...
