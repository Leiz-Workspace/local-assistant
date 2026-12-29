"""Query the owned fixed-loopback SearXNG instance: Yandex first, Mwmbl only when Yandex fails."""

import asyncio
import json
import logging

import httpx

from src.application.ports.search import SearchBatch, SearchHit
from src.application.services.search_pipeline import (
    SearchPipelineError,
    bounded_text,
    unique_pairs,
    relevant_hit,
    validate_batch,
    validate_query,
)

logger = logging.getLogger(__name__)
ENDPOINT = "http://127.0.0.1:8889/search"
# Yandex first (owner choice 2026-12-05). Mwmbl replaces Mojeek, which no longer answers this
# host: it has an open JSON API without a key, and gave 166/194 rows sharing the query's topic
# words on 24 Vietnamese and English queries (Yandex 239/240, Bing 101/240). The "duckduckgo web"
# engine is not used: it solves DuckDuckGo's bot challenge by itself, which this project does not
# do. Mwmbl is asked only when Yandex is unavailable or returns no usable relevant hit, never
# merged into its rows.
PRIMARY_ENGINE = "yandex"
FALLBACK_ENGINE = "mwmbl"
ENGINES = (PRIMARY_ENGINE, FALLBACK_ENGINE)
# Outcomes of the Yandex request that send the query on to Mwmbl. A timeout does not: the
# fallback would double the wait; HTTP and response errors come from the instance itself,
# except a page whose every row was refused, which has no usable hit (rows_refused).
FALLBACK_CODES = frozenset({"searxng_upstream_unavailable", "searxng_no_hits"})
# SearXNG may return its own /go redirect wrapper; the wrapper is not an evidence URL.
# The adapter accepts only direct HTTPS result URLs, so the instance must enable engines
# that emit direct links.
MAX_BODY_BYTES = 131072
# Mwmbl answers with up to about 60 rows in one page; the body limit still bounds the reply.
MAX_WIRE_RESULTS = 100
REQUEST_SECONDS = 10


class SearxNGError(Exception):
    """Report finite adapter outcomes without provider bodies, queries or diagnostic text."""

    def __init__(self, code):
        """Retain only known review, request, HTTP, upstream and transport failure codes."""
        if type(code) is not str or code not in {
            "searxng_instance_unreviewed",
            "searxng_options_invalid",
            "searxng_access_denied",
            "searxng_quota",
            "searxng_http",
            "searxng_response_invalid",
            "searxng_upstream_unavailable",
            "searxng_timeout",
            "searxng_transport",
        }:
            code = "searxng_transport"
        super().__init__(code)
        self.code = code
        self.rows_refused = False


def decode_response(raw, query, engine=PRIMARY_ENGINE, *, topic=None, limit=5):
    """Validate every bounded raw row and explicitly project the first five without treating engine answers as authority.

    Every row and failure must name the one engine this request asked for. ``topic`` is the
    question without search operators such as ``site:``; ``limit`` is how many rows to keep.
    """
    allowed = (engine,)
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
        if type(body) is not dict or body.get("query") != query:
            raise ValueError()
        rows = body["results"]
        failures = body.get("unresponsive_engines", [])
        if (
            type(rows) is not list
            or len(rows) > MAX_WIRE_RESULTS
            or type(failures) is not list
            or len(failures) > len(allowed)
        ):
            raise ValueError()
        for failure in failures:
            if (
                type(failure) is not list
                or len(failure) != 2
                or type(failure[0]) is not str
                or failure[0] not in allowed
                or not bounded_text(failure[1], 256)
            ):
                raise ValueError()
        hits, skipped, unrelated = [], 0, 0
        for row in rows:
            if (
                type(row) is not dict
                or type(row.get("engine")) is not str
                or row["engine"] not in allowed
                or type(row.get("engines")) is not list
                or not 1 <= len(row["engines"]) <= len(allowed)
                or len(set(row["engines"])) != len(row["engines"])
                or any(
                    type(name) is not str or name not in allowed
                    for name in row["engines"]
                )
            ):
                raise ValueError()
            # SearXNG can return internal /go wrappers when its bot-detection link token is
            # enabled. They are not usable evidence URLs; skip them and keep direct hits.
            url = row.get("url")
            if isinstance(url, str) and url.startswith("http:///"):
                logger.info("search_searxng_wrapper_skipped")
                continue
            # One odd hit (empty snippet, plain-http or non-ASCII URL) is dropped, not trusted or
            # repaired, so the remaining valid hits still answer the search.
            try:
                hit = SearchHit(row["title"], url, row["content"])
                validate_batch(SearchBatch("searxng", (hit,)), "searxng")
            except (KeyError, TypeError, ValueError, SearchPipelineError):
                skipped += 1
                continue
            if not relevant_hit(topic or query, hit.title, hit.snippet, hit.url):
                unrelated += 1
                continue
            hits.append(hit)
        if skipped:
            logger.info("search_searxng_invalid_rows_skipped count=%d", skipped)
        if unrelated:
            # Audit: counts only, never the query or the hit text.
            logger.info("search_searxng_unrelated_rows_skipped count=%d", unrelated)
        if not hits and failures:
            raise SearxNGError("searxng_upstream_unavailable")
        # Off-topic valid rows make an empty batch, not a refused one (review 2026-12-05).
        if not hits and skipped and not unrelated:
            error = SearxNGError("searxng_response_invalid")
            error.rows_refused = True
            raise error
        selected = tuple(hits[:limit])
        logger.info(
            "search_searxng_window received=%d selected=%d omitted=%d upstream_failures=%d",
            len(hits),
            len(selected),
            max(0, len(hits) - limit),
            len(failures),
        )
        return SearchBatch("searxng", selected)
    except (
        UnicodeError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        SearchPipelineError,
    ):
        raise SearxNGError("searxng_response_invalid") from None


