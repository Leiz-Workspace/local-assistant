# ADR-210 step 0: shared interfaces (to be folded into ADR-210)

> **2026-12-29: partly removed by [ADR-248](248-fewer-switches.md);** see the note at the top of ADR-210.

Status: landed in the worktree on branch `feat/aevra-p5-skills-router` (base P4 `e3ec571`), not committed.
Scope: the names and signatures that agents A, B, C and D import from each other, so they can work in parallel. Every item is inert: no request, catalog, schema or route changes. `benchmarks/tests/test_tpe2_request_identity_p4.py` stays green.

Not part of this step:
- C0 (capabilities golden capture and `src/application/services/capabilities.py`) belongs to agent C.
- The `compose_decision_base` / `append_host_blocks` split of `build_action_request` belongs to agent D (shared-file protocol).

After step 0 the owner of each file below may extend it. Renaming or removing a name listed here needs a note to every agent that imports it.

## 1. `apps/harness/assistant_flags.py` (owner A; ADR-210 §5.9, §17)

Constants:

| Name | Value |
|---|---|
| `SKILLS_CLAUDE_DIR_ENV` | `"ASSISTANT_SKILLS_CLAUDE_DIR"` |
| `SKILL_CATALOG_ENV` | `"ASSISTANT_SKILL_CATALOG"` |
| `TRANSFORM_TOOLS_ENV` | `"ASSISTANT_AGENT_TRANSFORM_TOOLS"` |
| `AGENT_ROUTER_ENV` | `"ASSISTANT_AGENT_ROUTER"` |
| `FLAGS` | `(("skills_claude_dir", …), ("skill_catalog", …), ("transform_tools", …), ("agent_router", …))`, reader name and variable in §17 order |
| `FLAG_VALUES` | `frozenset({"", "0", "1"})` |

Readers. Each takes an optional mapping, defaulting to `os.environ`, and returns a `bool`:

```python
def skills_claude_dir(environ=None) -> bool
def skill_catalog(environ=None) -> bool
def transform_tools(environ=None) -> bool
def agent_router(environ=None) -> bool
def read_all(environ=None) -> dict[str, bool]   # keys: the reader names of FLAGS
```

- An unset variable, `""` and `"0"` mean off. Only the exact value `"1"` means on.
- Any other value raises `RuntimeError("<reader name>_flag_invalid")`, for example `skill_catalog_flag_invalid`.
- Every flag defaults to off.
- Readers read the environment on every call, as `agent_mode()` does. B and D call the readers and never read the environment themselves.
- A must still call `assistant_flags.read_all()` once at startup (`main.py` lifespan, next to `agent_mode()`) so that a bad value stops the stack, and add the four keys to `scripts/aevra_stack.py`, `stacks/common.env.example` and the runbook. This is not done in step 0.

## 2. `src/application/ports/skill_source.py` (owner A; ADR-210 §5.1, S4, §6.1-§6.3, §7.4)

Types:

```python
Scope = Literal["user", "workspace", "claude"]
Tier = Literal["owner", "third_party"]
State = Literal["ok", "shadowed", "invalid_frontmatter", "too_large", "symlink",
                "not_owner", "unsafe_permissions", "name_mismatch", "scan_limit"]
RootKind = Literal["config", "workspace_aevra", "workspace_claude", "claude"]
```

Constants:

