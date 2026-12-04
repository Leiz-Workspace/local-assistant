# ADR-202: Chat tools and the disk artifact store

**Date:** 2026-11-30

**Status:** Accepted by the owner on 2026-11-30 through the approval of `docs/AEVRA_AGENT_CAPABILITY_PLAN.md` with every recommended default (QĐ-1 to QĐ-20, "Approve, start"). This ADR is deliverable 1 of phase 1 (plan §3.1).

**Scope:** `ai/` (Aevra / Local Assistant): harness chat, attachments, skills and a new artifact store. No model, preset, runtime flag, context size or service changes.

**Relates to:** ADR-181 (opt-in harness, readonly runs, process-local grants), ADR-197 (harness error codes), ADR-200 (proposed model-proposed tool calls, still Proposed), ADR-201 (aevra-core-stack, attachments, native app unit).

**Amends:**
- ADR-181 §"Decision and rationale" line 13: the explicit tools that ADR allowed for `/runs` (at most four readonly evidence calls, then one CORE completion) are also allowed for chat turns, and chat may run class A tools (below). Its "no recovered grants" rule no longer covers skill installations (D6); run history still recovers no authority.
- ADR-200: its read-only scope is widened to class A for host-run explicit tools only. ADR-200 stays Proposed; nothing here lets CORE propose or select a tool.

---

## 1. Context

The owner approved phase 1 of the capability plan: Aevra should do useful work (search, fetch, read files page by page, create DOCX/XLSX and text files, edit a DOCX into a new copy) without relying on a 9B model to pick tools. The user (through `/`) or a host suggestion chip picks the tool, the host runs it, and the result enters the context as untrusted evidence. Outputs need somewhere durable to live: today generated media live only in `GenerationJobs.artifacts` in process memory, and installed skills vanish on every restart, so `/skill` forgets them.

The core stack has no `DATABASE_URL`. QĐ-6 chose the harness disk over Postgres.

## 2. Decisions

### D1. Tool classes

| Class | Meaning | Runs |
|---|---|---|
| R | Read only (search, fetch, time, calc, read a file) | Automatically |
| A | Creates a new artifact in the store, never overwrites | Automatically (QĐ-5) |
| W | Changes existing data or has an outside effect, including overwriting an original | Only after owner approval |
| X | llama-server built-in tools and MCP (`--tools` stays unset, ADR-200) | Never |

Taint rule (plan §3): once untrusted text is in the context, every W tool and every network call to a model-chosen URL needs approval. Capabilities are fixed when a run starts. Tool, web and file results are always untrusted evidence, neutralized and wrapped by `evidence_block` (`context_composer.py:45-51`).

### D2. The seal does not move

Chat tools run in the harness process before the single model call. No `tools` key reaches CORE; `core_request_seal.py` is not changed and no `EXEMPT_FIELDS` entry is added. Any later relaxation is a new sealed site with a literal check, under its own ADR.

### D3. The artifact store lives on the harness disk

`ArtifactStore` (`src/infrastructure/artifact_store.py`) owns two directories inside `ASSISTANT_HARNESS_STATE_DIR`:

```
<state>/artifacts/<owner-uuid>/<artifact-uuid>        content, 0600
<state>/artifacts/<owner-uuid>/<artifact-uuid>.json   manifest, 0600
<state>/files/<owner-uuid>/...                        same layout for stored uploads
```

- Every directory is 0700, owned by the app user, opened with `O_NOFOLLOW` relative to a pinned descriptor. A link or a group/world-accessible directory makes the store refuse to open.
- An exclusive `flock` on `artifacts/` keeps a second process from evicting under the first.
- Writes are atomic: content first (temporary, fsync, rename), then the manifest, which is what makes an item visible. At open, temporaries and content without a manifest are removed; an unreadable manifest is hidden, logged by count, and its bytes keep counting against the quota until removed by hand.
- Manifest (schema 1, exact fields): `id`, `owner_id`, `kind` (`artifact` or `file`), `name`, `media_type`, `size`, `sha256`, `source` (`tool` or `upload`), `tool`, `run_id`, `created_at`, `last_used_at`. No prompt, argument or content is stored in it.
- Names are host-chosen display names: NFC, no path, control or reserved syntax, at most 255 bytes, with a suffix from a closed list (docx, xlsx, pptx, pdf, csv, md, txt, json, html, svg, png, jpg, jpeg, webp). The media type follows from the suffix.
- Downloads re-check size and SHA-256 before the first byte is sent; a mismatch answers `artifact_unavailable` (503).

`HarnessHistoryStore` already owns the state directory and refuses unknown entries. It now skips exactly `artifacts`, `files` and `skills` when they are directories; a file or link under those names still fails closed.

### D4. Limits and cleanup (QĐ-4)

