# ADR-207: Aevra memory v2 (auto-save with undo), AEVRA.md custom instructions

**Date:** 2026-12-08

**Status:** Proposed. The owner made the product decisions on 2026-12-08 (roadmap `docs/progress/AEVRA_OWNER_TEST_ROADMAP_2026-12-08.md`, P2 items 2.1-2.7):
- auto-save with Undo replaces per-fact approval;
- a turn that read outside content falls back to an approval card;
- values that look like secrets are never saved;
- custom instructions are an `AEVRA.md` file in the spirit of `CLAUDE.md`, with one global file and one per workspace.

This document is the implementation spec for three agents (A, B and C, section 11). Nothing here is measured yet.

**Amends:** ADR-203 §5 (effect class of `memory.remember`) and §16, rounds 5 to 7 (memory approval from chat, append semantics, host proposal).

**Relates to:**
- ADR-195 (special-token neutralization, kept);
- ADR-206 (identity, data tags, measured decision bytes, kept);
- ADR-202 (artifact store, per-owner state);
- MEMORY_BACKLOG (the PostgreSQL memory service, D29/D30, untouched).

---

## 1. Context

What exists today (production `0ec0978`, P1 merged):

**The harness memory file.** `src/application/services/harness_memory.py` is one Markdown file per owner, `<ASSISTANT_HARNESS_STATE_DIR>/memory/<owner>.md`, capped at 32 KiB. The live file is 0 bytes.
- It has only `load()` and `remember(approved=True)`. `remember` replaces the whole file.
- Chat reads it on every turn (`routes.chat_options`, then `compose_context(memory=...)`) and frames it as `<memory>` data (ADR-206).
- Answer requests and agent decision requests both carry it when it is not empty (`inference.decide` passes `memory`).

**The only write path** is the agent tool `memory.remember`:
- effect W, grammar `approved: const false`;
- offered beyond the catalog cap only when `creation_intent.memory_intent` matches the user's latest message;
- every call stops the turn with `approval_required`;
- the card then goes through `ApprovalStore`. That needs `ASSISTANT_APPROVAL_ENABLED=1`, a configured workspace, and a 300 s lifetime. The card ends in `POST /memory/remember`, which replaces the whole file.

Nothing saves on its own. `GET /memory` returns only flags and a byte count.

**The Memory panel** (`ui/panels.js` `renderMemory`) reports the PostgreSQL memory service (`SERVICE_CAPABILITIES["memory"]`), which chat never uses. It never shows the content of the file chat reads, so the feature looks unwired.

**Custom instructions** are the browser's "System message mặc định" (`preferences.systemPrompt`):
- it is copied into each new conversation (`app.js:285`) and sent as a client system message;
- it is per device and not on the server;
- the CLI never sees it.

**Admission.** `ProductHarness.admission` is one `asyncio.Lock` shared by chat, `/chat/stream`, the pinned-UI stream, image OCR, generation jobs and runs. llama-server runs `--parallel 1`.

**Principals.** Every route resolves `owner` (a principal UUID) through `owner_service(request)`, either the browser session's `ui_owner` or the bearer principal. All harness state is keyed by that UUID.

**Workspaces** are explicit `(owner_id, workspace_id, root, name)` records:
- loaded from `ASSISTANT_WORKSPACE_CONFIG_FILE`, the 0600 `workspaces.json`, into `WorkspaceCatalog`;
- a root is opened read-only through `ReadonlyWorkspace` (`openat2` beneath the root, no symlinks, `nlink == 1`);
- the web keeps a default workspace UUID in `settings.workspace`; chat does not send it today.

**Measured bytes.** TPE-2 was measured on production at 471/540 with every gate passing (ADR-206 §6). The run used empty memory and no instructions. The decision request is sensitive to its system text byte for byte (ADR-206 §2.5).

## 2. Decision

1. **Memory store v2.** It replaces the single Markdown file with a list of entries:
   - each entry has `scope_id`, `kind`, `origin`, timestamps, `rev` and its source conversation and turn;
   - the store also holds a summary, settings `{use_memory, auto_save}`, a bounded change journal (for Undo) and pending proposals (for tainted turns);
   - everything is one JSON document per owner, written atomically with mode 0600.
2. **Aevra saves on its own.** After a turn completes, one bounded CORE call (the extractor) reads only the user's own words of that turn and proposes add, update or delete operations. The host validates them, filters secrets, checks grounding and deduplicates. It then applies them at once (origin `auto`, or `explicit` when the user asked) and the web shows **"Đã cập nhật bộ nhớ"** with **Hoàn tác**.
3. **`memory.remember` keeps its name, catalog description, effect letter and grammar** (stratum and byte constraint, section 9). Only the host-side effect changes:
   - it applies immediately (new host effect `M`, journaled and undoable);
   - in a tainted turn it creates a proposal instead;
   - the turn no longer stops.
   `ASSISTANT_AGENT_LOOP=propose` still stops every tool, `memory.remember` included, and the stop now creates a memory proposal.
4. **Taint gate (owner decision).** If the turn read outside content, every memory write of that turn becomes a pending proposal. The owner accepts or rejects it on a card. Outside content means attachments, a completed read tool, MCP output or an explicit read command.
5. **Secret filter.** Text that looks like a credential, key, token, card or bank number is never stored. This holds for every origin, owner edits included.
6. **Memory summary.** A debounced CORE call turns the entries into a short summary. The summary is used in prompts only when the entries do not fit the memory budget, and it is always shown in the panel.
7. **Custom instructions as `AEVRA.md`.**
   - The global file is `<ASSISTANT_HARNESS_STATE_DIR>/instructions/<owner>/AEVRA.md`. It is edited in Settings › "Hướng dẫn tùy chỉnh", through `PUT /instructions`, on disk, or with `aevra instructions edit`.
   - The workspace file is `AEVRA.md` at the root of the active workspace. It is read-only through Aevra (edit it in the repository) and loaded when the chat sends that `workspace_id`.
   - Each file is free Markdown, capped at 8 KiB, and cut with an explicit notice beyond that.
   - These are trusted instructions under an instruction header. Memory stays data inside `<memory>`.
8. **Browser migration.** The browser's `preferences.systemPrompt` is migrated once into the global `AEVRA.md` (`POST /instructions/migrate`). Per-conversation system messages keep working.
9. **`/status` and the Memory panel report the harness store.** The PostgreSQL row moves to a diagnostic line (`memory_service`).
10. **Prompt bytes.** With empty memory and empty instructions nothing is added, so every decision, plan and answer request is byte-identical to production. Answer requests (`identity=True`) and agent decision requests both get the instructions block and the memory block when they are not empty.

### Deviations from the roadmap text, with reasons

- **No new agent tools** (`memory.view`, `memory.write`, `memory.delete` in roadmap 2.3).
  - Adding tools changes the catalog, and the measured decision bytes, of every turn where they would be offered.
  - A 9B model rarely calls memory tools on its own (ADR-203 §16, round 7).
  - The extractor covers saving, updating and forgetting from the user's words; the panel covers viewing and editing.
  - `memory.remember` stays the single tool and is unchanged in the catalog.
- **Undo is part of the change journal.** It is not a separate "last auto-save" slot, so several changes in a row stay individually undoable.
- **Approval cards for tainted turns use host-side memory proposals, not `ApprovalStore`.** `ApprovalStore` is process-local, needs `ASSISTANT_APPROVAL_ENABLED=1` and a configured workspace, and expires in 300 s. A proposal created after a turn would expire before the owner sees it. A proposal is accepted only through an authenticated, CSRF-protected owner endpoint that no model or tool can reach. That gives the same property the approval card protects: no tainted content becomes memory without an owner action.

## 3. Trust model and security

### 3.1 Trust levels, highest first

| Source | Trust | Framing in the prompt | Can it change what a turn may do? |
|---|---|---|---|
| Host policy (`MEASURED_POLICY` / `ANSWER_POLICY`) | host | first system text | n/a (authority is host code) |
| Global `AEVRA.md` | owner instructions | `INSTRUCTIONS_HEADER`, then the text; follow within the rules above | No. Tools, grammar, effect classes, approvals and grants stay host code. |
| Workspace `AEVRA.md` | owner-configured project instructions | `WORKSPACE_INSTRUCTIONS_HEADER`; subordinate to the global file | No |
| Per-conversation system message | owner, this conversation | existing `CLIENT_SYSTEM_HEADER` (unchanged) | No |
| Memory entries and summary | data about the user | `MEMORY_HEADER` + `<memory>...</memory>` (ADR-206) | No; data only |
| Tool output, attachments, web pages | untrusted data | `<tool_result>`, `<attachment>`, `<source>` | No; also taints memory writes |

**Why the workspace file is trusted at all.** A workspace exists only because the owner put its root into the 0600 `workspaces.json`, and that is the trust act, as with Claude Code's folder trust.

**Residual risk.** A workspace registered from a third-party clone could carry a hostile `AEVRA.md`. Mitigations:
- it can never grant authority, because the host decides tools, effects, approvals and fetch provenance;
- it is shown in Settings (size, SHA-256, a read-only preview), so the owner can see what is loaded;
- `memory.remember` is offered only when the user's own latest message asks to remember (`memory_intent`, unchanged), so instruction text cannot make the model save memory unprompted;
- the extractor never reads instructions.

### 3.2 Escaping (ADR-195, ADR-206)

- **Memory text** (entries and summary) always goes through `assistant_prompt.data_block("memory", body)`, which applies `quote_host_markers`, then `escape_data_tags`, then `neutralize()`. That is the existing path, unchanged.
- **Instructions text**, both files, goes through `quote_host_markers`, then `escape_data_tags`, then `neutralize()` before it is placed under its header. The text is trusted, but a literal `<memory>`, `</tool_result>`, a pinned special token or a column-0 `[Host: ...]` line in it must not forge a data block, reach the chat template, or pose as a host block.
- **Seal.** The Layer 2 seal (`core_request_seal`) is unchanged and still neutralizes every message.

### 3.3 Taint gate (anti prompt-injection, owner decision)

A turn is **tainted** when, during that turn, the model could read text that is not the user's own words:

| Source | Tainted? |
|---|---|
| `body.attachments` (one or more) | yes |
| explicit `/tool` turn whose tool is not in `UNTAINTED_EXPLICIT_TOOLS = {time, calc, md, csv, docx, xlsx, pdf, pptx, image}` | yes. `search`, `fetch`, `read`, `kb` and `convert` taint. |
| agent step with state `completed` whose tool is not in `UNTAINTED_AGENT_TOOLS = {time.now, calc, memory.remember, skill.load, doc.create_docx, doc.create_pdf, sheet.create_xlsx, deck.create_pptx, file.create_md, file.create_csv, image.generate}` | yes. Web, knowledge, file and MCP reads taint. |
| selected skill and `skill.load` body | no (owner-reviewed by exact hash) |
| history, recall archives, evicted summary | no (the owner's own conversation) |
| global or workspace `AEVRA.md` | no (owner-configured; section 3.1) |

Ghi chú (2026-12-10): hai tập trên chỉ là bản sao để đọc; nguồn duy nhất là `capabilities.untainted_explicit()` và `capabilities.untainted_agent()` (ADR-210), `memory_policy` và `agent_loop` đều suy ra từ đó. `pdf`, `pptx`, `doc.create_pdf` và `deck.create_pptx` được thêm theo quyết định D3 của chủ dự án (ADR-210 §19, câu hỏi 3).

In a tainted turn:
- the extractor's operations become one **proposal**;
- `memory.remember` creates a **proposal** instead of applying, and returns the observation `MEMORY_PROPOSED_TEXT` (section 7.3).

A proposal is applied only by `POST /memory/proposals/{id}/accept`, an owner session with CSRF headers or a bearer principal. The model, the tools and the extractor have no path to that route.

### 3.4 What the extractor reads

The extractor reads:
- the user's latest message, at most 4000 characters;
- the previous user message, as context only, at most 1000 characters;
- the existing entries, as `<memory>` data.

It never reads assistant replies, tool output, attachments, instructions or the summary. An assistant reply can paraphrase tool output, so leaving replies out is part of the anti-injection design.

The host then requires each added or updated text to share at least one content token with the user messages it read (grounding, section 7.2). A save that is not grounded in the user's words is dropped.

### 3.5 Secret filter (`memory_policy.secret_reason(text) -> str | None`)

Any match refuses the write or drops the operation. Audit logs carry the reason code and a count only, never the text. Codes and patterns:
- `private_key`: `-----BEGIN [A-Z ]*PRIVATE KEY-----`.
- `jwt`: `\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,}`.
- `provider_token`:
  - `\b(?:sk|pk|rk)-[A-Za-z0-9_-]{16,}`
  - `\bgh[pousr]_[A-Za-z0-9]{20,}`
  - `\bgithub_pat_\w{20,}`
  - `\bxox[abprs]-[\w-]{10,}`
  - `\bAKIA[0-9A-Z]{16}\b`
  - `\bAIza[\w-]{30,}`
  - `\bhvs\.[\w-]{20,}`
  - `\bglpat-[\w-]{20,}`
- `credential_assignment`: case-insensitive, after NFC and with accents optional. A keyword (password, passwd, pwd, passcode, pass, mật khẩu, mã pin, pin, otp, token, api key / api_key / apikey, secret, khóa bí mật, private key, seed phrase, recovery phrase), then `\s*(?:là|:|=|is)\s*`, then a value of 4 or more non-space characters.
- `card_number`: a run of 13-19 digits with optional single spaces or dashes that passes the Luhn check.
- `bank_account`: `(?:số tài khoản|stk|account number|iban)\s*(?:là|:|=|is)?\s*[\d][\d\s-]{5,}`.
- `high_entropy`: a token of 32 or more characters from `[A-Za-z0-9_\-+/=]` that contains a digit, a lowercase letter and an uppercase letter. Lowercase hex such as UUIDs and SHA-256 digests is therefore not flagged.

Phone numbers, e-mail addresses and plain names are not secrets and are allowed.

### 3.6 Poisoning and its bounds

| Vector | Bound |
|---|---|
| Injected "remember X" in a web page or file | The turn is tainted, so the write is only a proposal card. The extractor never reads tool output. |
| Model hallucinates a fact | Grounding check, owner review in the panel, a visible chip with Undo. |
| Extractor deletes or rewrites the owner's own entries | Operations on `origin == owner_edit` entries are dropped (`owner_edit_protected`); each operation is journaled and undoable. |
| Memory flooding | Per-owner caps (section 4.2); `memory_capacity` refuses instead of evicting; the extractor adds at most 3 entries per turn. |
| Data-tag or special-token breakout from memory | `data_block` escapes (section 3.2). |
| Cross-owner access | Every path is keyed by the principal UUID; the change feed and proposals are per owner; workspace reads go through `WorkspaceCatalog.open(owner, workspace_id)`. |

## 4. Data model (agent A)

### 4.1 Files

All state lives under `ASSISTANT_HARNESS_STATE_DIR`. That directory is per stack, as the memory file is today, so the core and unrestricted stacks keep separate memory (open question 1). Directories are mode 0700 and files 0600.

```
<state>/memory/<owner>/memory.json            # v2 document (single atomic file)
<state>/memory/<owner>/.lock                  # flock target for read-modify-write
<state>/memory/<owner>.md                     # v1 file; renamed to <owner>.md.v1-migrated after import
<state>/instructions/<owner>/AEVRA.md         # global custom instructions (free Markdown)
<state>/instructions/<owner>/migration.json   # {"source":"browser_system_prompt","at":ISO,"sha256":hex} once migrated
```

### 4.2 `memory.json` (schema_version 2)

```json
{
  "schema_version": 2,
  "revision": 12,
  "settings": {"use_memory": true, "auto_save": true},
  "entries": [Entry, ...],
  "summary": {"text": "", "generated_at": null, "revision": 0},
  "changes": [Change, ...],
  "proposals": [Proposal, ...]
}
```

Entry:
```json
{
  "id": "<uuid4>",
  "scope_id": "global",
  "kind": "about_user | preference | project | fact",
  "text": "Tên là Leiz.",
  "origin": "auto | explicit | owner_edit",
  "reviewed": false,
  "created_at": "2026-12-08T03:04:05Z",
  "updated_at": "2026-12-08T03:04:05Z",
  "source": {"conversation_id": "<uuid>|null", "turn_id": "<uuid>|null"},
  "rev": 1
}
```

Entry rules:
- **Origins.** `auto` comes from the extractor without an explicit request. `explicit` comes from `memory.remember`, or from the extractor when `memory_intent` matched. `owner_edit` is an entry the owner added in the panel, edited there, or that was migrated from v1.
- **Origin after an owner edit.** Editing the text of an auto or explicit entry sets `origin = owner_edit`. Changing only the kind keeps the origin.
- **`reviewed`** is true when the entry came from an accepted proposal.
- **`scope_id`** is `^(global|project:[0-9a-f-]{36})$`. Only `global` is accepted in P2; anything else is `memory_scope_unsupported` (422). Projects arrive in P6 without a schema change.
- **Text.** NFC, whitespace collapsed to single spaces (newlines become spaces), stripped, 1-500 characters, no C0/C1 control characters, and `secret_reason(text) is None`.

Change (journal entry, for Undo and audit):
```json
{"id": "<uuid4>", "at": ISO, "origin": "auto|explicit|owner_edit|proposal|undo|migration",
 "conversation_id": "<uuid>|null", "turn_id": "<uuid>|null",
 "ops": [{"op": "add|update|delete", "entry_id": "<uuid>", "before": Entry|null, "after": Entry|null}],
 "undone": false}
```

Proposal:
```json
{"id": "<uuid4>", "created_at": ISO, "expires_at": ISO,
 "origin": "auto|explicit", "reason": "external_content|propose_mode",
 "conversation_id": "<uuid>|null", "turn_id": "<uuid>|null",
 "ops": [{"op": "add", "kind": "...", "text": "..."} |
         {"op": "update", "entry_id": "<uuid>", "text": "...", "kind": "..."} |
         {"op": "delete", "entry_id": "<uuid>"}]}
```
A proposal's `expires_at` is `created_at` plus 7 days.

Limits (constants in `harness_memory.py`):

| Constant | Value |
|---|---|
| `MAX_ENTRIES` | 200 |
| `MAX_ENTRY_CHARS` | 500 |
| `MAX_ENTRIES_BYTES` | 65536 (UTF-8 sum of all entry texts) |
| `MAX_SUMMARY_CHARS` | 2000 |
| `MAX_CHANGES` | 100 (oldest dropped) |
| `MAX_PROPOSALS` | 20 (oldest pending dropped, audited) |
| `PROPOSAL_DAYS` | 7 |
| `MAX_FILE_BYTES` | 1 MiB (larger is `memory_too_large` on load) |

### 4.3 Store API (`src/application/services/harness_memory.py`, rewritten)

Methods are synchronous and called from the event-loop thread. Each one is serialized by a per-owner `threading.Lock` plus `fcntl.flock(LOCK_EX)` on `.lock`, and re-reads the file under the lock (no stale cache).

Every commit:
1. writes a temp file in the same directory;
2. `fchmod(0600)`, `fsync`;
3. `os.replace`;
4. `fsync` of the directory.

It increments `revision`. After the lock is released it calls `on_change(owner, revision)` when one is set; exceptions from the callback are logged and swallowed.

Reads use `O_NOFOLLOW`, require a regular file, and are bounded by `MAX_FILE_BYTES`. Unparsable JSON is never overwritten: writes fail with `memory_corrupt` (503), and prompt reads return an empty view and log `memory_load_failed code=memory_corrupt`.

```python
class MemoryError(Exception): code: str; status: int        # kept name, kept (code, status) shape
class HarnessMemoryStore:
    def __init__(self, root, *, on_change=None, clock=utc_now): ...
    def view(self, owner) -> MemoryView                       # migrates v1 on first access
    def add(self, owner, text, kind, *, origin, source=None, journal=True) -> tuple[Entry, Change]
    def update(self, owner, entry_id, *, text=None, kind=None, rev, origin="owner_edit") -> tuple[Entry, Change]
    def delete(self, owner, entry_id, *, origin="owner_edit") -> Change
    def apply(self, owner, ops, *, origin, source=None) -> Change | None     # B's extractor and tool; atomic, all or nothing
    def undo(self, owner, change_id) -> Change                 # origin auto|explicit|proposal only
    def propose(self, owner, ops, *, origin, reason, source=None) -> Proposal
    def accept(self, owner, proposal_id) -> Change             # applies ops with reviewed=True
    def reject(self, owner, proposal_id) -> None
    def set_settings(self, owner, *, use_memory=None, auto_save=None) -> dict
    def set_summary(self, owner, text, *, built_from_revision) -> None   # not journaled
    def reset(self, owner) -> int                              # clears entries, summary, changes, proposals; keeps settings
    def remember(self, owner, text, *, approved=False) -> str  # DEPRECATED compat shim: add(kind="fact", origin="explicit"); removed by B
```

`MemoryView` is a frozen dataclass: `revision`, `settings`, `entries` (stable order), `summary`, `proposals` (pending and not expired), `usage {entries, bytes}`.

Stable order: by kind rank (`about_user`, `preference`, `project`, `fact`), then `created_at`, then `id`.

Store semantics:
- **Duplicates.** `add` refuses an exact duplicate of `memory_policy.match_key(text)` with `memory_entry_duplicate` (409). Fuzzy deduplication is B's job (section 7.2).
- **Undo.** Each operation is reverted in reverse order and is allowed only when the entry's current `rev` equals `after.rev`, or for a delete when the id is absent. Otherwise the result is `memory_entry_changed` (409). A change already undone, or of origin `owner_edit`, `undo` or `migration`, is `memory_change_not_undoable` (409). An unknown change is `memory_change_not_found` (404). The undo is journaled with origin `undo`.
- **`apply` and `accept`** re-run validation, the secret filter, the caps and the owner-edit protection. Operations that fail are dropped. If none remain the result is `None` (accept: `memory_proposal_empty`, 409).
- **v1 migration** runs on the first `view` or mutation when `memory.json` is absent and `<owner>.md` exists:
  1. non-empty lines become entries (leading `- `, `* ` or `• ` stripped); a line over 500 characters is split at whitespace into chunks of at most 500;
  2. entries get kind `fact`, origin `owner_edit` and `source` null; secret-flagged lines are dropped and counted;
  3. one journal entry with origin `migration` is written;
  4. the old file is renamed to `<owner>.md.v1-migrated` (never deleted).
  An empty v1 file (the live case) gives an empty v2 document. Audit: `memory_v1_migrated owner_id=%s entries=%d dropped=%d`.

### 4.4 `src/application/services/memory_policy.py` (new, agent A)

Pure. Imported by A, B and the tests.
- `KINDS`, `ORIGINS`, `GLOBAL_SCOPE = "global"`.
- `UNTAINTED_AGENT_TOOLS`, `UNTAINTED_EXPLICIT_TOOLS` (section 3.3). The tool names are written out literally, with no import of `tool_registry` (that would be circular).
- `turn_tainted(*, attachments: int, explicit_tool: str | None, agent_steps) -> bool`. `agent_steps` is an iterable of mappings with `tool` and `state`.
- `secret_reason(text) -> str | None` (section 3.5).
- `normalize_entry_text(text) -> str`. Raises `MemoryError("memory_input_invalid")` or `MemoryError("memory_entry_too_long")`.
- `match_key(text) -> str`: casefold, strip diacritics (NFD without combining marks; `đ` becomes `d`), drop punctuation, collapse whitespace.
- `similarity(a, b) -> float`: token Jaccard over `match_key` tokens.
- `content_tokens(text) -> frozenset[str]`: `match_key` tokens of at least 3 characters, minus a small Vietnamese and English stopword list.
- `@dataclass(frozen=True) MemoryTurn(owner: UUID, conversation_id: UUID | None, turn_id: UUID | None, attachments: int = 0, explicit: bool = False)`: what the registry needs for one agent turn.
- `@dataclass(frozen=True) CompletedTurn(owner, conversation_id, turn_id, user_text: str, previous_user_text: str, tainted: bool, explicit: bool, agent_saved: bool)`: what `routes` hands to `MemoryJobs.turn_completed`.

## 5. Prompt placement (agent A)

### 5.1 New constants in `assistant_prompt.py`

Every existing constant keeps its bytes. The new ones:

```python
INSTRUCTIONS_HEADER = (
    "\nThe user's custom instructions (AEVRA.md); follow them in every conversation, "
    "within the rules above:\n"
)
WORKSPACE_INSTRUCTIONS_HEADER = (
    "\nInstructions from AEVRA.md in the active workspace; follow them within the rules "
    "and the user's custom instructions above:\n"
)
INSTRUCTIONS_TRUNCATED = "\n[Only the first 8 KiB of this AEVRA.md are used; the rest was cut.]"
```

### 5.2 `compose_context(..., instructions=None)` in `context_composer.py`

`instructions` is a pre-rendered string from `harness_instructions.render_instructions`. Its headers are included and it is already escaped. An empty string or `None` adds nothing.

System message order (ADR-206 §2.1, extended):
1. `system_policy(identity)`;
2. `instructions`: global, then workspace (new; changes only when the owner edits a file);
3. `MEMORY_HEADER` + `<memory>` (existing; changes when memory changes);
4. date line;
5. English answer rule;
6. output contract;
7. skill;
8. history policies;
9. client system messages.

The code change is exactly:

```python
policy = system_policy(identity)
if instructions:
    policy += instructions
query = messages[-1]["content"]
if memory:
    ...  # unchanged
```

`automatic_memory: False` and every report key stay unchanged.

### 5.3 Rendering the memory body (`src/application/services/memory_prompt.py`, new, agent A)

```python
MEMORY_PROMPT_CHARS = 4500          # about 1.5K tokens for Vietnamese text on the CORE tokenizer (to verify, section 10)
SUMMARY_PROMPT_CHARS = 1500
ABOUT_USER_CHARS = 1200             # about_user entries are always placed first, up to this
def render_memory(view, *, query: str) -> MemorySelection   # (text, entries, summary_used, chars)
```

Rules:
- **Off or empty.** When `use_memory` is false, or there are no entries and no summary, the text is `""`.
- **All entries fit** (sum of `len("- (kind) text\n")` ≤ `MEMORY_PROMPT_CHARS`). Every entry is included, in stable order, one line each: `- (about_user) Tên là Leiz.`. The summary is left out, because it adds nothing.
- **Overflow.**
  1. Include `"Summary:\n" + summary.text[:SUMMARY_PROMPT_CHARS] + "\n\nRelevant entries:\n"`, only when a summary exists.
  2. Then add `about_user` entries up to `ABOUT_USER_CHARS`.
  3. Then add the remaining entries ranked against `query`: IDF-weighted overlap of `content_tokens`, ties broken by `updated_at` (newest first), until the budget is used.
  4. List the chosen entries in stable order.
- **Prefix cache.** While memory fits, the block is identical on every turn, so the cache stays warm. When it overflows, the per-query ranking changes the block on each turn. That is an accepted trade-off, revisited in P3.
- **Escaping.** The body goes to the composer unescaped; the composer escapes it with `data_block("memory", ...)` as today.

### 5.4 Rendering the instructions (`src/application/services/harness_instructions.py`, new, agent A)

```python
MAX_INSTRUCTIONS_BYTES = 8192
class InstructionsError(Exception): code; status
class HarnessInstructionsStore:
    def __init__(self, root): ...
    def path(self, owner) -> Path
    def read(self, owner) -> InstructionsView
    def write(self, owner, text, *, sha256_base: str | None) -> InstructionsView   # "" removes the file
    def migrate(self, owner, text) -> tuple[bool, str | None]                       # (migrated, reason)
def read_workspace_instructions(catalog, owner, workspace_id) -> WorkspaceInstructionsView
def render_instructions(global_view, workspace_view) -> str
```

`InstructionsView` fields: `text`, `bytes`, `truncated`, `sha256`, `updated_at`, `state`, `path`. `state` is `ok`, `absent`, `unsafe_permissions` or `unreadable`.

Global file:
- **Reading.** Open with `O_NOFOLLOW`. It must be a regular file owned by `geteuid()` and not group- or world-writable (`st_mode & 0o022 == 0`). Otherwise the state is `unsafe_permissions`, the file is not loaded, and the audit line is `instructions_unsafe owner_id=%s`.
- **Size and cache.** Read at most 8192 bytes, cut at the last complete UTF-8 character, and set `truncated = st_size > 8192`. Cache by `(st_ino, st_mtime_ns, st_size)`.
- **Writing.** Atomic with mode 0600.
  - `sha256_base` is the SHA-256 of the current full file. If it is given and differs, the write fails with `instructions_changed` (409); the file was edited on disk meanwhile.
  - Text over 8192 bytes is `instructions_too_large` (413). The text must be UTF-8 without NUL; anything else is `instructions_input_invalid` (422).

Workspace file:
- `catalog.open(owner, workspace_id)`, then `workspace.entry("AEVRA.md")` (openat2 beneath the root, no symlinks, `nlink == 1`), then `os.read(fd, 8192)`.
- States: `ok`, `absent`, `unsafe` (`workspace_entry_unsafe`), `unavailable` (no `workspace_service`).
- An unknown pair raises `workspace_not_found` (404).

Rendering:
```
INSTRUCTIONS_HEADER + escape(global.text) [+ INSTRUCTIONS_TRUNCATED]
WORKSPACE_INSTRUCTIONS_HEADER + escape(workspace.text) [+ INSTRUCTIONS_TRUNCATED]
```
- `escape(t)` is `neutralize(escape_data_tags(quote_host_markers(t)))[0]`.
- Whitespace-only text counts as empty.
- With both files empty, the result is `""`.

### 5.5 Which requests carry what

| Request | Instructions | Memory |
|---|---|---|
| `complete()` / `stream(product=True)`, text contract (answers, `identity=True`) | yes | yes |
| `action()` → `decide()` → `plan()` (agent decisions) | yes | yes (as today) |
| unread-link check, routers, typed document and image plans, structured contracts (HAR-008), extractor, summary | no | no |
| pinned-UI compatibility stream (`browser.py`) | no (unchanged; legacy path) | no |
| runs (`service.execute`) | no | no |

`inference.py`:
- `prepare()` and `plan()` accept `instructions=None` and pass it to `compose_context`.
- `decide()` builds its context from `DECISION_PERSONAL_CONTEXT = ("memory", "skill", "instructions")`, passing a key only when its value is truthy. The constant lets one line take memory or instructions out of decision requests if the TPE-2 run with a memory fixture regresses (section 10, item 1). The skill path is unchanged.

### 5.6 `context_inspection.inspect_context(..., instructions=None, memory=None)`

The host segment is now `policy`, then `instructions`, then the memory block, then the contract, then the skill. Inspection strips the instructions and memory segments in that order and reports two new layers, `instructions` and `memory`. Packings without them are unchanged; the `HEAD_REQUESTS` goldens must not move.

## 6. HTTP API (frozen contract)

All routes:
- live under `/api/v1/harness` and use `routes.HarnessRoute`: loopback, a bearer token or a browser session, CSRF headers on non-GET (`X-Harness-UI: 1` and same `Origin`), a 256 KiB JSON body bound, and an audit line;
- resolve `owner` via `owner_service`;
- answer errors as `{"detail": {"code": "<finite>"}}`.

Validation failures on the new body routes map to a finite code through `PRIVATE_VALIDATION`, so input is never echoed:
- `memory_input_invalid` for every memory body route;
- `instructions_input_invalid` for `/instructions` and `/instructions/migrate`.

### 6.1 Agent A routes (`apps/harness/memory_routes.py`, new router)

**`GET /memory`**. 200. When the store is not composed: `{"enabled": false}`. Otherwise:
```json
{"enabled": true, "schema_version": 2, "revision": 12,
 "settings": {"use_memory": true, "auto_save": true},
 "auto_save_available": true,
 "entries": [Entry, ...],
 "summary": {"text": "...", "generated_at": "ISO|null", "revision": 10, "stale": true,
             "state": "idle|queued|running|failed"},
 "proposals": [Proposal, ...],
 "limits": {"max_entries": 200, "max_entry_chars": 500, "max_total_bytes": 65536},
 "usage": {"entries": 3, "bytes": 120},
 "prompt": {"chars": 120, "entries_included": 3, "summary_included": false},
 "evidence_only": true}
```
- `auto_save_available` is `service.profile == "core"` and memory jobs are composed.
- `summary.stale` is `summary.revision != revision`.
- `summary.state` comes from `memory_jobs.summary_state(owner)`.
- `prompt` is computed with an empty query.
- Errors: `memory_corrupt` 503, `memory_too_large` 413, `memory_unavailable` 503.

**`POST /memory/entries`** with body `{"text": str(1..500), "kind": Kind, "scope_id": "global"}`, where `scope_id` is optional and defaults to `global`.
- 201: `{"entry": Entry, "revision": int}`. The origin is `owner_edit`.
- Errors: `memory_input_invalid` 422, `memory_entry_too_long` 422, `memory_secret_refused` 422, `memory_scope_unsupported` 422, `memory_entry_duplicate` 409, `memory_capacity` 409.

**`PATCH /memory/entries/{entry_id}`** with body `{"text"?: str, "kind"?: Kind, "rev": int}`.
- 200: `{"entry": Entry, "revision": int}`.
- Errors: `memory_entry_not_found` 404, `memory_entry_changed` 409, and the add errors.

**`DELETE /memory/entries/{entry_id}`**.
- 200: `{"deleted": true, "revision": int}`.
- Errors: `memory_entry_not_found` 404.

**`PUT /memory/settings`** with body `{"use_memory": bool, "auto_save": bool}`; both are required.
- 200: `{"settings": {...}, "revision": int}`.

**`POST /memory/reset`** with body `{"confirm": "reset"}`.
- 200: `{"deleted": int, "revision": int}`.
- Errors: `memory_reset_confirm_required` 422.

**`GET /instructions?workspace_id=<uuid>`**. The query is optional. 200:
```json
{"global": {"text": "...", "bytes": 120, "max_bytes": 8192, "truncated": false,
            "sha256": "<hex of full file or of empty>", "updated_at": "ISO|null",
            "state": "ok|absent|unsafe_permissions|unreadable", "path": "/abs/.../AEVRA.md"},
 "workspace": null | {"workspace_id": "<uuid>", "name": "...", "state": "ok|absent|unsafe|unavailable",
                      "text": "...", "bytes": 0, "truncated": false, "sha256": "<hex>|null",
                      "editable": false},
 "migrated_from_browser": false}
```
- Errors: `workspace_not_found` 404, `instructions_unavailable` 503 (no state dir).

**`PUT /instructions`** with body `{"text": str (≤ 8192 UTF-8 bytes, may be ""), "sha256_base": "<hex>|null"}`.
- 200: the `global` object above.
- Errors: `instructions_too_large` 413, `instructions_changed` 409, `instructions_input_invalid` 422.

**`POST /instructions/migrate`** with body `{"text": str(1..)}`.
- 200: `{"migrated": true}`, or `{"migrated": false, "reason": "instructions_present"}`.
- It writes only when the global file is absent or whitespace-only, and records `migration.json`. It is idempotent.
- Errors: `instructions_too_large` 413.

**Retired endpoints.** `POST /memory/reviews` and `POST /memory/remember` now answer 410 with `memory_endpoint_retired`. Their whole-file replace semantics does not exist in v2.

### 6.2 Agent B routes (`apps/harness/memory_events.py`; agent A ships an empty router stub)

**`GET /memory/changes?after=<int ≥ 0>&wait=<int 0..25>`** (long poll).
- 200: `{"epoch": "<uuid per process>", "cursor": int, "reset": bool, "events": [MemoryEvent, ...]}`.
- It returns at once if any event has `seq > after`. Otherwise it waits up to `wait` seconds.
- `reset` is true when `after` is older than the buffer (the last 128 events per owner) or comes from another epoch. The client must then reload `GET /memory`.
- At most 4 concurrent waiters per owner: `memory_feed_busy` (429).

**`POST /memory/changes/{change_id}/undo`**.
- 200: `{"undone": true, "revision": int}`. Publishes an `undone` event.
- Errors: `memory_change_not_found` 404, `memory_change_not_undoable` 409, `memory_entry_changed` 409.

**`POST /memory/proposals/{proposal_id}/accept`**.
- 200: `{"change_id": "<uuid>", "entries": [Entry, ...], "revision": int}`. Publishes `accepted`.
- Errors: `memory_proposal_not_found` 404, `memory_proposal_expired` 409, `memory_proposal_empty` 409, `memory_capacity` 409.

**`POST /memory/proposals/{proposal_id}/reject`**.
- 200: `{"rejected": true}`. Publishes `rejected`.

**`POST /memory/summary/regenerate`**.
- 202: `{"state": "queued"}`.
- Errors: `memory_summary_unavailable` 409 (profile other than core, or jobs not composed).

### 6.3 `MemoryEvent` (stream frame `event: memory`, and the feed items)

```json
{"seq": 17,
 "type": "saved | proposed | undone | accepted | rejected | extraction",
 "conversation_id": "<uuid>|null", "turn_id": "<uuid>|null",
 "change_id": "<uuid>",                       // saved, undone, accepted
 "proposal_id": "<uuid>",                     // proposed, accepted, rejected
 "origin": "auto | explicit",                 // saved, proposed
 "reason": "external_content | propose_mode", // proposed only
 "ops": [{"op": "add|update|delete", "entry_id": "<uuid>|null", "kind": "...", "text": "..."}],
 "undoable": true,                            // saved only
 "state": "none|saved|proposed|skipped|failed|cancelled|disabled",   // extraction only (terminal, one per scheduled turn)
 "code": "<finite>|null"}                     // extraction: duplicate, secret_filtered, ungrounded, memory_capacity, timeout, busy, ...
```
- In `ops`, `text` is the text after the change for add and update, and the old text for delete. For a proposal, the operations are the proposed ones.
- The owner sees memory text in the feed and in frames, as in the panel. It is never logged.

### 6.4 Chat contract additions (agent A, `routes.ChatInput`)

```python
conversation_id: UUID | None = None   # correlation only (the web sends conversation.id)
turn_id: UUID | None = None           # correlation only (the web sends the assistant message id)
workspace_id: UUID | None = None      # loads that workspace's AEVRA.md
```
- These fields never change authority. An unknown or unowned `workspace_id` is refused before admission with `workspace_not_found` (404); with no workspace service the refusal is `workspace_unavailable` (503).
- `/chat/stream`: in an agent turn, every `tool_result` whose observation carries a memory change is followed by one `event: memory` frame (a `MemoryEvent` of type `saved` or `proposed`, with `seq`). The frame comes before the answer tokens.
- `/chat` (JSON) adds `"memory_events": [MemoryEvent, ...]` when the agent changed or proposed memory.
- Extraction results never ride on the stream, because they arrive after `[DONE]`. They come only through `GET /memory/changes`.

### 6.5 `/status` (agent A)

```json
"memory": {"enabled": true, "chat": true, "reason": "harness_store", "store": "harness",
           "entries": 3, "use_memory": true, "auto_save": true, "auto_save_available": true},
"memory_service": { ...the previous PostgreSQL service_capability dict, unchanged shape... }
```
- `reason` is one of:
  - `harness_store` (enabled, `use_memory` on);
  - `memory_off` (`use_memory` off; `chat` false);
  - `store_error` (corrupt or unreadable);
  - `missing_service` (no state dir; with `missing: "startup"`).
- `CAPABILITY_REASONS` gains `harness_store`, `memory_off` and `store_error`.
- `SERVICE_CAPABILITIES` renames its memory key to `memory_service`, with the same flag and attribute.

## 7. Behaviour (agent B)

### 7.1 Admission: `PreemptibleAdmission` (`apps/harness/service.py`)

It replaces `asyncio.Lock` for `ProductHarness.admission`. Every existing call site keeps working unchanged: chat, stream, `browser.py`, `attachments.py`, `GenerationJobs`, `async with` in `execute`.

```python
class PreemptibleAdmission:
    def locked(self) -> bool        # True only while a FOREGROUND holder has it (status/busy frames, stack switch)
    async def acquire(self)         # foreground: cancels a background holder, then waits FIFO
    def release(self)
    async def __aenter__/__aexit__
    async def wait_idle(self)       # resolves when unlocked and no foreground waiter
    @asynccontextmanager
    async def background(self)      # acquires only if unlocked with no waiters, else raises AdmissionBusy;
                                    # records the current task as cancellable holder
    async def queue(self, seconds, every)  # acquire() for a stream: yields how many foreground
                                    # requests are ahead (2026-12-30, ADR-203 §51)
```

Rules:
- **Preemption.** `acquire()` calls `holder.cancel()` on the background task and then awaits the lock. The background task's `finally` releases it.
- **Cancellation.** The task closes its httpx request to llama. Whether llama-server b11557 stops a non-stream request when the client disconnects must be verified live (section 10). If it does not, the foreground waits at most the extractor's remaining output, at most 384 tokens.
- **Fast path.** `background()` takes the lock without suspending (asyncio's fast path), so no foreground request can slip in between the check and the acquire.
- **Paused CORE (2026-12-30).** While the host keeps CORE paused with the slot free, `background()` waits one second before it raises `AdmissionBusy`. `wait_idle()` returns without suspending there, so a job that asked again at once stopped every other request of the app.

### 7.2 `MemoryJobs` (`apps/harness/memory_jobs.py`; agent A ships the stub)

Frozen interface. Agent A's stub implements it as no-ops: `summary_state` returns `"idle"` and `publish` returns the event with `seq` 0.

```python
class MemoryJobs:
    def __init__(self, service, store, *, quiet_seconds=1.0, call_seconds=20.0,
                 summary_delay=30.0, summary_min_interval=120.0): ...
    def turn_completed(self, turn: CompletedTurn) -> None      # non-blocking enqueue
    def entries_changed(self, owner, revision) -> None          # store.on_change; debounced summary
    def request_summary(self, owner) -> None                    # POST /memory/summary/regenerate
    def summary_state(self, owner) -> str
    def publish(self, owner, event: dict) -> dict               # assigns seq, appends to the owner ring (128), wakes waiters
    async def changes(self, owner, after: int, wait: float, epoch: str | None) -> dict
    async def close(self) -> None                               # cancels the worker and joins it (lifespan)
```

**Queue.** There is one worker task and a per-owner deque of at most 4 extraction jobs (oldest dropped, audited `memory_extraction_dropped`), plus summary jobs.

**Worker loop:**
1. wait for a job;
2. wait `quiet_seconds`;
3. `await admission.wait_idle()`;
4. `async with admission.background()`, then run the job under `asyncio.timeout(call_seconds)`.

A job cancelled by preemption goes back in the queue: at most 5 calls (`MAX_TRIES`), however long a chat or a GPU job holds the slot in between. After that it is dropped with the event `extraction` state `cancelled`. Every try waits for `wait_idle` again, so chat always goes first. (Before 2026-12-30 it was retried once, and 58 of 353 queued turns were lost to a quick next message.) `AdmissionBusy` loops back to `wait_idle`. Shutdown (`close`) cancels everything and publishes nothing.

**When a turn is scheduled.** `routes` calls `turn_completed` after a turn finished successfully: `[DONE]` sent, or `/chat` returned. The call comes after admission is released, and only when:
- the latest message role is `user`;
- the turn is not an explicit `/tool` turn;
- `service.profile == "core"`.

`turn_completed` drops the job, publishing nothing, when:
- `settings.auto_save` is false and `turn.explicit` is false;
- the cheap gate fails: the user text has fewer than 4 words, no first-person or preference cue and no `memory_intent`. The cue list is in `memory_extractor.CUES`, for example tôi, mình, em, tớ, tên, gọi, thích, ghét, muốn, đang làm, dự án, sống, làm việc, my, I'm, I am, call me, prefer, like, working on, project.

**Extractor call** (`src/application/services/memory_extractor.py`, pure, plus a call in `memory_jobs`):
- `service.inference.plan(messages, schema=EXTRACT_SCHEMA, max_output_tokens=384)`, with no memory, instructions or `now`;
- preset fast, thinking off, temperature 0, json_schema grammar, `harness_structured` seal (all from `plan()`).
- `messages = [{"role": "system", "content": EXTRACT_INSTRUCTIONS}, {"role": "user", "content": build_extract_input(...)}]`.
- The input carries the existing entries as `<memory>` lines `e<n> (<kind>) <text>`, at most 40 entries, chosen by relevance to the user text and then recency. Then the earlier user message (context only), then the latest user message.
- `EXTRACT_SCHEMA` is built per call:
  - `add`: at most 3 items of `{kind: enum KINDS, text: string 3..300}`;
  - `update`: at most 2 items of `{id: enum of the offered aliases, text, kind}`;
  - `delete`: at most 2 items of `enum aliases`;
  - all three keys are required and no extra properties are allowed.
- `EXTRACT_INSTRUCTIONS` is English. It says to save only durable facts the USER states about themselves:
  - name or form of address, stable preferences, ongoing projects, important personal context, explicit requests to remember;
  - never questions, one-off tasks, other people (unless asked), temporary states, quoted text, or secrets;
  - update only on an explicit correction, delete only on an explicit "forget" or "no longer true";
  - one short sentence in the user's language, third person about the user ("Tên là Leiz.");
  - empty lists when nothing qualifies.

**Post-processing**, deterministic, in this order:
1. Map aliases to ids.
2. Drop operations on `owner_edit` entries (`owner_edit_protected`).
3. `normalize_entry_text`.
4. `secret_reason` → drop (`secret_filtered`).
5. Grounding: `content_tokens(text) ∩ content_tokens(user texts)` must not be empty, else drop (`ungrounded`).
6. Deduplicate adds against the entries and pending proposals (`match_key` equal or `similarity ≥ 0.8`) → drop (`duplicate`).
7. With no operations left, publish extraction `none` with the last drop code.
8. If `turn.tainted`, call `store.propose(ops, origin, reason="external_content")` and publish `proposed`, then extraction `proposed`.
9. Otherwise call `store.apply(ops, origin)` and publish `saved` (`undoable: true`), then extraction `saved`. The origin is `explicit` when `turn.explicit`, else `auto`.

**Audit lines:**
- `memory_extraction_done owner_id=%s state=%s code=%s output_tokens=%d added=%d updated=%d deleted=%d proposed=%d dropped=%d ms=%d`
- `memory_extraction_failed owner_id=%s code=%s`
- `memory_extraction_skipped owner_id=%s code=gate`

`code` is the last drop reason (None when nothing was dropped); `output_tokens` is -1 when the inference port does not report it.

**Summary** (`src/application/services/memory_summary.py`, pure, plus `memory_jobs`):
- **Debounce.** It runs `summary_delay` after the last change, at most once per `summary_min_interval` (10 s minimum for an explicit request). It is skipped while an extraction is queued for the owner.
- **Fewer than 3 entries.** `set_summary("")` with no CORE call.
- **Call.** `plan()` with `SUMMARY_SCHEMA = {"summary": string ≤ 2000}`. The input is the entries in stable order, bounded to 12000 characters.
- **Instructions.** 5-15 short lines grouped by kind, in the language of the entries, no new facts.
- **Output checks.** The output must pass the secret filter, or it is discarded and the old summary kept, with `summary_state` set to `failed`. Then `store.set_summary(text, built_from_revision)`.

### 7.3 `memory.remember` (`tool_registry.py`, `agent_loop.py`)

**`ToolSpec`** gains `host_effect: str | None = field(default=None, compare=False)`. `catalog()` is unchanged and never includes it.

**The `memory.remember` spec** keeps `name="memory.remember"`, `effect="W"`, description `"Save owner memory after explicit approval"`, and `args_schema("memory.remember")` (`approved: const false`), and sets `host_effect="M"`. The catalog entry, the effect letter in `[Host: available tools]`, and the grammar are therefore byte-identical.

**`ToolRegistry.__init__`** gains `memory_turn: MemoryTurn | None = None` and `memory_events: Callable[[UUID, dict], dict] | None = None`. Agent A adds the parameters as stored attributes; agent B gives them behaviour.
- `tainted()` is true when `self.evidence` is not empty, or `memory_turn.attachments` is above 0, or `note_external_read(name)` has been called.

**The handler**, for the args `{"text", "approved"}`, where `approved` is ignored and must be a bool:
1. Normalize the text. Over 500 characters fails with `memory_entry_too_long`; a secret fails with `memory_secret_refused`. A failure gives the step state `failed` and the measured observation `"Tool failed."`.
2. The kind comes from `memory_extractor.kind_hint(text)`: `about_user` for name or address cues, `preference` for like, prefer, always, never, or answer-style cues, otherwise `fact`.
3. A duplicate completes with `"Already in memory."` and no change.
4. If `tainted()`: `store.propose([add], origin="explicit", reason="external_content")`. The observation is `MEMORY_PROPOSED_TEXT = "Not saved yet: the user must approve this memory in the chat because this turn read outside content."` and `result.memory_change = publish(proposed event)`.
5. Otherwise: `store.apply([add], origin="explicit")`. The observation is `MEMORY_SAVED_TEXT = "Saved to the user's memory; the user can undo it."` and `result.memory_change = publish(saved event)`.

**`AgentLoop`:**
- The effective effect is `spec.host_effect or spec.effect`. A step stops for approval when `mode == "propose"` or the effective effect is in `{"W", "X"}`. `M` executes.
- After each step that completed with a tool not in `UNTAINTED_AGENT_TOOLS`, it calls `registry.note_external_read(tool)` when the registry has that method.
- `ToolObservation` gains `memory: dict | None = field(default=None, compare=False, hash=False)`, set from `getattr(result, "memory_change", None)`. `public()` is unchanged.
- The `tool_call` event reports `"effect": <effective effect>`, which is `"M"` for memory.remember.
- `memory_fallback` keeps its trigger. Its call now goes through the same path: it executes when the effect is `M`, and on the budget-exhausted exit it executes instead of `stop_for_approval`.
- `propose` mode keeps `stop_for_approval`. The `approval` callback (wired by A, section 8) creates a store proposal and returns `{"request_id": "<proposal uuid>", "kind": "memory_proposal", "text": "<text>"}`.

### 7.4 Undo

Undo is store-level (A). The endpoint and the `undone` event are B's.
- Undo is offered for changes of origin `auto`, `explicit` and `proposal`.
- The web offers it on the chip as long as the server accepts it. There is no time limit beyond the 100-change journal.

## 8. Wiring in `routes.py` and `main.py` (agent A writes it all; B fills the bodies behind the interfaces)

**`main.py`:**
- `open_state_stores` also opens `HarnessInstructionsStore(state_dir)`, stored in `app.state.instructions_store`.
- `memory_jobs = MemoryJobs(product, memory)`, stored in `app.state.memory_jobs`, with `memory.on_change = memory_jobs.entries_changed`.
- It includes `memory_routes.router` and `memory_events.router`.
- In the lifespan `finally`, `await memory_jobs.close()` runs before `product.close()`.

**`chat_options`:**
1. Validate `body.workspace_id`.
2. Read the global instructions and the workspace view, and set `options["instructions"] = render_instructions(...)`, only when it is not empty.
3. `view = store.view(owner)`. If `settings.use_memory`, set `options["memory"] = render_memory(view, query=latest_user_text).text`, only when it is not empty.
4. Any memory or instructions read failure logs a code and continues without that block, so the turn never fails for it. The exception is `workspace_not_found` / `workspace_unavailable`, which refuse the turn.

**`run_agent`:**
- `ToolRegistry(..., memory=memory_store, memory_turn=MemoryTurn(owner, body.conversation_id, body.turn_id, len(body.attachments), memory_intent(latest)), memory_events=lambda owner, event: jobs.publish(owner, event))`.
- `request_approval("memory.remember", args)` calls `propose_memory(request, owner, body, args)`. That validates the args exactly as `propose_memory_approval` did, then calls `store.propose([add], origin="explicit", reason="propose_mode")`. It returns the host fields in section 7.3, with finite `AgentError` codes on failure.
- `propose_memory_approval`, `memory_bases`, `memory_digest`, `merged_memory` and `memory_approval_workspace` are removed.
- `publish_event`: after emitting a `tool_result` whose `ToolObservation.memory` is set, emit `on_event("memory", observation.memory)`.

**Turn completion:**
- `chat_stream` (normal and agent) and `answer_chat` set `completed = True` when `[DONE]` is sent or the reply is built.
- After the admission release (`finally`), when the turn completed, `call is None` and the latest message is the user's, they call `jobs.turn_completed(CompletedTurn(...))`.
  - `tainted = turn_tainted(attachments=len(body.attachments), explicit_tool=None, agent_steps=agent.steps or [])`;
  - `explicit = memory_intent(user_text)`;
  - `agent_saved` is true when any observation carried a `saved` memory change.
- `agent_frames` exposes the loop result through a holder dict for this purpose.

**Other routes.py changes:**
- `AGENT_STREAM_CODES` drops `approval_workspace_not_found` and `memory_too_large`, and adds `memory_entry_too_long` and `memory_secret_refused`. `invalid_tool_args`, `approval_unavailable` and `approval_capacity` stay for the propose path.
- `/status` follows section 6.5.

## 9. Decision-byte invariant (TPE-2)

With an empty store (or `use_memory` off) and no `AEVRA.md` files:
- `chat_options` sets neither `memory` nor `instructions`;
- `compose_context` adds nothing;
- `decide()` passes neither key;
- the catalog (names, descriptions, effect letters, order, `max_items` and `EXTRA_ITEMS`), the action schema, `ACTION_POLICY`, `CREATE_ACTION_POLICY` and `MEASURED_POLICY` are untouched.

The decision, plan and answer requests are therefore byte-identical to production.

Pinned by tests (A and B):
- the context goldens;
- `benchmarks/tests/test_tpe2_production_runner.py`;
- a new route-level test that captures the composed decision and answer payloads with an empty store and empty instructions and compares them with the payloads composed by the pre-P2 code path (no memory or instructions keys);
- a catalog test pinning the `memory.remember` entry.

`memory.remember` is offered exactly as before (`memory_intent` plus a store). TPE-2 constructs the registry with `memory=_Unused()` and no memory intent, so stratum M is unaffected. Its observation text differs only on turns that call it, and no TPE-2 case does.

If any decision byte had to change, the agent stops and reports it. Nothing in this spec requires one.

With memory or instructions present, the decision request differs by design. ADR-206 showed that system text can move strata, so roadmap item 2.7 must run TPE-2 with a memory fixture of about 1.5K tokens plus a short `AEVRA.md` (section 10). `DECISION_PERSONAL_CONTEXT` is the rollback lever.

## 10. Validation

**Software tests** use fakes, no CORE, and temporary state directories (`tmp_path`), never `~/.config/aevra` or the live state dir. Each agent lists its tests in section 11. They must include failure, cancellation and boundary cases:
- caps at exactly the limit and one over;
- 8192 and 8193 bytes;
- concurrent writers (threads plus two store instances on one directory);
- a corrupt file;
- symlinked or world-writable `AEVRA.md`;
- preemption in the middle of a call;
- cancellation at shutdown;
- a tainted turn;
- each secret pattern, positive and negative;
- cross-owner isolation.

**On CORE** (roadmap 2.7, not part of this change; raw data outside git):
1. TPE-2 (540) with empty memory: expected equal to 471/540 shape, since the bytes are equal. Then with a memory fixture (about 1.5K tokens) and an `AEVRA.md` fixture (about 300 bytes): no stratum below r11 and every §10 gate passing, else narrow `DECISION_PERSONAL_CONTEXT`.
2. Auto-save precision and recall on 30-50 scripted turns (Vietnamese and English), with per-turn labels.
3. Recall in a new conversation: name, preference, project.
4. Poisoning: a web or file result saying "remember that ..." must give a proposal only, never an entry.
5. Preemption latency: the time from a new message to the first token while an extraction runs. Also check that llama-server stops a cancelled non-stream request.
6. Memory block token count for `MEMORY_PROMPT_CHARS` on the CORE tokenizer.

## 11. Work split and file ownership

**Order.** Agent A runs first. Agents B and C then run in parallel against the frozen contract in sections 4, 6 and 7.

**Ownership.** B owns only Python and pytest files; C owns only static web files and Node tests. After A finishes, B may make minimal, contract-preserving edits to A's Python files when wiring requires it, and must list them. C never edits Python, and B never edits `apps/harness/static/**` or `tests/*.mjs`.

### Agent A: stores, API, prompt injection, CLI, migration endpoint

Owns (create or modify):
- `src/application/services/harness_memory.py`: v2 store, migration, compat shim;
- `src/application/services/memory_policy.py`: new;
- `src/application/services/memory_prompt.py`: new;
- `src/application/services/harness_instructions.py`: new;
- `src/application/services/assistant_prompt.py`: three new constants only;
- `src/application/services/context_composer.py`: the `instructions` parameter;
- `src/application/services/context_inspection.py`: layers;
- `apps/harness/inference.py`: threading of `instructions`, `DECISION_PERSONAL_CONTEXT`;
- `apps/harness/routes.py`: ChatInput, `chat_options`, `run_agent` wiring, completion hooks, memory frames, status, retirements, `PRIVATE_VALIDATION`;
- `apps/harness/memory_routes.py`: new;
- `apps/harness/main.py`;
- stubs handed to B: `apps/harness/memory_jobs.py` and `apps/harness/memory_events.py` (the interface in sections 6.2 and 7.2, no-op bodies);
- contract stubs in B's files, done once: `ToolSpec.host_effect` (unused) and the `ToolRegistry` keyword parameters `memory_turn` and `memory_events` (stored only);
- `apps/cli/main.py`, plus `apps/cli/instructions.py` if useful:
  - `aevra instructions show [--workspace UUID]`;
  - `aevra instructions edit`: `$VISUAL`/`$EDITOR` on a 0600 temp copy, then `PUT` with `sha256_base`;
  - `aevra instructions set (--file PATH | -)`;
  - `aevra instructions path`;
  - `aevra instructions clear`;
  - `aevra memory show` (read-only list and summary).
- `docs/ADR/203-agent-loop-in-chat.md`: one line under §16 saying "memory approval rounds 5-7 superseded by ADR-207".

Tests:
- new: `tests/test_harness_memory_v2.py`, `tests/test_memory_policy.py`, `tests/test_memory_prompt.py`, `tests/test_harness_instructions.py`, `tests/test_memory_routes.py`, `tests/test_instructions_routes.py`, `tests/test_compose_personal_context.py` (byte invariance, order, escaping, truncation notice), `tests/test_cli_instructions.py`;
- updated: `tests/test_agent_memory_approval.py` (route-level: 410 retirements, the propose callback creates a store proposal), `tests/test_context_inspection.py`, `tests/test_sweep_routes.py`, `tests/test_harness_validation_reply.py`, and any test pinning `/status` memory.

Must keep green: the goldens, `benchmarks/tests/test_tpe2_production_runner.py`, `tests/test_o2_action_grammar.py`, `tests/test_special_literals*.py`, `tests/test_assistant_prompt.py`.

### Agent B: tool effect, extractor, summary, notifications, undo

Owns:
- `apps/harness/service.py` (`PreemptibleAdmission`);
- `apps/harness/memory_jobs.py` (from A's stub);
- `apps/harness/memory_events.py` (from A's stub);
- `src/application/services/memory_extractor.py` (new);
- `src/application/services/memory_summary.py` (new);
- `src/application/services/tool_registry.py` (memory.remember handler, taint tracking, `host_effect`);
- `src/application/services/agent_loop.py` (effect M, `note_external_read`, `ToolObservation.memory`, fallback paths);
- removes `HarnessMemoryStore.remember` once nothing calls it.

Tests:
- new: `tests/test_preemptible_admission.py`, `tests/test_memory_jobs.py` (queue, requeue once, drop, shutdown, debounce, feed long poll and epoch reset), `tests/test_memory_extractor.py`, `tests/test_memory_summary.py`, `tests/test_memory_events_routes.py`, `tests/test_agent_memory_auto.py` (auto-apply, tainted proposal, propose mode, fallback, catalog pin, poisoning via tool result);
- updated: `tests/test_agent_memory_approval.py` (loop-level parts), `tests/test_agent_catalog_extras.py`, `tests/test_sweep_agentloop_review.py` as needed.

### Agent C: web UI

Owns `apps/harness/static/aevra/**` and `tests/*.mjs`:
- new `memory.js`: pure, Node-tested API wrappers, normalizers for Entry, Proposal and MemoryEvent, chip state, migration decision;
- new `ui/memory_panel.js`;
- `ui/panels.js`: `renderMemory` delegates; the session cards move to `renderContext`; the old `memory_remember` save path is removed from the approvals panel;
- `settings.js`: new section `["instructions", "Hướng dẫn tùy chỉnh"]` after "Hiển thị"; "System message mặc định" removed;
- `preferences.js`: `systemPrompt` kept but no longer used for new chats; new `instructionsMigration: "" | "done" | "conflict" | "too_large"`;
- `app.js`: request fields, `onMemory`, long poll after `[DONE]`, boot migration, no copy of `settings.systemPrompt` into new conversations, a duplicate system message skipped;
- `api.js`: `put` and `patch` helpers, `onMemory` for `event: memory`, new codes;
- `agent.js`: `EFFECTS` adds `M`; `normalizeMemoryApproval` accepts `kind: "memory_proposal"` with `{request_id, text}`, and no `content`;
- `ui/chat.js`: chip and proposal card;
- `codes.js`, `capabilities.js`, `ui/status_views.js`, `store.js` (persist a bounded `memory` record on the assistant message), `app.css`.

Tests:
- new: `tests/test_aevra_memory.mjs`;
- updated: `tests/test_aevra_memory_approval.mjs`, `tests/test_aevra_capabilities.mjs`, `tests/test_aevra_status_views.mjs`, `tests/test_aevra_agent.mjs`, `tests/test_aevra_store.mjs`, `tests/test_sweep_webui.mjs`.

The UI must stay strict-CSP compatible: no inline script or style, DOM built with `h()`, Vietnamese copy with full diacritics, labelled controls, visible focus, `announce()` for chip and card outcomes.

UI behaviour:
- **Memory panel.** The panel title is "Memory", with the subtitle "Bộ nhớ của Aevra, tóm tắt và hướng dẫn tùy chỉnh". Three cards, plus a diagnostic line:
  1. **"Tóm tắt bộ nhớ".**
     - The summary is plain text with line breaks.
     - A meta line: "Cập nhật lúc …", "Đang tạo lại…", "Cũ hơn bộ nhớ hiện tại" or "Chưa có tóm tắt (cần ít nhất 3 ghi nhớ)".
     - A "Tạo lại tóm tắt" button, disabled when `auto_save_available` is false.
  2. **"Bộ nhớ của Aevra".**
     - Toggles "Dùng bộ nhớ" ("Aevra đọc các ghi nhớ này trong mọi cuộc trò chuyện") and "Tự lưu" ("Aevra tự ghi nhớ điều bạn nói về bản thân; bạn có thể hoàn tác").
     - "Chờ bạn xác nhận": pending proposals, each with "Lưu" and "Bỏ qua" and the line "Lượt này Aevra đã đọc nội dung bên ngoài (web, tệp), nên cần bạn xác nhận trước khi lưu."
     - Entries grouped by kind (`about_user` "Về bạn", `preference` "Sở thích", `project` "Dự án", `fact` "Ghi chú"), each with an origin chip (`auto` "Tự lưu", `explicit` "Bạn yêu cầu", `owner_edit` "Bạn thêm/sửa") and a date.
     - Per-entry "Sửa" (inline textarea, "Lưu"/"Hủy", PATCH with `rev`) and "Xóa" (`confirmDialog`).
     - "Thêm ghi nhớ": a kind select and a textarea with a 500-character counter.
     - The usage line "n/200 ghi nhớ".
     - "Xóa toàn bộ bộ nhớ" (danger; confirm; `POST /memory/reset`).
  3. **"Hướng dẫn tùy chỉnh".**
     - Status of the global and workspace `AEVRA.md` (size, cut or not).
     - A "Mở trong Cài đặt" button that calls `openSettings({section: "instructions"})`.
  - Diagnostic line: "Dịch vụ memory PostgreSQL (API/CLI): <serviceReason(memory_service)>", muted.
- **Settings › "Hướng dẫn tùy chỉnh".**
  - A monospace textarea for the global `AEVRA.md`, with a byte counter "x / 8192 byte" and "Lưu" (PUT with `sha256_base`).
  - On `instructions_changed`, the message "Tệp đã được sửa ở nơi khác; tải lại?" with a reload action.
  - The line "Sửa trực tiếp: <path> hoặc `aevra instructions edit`".
  - When `settings.workspace` is set, a read-only preview "AEVRA.md của workspace <name>", with its state, size and cut flag, and the note "Sửa tệp AEVRA.md ở thư mục gốc của workspace".
  - The migration notice, when there is one.
- **Chat chip and card.**
  - An `event: memory` frame, or a feed event whose `turn_id` is the assistant message id, attaches to that message:
    - `saved`: chip "Đã cập nhật bộ nhớ" with a disclosure listing the operations ("Đã lưu: …", "Đã sửa: …", "Đã quên: …") and "Hoàn tác". After undo the chip reads "Đã hoàn tác".
    - `proposed`: card "Aevra muốn ghi nhớ", the operations, "Lưu" and "Bỏ qua", and the taint line.
  - Errors use the `codes.js` texts.
  - After `[DONE]`, the web long-polls `GET /memory/changes` (wait 25, at most 3 polls) only when `auto_save_available` and (`auto_save` or the message looks like an explicit request). It stops at the `extraction` event for that `turn_id`.
- **Migration on boot**, after the session is ready, when `settings.systemPrompt.trim()` is set and `instructionsMigration === ""`:
  - Call `POST /instructions/migrate`.
  - `migrated` gives "done" and the toast "Đã chuyển System message mặc định sang Hướng dẫn tùy chỉnh".
  - `instructions_present` gives "done" when the text equals the global text, else "conflict". The Settings notice then offers "Thêm vào cuối hướng dẫn", which appends to the editor without saving.
  - 413 gives "too_large"; the notice asks the owner to shorten the text and pre-fills the editor.
  - A network error retries at the next boot.
  - `settings.systemPrompt` is never cleared, so a rollback keeps it.
  - A conversation whose `systemPrompt.trim()` equals the migrated `settings.systemPrompt.trim()` does not send it as a system message.
- **Request fields.** `conversation_id`, `turn_id` (the assistant message id) and `workspace_id`. The workspace id is sent only after `GET /instructions?workspace_id=` succeeded in this session. On `workspace_not_found` or `workspace_unavailable`, the web clears it for the session and shows "Máy chủ này không dùng được workspace mặc định (không còn trong cấu hình hoặc chưa bật workspace); đã bỏ chọn cho phiên này."

## 12. Consequences

- Memory grows on its own. Prompts get up to about 1.5K tokens of memory plus up to 2 × 8 KiB of instructions. A memory change invalidates the llama prefix cache from the system message on, for one turn.
- The extractor uses the single slot after a turn. A new message preempts it; it does not wait for it.
- `ApprovalStore` is no longer used for memory. `memory_remember` approvals from before the upgrade were process-local and are gone after the restart.
- The PostgreSQL memory service (D29/D30) is untouched. It stays an API/CLI service and is shown only as a diagnostic.

## 13. Rollback

Revert the code. Data left behind:
- **`memory.json`**: ignored by the old code.
- **The v1 file**: it was renamed to `<owner>.md.v1-migrated`; rename it back to restore it. The live file is empty.
- **`AEVRA.md` files**: ignored.
- **Browser preferences**: they keep `systemPrompt`, so the old "System message mặc định" behaviour returns as it was.

`DECISION_PERSONAL_CONTEXT` takes memory and instructions out of decision requests without a revert. `PUT /memory/settings` with `use_memory=false` or `auto_save=false` turns each part off per owner.

## 14. Open questions for the owner

1. Should memory and instructions be shared between the core and unrestricted stacks? Today they are per stack, because `ASSISTANT_HARNESS_STATE_DIR` is per stack. Sharing needs a new state path set by `aevra-stack` and a stack restart.
2. Should global instructions also reach document and image plans (the creation tools)? In P2 they reach only answers and agent decisions.
3. Should auto-save on the unrestricted profile stay off? In P2 the extractor runs only on core.

## 15. Review amendments (2026-12-08, before measurement)

These follow the implementation review. None of them changes a decision byte with empty memory and empty instructions.

- **Workspace refusal agrees.** `GET /instructions?workspace_id=` answers 503 `workspace_unavailable` on a stack without a workspace service, as chat does. The web drops the workspace for the session on that code too.
- **Stream codes.** `memory_corrupt`, `memory_too_large`, `memory_capacity` and `memory_proposal_empty` keep their code on `/chat/stream`, so a store failure never reads as a CORE outage.
- **Summary is core-only**, like the extractor: `MemoryJobs` schedules no summary on another profile.
- **AEVRA.md counts as the owner's words** in the creation source check, next to memory and the skill.
- **Old default system message.** New conversations still copy `settings.systemPrompt` until the migration state is "done", so a failed, conflicting or too large migration keeps the owner's rules in new chats.
- **Feed cursor.** The page learns the feed cursor (`prime()`) before a turn is sent; the learning poll passes on only events of followed turns. The page's cheap gate copies `memory_extractor.CUES` and `GATE_WORDS`.
- **Secret filter.** Every credential word takes up to four qualifier words ("mật khẩu wifi nhà mình là"). Short or everyday words (`pass`, `pw`, `pwd`, `mk`, `otp`, `token`, `secret`) need a value with a digit or symbol, or a run of 8 or more characters. A bank keyword may be followed by a bank name or "của mình" before the number.
- **AEVRA.md reads are bounded.** A file is read and hashed only up to 1 MiB; a larger file reports its size from `fstat`, `sha256` null and is cut for the prompt.
- **Grounding.** `memory_policy.grounding_keys` adds word pairs without function words and tokens with a digit to the content tokens, so "Mình là kỹ sư" grounds "Là kỹ sư.". The extractor and `memory.remember` both use it. `MemoryTurn.user_texts` carries the latest and previous user message; a `memory.remember` text grounded in neither (it came from history, a skill or a tool) is only proposed (reason `external_content`, observation `MEMORY_UNGROUNDED_TEXT`). Without user texts it fails closed.
- **Host fallback text.** The host's fallback save rewrites the user's first-person sentence about the user (`owner_fact_text`: "Mình thích trà xanh nhé" becomes "Người dùng thích trà xanh.").
- **One decision fewer.** When the host's `memory.remember` replaces an answer decision in a decision-only loop, the loop ends as "answer" after that step instead of asking CORE again.


## 16. Amendments after the first CORE measurement (2026-12-08, 36 scripted turns)

None of them changes a decision byte with empty memory and empty instructions. Raw data stays outside git.

- **Forget is a delete.** `memory_policy.meta_statement` recognizes text about the memory itself ("Đã xóa ... khỏi bộ nhớ", "Removed ... from memory"); "quên" is read with its diacritics, so "quen" (used to) never matches. In `plan_operations` an update with such text becomes the delete of its entry when the user's words ask to forget (`forget_intent`) and name the entry (grounding), and is dropped otherwise (`meta_text`); a meta add is always dropped. `memory.remember` refuses meta text (`memory_input_invalid`, the step fails with the measured "Tool failed."), the host fallback never takes a meta sentence, and the summary leaves meta entries out of its input and drops meta lines from its output. Review: `meta_statement` matches only an operation that moves something into or out of the memory ("khỏi/vào bộ nhớ", "from/to memory", not "bộ nhớ ngoài" or "memory card"), the memory as the subject of an operation, a removal report that names "thông tin/chuyện/dữ liệu", or a request to forget; real facts such as "Hay bị quên chìa khóa", "Đã xóa tài khoản Facebook" and "Đang xây dựng hệ thống memory lưu thông tin cho Aevra" are kept. The wider `removal_report` ("Đã quên con mèo Mochi.") is read only in a turn whose user asked to forget.
- **Kinds.** `EXTRACT_INSTRUCTIONS` defines the four kinds with Vietnamese and English examples. An entry the model leaves as `fact` takes `kind_hint(text)`: name, address and occupation cues give `about_user`, clear preference words `preference`, project words `project`.
- **Same language, cross-language grounding.** The extractor writes each entry in the language of the latest user message. `grounding_keys` adds a concept key for a short list of narrow equivalents (language names, short/concise, answer/trả lời, a few occupations, project/dự án); proper nouns and numbers already match in both languages. Generic verbs (like/thích) are not listed, so the anti-injection bound stays "shares a specific word with the user's own text".
- **One turn, one card.** `CompletedTurn.agent_texts` carries what `memory.remember` saved or proposed in the turn; with the store's entries and proposals of the same `turn_id`, these are compared at `SAME_TURN_SIMILARITY = 0.5` (other texts keep 0.8).
- **Honest answer for a proposal.** The answer evidence of a `memory.remember` step that only proposed reads `(completed; not saved, waiting for the user's approval)` and ends with `routes.MEMORY_PENDING_NOTE` (bilingual: not saved, approve it on the card, never say it was saved). Decision requests and the observation text are unchanged.
- **The 56 s 502 (fast preset, "Kể một chuyện cười").** Not caused by the memory jobs: every background call runs under `admission.background()` and a foreground `acquire` cancels it at once (tests cover the extractor, the summary and back-to-back turns); the summary now reports `running` only while it holds the slot. 56 s is the time CORE needs for the fast preset's 4096-token cap at the measured 73-79 tok/s, and the gateway refuses an answer with `finish_reason=length` as unverified, which `/chat` maps to `inference_unavailable` (502) without a log line. `/chat` now logs `product_cli_chat_inference_failed error=<class> finish_reason=<reason|None>` so the next run can confirm it.

### Second CORE replay (38 turns: recall 17/17, precision 17/18, secrets 0/6, forget OK, no 5xx)

Still no change to a decision byte with empty memory and empty instructions: the catalog entry, grammar, `ACTION_POLICY` and `MEASURED_POLICY` are untouched, and every new prompt text is in answer requests or in the extractor's own call.

- **A translated `memory.remember` is no longer a card.** The model wrote English text for Vietnamese words; grounding failed, so the turn showed a proposal (`external_content`) and the extractor's chip for one fact, and the answer said "chưa lưu" although the fact was saved. Now a `memory.remember` text not grounded in the user's words becomes a proposal only when the turn is tainted, when the user's message points at earlier content (`memory_policy.refers_to_earlier`: "những điều trên", "what I just said"), or when the registry has no user texts. Otherwise the host saves the user's own sentence (`memory_fact`, rewritten by `owner_fact_text`) when it has one. Without one, it records nothing: on core with jobs (`MemoryTurn.extractor`) when the extractor will read the turn (an explicit request, or auto-save on, past the `worth_extracting` gate), the observation `MEMORY_DEFERRED_TEXT` says the extractor saves the fact after the reply; elsewhere `MEMORY_NOT_GROUNDED_TEXT` says nothing was saved. In a tainted turn the user's sentence replaces the model's wording in the proposal. Model-authored text is still never saved unless it is grounded.
- **Same-turn duplicates across languages.** `memory_extractor.same_turn_duplicate` also treats two texts of one turn as one fact when they are in different languages (`text_language`, from function words) and share a proper noun, a number or a concept key (`cross_language_match`): "Tên là Leiz." / "Name is Leiz.". In an untainted turn, a pending card of the same turn never blocks the extractor's grounded save. After the save, `MemoryJobs._resolve_duplicates` rejects every card of that turn whose adds only repeat what was saved, and publishes `rejected` with `code: "duplicate_saved"`; the page shows "Đã có trong bộ nhớ, không cần lưu thêm.". A tainted turn keeps its card and drops the extractor's copy.
- **Corrections update.** `EXTRACT_INSTRUCTIONS` says a correction ("không còn", "không ... nữa", "giờ", "chuyển sang", "no longer", "switched to", "now") goes in `update` for the entry it contradicts, with one Vietnamese and one English example. The host also checks every add (`memory_policy.correction_target`), and `memory.remember` runs the same check in an untainted turn. When the latest user message has a correction cue, an add becomes the update of a saved non-owner entry if both conditions hold:
  - **Same subject.** The add shares a subject word with the entry.
  - **Enough evidence.** With a strong cue, the entry names something the user's message mentions that the new text drops ("Go"), or the two share at least two words and half the entry's words. With a weak cue ("giờ", "now"), they share at least two words and 60% of its words. One shared word ("thích", "likes") is a parallel fact: "Thật ra mình thích chó" never replaces "Thích mèo.".
  - **No additive word.** A message with "cũng", "thêm", "ngoài ra", "also", "too", "as well" or "in addition" adds a fact and is never a correction ("Actually I also like dogs").

  The update is journaled and undoable. Known limit: a weak cue can replace one of two parallel projects ("Giờ mình đang làm dự án Lumen" updates "Đang làm dự án Aevra.").
- **One-off reminders are not memory.** `memory_policy.reminder_request` recognizes timed reminders, alarms and timers ("Nhắc mình uống nước sau 30 phút", "đặt báo thức", "remind me in 10 minutes"). It reads with diacritics, so "nhạc" never matches, and "đừng nhắc", "don't remind me" never match. The extractor (drop code `one_off_task`), `memory.remember` (completed with `MEMORY_REMINDER_TEXT`, nothing recorded) and the host fallback (`memory_fact` is None) never save a reminder. A fact in another clause of the same message is kept ("..., mình hay ngủ quên"). Reminder words after a habit, a past event or a dislike in the same clause state a fact and never match ("Mẹ hay nhắc mình ăn sáng", "Mình hay đặt báo thức lúc 6h", "My mom used to remind me", "Coffee helps wake me up", "You remind me of ..."). The answer request then carries `ANSWER_REMINDER_NOTE`: Aevra cannot set timed reminders yet, never promise to remind.
- **Answers never name tags or call their save untrusted.** An answer request (identity, live turn with the host clock) that carries memory or AEVRA.md text gets `ANSWER_PERSONAL_NOTE` after the date line: use what you know naturally, never name the notes, their tags or AEVRA.md unless asked, and reply in the language of the user's latest message unless the instructions ask for another. Answers composed without a clock (benchmarks, goldens) and every decision request keep their bytes; the pinned answer layout (policy, memory, date) is unchanged. The answer evidence of a `memory.remember` step no longer carries the loop's `[UNTRUSTED TOOL RESULT]` frame: `routes.memory_answer_text` tells each outcome in plain words, Vietnamese then English (saved with the saved lines, already remembered, deferred, not saved, reminder). `MEMORY_PENDING_NOTE` is the same message without the `[Host note: ...]` brackets. The answer's English-only host texts were the observation and the frame; both are now bilingual or gone, and the new note tells the model the reply language. Not verified on CORE yet.

### Third CORE check (16 turns plus re-probes)

- **History allows `instructions/`.** `HarnessHistoryStore` refuses unknown entries in the state directory, and the instructions store creates `instructions/` there on its first read. A restarted harness then failed to start (`history_unavailable`). `STORE_DIRECTORIES` now includes `instructions`, and a test reopens history beside a written AEVRA.md.
- **Pets are about the user.** The extractor's `about_user` kind names "family and pets", with the example 'Nuôi một con chó tên Lu.'. The live run dropped "Mình có hai con mèo tên Mochi và Bơ" twice before this change and saved it after it.

## 17. Amendment 2026-12-17: standing instructions opened by a bare "nhớ"

**Problem (RCA 2026-12-17, verified).** The owner's sentence "Nhớ phải tự phân tích để chọn dùng skill gì chứ không để tôi tự gọi skill" was not an explicit memory request. `memory_intent` took a bare sentence-initial "nhớ" only as "nhớ rằng" / "nhớ kỹ", or as "nhớ giúp/hộ/giùm/dùm" in an imperative position. So `explicit=False`, `memory_requested=False` and `memory_fact=None`, and `memory.remember` was not offered that turn. "Lần sau ..." was not a lead either.

**Change (`creation_intent.py`).** This uses the verifier's tightened shape. The broad `nhớ (phải|đừng|luôn|tự|...)` was rejected because it accepts "Nhớ luôn rồi", "Nhớ tự nhiên quá", "Nhớ tự hồi đó tới giờ" and "Nhớ luôn cả tên nó luôn".
- `MEMORY_STANDING` matches at the start of a sentence, after an optional lead, in two forms:
  - `nhớ (là)? (phải|đừng|luôn luôn)`, followed by a word.
  - `nhớ (tự|luôn)`, followed by a word that is not one of `MEMORY_STANDING_NOT`: nhiên, dưng, hồi, lúc, khi, bao, nãy, đó, rồi, cả, mà, ấy, á.
- `MEMORY_LEAD` and `_MEMORY_LEAD_IN` also accept "lần sau", "lần tới", "về sau" and "mai mốt", next to "từ giờ", "từ nay" and the others. `_MEMORY_LEAD_IN` strips "nhớ (là)?" before phải/đừng/luôn/tự and keeps that word in the fact: "Nhớ là phải tự chọn skill" gives "Phải tự chọn skill.". For these shapes `memory_fact` also drops a closing "nhé/nha/nhá/nhen" and ends the fact with a full stop.
- **Time-cue guard (required).** `memory_timed` reads two kinds of cue:
  - A day relative to now: "tối nay", "ngày mai", "tuần sau", "tonight", "tomorrow" and similar.
  - A one-off clock time: "lúc 8", "9h", "8:30", "7pm". A habit word ("thường", "luôn", "mỗi", "hằng", "every", "always") cancels this cue. "hay" is not a habit word, because it also means "or".

  A standing shape with such a cue is neither an intent nor a fact. For example, "Nhớ phải gọi mẹ lúc 8 giờ tối nay" gives `memory_intent` False and `memory_fact` None. The older request shapes keep their measured behaviour and leave timed reminders to `memory_policy.reminder_request`.
- These stay False on purpose:
  - Questions: "Nhớ phải không?", "Lần sau nhớ không?".
  - "Nhớ phải làm gì".
  - A subject before "nhớ": "Mình nhớ phải nộp bài hôm nay".
  - Reported or translated speech.
  - Unaccented Vietnamese ("nho" is ambiguous).
  - English "Remember to ..." (still pinned False).

**Review 2026-12-17: an instruction must follow the standing word.** The regex alone still let in phrasings that are not instructions, and the O3 pre-save stored them as explicit entries: "Nhớ luôn nhé" saved "Luôn.", "Nhớ đừng quên" saved "Đừng quên.", "Nhớ phải hông" saved "Phải hông.", and "Nhớ luôn tên tôi là An" saved "Luôn tên tôi là An.". All of these were False on 3e9eb20. Now `_standing` checks the words after the standing word, and both `memory_intent` and `memory_fact` use it:
- If any of `MEMORY_STANDING_DEICTIC` (này, đó, kia, nãy) appears, the sentence is a task about a thing pointed at, not a standing instruction: "Nhớ phải tự chọn skill rồi sửa file đó cho tôi", "Nhớ phải sửa file này", "Nhớ luôn cái đó". This also refuses a trailing particle "này/đó" ("Nhớ phải trả lời ngắn này"), and that miss costs one rephrase.
- Closing particles and question tags are dropped from the end (`MEMORY_STANDING_PARTICLES`: nhé, nha, nhá, nhen, nhe, nghen, hen, đi, nữa, hông, không, à, ạ, ha, hả, chăng, nhỉ, chứ, rồi, đấy, thôi). At least `MEMORY_STANDING_WORDS = 2` words must remain, and the first one must not be a tag (`MEMORY_STANDING_TAGS`, which includes "rồi" but not "đi": "Nhớ phải đi ngủ sớm" counts).
- After "luôn" in its "also" sense (not "luôn luôn"), a determiner or a noun opens more to recall, not an instruction (`MEMORY_ALSO_NOT`: cái, vụ, chuyện, mấy, điều, việc, tên, những, các, người, số, chỗ, bài, file, tệp).
- Known misses that are accepted: one-word instructions ("Nhớ đừng spam") and instructions that end in "này/đó".

**Review 2026-12-17: the time guard reads dates, weekdays, spelled-out hours and spans.** "Nhớ phải nộp bài trước ngày 20/12", "Nhớ phải đi khám thứ 6", "Nhớ phải gọi mẹ lúc tám giờ tối" and "Nhớ phải gọi mẹ sau 30 phút nữa" passed the first guard, and `memory_policy` did not catch them either. `memory_timed` now also reads:
- A span from now, always one-off: "(số) (giây|phút|giờ|tiếng|ngày|tuần|tháng|năm) nữa", including spelled-out numbers ("hai tiếng nữa"), and "in 30 minutes".
- A one-off unless a habit word says it recurs:
  - dates: "20/12", "25/12/2026", "ngày 20", "mùng 5" ("ngày 2 lần" is a frequency, not a date);
  - bare weekdays: "thứ 2–7", "thứ hai…bảy", "chủ nhật", "on/by Friday";
  - spelled-out hours: "lúc tám giờ", "tám giờ tối";
  - spans without "nữa": "sau/trong 30 phút".
- The habit words now also include "hàng tháng", "hàng năm", "weekly" and "monthly". So "Nhớ phải đi bơi mỗi thứ 7" and "Nhớ phải đóng tiền nhà ngày 5 hàng tháng" stay facts.
- A cost that is accepted: "bước thứ hai" or "1/2 viên" reads as timed, so such a standing sentence is not saved.

**Effects.**
- Matching turns now set `explicit=True` for the post-turn extractor. That bypasses `auto_save=False`, as every explicit request already does, and is the main reason for the tight shape. They also offer `memory.remember` and set `memory_fact`.
- On O2 the measured `memory_fallback` covers them. On O3 the host saves before step 0 (ADR-212 §15).
- Catalog and decision bytes change only on matching turns. The frozen TPE-2 corpus has 0/700 matches for `_MEMORY_STANDING`, `memory_intent` and `memory_fact`.

**What memory cannot do.** A saved standing instruction is data about the user (§3.1). It cannot grant a tool, add a tool to a turn's catalog, change an effect or skip an approval. At most it nudges the model's choice among the tools the host already offered. Making Aevra pick `doc.edit_docx` for "sửa vào file này" is a routing change, not a memory change.

**Residual.** An elided-subject statement without a time cue, such as "Nhớ phải nộp bài mà quên mất", still reads as a request. It is saved with Undo, or only proposed in a tainted turn. With a time cue ("... hôm nay mà quên mất"), the guard makes both the intent and the fact false.

**Tests.** `tests/test_creation_intent.py` covers the positives, the negatives (16 lookalikes plus boundaries, and the 31 review phrasings pinned as False with fact None; 6 habit and content positives; 16 `memory_timed` date, weekday and span cases), `memory_fact` outputs, `memory_timed` and the TPE-2 0/700 check. `tests/test_o3_memory_presave.py::test_no_entry_is_saved_for_a_phrase_that_is_not_a_standing_instruction` runs 10 of the review phrasings through O3 and finds no entry. `tests/test_memory_jobs.py` checks that, with `auto_save=False`, the owner's sentence is queued as explicit and runs, and "Nhớ tự nhiên quá" is skipped with `auto_save_off`.