class SearxNGSearchAdapter:
    """Bind an explicitly reviewed owned instance without credentials, endpoint overrides or automatic startup."""

    def __init__(self, *, instance_reviewed=False, transport=None):
        """Retain trusted configuration without reading environment/Vault or contacting the instance."""
        self._instance_reviewed = instance_reviewed is True
        self._transport = transport
        logger.info("search_searxng_constructed reviewed=%s", self._instance_reviewed)

    async def search(self, *, query, max_results):
        """Ask Yandex, then Mwmbl once when Yandex is unavailable or has no usable relevant hit."""
        if not self._instance_reviewed:
            raise SearxNGError("searxng_instance_unreviewed")
        try:
            validate_query(query)
        except SearchPipelineError:
            raise SearxNGError("searxng_options_invalid") from None
        if type(max_results) is not int or max_results != 5:
            raise SearxNGError("searxng_options_invalid")
        logger.info("search_searxng_started")
        primary = None
        refused = False
        try:
            primary = await self._request(query, PRIMARY_ENGINE)
            if primary.hits:
                logger.info("search_searxng_completed count=%d", len(primary.hits))
                return primary
            reason = "searxng_no_hits"
        except SearxNGError as error:
            refused = error.rows_refused
            if error.code not in FALLBACK_CODES and not refused:
                raise
            reason = "searxng_rows_refused" if refused else error.code
        # Audit: the finite reason only, never the query or upstream text.
        logger.info(
            "search_searxng_fallback engine=%s reason=%s", FALLBACK_ENGINE, reason
        )
        try:
            result = await self._request(query, FALLBACK_ENGINE)
        except SearxNGError:
            # The primary engine's every row was refused: that stays the outcome when the
            # fallback fails too.
            if refused:
                raise SearxNGError("searxng_response_invalid") from None
            # The primary engine answered with no hit: that stays the truthful outcome when
            # the fallback fails.
            if primary is None:
                raise
            result = primary
        # Refused primary rows are not "no sources": an empty fallback page keeps the refusal.
        if refused and not result.hits:
            raise SearxNGError("searxng_response_invalid")
        logger.info("search_searxng_completed count=%d", len(result.hits))
        return result

    async def ask(self, query, engine, *, topic, limit):
        """Ask one engine alone, for a caller that orders the rows of several sources itself."""
        if not self._instance_reviewed:
            raise SearxNGError("searxng_instance_unreviewed")
        if engine not in ENGINES:
            raise SearxNGError("searxng_options_invalid")
        return (await self._request(query, engine, topic=topic, limit=limit)).hits

    async def _request(self, query, engine, *, topic=None, limit=5):
        """Make one bounded fixed-loopback form POST to one engine and await HTTP cleanup."""
        try:
            async with asyncio.timeout(REQUEST_SECONDS):
                async with httpx.AsyncClient(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=httpx.Timeout(10, connect=3),
                    limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
                    transport=self._transport,
                ) as client:
                    async with client.stream(
                        "POST",
                        ENDPOINT,
                        headers={
                            "Accept": "application/json",
                            "Accept-Encoding": "identity",
                        },
                        data=dict(
                            q=query,
                            format="json",
                            pageno="1",
                            language="auto",
                            engines=engine,
                            safesearch="1",
                        ),
                    ) as response:
                        if response.status_code in (401, 403):
                            raise SearxNGError("searxng_access_denied")
                        if response.status_code == 429:
                            raise SearxNGError("searxng_quota")
                        if response.status_code != 200:
                            raise SearxNGError("searxng_http")
                        if (
                            response.headers.get("content-type", "")
                            .split(";", 1)[0]
                            .strip()
                            .lower()
                            != "application/json"
                            or response.headers.get(
                                "content-encoding", "identity"
                            ).lower()
                            != "identity"
                        ):
                            raise SearxNGError("searxng_response_invalid")
                        length = response.headers.get("content-length")
                        if length is not None and (
                            len(length) > 6
                            or not length.isascii()
                            or not length.isdecimal()
                            or int(length) > MAX_BODY_BYTES
                        ):
                            raise SearxNGError("searxng_response_invalid")
                        raw = bytearray()
                        async for chunk in response.aiter_raw(chunk_size=8192):
                            if len(raw) + len(chunk) > MAX_BODY_BYTES:
                                raise SearxNGError("searxng_response_invalid")
                            raw.extend(chunk)
                        result = decode_response(
                            bytes(raw), query, engine, topic=topic, limit=limit
                        )
            return result
        except asyncio.CancelledError:
            logger.info("search_searxng_cancelled")
            raise
        except (TimeoutError, httpx.TimeoutException):
            logger.info("search_searxng_timeout")
            raise SearxNGError("searxng_timeout") from None
        except SearxNGError:
            logger.info("search_searxng_rejected")
            raise
        except Exception:
            logger.info("search_searxng_transport_failed")
            raise SearxNGError("searxng_transport") from None
