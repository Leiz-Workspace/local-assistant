# ADR-019 — Owner-scoped file metadata and bounded local blob storage

**Purpose:** Decide the D16 foundation and record why D17 must use an explicit journal, quotas and descriptor-safe I/O.

**Date:** 2026-10-18 (Asia/Ho_Chi_Minh)
**Status:** Design accepted after executable policy tests and review; runtime file persistence/HTTP acceptance belongs to D17.

## Context

Day 15 has authenticated UUID principals, owner checks, shared PostgreSQL, DB-clock leases and verified local recovery. No file metadata table or blob adapter exists. MinIO is shared and available for future use, but adding an object provider now introduces credentials/policy and consistency work unrelated to a local single-worker upload milestone. Existing disk inspection showed approximately 617 GiB available; other server applications share the filesystem.

## Decision

Use the existing app PostgreSQL schema for typed file ownership, lifecycle/idempotency/provenance and global/owner allocated usage. Use a new private local root `ai/data/files` for V1 opaque blobs. Never store binary payloads in JSONB or use client filenames as paths. All keys derive from authenticated owner UUID + server file UUID; root paths and storage keys are internal. No new instance/service, migration, bucket, credential or runtime route is introduced in D16.

Keep display labels normalized and conservative; enforce declared and observed size/hash. Defaults are an 8 KiB pre-parse metadata envelope, 25 MiB/file, 1 GiB/1,000 allocated files per owner, 10 GiB/10,000 globally, two owner/four global upload slots, 2 GiB free-space floor, 64 KiB chunks, bounded stream/reservation/lease deadlines and bounded OOXML expansion. These are initial product limits, not throughput or security benchmark claims. Executable helpers in `file_storage_policy.py` validate these contracts; they are not invoked by any existing endpoint.

Require metadata reservation before accepting raw body streaming. The versioned fingerprint includes owner, normalized label, declared size and expected SHA-256, excluding generated file UUID and request key. Same-owner/same-key conflict/replay is deterministic. No cross-owner deduplication, implicit conversation attachment, remote URL import, macro or executable upload.

Atomic quota admission locks global -> owner -> file; streaming/verification/fsync/file-lock waits occur outside SQL sessions. Retain allocation until every owned payload link/FD is gone; ready releases the upload slot but retains bytes/file allocation. Release markers make cleanup idempotent. Use file locks in addition to DB leases: an expired but paused process or active reader can still hold inode bytes, so expiry/unlink alone is insufficient to release quota.

Create and verify staged regular files through directory descriptors/no-follow/exclusive opens. Durable same-filesystem publication must not replace an existing object. Only a verified, durably published journal row may become ready. A cross-resource crash leaves a hidden charged resource for fenced reconciliation. Purging never scans/deletes arbitrary paths and never releases usage before physical cleanup/close.

Future V002 is additive and owner-typed; structural checks, owner indexes, key equality, request uniqueness, usage consistency and app grants are specified in `FILE_STORAGE_DESIGN.md`. V001/Day 15 remain untouched. Rollback disables admission, drains/fences writers and preserves added tables/blobs. Once bytes exist, backup and restore must pair metadata, inventory and blobs; the existing DB-only drill is not enough.

## Alternatives

| Alternative | Decision and consequence |
|---|---|
| Shared MinIO immediately | Defer; no new MinIO service or broad root credential use. A later adapter requires scoped app bucket identity and parity tests for create/delete/lease/restore semantics |
| Client pathname or hash-only global object keys | Reject; traversal and cross-owner existence/deduplication leakage; opaque server UUID keys remain independently authorized |
| Filesystem-only metadata | Reject; loses atomic owner/quota/idempotency and crash-journal queries |
| Database BYTEA payloads | Defer; couples large streaming/restore to the metadata DB and pool; does not satisfy the selected bounded blob contract |
| Drop quota on lease expiry or unlink | Reject; an old writer/reader FD can retain bytes. Require cooperative file-lock cleanup/close before release |
| Hold a SQL transaction while receiving/verifying | Reject; consumes the validated shared pool for unbounded client I/O |
| Implement upload endpoints during D16 | Reject; D16 is design/policy acceptance. D17 requires real DB/FS/HTTP failure/race and paired-backup evidence |

## Review and validation

The detailed specification maps ownership, bounds, schema, request replay, lock order, blob durability, provenance and rollout/rollback to D17 tests. Scope additions carry priority/dependency/effort/risk assessments; unsupported features remain unscheduled rather than being silently inserted into a day.

D16 pure policy tests exercise boundary bytes/UTF-8, traversal labels, UUID-derived keys, canonical fingerprints, corrupt usage, quota/concurrency/free-space limits, type mismatch, ZIP expansion and log privacy. The complete Day 15 suite must be rerun with the existing app credential from Vault and ready CORE. Exact outputs are recorded in the D16 dev-log entry, never inferred from this ADR.

Remaining implementation risks: atomic SQL counters, real byte sniffing, bounded parsing, no-follow FD/inode behavior, file-lock fencing, no-replace publication, crash cleanup and paired backup. D16 PASS does not make any of these D17 behaviors PASS.