- 1 GiB per owner across artifacts and stored files, at most 1000 items per owner.
- 50 MiB per item.
- At most 4 artifacts per run (`artifact_run_limit`, 429).
- When a new item does not fit, the owner's least recently used items are deleted until it does (LRU on `last_used_at`, updated on download). Other owners are never touched. An item larger than the quota is refused (`artifact_too_large`). The eviction is planned first: the quota (`artifact_quota_exceeded`, also when unindexed bytes leave no room) and the free-space reserve (`artifact_store_full`, counting the bytes eviction would free) are checked before anything is deleted, so a refused write never costs the owner an item.
- The new bytes are written and synced outside the store lock, and a download's digest is computed outside it, so listings and other requests never wait on a large write or hash; the chat tools and the delete routes call the store off the event loop. An item removed while its download was being checked answers 404.
- The store keeps a 2 GiB free-space reserve on its filesystem (`artifact_store_full`, 507), like the upload spool.

### D5. Artifact routes

Under the existing harness router and its rules (`HarnessRoute`: loopback only, bearer or browser cookie; browser writes need `Origin` equal to the app origin and `X-Harness-UI: 1`; bodies bounded; every request audited with method, route and status only):

| Route | Result |
|---|---|
| `GET /api/v1/harness/artifacts` | `{items, used_bytes, quota_bytes}`, newest first |
| `GET /api/v1/harness/artifacts/{id}` | One manifest without `owner_id` |
| `GET /api/v1/harness/artifacts/{id}/content` | Bytes with `Content-Disposition: attachment` (ASCII fallback plus RFC 5987 UTF-8 name), `X-Content-Type-Options: nosniff`, `Cache-Control: private, no-store`, `Content-Security-Policy: default-src 'none'; sandbox`, exact `Content-Length` |
| `DELETE /api/v1/harness/artifacts/{id}` | `{removed: true}` |

Absent and foreign identifiers both answer `artifact_not_found` (404). Without a state directory the routes answer `artifact_store_unavailable` (503). `/status` reports `artifacts: {enabled, quota_bytes, max_item_bytes, max_per_run}`.

### D6. Installed skills persist

`SkillStore` (`src/infrastructure/skill_store.py`) writes one record per explicit installation to `<state>/skills/<installation-uuid>.json` (0600): schema 1, installation, owner and workspace identifiers, the exact manifest text and its SHA-256. At startup `ProductHarness` restores each valid record through `SkillRegistry.restore`, which parses the manifest again and requires the recorded digest. The persisted record is the owner's earlier explicit trust confirmation, so no new review is created. A record that fails any check is skipped, counted in the log and never restored (the safe direction).

- Install: the registry installs first, then the record is written; if writing fails the installation is revoked and the reply is `skill_store_unavailable` (503), so a skill is never silently process-local.
- Uninstall: the record is deleted first; if that fails the in-memory grant stays and the reply is 503, so a restart cannot resurrect a skill the owner was told is gone.
- `/status` reports `skills_persistent: true` only when the store is open.

Runs, reviews, browser sessions and context archives stay process-local as before.

### D7. More attachment formats

`POST /api/v1/harness/attachments/extract` also accepts DOCX, XLSX, PPTX, Markdown and CSV (it already accepted PDF and images):

- Every upload still passes the sandboxed verifier first. PPTX joins the shared OOXML checks (`file_content_verifier.verify_ooxml`: bounded ZIP expansion, no macros, ActiveX, embeddings or external relationships) and the shared `MEDIA_BY_EXTENSION` policy.
- DOCX and XLSX are read by the existing bwrap workers (`docx_processor`, `xlsx_processor`); PPTX by a new worker of the same shape (`pptx_worker`, no network, cleared environment, rlimits, data through file descriptors). Workbook formulas are shown as text with their cached value and are never evaluated.
- Text is cut at a slide, worksheet or line boundary to the existing 64 KiB per-attachment limit and the reply says where it stopped (`unit`: `page`, `slide`, `sheet` or `document`). The header states that the content is unverified data, not instructions.
- `/status.attachments` gains `office`, `text` and `extensions`. The web composer and the CLI send DOCX, XLSX and PPTX to the route; the web composer also sends Markdown or CSV there when the file is too long for the in-browser path.

No new dependency: reading uses `lxml` and `defusedxml`, already runtime dependencies. `python-docx` and `openpyxl` stay dev-only; tests use them to build fixtures. Creating DOCX/XLSX (deliverable 5) uses them from the project environment without a lockfile change (D9).

### D8. Explicit chat tools (`apps/harness/chat_tools.py`)

A chat turn whose current user message starts with `/<tool>` on its first line runs that tool on the host before the single model call. Later lines stay the user's question; earlier turns are history and never run again. Only the core profile may run tools (`tools_not_authorized_for_profile`, 403); a malformed tool line is refused before admission (`tool_arguments_invalid`, 422).