| Name | Value | Used by |
|---|---|---|
| `SCOPES` | `("user", "workspace", "claude")`, precedence order | A |
| `ROOT_KINDS` | `("config", "workspace_aevra", "workspace_claude", "claude")`, precedence order | A |
| `STATES` | the 9 states of `State`, `"ok"` first | A, UI |
| `SCOPE_TIER` | `{"user": "owner", "workspace": "third_party", "claude": "third_party"}` | A, B |
| `MAX_SKILL_FILE_BYTES` | `256 * 1024` (S4, PUT cap) | A |
| `MAX_SKILL_BODY_BYTES` | `12000` (S4, delivered body) | A, B |
| `MAX_CATALOG_BYTES` | `2400` (§6.2) | A (`catalog_rows`), B |
| `MAX_CATALOG_DESCRIPTION_BYTES` | `120` (§6.2) | A, B |
| `MAX_LOADED_SKILLS` | `2` (§6.3, a third load gives `skill_load_limit`) | B |
| `MAX_SKILL_READ_FILE_BYTES` | `64 * 1024` (S4) | A |
| `MAX_SKILL_READ_CHUNK_BYTES` | `6000` (§6.3) | A, B |
| `MAX_SKILL_READ_PATH_BYTES` | `255` (S9, schema `maxLength`) | A, B |
| `MAX_SKILL_READ_OFFSET` | `65536` (§6.3, schema `maximum`) | B |
| `SKILL_ERROR_CODES` | `frozenset` of the 17 skill codes of §7.4 | A, C (`STATUS`), B |

Functions and classes:

```python
def tier_of(scope: str) -> Tier                 # ValueError("skill_scope_invalid") for an unknown scope

class SkillLibraryError(RuntimeError):
    def __init__(self, code: str)               # code must be in SKILL_ERROR_CODES, else ValueError("skill_error_code_invalid")
    code: str

@dataclass(frozen=True, slots=True)
class SkillEntry:
    scope: Scope; name: str; description: str; tier: Tier; state: State
    root_kind: RootKind; bytes: int; raw_sha256: str; has_files: bool
    ignored_keys: tuple[str, ...]
    workspace_id: UUID | None = None            # set only for the workspace scope

@dataclass(frozen=True, slots=True)
class SkillDoc:                                 # duck-compatible with SkillManifest: instructions, raw_sha256
    entry: SkillEntry; instructions: str; raw_sha256: str; truncated: bool

@dataclass(frozen=True, slots=True)
class SkillFileChunk:                           # skill.read_file result
    scope: Scope; name: str; path: str; offset: int; text: str
    next_offset: int | None                     # None when the file ended in this chunk
    file_bytes: int

@dataclass(frozen=True, slots=True)
class SkillCatalogRow:
    name: str; description: str                 # name "" marks the final "+k more skills; ask the user" row
    def as_json(self) -> dict[str, str]         # {"name": ..., "description": ...}

@dataclass(frozen=True, slots=True)
class SkillView:                                # one agent turn's catalog (§6.1); default empty and inert
    catalog: tuple[SkillCatalogRow, ...] = ()   # trimmed rows, "+k more" row last when present
    names: tuple[str, ...] = ()                 # skill.load enum; never contains ""
    entries: tuple[SkillEntry, ...] = ()        # winners behind names, same order
    source: SkillSource | None = None           # the library serving get/read_file this turn
    workspace_id: UUID | None = None
    empty: bool                                 # property: not names
    def entry(self, name: str) -> SkillEntry | None

EMPTY_SKILL_VIEW = SkillView()

class SkillSource(Protocol):
    def entries(self, owner: UUID, workspace_id: UUID | None) -> tuple[SkillEntry, ...]
    def get(self, owner: UUID, workspace_id: UUID | None, scope: Scope, name: str) -> SkillDoc
    def read_file(self, owner: UUID, workspace_id: UUID | None, scope: Scope, name: str,
                  path: str, offset: int) -> SkillFileChunk
```

Agreed boundaries:
- A implements `SkillSource` as `src/infrastructure/skill_library.SkillLibrary`. A also implements the pure `catalog_rows(...)` there (§6.2). It returns `SkillCatalogRow` rows plus the loadable names.
- B builds the `SkillView` in `routes.run_agent_registry`, only when `assistant_flags.skill_catalog()` is true, and otherwise passes `EMPTY_SKILL_VIEW` or `None`.
- `ProductHarness.resolve_skill(owner, workspace_id, scope, name) -> SkillDoc` (A, §5.8) raises `SkillLibraryError`.