## Observed acceptance — 2026-10-18

Policy suite: **86 passed in 0.06s**. Full regression using the existing application credential from Vault and ready CORE: **237 passed in 9.48s**, zero skipped/no exclusions. Read-only inspection confirmed Alembic `0001` and four current tables; no V002 or blob-root mutation occurred. Existing Day 15 runtime and API code stayed unchanged.

Review corrected owner deletion during receiving/verifying to retain allocation until old FDs close, and required stable principal identity restoration instead of assigning records to a new credential identity. Detailed D17 gates remain open by design. This accepts D16's planned schema/storage/rollback contract, not file upload capability.

## Amendment — 2026-12-17: images in more formats and long documents

**Trigger.** The owner reported that PNG and other image formats were refused and that a 100-page document could not be read. The live journal showed two `POST /api/v1/harness/attachments/extract` refusals with 415 `invalid_file_content`, an accepted JPEG and one 413 `archive_limits_exceeded`. Refused uploads are not kept, so the exact files are unknown. Reproduction with the real sandboxed verifier found these causes, each mapped to the generic code:

- a multi-picture phone JPEG (Pillow format `MPO`), an animated PNG and a WEBP saved under `.png` failed `verify_image` (format must equal the suffix, one frame only);
- GIF, BMP, TIFF, AVIF and HEIC/HEIF were not accepted at all, and an image over 25 MiB or 20 MP was refused instead of reduced;
- the PDF walk was recursive with a depth cap of 64, so an outline of more than about 60 bookmarks (`/Next` chain, as Word exports headings) was refused as an archive limit; it also decoded every image XObject into the 100 MiB budget, so scanned PDFs were refused;
- one OOXML XML part was capped at 2 MiB and parsed into a full tree; a 100-page Word body with `w:rsid*`/`w14:paraId` attributes is about 5 MiB.

**Decision — images.** The harness attachment route runs a new sandboxed worker (`image_normalizer.py`, `image_normalizer_worker.py`; same bwrap command as the verifier, cleared environment, no network) before verification. It opens the upload with an explicit Pillow plugin list (PNG, JPEG/MPO, WEBP, GIF, BMP, TIFF, AVIF, and HEIF through `pillow-heif` when installed) and detects the format from the bytes, never from the suffix:

- PNG, JPEG or WEBP with one frame, at most 20 MP and at most 25 MiB are kept byte for byte; only the display name follows the content (`anh.png` holding WEBP becomes `anh.webp`). Existing uploads therefore produce the same name, header text, kept bytes and chat request as before.
- Everything else (other formats, MPO, animations, over 20 MP or over 25 MiB) becomes one PNG (drawings, alpha) or JPEG quality 90 (camera formats, or a PNG that would not fit) of the first frame, orientation applied, metadata dropped, at most 20 MP, longest side 16384 and at most 25 MiB (proportional re-encode, at most five rounds). The converted copy, not the original, is verified, read by the vision model and kept.
- Decoding stays bounded: Pillow's bomb check at 256 MP declared, an explicit full-decode cap of 50 MP (a JPEG may declare more when DCT draft scaling decodes it at or under 50 MP), `RLIMIT_AS` 1 GiB, CPU 20 s, wall 30 s, output `RLIMIT_FSIZE` 25 MiB + 8 KiB. 48.8 MP WEBP, RGBA TIFF, RGBA PNG, HEIF and palette GIF were measured to convert inside these limits; a 64 MP RGBA TIFF was not, hence 50 MP.
- The worker replies image bytes followed by a JSON header and an 8-byte length; the host validates every field (action, formats, sizes, frames, byte count) and fails closed with `verification_unavailable`.
- HEIC/HEIF uses `pillow-heif` 1.8.1 (manylinux wheel with libheif, the libde265 decoder and the x265 encoder; x265 is GPL-2). It is pinned below 1.9 because 1.9 requires Pillow 13. Decoding uses one thread and no thumbnails, depth or auxiliary images. When the module is missing from the venv, `/status.attachments.extensions` omits `heic`/`heif` and a HEIC upload answers `image_format_unsupported`.
- The upload bound stays 50 MiB for the harness route and 25 MiB for the shared policy; only the kept copy is held to 25 MiB.

**Decision — long documents.**