| Command | Class | Bound | Source |
|---|---|---|---|
| `/search q` | R | 20 s | `WebSearchService.snippets` → `SearchPipeline.sources`: the existing quota, query normalization and SearXNG adapter, provider stage only (no search-answer CORE call), at most five `[S1]`-cited snippets |
| `/fetch url` | R | 25 s | `BoundedWebFetcher` with the D49 policy: public HTTPS only, IP literals, private names and credentials refused before DNS, every hop's pinned address checked; `http://` and bare hosts are asked over HTTPS (`upgraded_to_https`); before the unchanged strict check the tool drops a `#fragment`, IDNA-encodes a non-ASCII host and percent-encodes non-ASCII path and query characters as UTF-8 (ASCII stays as written); `ASSISTANT_WEB_FETCH_ENABLED=0` turns it off (QĐ-13 default on) |
| `/time [zone]` | R | 2 s | Server clock in Asia/Ho_Chi_Minh or a named zone: an IANA name in any case, a bare city (`Tokyo`, `New York`), a fixed alias table (`Asia/Saigon`, `Vietnam`, `ICT`, `giờ Việt Nam`, `Hà Nội`, `Sài Gòn` → Asia/Ho_Chi_Minh, and a few country and city names) or `UTC/GMT±H[:MM]`; input is stripped. For another zone the result also gives Vietnam time and the difference (`host_iso`, `difference_minutes`). Unknown names answer `time_zone_unknown`; a city whose zones differ now answers `time_zone_ambiguous` (422). The host line that closes every turn names the zone and offset (`[Host] Bây giờ là 10:05 giờ Việt Nam (Asia/Ho_Chi_Minh, UTC+07:00).`) |
| `/calc expr` | R | 2 s | Closed AST subset: numbers, `pi`/`e`/`tau`, `+ - * / // % **` (`^` is a power), an allowlist of math functions; integer results at most 4096 bits; no names, attributes or `eval`. Everyday notation (see below) |
| `/read [file] [N or N-M]` | R | 90 s | A kept upload or an artifact by id or exact name (the range may carry a unit word such as `trang`, `dòng`, `slide`, `page`, an en or em dash, spaces around the dash or `đến`/`to`): PDF pages (sandboxed range extractor, pages before the range are not parsed for text), DOCX lines, XLSX sheets, PPTX slides, CSV/MD/TXT lines; the stored bytes pass the store's digest check and the sandboxed verifier first; without an argument it lists the owner's newest items. A unit cut partway is named in the evidence: a single page, line, sheet or slide larger than one read shows its start with `Đã cắt: … dài hơn giới hạn một lần đọc` and the continuation starts at the next unit; a sheet or slide cut after earlier units says `Đã cắt: … chỉ hiện phần đầu` and the continuation restarts at it |

