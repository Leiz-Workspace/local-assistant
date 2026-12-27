# ADR-067: Public pinned HTTPS fetch and static text

**Purpose:** Assess the existing D49 fetch/text/redirect/canonical-source task before implementation, preserving accepted search, models, infrastructure and data.

**Date:** 2026-10-21 (Asia/Ho_Chi_Minh)

**Status:** Accepted and verified within the local separate static-public-fetch scope:219 controlled included in1859 related PASS/0SKIP/exit0, distinct actual public DNS/TLS/HTTP/text/FD gate and readonly audit pass. D48 commit6a0c042/fresh3010 full source remains byte-identical; no new full claim.

## Priority, dependencies, effort and risks

Existing P1 D49 follows D48. Estimate one separate internal fetch contract/policy/network/extraction milestone plus URL/DNS/TLS/HTTP/parser/cancellation tests and one frozen actual public-source attempt. Dependencies are accepted D48 and existing locked asyncio/ssl/h11/lxml packages; no installation, new model, database/schema, Vault or Docker change. Later explicit research-tool composition remains separate; do not modify the accepted search API/provider or fetch arbitrary model-generated links automatically.

Risks include SSRF through rebinding/redirects/special addresses, ambiguous URL syntax, losing TLS hostname verification while pinning an IP, unbounded headers/body/decompression/DOM, unjoined resolver/socket cleanup, webpage instructions becoming authority and canonical metadata impersonating fetched evidence. Dynamic pages, cache/dates/dedupe, red-team/coverage and semantic citation validation remain D50/D51/D52/D53/D56.

## URL and network policy

Accept an explicit bounded ASCII HTTPS URL on443 only, without credentials, fragments, controls, backslashes, ambiguous/encoded authority, IP literals or internal/special-use host names. Preserve path/query semantics; reject unsupported inputs instead of silently repairing them. Bound2048bytes. Validate every redirect target again; at mostthree redirects, detect loops and refuse downgrade/credentials/private targets before any connection.

Resolve once per hop, validate the complete finite DNS answer set, select one public address, and connect to that numeric address only. No second hostname lookup, address failover, retries, environment proxy/credentials, cookies, authentication headers or subresource fetch. Keep original hostname for TLS SNI/certificate verification and Host. Compare actual peer address with the selected pin. Trust explicit system CA locations without environment key logging or disabled verification.

Use a conservative special-address deny policy in addition to local ipaddress flags, including mapped/tunnel/translation addresses and ranges corrected after this host's Python3.12.3. Restrict IPv6 to eligible global unicast and reject registered special/deprecated/documentation blocks. This is public-destination filtering, not a guarantee that every public endpoint is harmless or that remote GET semantics are enforced. [Python classification changes](https://docs.python.org/3.12/library/ipaddress.html), [IANA IPv4 special registry](https://www.iana.org/assignments/iana-ipv4-special-registry), [IANA IPv6 special registry](https://www.iana.org/assignments/iana-ipv6-special-registry), [IPv6 assignments](https://www.iana.org/assignments/ipv6-unicast-address-assignments).

## Framing, extraction and ownership

