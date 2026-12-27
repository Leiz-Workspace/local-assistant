# ADR-083 — Next search upstream qualification proposal

**Purpose:** Present a concrete next option after retained selected-provider and Mwmbl/spacing failures without silently switching a provider or changing any model.

**Date:** 2026-10-22. **Status:** DEFERRED by operator on2026-10-22: retain Brave and wait for upstream recovery; no Bing evaluation, runtime wiring or adoption. **2026-12-05:** the owner enabled Bing as the single fallback behind Brave (see the last section).

## Current evidence

Vault/runtime recovery and final readonly audit PASS at540 source/config files; all538 prior bytes and model/data/security/services remain unchanged. D60's operator recovery trial finds actual SearXNG API URLs but no required RFC family; first spaced trial stops after its first upstream error. Actual live spacing was not exercised. The searched-source→report/native/archive gate remains failed. Further repetitions of these trials or label/source-family relaxation are not a qualification strategy.

Official SearXNG documentation distinguishes [Brave web engine from keyed Brave API](https://docs.searxng.org/dev/engines/online/brave.html). The current owned service uses the former; self-hosting SearXNG does not create an upstream availability or API-key guarantee. Mwmbl's actual panel remains0/8 expected-primary hits. [Bing web](https://docs.searxng.org/dev/engines/online/bing.html) is another built-in upstream; its docs state paging/time-range functionality is limited by JavaScript. [DuckDuckGo](https://docs.searxng.org/dev/engines/online/duckduckgo.html) documents bot detection and reverse-engineered form fields, so it is not assumed to remove the observed website-engine availability risk. None of this documentation is a measured local quality comparison or independent permission determination.

## Concrete proposed next step

Keep the existing selected Brave instance and every agreed model unchanged. If the operator chooses further upstream qualification, evaluate **one Bing-only isolated candidate**, not a rotating fallback pool. Before startup, review current provider usage/result-retention requirements; the existence of a built-in module is not sufficient proof of permitted use. If that review cannot support a bounded technical evaluation, do not send queries. No account/key purchase or service registration is included.

Use the exact cached SearXNG digest already present, original nonroot/readonly/cap-drop/no-new-privileges/noGPU/768MiB1CPU128PID constraints, a unique owned temporary project/container/loopback port and fresh throwaway fixture signing key. Never pull/build/install, mount private credentials/models/workspaces, change the original service/config/default route, or use CAPTCHA/proxy/cookie/IP/suspension workarounds. Prepare strict conformance/identity/cleanup tests and frozen complete evaluated files before any startup.

The first panel uses the unchanged eight-query/four-primary D53 corpus and original complete strict response/URL/source-family rules, at mosteight ordinary public queries with fixed spacing; stop on the first declared restriction/upstream failure, retaining every unattempted row in the denominator. Persist hashes/URLs/counts/finite errors only. Report actual executed/accepted/blocked requests, expected-primary presence/rank, latency and bounded container-resource samples separately. No semantic precision/recall or general-quality claim from these URI labels.

Require both actual D60 primary families before considering any separate same-goal/model/claims/label live source→signed report/native/archive trial. No caller-designated fallback or redirect/canonical/source-family relaxation to manufacture a hit. A successful candidate panel does not automatically qualify production or relabel any previous failed gate. A failed candidate ends this proposed panel; no engine loop.

## Priority, impact and rollback

P1/current WEB-SEARCH-003 dependency; depends on compliant upstream access, cached immutable runtime and existing strict source/ownership/cleanup corpus. Estimated effort one isolated compatibility/coverage/resource panel, then a distinct end-to-end measurement only if prerequisites pass. Risks: upstream restrictions, insufficient primary coverage, filtering/paging/date differences, parser/URL incompatibility, data-use rights, transient outcomes and false equivalence with a licensed API. No measured performance or quality benefit is claimed now.

Future adoption requires a separate concrete compatibility/performance/resources/privacy/retention/migration/rollback review. Reconfigure no production provider until that decision; preserve exact original Brave adapter/settings/container identity as rollback. Trial cleanup stops/removes only the verified owned candidate ID/empty project network and removes its fresh temporary secret. Existing models, collections, database, Vault secret values, accepted artifacts and original15 resources stay intact. No model replacement, migration or reindex.

## Operator resolution — 2026-10-22

The operator explicitly selected: retain Brave and wait for upstream recovery. The Bing-only qualification proposal is deferred and not scheduled or authorized for execution by this decision. Preserve the existing SearXNG/Brave instance, configuration and every agreed model. No further provider trials, automatic polling/retry schedule, engine rotation or background monitoring is started. No recovery time or upstream Retry-After is known.

D60 remains IN PROGRESS / WAITING FOR UPSTREAM; the failed searched-source artifact gate and every original score/exception remain unchanged. Do not advance D61 or infer PASS from elapsed time, source-designated reports or the successful Vault/data audit. Resume a bounded verification only after the operator reports upstream recovery or explicitly requests a new verification; freeze that invocation and retain prior outcomes. Reconsidering another upstream requires a new operator selection.

## Owner resolution — 2026-12-05

The owner asked to enable the fallback engine. Brave had answered "too many requests" or "Suspended" for most of 2026-12-04 and 2026-12-05.

- **Probe.** One throwaway container from the same cached digest, with the original nonroot, read-only, cap-drop and resource limits, on another loopback port and with a fresh secret, sent three ordinary queries (Vietnamese gold price, Python documentation, Hà Nội population) to each built-in engine, spaced two seconds apart. Brave was suspended, DuckDuckGo answered with a CAPTCHA, and Google and Qwant were denied. Bing and Yahoo each returned 7–10 direct HTTPS results on topic. The container was then removed. No CAPTCHA, proxy, cookie or IP workaround was used.
- **Decision.** Bing, the candidate this ADR named, is enabled as the single fallback, not a rotating pool. `infras/searxng-server/config/settings.yml` keeps only `brave` and `bing`. `SearxNGSearchAdapter` asks Brave first and Bing once only when Brave is unavailable or returns no usable hit. Each request names one engine, and its rows and failures must name that engine. Instance errors (HTTP, access, quota) and a Brave timeout do not fall back. A Brave answer with no hit stays the outcome when Bing also fails.
- **Audit.** `search_searxng_fallback engine=bing reason=<code>` records only the finite reason, never the query or upstream text.
- **Live.** Through Aevra, a gold-price Excel request was answered from Bing results (24h.com.vn) while Brave was suspended.
- **Limits.** This is no licensed API and no coverage or availability guarantee. Bing's terms and rate limits apply, and queries reach Bing from the server's IP when Brave fails. Relevance was checked on three queries only, not on the D53 corpus. D60's searched-source gate is not re-scored by this change.
- **Rollback.** Revert `b96e126` in the application and `e5d21bd` in the server repository, then recreate the SearXNG container. The Brave-only configuration and adapter return.


## Owner resolution — 2026-12-05 (engines replaced)

A live "sách hay" request produced wrong book authors. Its search had returned no usable source: Brave rows carried `http:///go/v1/` wrapper links (SearXNG issue 6987; upstream disabled Brave on 2026-11-20), which the adapter refuses, and Bing returned unrelated pages (issues 6937, 6392), for example the Wikipedia page of the number 3 and a loan calculator.

- **Panel.** A throwaway container from the same cached digest, with the original nonroot, read-only, cap-drop and resource limits and a fresh secret, on another loopback port, sent six fixed queries (Vietnamese and English) to each built-in engine. A row counted as relevant when it had a direct HTTPS URL and shared at least half of the query's topic words. Of the top 10 rows per query: Yandex 48/60, Mojeek 38/60, Bing 11/60. DuckDuckGo answered with a CAPTCHA, Google and Qwant refused access, and Startpage and Wikipedia returned nothing. The container and its configuration were removed afterwards.
- **Decision.** The owner chose Yandex first and Mojeek as the fallback; Brave and Bing are removed. `settings.yml` keeps only `yandex` and `mojeek`; Mojeek ships inactive upstream, so it is activated explicitly. The adapter's flow is unchanged: one engine per request, Mojeek only when Yandex is unavailable or has no usable hit.
- **Relevance gate.** `search_pipeline.relevant_hit` drops a row that shares fewer than half of the query's topic words (rounded up; NFKC and casefolded, stopwords and one-character words removed). Scripts written without spaces (Chinese, Japanese kana, Thai, Lao, Myanmar, Khmer) are compared by overlapping character pairs, split at grammatical characters such as 的 or の, and a third of the query's pairs must occur in the row. A Korean word also matches when one of its character pairs occurs, because particles attach to it. Dropped rows count as no hit, so Mojeek is asked when every Yandex row is dropped. The audit log `search_searxng_unrelated_rows_skipped count=<n>` records only the count.
- **Live.** Through the adapter, "Việt Nam sử lược tác giả" returned pages naming Trần Trọng Kim, the gold-price and Python queries returned on-topic pages, and news front pages that shared only "Việt Nam" with a book question were dropped.
- **Limits.** Yandex rows vary between identical calls, and a query-biased snippet can let a front page through: the gate is a lexical floor, not a relevance judgment. Mojeek rows for Vietnamese queries were mostly keyword-stuffed spam on the same day, so the fallback keeps search answering but is weak for Vietnamese. No licensed API, coverage or availability guarantee; queries reach Yandex (and Mojeek on fallback) from the server's IP under their terms and rate limits. D60's searched-source gate is not re-scored by this change.
- **Rollback.** Revert `8cfaa16` in the application and `93ee74f` in the server repository, then recreate the SearXNG container; the Brave and Bing configuration returns.

## Owner resolution — 2026-12-27 (Mwmbl replaces Mojeek)

Mojeek no longer answers this host (connection timeout), so searches had no working fallback.

- **Panel.** Throwaway containers from the same cached digest on another loopback port. 24 public Vietnamese and English queries, top 10 rows, counting only rows of the asked engine that name the query's topic: Yandex 239/240, Mwmbl 166/194, Bing 101/240, Mojeek 0. Google, Brave and Qwant refused this host.
- **DuckDuckGo rejected.** The owner first chose DuckDuckGo with Yandex behind it. SearXNG's `duckduckgo web` engine contains code that solves DuckDuckGo's bot challenge by itself, which this project does not do; the plain `duckduckgo` engine meets a CAPTCHA here. Through the adapter (`language=auto`) all 12 test queries also came back empty and fell back to Yandex. It gave 239/239 only when the probe named a language.
- **Decision.** The owner chose Mwmbl ("Dùng Mwmbl trước đi"). Yandex stays first; Mwmbl is asked only when Yandex is unavailable or has no usable relevant hit. It has an open JSON API without a key.
- **Row limit.** Mwmbl sends up to about 60 rows in one page and the adapter refused pages above 50, so `MAX_WIRE_RESULTS` is now 100; the 128 KiB body limit is unchanged.
- **Check.** With Yandex forced unavailable, 17 of 18 public queries returned hits through the adapter (15 of 18 before the row limit changed); one unaccented Vietnamese query returned none.
- **Limits.** Mwmbl's index is small: many queries give two or three usable hits, unaccented Vietnamese may give none, and it does not support languages or safe search. Queries reach Mwmbl from the server's IP on fallback. No availability guarantee.
- **Not live yet.** It needs the new `settings.yml` in the server repository, a recreated SearXNG container and a restarted app, together.
- **Rollback.** Revert both changes and recreate the SearXNG container; Mojeek returns as the (unreachable) fallback.