- OOXML: every XML part is streamed through the defused parser (`DefusedXMLParser` with a target that records the root and direct child tags), so its size costs no memory. Only package metadata (`[Content_Types].xml`, `*.rels`, `xl/workbook.xml`) is still built as a tree and keeps the 2 MiB cap (`MAX_XML_TREE_BYTES`, reason `xml_metadata`). Any other part may reach 32 MiB (`MAX_XML_BYTES`, reason `xml_part`); a 30 MiB Word body (about 22,500 paragraphs) verifies inside the 512 MiB verifier limit. Verification is not reading: the DOCX, XLSX and PPTX readers still build an lxml tree of each part they read under the same 512 MiB `RLIMIT_AS`, so the part they can read is smaller. Measured with numeric cells (ten per row): a worksheet of 18.8 MiB XML still parses, one of 21.9 MiB does not, so a sheet or `sharedStrings.xml` above about 20 MiB is refused by the reader; Word bodies of 25 MiB parse and stop at the paragraph and run caps. libxml2 reports an exhausted address space as `XMLSyntaxError` with code `ERR_NO_MEMORY` ("unknown error"); `ooxml_tree.parse_verified_xml` maps that code, `ERR_RESOURCE_LIMIT` (libxml2's own depth and text-node guards) and `MemoryError` to `docx/xlsx/pptx_limits_exceeded`, which the route returns as `document_too_large`/`reader`. A genuine syntax error keeps `invalid_*_content`. Synthetic Word bodies compress 16–18x. XML parts get a ratio cap of 400 (`MAX_XML_RATIO`), other entries keep 100, and the archive total is checked against the sum of per-entry allowances; the absolute caps (32 MiB per part, 100 MiB in total, 1,000 entries) bound a bomb.
- PDF: the walk uses an explicit stack, so link chains are no measure of hostility; it counts containers only (at most 200,000). Image XObjects are not decoded; each is bounded by its declaration (side at most 65,535, at most 400 MP, at most 2 GiB declared) and an absurd one is refused. Only a stream used as a raster gets this treatment: one reached as an entry of a `/XObject` resource dictionary, or as the `/SMask` or `/Mask` of such an image. The walk carries that role with each value, so a stream labelled `/Subtype /Image` but reached through any other key (a font's `/ToUnicode` CMap, which the text extractor decodes) is decoded and counted, even when the same object is also listed under `/XObject`. Page `/Contents` streams are always decoded, whatever their dictionary claims, so a bomb disguised as an image is still counted. The decoded total of every stream that is not a raster stays at most 100 MiB, and pypdf's own 75 MB per-stream inflate cap maps to the same reason. JavaScript, actions, forms, embedded files and encryption stay refused.

**Decision — precise codes.** New finite codes: `image_too_large` (413), `image_format_unsupported` (415) and `document_too_large` (413) with one reason from `xml_part`, `xml_metadata`, `expanded`, `entries`, `ratio`, `decoded_streams`, `objects`, `pages`, `pdf_image` or `reader`. The verifier worker and `verify_file` pass these through, together with `file_type_mismatch` and `text_encoding_unsupported`; the latter closes the round-2 open issue. Office reader limits (`docx/xlsx/pptx_limits_exceeded`) reach the client as `document_too_large`/`reader`. The error body carries `detail.reason` only for `document_too_large` and only from the finite set. The web client explains each code and reason in Vietnamese with the limit and what to do, widens the picker and client checks to GIF, BMP, TIFF, AVIF and HEIC/HEIF, and announces a rename, conversion, downscale or first-frame read. The CLI accepts the same suffixes. `archive_limits_exceeded` stays a known stored code for older journal rows.

**Unchanged.** ADR-202 D7 still gives the model at most 64 KiB of text per attachment and the prompt bytes are unchanged. A cut is reported in the evidence header (`Đã cắt bớt: … vượt giới hạn 64 KB`) and to the owner (toast). On an agent turn the attachment evidence names the kept `file_id`, and `file.read_range` and `file.grep` read the rest of the kept upload on the same turn. A plain chat turn has no tool call, so the model there sees only the first 64 KiB.

**Remaining limits.** The DOCX reader still caps at 10,000 paragraphs, 20,000 runs, 1 MiB of paragraph text and 10,000 table cells (`document_too_large`/`reader`). A worksheet or shared-string table above about 20 MiB of XML verifies but is refused by the XLSX reader with the same `reader` reason; streaming the readers is future work. Office readers still take sources up to 25 MiB. Conversions are lossy for MPO, oversized PNG and HEIC (JPEG quality 90), and animations keep only their first frame. PSD, SVG, JPEG 2000 and JPEG XL are refused as `image_format_unsupported`. The live venv needs `uv sync` to get `pillow-heif`; this change restarts no service.

**Validation.** `tests/test_upload_images_long_docs.py` covers every format, mislabels, animations, downscaling, pixel bombs, Word bodies above 2 MiB and up to 30 MiB, ratio and ZIP bombs, image-heavy and outline-heavy PDFs, PDF bombs, worker reply contract, rlimits, timeout teardown, codes and texts, and route byte identity. Review corrections added: a ~25 MiB worksheet through the route answers `document_too_large`/`reader`; a real out-of-memory parse under the 512 MiB limit, libxml2's depth guard and malformed XML keep their distinct codes in all three readers; a 2 MiB+ relationships part answers `xml_metadata`; ToUnicode bombs labelled as images, also when listed under `/XObject`, answer `decoded_streams`; image soft masks and images inside form XObjects are still not decoded. The existing hostile-archive and PDF tests still refuse, now with `document_too_large` and a reason. The dev log for 2026-12-17 records the commands and counts.