## 3. `src/application/services/capability_router.py` (owner D; ADR-210 §10)

This is a name-only stub. D adds the enum construction, the schema, the parser and `widen`.

| Name | Value |
|---|---|
| `ROUTE_NONE` | `"none"` |
| `ROUTE_IMAGE` | `"image"` |
| `ROUTE_COMPUTE` | `"compute"` |
| `ROUTE_MEMORY` | `"memory"` |
| `ROUTE_CONVERT` | `"convert"` |
| `ROUTE_EDIT_DOCX` | `"edit_docx"` |
| `ROUTE_DOCUMENT_PREFIX` | `"document:"`, followed by one ready creation kind taken from capability data |
| `ROUTE_SKILL_PREFIX` | `"skill:"`, followed by one name of `SkillView.names` |
| `ROUTE_GROUPS` | `("none", "image", "compute", "memory", "convert", "edit_docx")`; `web` and `file` are absent on purpose |
| `MAX_SKILL_ROUTES` | `24` |
| `ROUTER_SECONDS` | `3` |
| `ROUTER_OUTCOMES` | `("ok", "timeout", "invalid", "busy", "error")` |
| `DELIBERATE_RAISES` | `frozenset({"fast", "balanced", "auto"})` |
| `DELIBERATE_PRESET` | `"deep"` |

```python
@dataclass(frozen=True, slots=True)
class Route:
    group: str = "none"
    deliberate: bool = False
    document_kind: str | None     # property: kind of "document:<kind>", else None
    skill_name: str | None        # property: name of "skill:<name>", else None

NO_ROUTE = Route()
```

On any non-`ok` outcome the router gives `route=None`, not `NO_ROUTE`. Both must leave the registry unchanged.

`ROUTER_BLOCK`, `ROUTER_TOKENS` and the router schema live in `apps/harness/inference.py` (D's region, §15.4). They are not part of step 0.

## 4. `ToolRegistry.__init__` keywords (`src/application/services/tool_registry.py`)

These keywords are appended after `workspace_tools=None`. They are stored on the instance and nothing reads them yet, so `_build`, `catalog()`, `creation_seconds()` and `code_seconds()` are unchanged:

| Keyword | Default | Stored as | Owner |
|---|---|---|---|
| `skill_view` | `None` | `self.skill_view` (as given; a `SkillView` or `None`) | B |
| `transform_tools` | `None` | `self.transform_tools` (as given) | B |
| `transform_sources` | `()` | `self.transform_sources = tuple(...)`; each item `{id, name, suffix}` (§9.1) | B |
| `transform_intent` | `None` | `self.transform_intent` (a `transform_intent.TransformIntent` or `None`) | B |
| `attachments` | `()` | `self.attachments = tuple(...)`; attachment names, as in `chat_tools.ToolCall.attachments` | B |
| `attachment_ids` | `()` | `self.attachment_ids = tuple(...)`; kept-upload ids or None, same order | B |
| `route` | `None` | `self.route` (a `capability_router.Route` or `None`) | D (`_apply_route`) |

- `skill_registry=` and `installed_skill=` are unchanged in step 0. B removes them from the chat call in `routes.run_agent_registry` after checking with grep (§6.1).
- `routes.run_agent_registry` passes none of the new keywords yet. B adds its keywords to the `ToolRegistry(...)` call there, and D adds `route=`.

## 5. Tests added in step 0

- `tests/test_assistant_flags.py` (A extends it): §17 names, off by default, only exact `1` is on, invalid values raise `<name>_flag_invalid`, process-environment default, `read_all`.
- `tests/test_p5_step0_interfaces.py`: the port constants and dataclasses, the `SkillLibraryError` code check, `SkillView` resolution, the router names and `Route` parts, and the new `ToolRegistry` keywords. With non-empty values for every keyword, the test checks that `catalog()` JSON, `creation_seconds()` and `code_seconds()` are byte-equal to a registry built without them (creation flags off and all on). Owners may move these cases into their own test files.
