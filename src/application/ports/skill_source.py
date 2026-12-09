"""Describe SKILL.md skills trusted by filesystem ownership; a skill grants no tool or right (ADR-210 §5.1)."""

from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

Scope = Literal["user", "workspace", "claude"]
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
RootKind = Literal["config", "workspace_aevra", "workspace_claude", "claude"]

# Scopes in precedence order (user > workspace > claude, ADR-210 §5.2 and S7).
SCOPES = ("user", "workspace", "claude")
# Root kinds in precedence order; within the workspace scope .aevra wins over .claude.
ROOT_KINDS = ("config", "workspace_aevra", "workspace_claude", "claude")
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
# user is text the owner wrote; workspace and claude may come from a clone or a sync tool.
SCOPE_TIER = {"user": "owner", "workspace": "third_party", "claude": "third_party"}

# Bounds shared by the adapter (A) and the disclosure path (B); ADR-210 S4, §6.2, §6.3.
MAX_SKILL_FILE_BYTES = 256 * 1024
MAX_SKILL_BODY_BYTES = 12000
MAX_CATALOG_BYTES = 2400
MAX_CATALOG_DESCRIPTION_BYTES = 120
MAX_LOADED_SKILLS = 2
MAX_SKILL_READ_FILE_BYTES = 64 * 1024
MAX_SKILL_READ_CHUNK_BYTES = 6000
MAX_SKILL_READ_PATH_BYTES = 255
MAX_SKILL_READ_OFFSET = 65536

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
        "skill_load_limit",
        "skill_file_not_found",
        "skill_file_too_large",
        "skill_file_binary",
        "skill_path_invalid",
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


@dataclass(frozen=True, slots=True)
class SkillFileChunk:
    """Hold one bounded text chunk of a file inside a loaded skill's directory (skill.read_file)."""

    scope: Scope
    name: str
    # The validated relative path inside the skill directory.
    path: str
    offset: int
    # At most MAX_SKILL_READ_CHUNK_BYTES of UTF-8 text; always untrusted.
    text: str
    # Where the next chunk starts, or None when the file ended in this chunk.
    next_offset: int | None
    file_bytes: int


@dataclass(frozen=True, slots=True)
class SkillCatalogRow:
    """One model catalog row; the final "+k more" row has an empty name and is not loadable."""

    name: str
    description: str

    def as_json(self) -> dict[str, str]:
        """Return the row as the {"name", "description"} object the catalog block serialises."""
        return {"name": self.name, "description": self.description}


@dataclass(frozen=True, slots=True)
class SkillView:
    """Hold one agent turn's visible skill catalog (ADR-210 §6.1); the default is empty and inert."""

    # Trimmed rows in catalog order, the "+k more" row last when present.
    catalog: tuple[SkillCatalogRow, ...] = ()
    # Loadable winner names (the skill.load enum); excludes the "+k more" row.
    names: tuple[str, ...] = ()
    # The winners behind ``names``, in the same order, so a name resolves to its scope.
    entries: tuple[SkillEntry, ...] = ()
    # The library that serves get/read_file for this turn, None when the view is empty.
    source: "SkillSource | None" = None
    workspace_id: UUID | None = None

    @property
    def empty(self) -> bool:
        """True when no skill is loadable on this turn."""
        return not self.names

    def entry(self, name: str) -> SkillEntry | None:
        """Return the winner entry for a loadable name, or None."""
        for entry in self.entries:
            if entry.name == name:
                return entry
        return None


EMPTY_SKILL_VIEW = SkillView()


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

    def read_file(
        self,
        owner: UUID,
        workspace_id: UUID | None,
        scope: Scope,
        name: str,
        path: str,
        offset: int,
    ) -> SkillFileChunk:
        """Return one bounded text chunk beneath the skill directory, or raise SkillLibraryError."""
        ...