Use asyncio TLS streams and the existing h11 public event API for HTTP/1.1 framing, rather than inventing an HTTP parser or changing global HTTP client logging. h11 maps socket bytes to response/data/end events and bounds incomplete events; enforce complete header/trailer/body budgets independently. [h11 API](https://h11.readthedocs.io/en/stable/api.html), [client pattern](https://h11.readthedocs.io/en/stable/basic-usage.html). Considered existing HTTPCore custom networking; direct streams keep URL logging, peer pinning and ownership explicit without private transport mutation. [HTTPCore network interface](https://www.encode.io/httpcore/network-backends/).

Fixed initial limits: one nonqueued operation per fetcher,15second cooperative total deadline,3second DNS/connect/handshake/read stages,16KiB/128 header fields,1MiB complete raw body,2MiB complete wire including chunk overhead, and8192byte reads. Strict CRLF headers and no folded fields; deny nonempty trailers. Original duplicate framing fields are checked before h11 normalization. Accept200 static UTF-8 HTML/plain text only, identity encoding only; reject compression, incomplete framing, unsupported media/encoding and overbudget content without clipping. Up tothree bounded informational responses, no protocol upgrade. Close and join every owned writer before admission release.

A system DNS operation cannot safely be preempted inside a thread. Shield and join the owned lookup on cancellation/timeout, retaining admission until it returns; never claim a hard wall-clock DNS/cleanup SLO or orphan repeated lookups. Test repeated caller cancellation while lookup/socket cleanup is held. No unrelated task/backend/model cancellation.

Parse HTML with an incremental no-network strict non-huge parser, bounded node count32768 and explicit external-resource denial. Remove executable/embedded/template/navigation-like content and extract deterministic static text, not rendered visibility or JavaScript evaluation. No DTD/external entity/file/network retrieval. Bound title1024bytes, complete extracted text128KiB and encoded result256KiB. Unsupported/overbudget/deep input fails instead of returning a clipped page. [lxml parser restrictions/recovery](https://lxml.de/parsing.html).

Return exact requested/final fetched URL, redirect chain, title, media type, body/text hashes and untrusted text. Source authority is the URL actually fetched. An advertised canonical link is an explicitly unverified metadata claim, never fetched or substituted for final URL; reject/mark ambiguous unsupported relative/base/multiple/invalid claims. No freshness/entailment/cache/independent-quality claim or raw HTML persistence.

## Acceptance and rollback

Initial contracts: immutable hop response and fetched-page result; finite WebFetchError codes only, no raw diagnostics. At most64 DNS entries, one selected pin/no failover. Header budget16KiB/128 fields, no nonempty trailers; at mostthree informational responses. HTML node ceiling32768/title1024/text131072/encoded result262144 bytes; one unverified canonical claim, reject ambiguous/invalid/base-dependent claims. No source clipping. Finalize and freeze source/oracle before the first actual public fetch. Controlled development failures remain retained, without changing their expected denial oracles. Test URL tricks/special IP families, whole-answer mixed DNS denial and pin/peer/SNI preservation, redirect revalidation/loops/limits, duplicate/oversized/header/trailer/chunked/EOF/compression cases, actual controlled TLS with a disposable CA, strict static extraction/canonical/injection cases, finite errors/log privacy and joined repeated cancellation/timeout/shutdown. Separate controlled seams from actual public network evidence.

Freeze source/query/oracle before one actual public HTTPS attempt; retain the first outcome including failure, no query/threshold switching or automatic retry. Run affected regression and readonly source/model/security/data/container audit; report historical full D48 separately if accepted sources/composition remain untouched. Full suite is required again if necessary implementation changes shared composition/dependencies beyond this separate adapter scope. D49 PASS only after actual gates.

Rollback drops/drains only the later fetch adapter/tool; no model swap, reindex, migration, old evidence rewrite, accepted search API change or existing service restart.


## Controlled development observations before actual fetch

Initial policy/parser138 PASS/2 FAIL/.18s:explicit3fff::/20 documentation prefix was missing on old Python3.12.3; direct-address and unsafe-DNS-tail tests caught it. Whole first source/tests/log/ADR archive retained; policy-only repair140 PASS. Expanded network172 PASS, service/TLS203 PASS and final hardening219 PASS/.48s (zero skips). One intermediate test insertion was caught by isolated Ruff (one unused/three undefined locals) before pytest ran; moved the new constructor test outside the existing shutdown test, no oracle relaxation. Initial import ordering fixes also occurred before freeze. [First failure](../evidence/d49-initial-ipv6-failure.json). Actual network/related/audit gates still pending.

TLS tests use real loopback sockets and disposable certificates. Their positive framing test explicitly authors the public peer view; real loopback peer denial and hostname/CA failures are separately verified. The actual public gate must use original system trust, actual public DNS/pin/peer/SNI without that authored view. Input/structure caps are not a separate-process OS CPU/RSS sandbox or a hard DNS wall-clock guarantee. URI-equivalent host case/default443/root-path normalization is visible through separate requested/final URLs; path/query bytes, including an explicit empty query, are preserved.


## Actual completion

[Acceptance](../evidence/d49-public-fetch-acceptance.json), [scope/failures](../progress/D49_BOUNDED_PUBLIC_FETCH.md), [observed actual fetch](../evidence/d49-observed-public-fetch.json), [audit](../evidence/d49-final-readonly-audit.json).219 controlled/1859 related PASS/117.93s/0SKIP,462 source/config/932 hashes,11 Python files/141 described functions/classes. First IPv6 two-test failure and first HTTP200/closed-writer observer AttributeError retained; observer-only separate cohort .242s/one DNS/TLS/HTTP/final4825byte static text/actual FD retirement, unchanged production adapter/source URL/content oracle. All451 accepted D48 source/config bytes remain current; its full3010 is historical, no new full claim. D50 NEXT.

## Trial — 2026-12-27 (Trafilatura in the page reader; not adopted)

The owner asked for Trafilatura, saw the results and chose to drop it ("Bỏ, sửa lỗi trang"). Nothing of it is in the source or the lock file.

- 56 questions with known answers on 28 real pages, answered by CORE at temperature 0: the current reader 52, a line-by-line reader of our own 52, Trafilatura's text alone 43. It drops tables and figures (9 of 14 table questions against 14).
- With the current reader the answer was inside the excerpt for all 56 questions, so the set can show a loss but hardly a gain.
- A hostile page within the reader's limits held the event loop for 15 seconds inside Trafilatura, and its caches kept page text in memory.

## Fewer wrongful refusals — 2026-12-27

97 result pages of real searches were opened. 74 could be read; ten of the refusals came from this ADR's own rules, not from the site. The rules below replace the ones above where they differ.

| Page | Old rule | New rule |
|---|---|---|
| baoquangninh.vn, tuoitre.vn | compressed answer refused | one complete gzip layer is decoded, within the 5 MiB body limit; the request still asks for none; a cut, repeated or trailing stream is refused |
| AWS documentation | two canonical links refused | equal claims count once; an invalid or conflicting claim is ignored, since it is metadata and never the source identity |
| postgresql.org | page's meta tag names another media type | the response header decides the media type; the meta charset is still checked, wherever the tag names it |
| tiki.vn, bitget.com | one damaged byte or NUL refused | HTML keeps at most one damaged place per 10,000 bytes of page and 1,000 bytes of visible text, marked U+FFFD; anything denser, and plain text, is still refused |
| luatvietnam.vn | 40,947 elements over 32,768 | limit 65,536 |
| nxbtre.com.vn | first byte after 3 s | 8 s for the first bytes of an answer; every other stage stays 3 s, the whole fetch 15 s |

Address checks, pinning, TLS verification, redirects, header limits and the 128 KiB text limit are unchanged.

**Result.** The 97 pages were opened twice with each version, alternating, on a quiet host: 75 and 73 before, 84 and 83 after. Median time stays 0.3 s. Text is identical to the old walk on 74 saved pages and 20,000 random ones. On 30,000 random pages with misplaced `html` tags it differs in one way only: menus, hidden text and scripts after an early `</html>` are now dropped too; the old walk kept them. The rest fail at the site: bot checks (not bypassed), dead hosts, an expired certificate, a missing page, text that only JavaScript writes, or connections the site delays past 3 s. In one earlier run beside five test suites only 78 opened, because connections timed out.

## Pages are read in their own process — 2026-12-27

Review of this change used hostile pages and found faults the live version has too:

- Removing an element copied the text behind it. A 450 KB page of empty `nav` elements took 17.5 GB in a review script and the kernel closed the desktop app. The text is now collected in one pass that leaves the tree as it is.
- libxml2 compares every attribute name of a tag with all earlier ones. One tag in a 1 MB page held the event loop for 19 seconds; the time grows with the square of the size, and the fetch timeout cannot stop it.

**Decision.** `src/infrastructure/static_page_worker.py` runs `extract_static` in a process of its own: 5 s, 1 GiB of address space, an empty environment, no core file. It costs about 0.03 s per page. A stopped page is `web_fetch_timeout`; a process that dies otherwise is `web_fetch_html_invalid`. A thread was tried and does not help, since the parser keeps Python's lock.

**Still in the main process:** `source_dates` and `publisher_links`, on pages of at most 1 MiB, used by the research API and not by chat.

**Rollback.** Revert the change; no data, model or service depends on it.

## PDF files — 2026-12-27

The owner asked for web PDFs in the list approved on 2026-12-27. `/fetch` and the chat tool `web.fetch` now read them; the evidence and research paths keep refusing everything but HTML and plain text (`BoundedWebFetcher(pdf=False)`, the default).

- **What counts as a PDF.** `application/pdf`, `application/x-pdf`, or `application/octet-stream`, and the body must carry the `%PDF-` signature. Limit 20 MiB; pages keep 5 MiB.
- **Reader.** `src/infrastructure/web_pdf.py` pipes the bytes to `pdftotext` (already on the host with `pdftoppm`) in bubblewrap: no network, no host files but `/usr`, 5 s, 1 GiB, nothing written to disk. Pages are labelled `[Trang n]` and the text is clipped like a long web page (128 KiB).
- **Why not the stored-file reader.** Its verifier refuses files with an open action, a script or an attachment. That is right for a file Aevra keeps and hands back, but only text leaves this reader.
- **Check.** 20 public links from ten searches: 13 read in 0.4 to 5.1 s, including a 26-page draft circular from the Ministry of Education and a 37-page annual report, both with correct Vietnamese. The other seven never arrived: two HTTP errors, one TLS failure, four timeouts.
- **Review.** Three faults found and fixed with tests: a cancel in the first milliseconds left a sandbox process that blocked every later fetch; a body sent in one-byte chunks kept the event loop busy for 11 s (now refused after 256 KiB of framing, for pages too); a passage from the middle of a long PDF lost its page number.
- **Limits.** A scanned PDF has no text and gets its own message (`web_fetch_pdf_no_text`) that suggests attaching the file, which does read pictures. Tables lose their columns. Only about the first 128 KiB of text is available to a question.
- **Rollback.** Remove `pdf=True` in `apps/harness/chat_tools.py` and restart the app.
- **Live** since 2026-12-27 20:29 (PR #362).

### A typed link the model does not open

The first question on the live site failed. The tool was offered, but the model wrote that it cannot read links and then gave figures and page numbers from memory. In a new conversation this did not happen; it depends on the earlier turns.

**Decision.** When the user's message holds a link, `web.fetch` is offered, and the model answers without calling any tool, the loop reminds it once that `web.fetch` reads pages and PDF files (`LINK_NUDGE`, the same single reminder as for skipped file edits, charts and documents). The model still decides, so a link that is only mentioned stays unopened. The first draft is removed once the page has been read.

**Check with the live model** (own sentences, a stub instead of the page, not a registered run): eight requests after three kinds of earlier turns opened the link 20 of 24 times without the reminder and 24 of 24 with it. Three requests that only mention a link opened nothing, before and after; such a turn costs one more answer.

**Live** since 2026-12-27 20:51 (PR #363). The question that failed was asked again on the site: the file was opened and the answer gave the right figure and page.
