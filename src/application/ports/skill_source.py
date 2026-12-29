"""Describe SKILL.md skills trusted by filesystem ownership; a skill grants no tool or right (ADR-210 §5.1)."""

from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

Scope = Literal["user", "workspace"]
Tier = Literal["owner", "third_party"]
State = Literal[
    "ok",
    "shadowed",
    "invalid_frontmatter",
    "too_large",
    "symlink",
    "not_owner",
    "unsafe_permissions",
    "name_mismatch",
    "scan_limit",
]
RootKind = Literal["config", "workspace_aevra", "workspace_claude"]

# Scopes in precedence order (user > workspace, ADR-210 §5.2 and S7).
SCOPES = ("user", "workspace")
# Root kinds in precedence order; within the workspace scope .aevra wins over .claude.
ROOT_KINDS = ("config", "workspace_aevra", "workspace_claude")
STATES = (
    "ok",
    "shadowed",
    "invalid_frontmatter",
    "too_large",
    "symlink",
    "not_owner",
    "unsafe_permissions",
    "name_mismatch",
    "scan_limit",
)
# user is text the owner wrote; workspace may come from a clone.
SCOPE_TIER = {"user": "owner", "workspace": "third_party"}

# Bounds of one SKILL.md (ADR-210 S4).
MAX_SKILL_FILE_BYTES = 256 * 1024
MAX_SKILL_BODY_BYTES = 12000
# Finite skill codes of ADR-210 §7.4 (A adds their texts to STATUS, codes.js and api.js).
SKILL_ERROR_CODES = frozenset(
    {
        "skill_not_found",
        "skill_invalid_frontmatter",
        "skill_name_mismatch",
        "skill_too_large",
        "skill_unsafe_permissions",
        "skill_not_owner",
        "skill_symlink",
        "skill_scan_limit",
        "skill_exists",
        "skill_conflict",
        "skill_read_only",
        "skill_legacy",
    }
)


def tier_of(scope: str) -> Tier:
    """Return the trust tier of a scope; an unknown scope is refused."""
    if scope not in SCOPE_TIER:
        raise ValueError("skill_scope_invalid")
    return SCOPE_TIER[scope]


class SkillLibraryError(RuntimeError):
    """Carry one finite skill code from SKILL_ERROR_CODES; the message never holds skill text."""

    def __init__(self, code: str):
        if code not in SKILL_ERROR_CODES:
            raise ValueError("skill_error_code_invalid")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class SkillEntry:
    """Describe one scanned skill without its body; refused entries keep their state for the UI."""

    scope: Scope
    name: str
    description: str
    tier: Tier
    state: State
    root_kind: RootKind
    bytes: int
    raw_sha256: str
    has_files: bool
    ignored_keys: tuple[str, ...]
    # Set only for the workspace scope.
    workspace_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class SkillDoc:
    """Hold one loaded skill; duck-compatible with SkillManifest (instructions, raw_sha256)."""

    entry: SkillEntry
    # Escaped body, at most MAX_SKILL_BODY_BYTES, with a truncation marker when cut.
    instructions: str
    raw_sha256: str
    truncated: bool


class SkillSource(Protocol):
    """Expose owner-visible skills; implementations refuse unsafe files instead of reading them."""

    def entries(self, owner: UUID, workspace_id: UUID | None) -> tuple[SkillEntry, ...]:
        """Return every entry of every enabled root, refused and shadowed ones included."""
        ...

    def get(
        self, owner: UUID, workspace_id: UUID | None, scope: Scope, name: str
    ) -> SkillDoc:
        """Return the escaped body of one ok winner, or raise SkillLibraryError."""
        ...