- `/calc` everyday notation, applied before parsing; a reading that cannot be decided is refused, never guessed:
  - `N%` not followed by an operand is a percentage (`15% * X`, `15% của X`, `15%+1` = 1.15); `10 % 3` and `10%3` stay modulo. `N% X` with the percent sign on `N`, a space and then an operand (`50% 200`, `15% (200)`, `15% 200.000đ`) is refused as `calc_ambiguous_number`, because it reads as "N percent of X" to a person and as modulo to the parser; so is any `%` whose right operand is a money amount in đồng, USD or `$` (`15%200.000đ`, `15 % 200.000đ`, `15 % 200 USD`, `15 % $200`). A percentage that is the whole right operand of `+` or `-` is relative to the left operand, as on a desk calculator: `A + p%` = `A * (100 + p) / 100`, `A - p%` = `A * (100 - p) / 100` (the result shows the rewritten expression).
  - Two or more dot groups (`1.200.000`) or two or more comma groups (`1,200,000`, outside a function's argument list) group thousands; inside a call, a comma between a 1-3 digit head and exactly three digits (`hypot(3,000, 4,000)`, `max(1,000, 5)`, `pow(2,100)`, also with a dot decimal after it as in `max(1,000.5, 2)`) may be English grouping or an argument separator and is refused, while `max(1,5)`, `max(0,500)`, `max(0,500.5, 2)`, `max(1, 500)` and `round(2.5,100)` stay argument lists; `1.200.000,5` and `1,5` (a comma before other than three digits, or after a leading 0) use a decimal comma; `1,200.5` is English.
  - One separator followed by exactly three digits (`50.000`, `1,500`) is ambiguous and is decided by evidence elsewhere in the expression:
    - A number right before a đ/₫/VND/vnđ/đồng marker is an amount in đồng and is thousands either way (`50.000đ`, `50,000đ`); mixed separators with a three-place fraction (`1.200,000đ`) are refused. Its separator still counts as evidence for the other numbers: `50.000đ` is Vietnamese grouping, `1,500đ` is English grouping (so `1,500đ + 20.000` is refused).
    - A single dot group is thousands when the expression has Vietnamese dot grouping or a decimal comma and no English evidence (`2.500.000 - 500.000`, `50.000 * 0,5`, `50.000đ + 20.000`). A marker on an ungrouped amount shows the currency, not how the writer groups digits, so it is not such evidence: `50000đ * 1.125`, `200000 vnd x 1.075` and `5đ + 1.500` are refused rather than read as 1125, 1075 and 1500.
    - A single comma group is thousands only when there is English comma grouping and no sign of a Vietnamese writer (`1,200,000 + 1,500`). Vietnamese evidence, including a marker alone, makes it refused (`1.200.000 + 1,500`, `50000đ + 1,500`, `1,500,000đ + 1,500`); it is never read as a decimal, because `1,500` is also how English writes 1500.
    - Every other case, evidence for both conventions, and a digit-comma-digit inside a function call next to Vietnamese evidence or a marker (`round(1.200.000*1,1, 0)`, `max(50000đ*1,1)`) answer `calc_ambiguous_number` (422).
  - A standalone `x`/`X` between operands is `*` (`0x1F` stays hexadecimal), `:` between operands is `/`, and trailing đ, ₫, VND, vnđ, đồng, USD and a leading `$` are dropped.
- `/convert` also reads `tệp sang pdf`, `tệp thành file pdf` and `tệp -> pdf`: the connector words are dropped before the reference and target are split.
- The caller holds the CORE admission for the tool and the answer. The result is framed as `Tool result: /<tool> (host-run, untrusted)` and goes into evidence slot 0, ahead of attachments, at most 32 KiB, cut at a line with a visible marker; `evidence_block` neutralizes and wraps it like any attachment. A turn with four attachments has no slot left (`tool_evidence_full`, 409). The answer must see slot 0: if the context leaves it out, the turn fails with `tool_evidence_omitted` (422) before CORE is called, and the web UI shifts the attachment indices of the context report by one on tool turns.
- Attachments carry the `file_id` the extraction route returned. A tool that opens "the attached file" (an `/edit-docx` without a reference, or `/read`, `/convert` and `/edit-docx` naming an attachment of the turn) opens that kept upload by id; an attachment without an id is refused with `file_not_kept` (422) instead of falling back to an older file of the same name. If `/chat` fails after a class A tool stored files, the error body still lists them under `detail.artifacts`, and the CLI prints their ids.
- The seal is unchanged: CORE receives the same `harness_stream` or `gateway_complete` payload with evidence in the user turn; no `tools` or `tool_choice` key.
- `/chat/stream` frames, all before `event: context`: `event: status` (`waiting`, holder `tool` or `inference`) when the slot is held on arrival; `event: tool` (`running`, then `done` or `failed`, with the detailed code); `event: artifact` for each item a class A tool stored. A failed tool ends with `event: error` carrying `tool_failed`, `tool_timeout`, `tool_busy` or `tool_unavailable`, and CORE is not called. `/chat` returns the same record under `tools` or answers the detailed code.
- `/status` gains `chat_tools` (per-tool availability, slot size, running tool) and `busy` (`admission`, `tool`); `web_search` reports `chat: true, reason: explicit_tool` when the service runs and the profile is core.
- Uploads: `/attachments/extract` keeps each verified PDF, DOCX, XLSX, PPTX, CSV, MD, TXT, PNG, JPG/JPEG or WEBP upload in the owner's `files/` (source `upload`) and returns its `file_id`; the same bytes under the same name are kept once (the existing item is marked used and its id returned). Keeping counts against the same quota and LRU, a store failure only skips it, and `ASSISTANT_KEEP_UPLOADS=0` turns it off. Kept images are what `/docx` may place. `GET /files`, `GET /files/{id}` and `DELETE /files/{id}` list and remove kept uploads under the D5 rules. TXT joins the extraction route.
- Audit logs carry the tool call id, owner, tool, class, state, code, bytes, truncation, artifact count and duration; never queries, URLs, expressions, file names or results.

### D9. Creation tools (deliverable 5)

Four class A commands create a new artifact from a typed plan and one converts a stored file. None overwrites anything (QĐ-5).

| Command | Tool | Bound | Output |
|---|---|---|---|
| `/docx request` | `doc.create_docx` | 240 s | DOCX (A4) from typed blocks: heading 1-3, paragraph (quote, bold, italic, alignment), list, table, code, page break, image from a stored PNG/JPG/WEBP |
| `/xlsx request` | `sheet.create_xlsx` | 240 s | XLSX: typed values, styled cells, allowlisted formulas written as text, native charts (column, bar, line, pie, area, scatter) |
| `/md request`, `/csv request` | `file.create_text` | 240 s | Markdown without raw HTML; UTF-8 CSV with formula-like text guarded by `'` |
| `/convert file target` | `file.convert` | 100 s (60 s LibreOffice) | Allowlisted pairs only: DOCX, XLSX, PPTX, MD, TXT, CSV → PDF; MD, TXT → DOCX; CSV → XLSX; XLSX → CSV (first sheet) |

**Plan call.** The creation commands make one CORE call before the answer: `ProductInference.plan` sends the conversation, the host task and the request with `response_format` `json_schema` at the existing `harness_structured` seal site, preset `fast` (thinking off), temperature 0, no stream, no `tools`. The schema bounds structure; `office_plan_contract` then validates the first answer completely and never repairs it (unknown keys, control characters, oversized parts and bad references are refused). The only rewrites are the stored formula forms named under **Formulas** and the file name: an extension the model wrote into the title (`Bảng lương.xlsx`) is dropped before the host adds the plan's own suffix, so names never end in `-xlsx.xlsx`. The model writes data only: no code, paths, markup or package parts.

**Formulas.** A formula is accepted only if every token is a literal, an operator, an A1 cell/range/column/row reference on a sheet of the same workbook, or a call of a fixed function list (SUM, IF, VLOOKUP, ROUND, ... 80 names). Refused: `HYPERLINK`, `WEBSERVICE`, `FILTERXML`, `INDIRECT`, `OFFSET`, `CALL`, `REGISTER`, `RTD`, `INFO`, `CELL`, external workbooks (`[1]Sheet!A1`), DDE (`cmd|...`), structured references, defined names, array braces, `@` and error literals. A comma outside every function call is refused (a decimal comma Excel cannot read). An unquoted sheet name may use Unicode letters (`Tháng1!B2`); it must still be a sheet of the workbook and is stored quoted (`'Tháng1'!B2`). Vietnamese-locale `;` argument separators outside strings are stored as `,`; in such a formula a comma is accepted only between two digit runs (a decimal comma, `1,5` → `1.5`) and any other comma is refused. Text cells that start with `=` stay text. The same check runs on every formula, defined name and validation formula found in the produced workbook, including workbooks LibreOffice writes from CSV (its import evaluates no formulas).

**Sandbox.** `office_create.worker_command` derives from the shared document sandbox: `--unshare-all` (no network), `--cap-drop ALL`, cleared environment, read-only root and code, uid/gid 65534, a private 512 MiB `/tmp` for the LibreOffice profile, input through the sandbox payload and one JSON result through a host file. The worker re-validates the plan, sets rlimits (3 GiB address space, 90 s CPU, 128 MiB files), builds with python-docx or openpyxl or renders text, and checks its own output before writing it. The host requires uid 65534, zero capabilities and an empty route table in the result, binds the bytes to their SHA-256 and magic, and then runs the shared sandboxed verifier (`verify_file`) over DOCX, XLSX, PDF, CSV and Markdown outputs, so every artifact can also be read with `/read`. One worker runs at a time. A chat tool waits up to 65 s for a preview conversion to free it (chat tools are already serialized by the admission and a preview never waits for the admission, so this cannot deadlock), then answers `create_busy`; a preview refuses at once. A cancelled turn stops and joins the namespace before it returns.

**Output checks** (`office_output_checks`): no VBA, macro sheets, ActiveX, embeddings, external links, data connections, custom UI or macro-enabled content types; every relationship internal, relative and resolvable, none of type attachedTemplate, oleObject, package, aFChunk, externalLink, control, subDocument, frame or hyperlink; no `altChunk`, `object`, `control`, `subDoc` or font embedding in Word parts; Word fields only PAGE, NUMPAGES, SECTIONPAGES, TOC, PAGEREF, REF, SEQ, STYLEREF, NOTEREF, DATE, TIME (instruction text joined across runs); PDFs unencrypted without actions, scripts, forms, attachments, remote go-tos or URI links; HTML and SVG only from fixed tag and attribute lists (HTML and SVG and JSON rendering exist in the worker but no command exposes them yet). openpyxl's absolute part targets are rewritten as relative ones so the shared verifier accepts its workbooks.

**Codes.** `plan_invalid` (502), `plan_truncated`, `plan_context_overflow`, `formula_refused`, `plan_image_invalid` (422), `plan_too_large`, `output_limits_exceeded` (413), `plan_unavailable`, `create_unavailable`, `convert_unavailable` (503), `plan_timeout`, `create_timeout`, `convert_timeout` (504), `create_busy` (429), `create_image_not_found`, `convert_file_not_found` (404), `create_image_unsupported`, `convert_pair_unsupported` (415), `output_rejected`, `create_failed`, `convert_failed` (502), and the store's own codes. The stream's closed error event maps them to the D8 umbrella codes. `/chat` allows 120 s plus the tool's bound.

**Dependencies.** No dependency or lockfile change. python-docx 1.2.0 and openpyxl 3.1.5 stay in the dev group, as ADR-077 did for report export: the core stack runs from the project `.venv` (`uv run --no-sync`), which has them. Where they are missing (a `--no-dev` image or package) `/docx` or `/xlsx` report `available: false` in `/status` and answer `create_unavailable`; `/md`, `/csv` and `/convert` need only bubblewrap and LibreOffice. Promoting both to runtime dependencies for packaged builds is an owner decision.

**Logs** carry the tool call id, owner, kind, plan byte count, artifact id, byte counts and codes; never the request, the plan, file names or content.

### D10. Word edit into a new copy (deliverable 6)

`/edit-docx [file | "file" | id] [N | N-M] request` (tool `doc.edit_docx`, class A, 240 s) replaces text in a stored DOCX and keeps the result as a **new** artifact named `<source> (đã sửa).docx`. The original upload or artifact is never written (QĐ-5: overwriting stays class W). Tracked changes, comments and wider structure support are phase 4 (plan §3.4).

- **Source.** A quoted name, a leading file id or a leading name ending in `.docx`; without one, the turn's single attached `.docx`, opened by its kept id (several are `edit_source_ambiguous`, none is `edit_source_required`, one that was not kept is `file_not_kept`). An unquoted leading name, or a quoted phrase not ending in `.docx` (`/edit-docx "quý 3" đổi thành "quý 4"`), that matches nothing falls back to the attached DOCX, because it is then the start of the request. The bytes pass the store's digest check and the shared sandboxed verifier, and must fit the 25 MiB DOCX worker limit.
- **Listing.** The existing sandboxed DOCX reader (`docx_processor`, `docx_contract`) returns the paragraph view. The host lists non-empty paragraphs as `[P<id> style or table cell] "text"` (runs as `R1=... R2=...` when a paragraph has several) within 20 KiB, from the optional range; paragraphs the reader marks not editable (fields, hyperlinks, drawings, revisions, bookmarks and other non-run content) are shown as `khóa` and never offered. The listing goes to the planner as evidence slot 0, wrapped and neutralized like any attachment; the turn's other attachments follow, and the attached copy of the source itself is not sent twice. If the composer omits the listing, the plan is refused (`plan_context_overflow`).
- **Plan call.** One `ProductInference.plan` call, unchanged from D9: `harness_structured` seal site, preset fast, thinking off, temperature 0, no stream, no `tools`. Schema: `{"edits": [{"paragraph_id", "text", optional "run_index"}]}`.
- **Validation without repair** (`docx_edit_contract`). Unknown keys, wrong types, control characters, carriage returns, text over 8000 characters and more than 100 edits are refused. A target outside the offered paragraphs or runs is `edit_target_invalid`; two edits of one run are `plan_invalid`. A paragraph edit without `run_index` writes the text into the first run (keeping its formatting) and empties the other runs. Edits equal to the current text are dropped; a plan that then changes nothing is `edit_no_changes`. The result is a `docx_contract.RewritePlan` bound to the source SHA-256, which the worker checks again (`edit_source_changed`).
- **Rewrite and oracle.** The existing DOCX worker rewrites a copy in its sandbox (no network, uid 65534, cleared environment, rlimits) and verifies the OOXML it wrote. The host then reads the copy back through the same sandboxed reader and requires the view to equal the source view everywhere except the planned run texts: paragraph count, order, styles, editability, run count and direct formatting, tables and declared styles (`edit_verify_failed` otherwise). The copy then passes the shared verifier and is stored as in D9.
- **Sandbox slot.** The edit takes the single extraction slot before the first read and holds it through the plan call and the rewrite, refusing at once when it is held (`edit_busy`), like `/read`; waiting could deadlock with a vision extraction that holds the slot and waits for the admission. An extraction or preview started meanwhile answers busy at once, so the edit never fails after its plan was written. Each sandbox phase is bounded at 45 s (`edit_timeout`). A cancelled turn joins the running phase and releases the slot before it returns.
- **Answer receipt.** The tool result names the new artifact, says the original is unchanged and lists at most 40 changed paragraphs as `P<id>: "before" → "after"` (each side cut at 240 characters, 12 KiB in all); a cut listing names the next range to edit.
- **Codes.** `edit_source_required`, `edit_source_ambiguous`, `edit_range_invalid`, `edit_nothing_editable`, `edit_target_invalid`, `edit_no_changes` (422), `edit_file_not_found` (404), `edit_type_unsupported`, `edit_source_invalid` (415), `edit_too_large` (413), `edit_source_changed` (409), `edit_busy` (429), `edit_unavailable` (503), `edit_timeout` (504), `edit_verify_failed`, `edit_failed` (502), plus the D9 plan codes and the store's codes. The command parser now accepts a hyphen in tool names.
- **Dependencies.** None added: the reader and rewriter use `lxml`, already a runtime dependency.
- **Logs** carry the tool call id, owner, source and artifact ids, plan byte count, run and paragraph counts and codes; never the request, the plan, document text or file names.

### D11. Tool cards, file chips, preview panel and the pre-router (deliverables 7 and 9)

- **Stream reader.** `api.js` `streamChat` passes `event: status`, `event: tool` and `event: artifact` frames to the controller. `tools.js` validates each frame field by field (UUID ids, known tool names and states, finite codes, bounded strings, lists and depth, control characters removed) before anything is stored or drawn. A message keeps at most 4 tool records and 8 artifacts in IndexedDB; export/import carries them through the same validation, and a record still `running` when a stream stops or is imported becomes `failed` with `tool_cancelled`.
- **Tool card** (`ui/chat.js`). One collapsed `<details>` per call above the answer: command, shortened argument, state, one-line summary; opened, it shows the class (R or A), duration, evidence size, the detailed failure code in Vietnamese, per-tool rows, and for `/search` and `/fetch` the cited sources. Only `http(s)` URLs without credentials become links (`rel="noopener noreferrer"`, new tab); every other value is text.
- **File chips.** One chip per artifact with **Tải về** (a session-aware `fetch` of `/content` into a same-origin `blob:` download, which the existing Electron allowlist already permits) and **Xem trước** when a preview exists.
- **Preview route.** `GET /api/v1/harness/artifacts/{id}/preview?page=N` and `GET /files/{id}/preview` (`apps/harness/artifact_preview.py`), owner-scoped like D5, `private, no-store`, JSON only:
  - `pages`: PDF, DOCX and PPTX. DOCX and PPTX pass the shared verifier, then the D9 LibreOffice sandbox converts them to PDF once per content digest; one page per request is rendered to PNG by the existing page sandbox (`page_ocr.prepare_page`, mode `vlm`, ≤ 2000 px). `image`: PNG, JPG and WEBP re-encoded by the same sandbox.
  - `table`: XLSX through the sandboxed workbook reader (formulas as text with the saved value, never recalculated) and CSV parsed on the host; at most 8 sheets, 50 non-empty rows, 20 columns and 256 characters per cell.
  - `markdown` and `text`: the first 128 KiB, decoded as UTF-8 with control characters removed. `svg`: at most 1 MiB and only if it passes the D9 element and attribute allowlist (`preview_refused` otherwise).
  - Codes: `preview_unsupported` (415), `preview_page_invalid` (422), `preview_busy` (429: the extraction slot or the office worker is taken; previews never wait), `preview_timeout` (504, 100 s bound), `preview_unavailable` (503), `preview_failed` (502), `preview_refused` (415), `preview_too_large` (413), plus the store's codes.
  - A process cache keeps 48 entries / 64 MiB of converted PDFs and preview bodies, keyed by owner, item and SHA-256; a deleted or changed item is never served from it because the manifest is read first.
- **Preview panel** (`ui/preview.js`). A right-side panel (a full-screen overlay under 1024 px) renders pages as `data:` images, tables through `textContent`, Markdown through the existing escaped renderer, text in `<pre>`, and SVG only as an `<img>` from a `blob:` URL, so it cannot run script or load anything. The page CSP is unchanged (`frame-src 'none'`).
- **Slash menu.** All eleven phase 1 tools are listed when `/status.chat_tools.enabled`; tools the server cannot run now are listed disabled. Picking one inserts `/<tool> ` into the draft; nothing is sent until the owner sends it. When the server runs `/time`, it replaces the device-clock `/time` entry.
- **Pre-router** (`prerouter.js`, plan §3.1 deliverable 9). Fixed rules over the draft, in order: a URL → `/fetch <url>` with the draft below; an attached `.docx` plus sửa/chỉnh/edit → `/edit-docx`; tạo/create … word/docx → `/docx`; tạo/create … excel/xlsx/bảng tính → `/xlsx`; a date or time question → `/time`; tìm/search/mới nhất/giá (not "giá trị", "đánh giá") → `/search`. At most three chips, only for tools the server runs now; a chip only rewrites the draft. It never calls the model or a tool.
- **Routing data for TPE-2.** `POST /api/v1/harness/route-hints` (`apps/harness/route_hints.py`) accepts only a closed vocabulary (`event` accepted, dismissed or sent; rule ids; suggested tools; the tool the sent message named; attachment count), refuses unknown keys or values, is limited to 120 events per owner per minute, and writes one `chat_preroute_event` log line. No draft text, URL, query or file name reaches the route or the log.

### D12. Electron "Mở bằng ứng dụng" and CLI parity (deliverable 8)

- **Download allowlist** (`desktop/electron/downloads.cjs`). `will-download` accepts same-origin `blob:` URLs, `/api/v1/harness/generations/…` and exactly `/api/v1/harness/artifacts/<lower-case uuid>/content` on the Aevra origin (no query, fragment or credentials); everything else is cancelled. An ordinary artifact download keeps Electron's save dialog.
- **Open in another application.** The preload exposes one call, `aevraDesktop.openArtifact(id)` (`ipcRenderer.invoke("aevra:open-artifact")`); no listener or send channel. The main process accepts it only from the top frame of the Aevra origin and for a lower-case UUID, at most one request per artifact and four at once. It starts `downloadURL` with the page's session cookie (no bearer in the main process), saves into `userData/opened-artifacts/<id>/` (0700 folder, 0600 file, sanitised name, no save dialog), checks the received size, and hands the file to `shell.openPath`. Only PDF, DOCX, XLSX, PPTX, CSV, MD, TXT, PNG, JPG/JPEG and WEBP are opened; HTML, SVG and other types are deleted after download and answer `open_type_unsupported`. Bounds: 50 MiB, 120 s. Outcomes are finite codes (`open_refused`, `open_invalid`, `open_busy`, `open_timeout`, `open_too_large`, `open_type_unsupported`, `open_cancelled`, `open_no_application`, `open_failed`) with Vietnamese text in `api.js`; logs carry the code only. Copies older than a day are removed at start. The web chip shows the button only when the bridge exists (`desktop.js`).
- **CLI.** `aevra assets list [--files]`, `assets show ID [--files]` and `assets get ID -o PATH` use the D5 routes with the CLI bearer; `get` streams into a new exclusive 0600 file, checks size and SHA-256 against the manifest and removes the file on any failure or interruption. `aevra search|fetch|read|docx|xlsx|edit-docx …` send one `/chat` turn whose first line is the same `/<tool> …` the web composer sends (local checks mirror the server's first-line rules), with up to three `--attach` files, `--question` lines and `--save-to DIR` to download new artifacts. No `tools` key is sent; the seal is unchanged.

## 3. Consequences

- Artifacts and skills survive restarts; verified document uploads are kept in `files/` for `/read` (D8) until the owner deletes them or LRU evicts them.
- The state directory now needs disk headroom: up to 1 GiB per owner plus the 2 GiB reserve.
- Persisted skills restore authority across restarts, a deliberate change from ADR-181; the exact-digest check and fail-closed uninstall bound it.
- The shared file policy now also accepts PPTX for the Postgres-backed files API when that API is enabled; it is verified by the same OOXML rules.

## 4. Validation (software only)

Software tests cover: store round trip, owner isolation, unsafe names, provenance validation, empty and oversized items, the 4-per-run limit, LRU eviction, the free-space reserve, crash leftovers, tampered manifests and content, links and permissive directories, the process lock, write failure, log hygiene and coexistence with run history; artifact routes with bearer, cookie and CSRF rules, cross-owner 404, headers, restart and the no-state case; skill persistence across restarts, tampered records, write and delete failures; and real sandboxed DOCX/XLSX/PPTX/Markdown/CSV extraction with truncation, refusals, timeouts, error mapping, cancellation and prompt-injection text. These are software checks, not model-quality measurements.

## 5. Limitations and open items

- The read tools, the explicit runner and the SSE events are D8; the creation tools are D9; `/edit-docx` is D10; the web tool card, file chips, preview panel and pre-router are D11; Electron "Mở bằng ứng dụng" and the CLI commands are D12. D12 is tested without launching Electron (injected fakes for `DownloadItem`, IPC and `shell`); the real Electron download and `xdg-open` path has not been exercised on a desktop session.
- An opened copy is a temporary file: edits saved in the other application stay in `userData/opened-artifacts/` and are removed after a day; they are never written back to the store.
- The CLI offers six of the eleven tools as commands (`search`, `fetch`, `read`, `docx`, `xlsx`, `edit-docx`); `/time`, `/calc`, `/md`, `/csv` and `/convert` work through `aevra chat --message "/calc 2+2"`.
- Pre-router precision and recall have not been measured; its log lines are input for TPE-2 (plan §4), not an evaluation.
- `/edit-docx` edits only paragraphs made of plain runs (text, tabs, line breaks). Documents saved by Word often carry bookmarks or proofing marks in paragraphs, which makes those paragraphs locked; widening this, tracked changes and comments are phase 4. Its quality target (8/10 edits through an XML oracle, plan §3.1) has not been measured.
- Creation plans come from a 9B model at temperature 0: an invalid plan ends the turn with `plan_invalid` and is never repaired, so the plan-validity panel of plan §3.1 (target 18/20) still has to be measured. Software tests use fixed plans only.
- Bulleted and numbered lists use the template's single numbering definition, so numbering continues across separate numbered lists in one DOCX.
- `/read` does not run vision on scanned PDF pages; it says the page has no text layer.
- `GenerationJobs` artifacts stay in memory; image generation is deferred (QĐ-19).
- Files with external hyperlinks, embedded objects or absolute part targets (for example workbooks saved by openpyxl) are refused by the shared verifier, as DOCX and XLSX already were.
- DOCX/XLSX/PPTX readers accept at most 25 MiB (the shared worker limit), although the upload limit is 50 MiB; a larger Office file answers `verification_limits_exceeded`.
- Corrupt store entries are never deleted automatically.
