"""Search the web by topic: the sites that know a subject first, search engines after (ADR-246).

The order for one question:
1. the topic of the question, with the words each kind of site understands;
2. the public sites and feeds of that topic, asked directly, and for law and public services also
   Yandex within gov.vn and within the sites that explain the law;
3. Yandex, when the answers so far are not enough;
4. Mwmbl, only when Yandex fails or has nothing: it is often slow and seldom adds a page.
All results share one ranking (source_ranking). A source that fails rests for a while.
"""

import asyncio
import json
import logging
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from src.application.ports.search import SearchBatch, SearchHit
from src.application.services.search_pipeline import query_terms
from src.application.services.source_ranking import (
    FRESH,
    RULE_FRESH,
    PER_SITE,
    YEAR,
    Found,
    address_of,
    good,
    host_of,
    past_year,
    ranked,
    role_of,
    rule_day,
)
from src.infrastructure.open_sources import WAITED, OpenSources, SourceError
from src.infrastructure.searxng_search import FALLBACK_ENGINE, PRIMARY_ENGINE

logger = logging.getLogger(__name__)
PROVIDER_ID = "aevra_sources"
SOURCES_FILE = Path(__file__).parents[2] / "configs" / "search-sources.json"
RANKS_FILE = Path(".cache") / "aevra" / "source-ranks" / "ranks.sqlite"
# The pipeline allows ten seconds for the whole search.
TOTAL_SECONDS, TOPIC_SECONDS, DIRECT_SECONDS = 9, 2.5, 2.5
# SearXNG gives an engine five seconds; a second is always kept for the one after it.
ENGINE_SECONDS, KEPT_SECONDS = 5, 1
# A site that refuses is left alone for longer than a slow one, a lost connection or an engine.
REST_SECONDS, SHORT_REST_SECONDS = 300, 60
ENOUGH = 3
ENGINE_ROWS = 10
# Narrow requests to Yandex for a question about law. Measured 2026-12-30: without them a
# question about helmets or renting a room got pages of a bus company and a travel site.
# luatvietnam.vn is asked alone: its pages can be opened and say from which day a rule holds, and
# together with the others it lost half of its rows. Each rests on its own, for its failure says
# nothing about Yandex itself.
LAW_REQUESTS = {
    "yandex_gov": "(site:gov.vn | site:chinhphu.vn | site:thuvienphapluat.vn)",
    "yandex_law": "site:luatvietnam.vn",
}
# "com.vn" and "co.uk" are in the table of domains but are nobody's site.
SHARED_ENDING = re.compile(
    r"(?:com?|net|org|edu|gov|ac|biz|info|name|pro|health|int|ai|id|io)\.[a-z]{2}"
)
ANY = "other"
# Places kept for papers when the question asks for studies, and for official and law pages when
# it asks about law; an explanation needs none.
PLACES = {"studies": 3, "law": 3}
PAPER_SITES = ("pubmed", "arxiv", "openalex")


@dataclass(frozen=True, slots=True)
class Topic:
    """What a question is about: its topic, its subject and English words for foreign sites."""

    name: str = ANY
    subject: str = ""
    english: str = ""
    fresh: bool = False
    studies: bool = False

    @property
    def needs(self):
        """The kind of source this question is to be answered from, or nothing."""
        return "studies" if self.studies else "law" if self.name == "law" else ""


# topic: (site, which words it is asked) in the order they are listed; feeds come from the file.
ROUTES = {
    "general": (("wikipedia_vi", "subject"), ("wikipedia_en", "english")),
    "news": (),
    "health": (("wikipedia_vi", "subject"), ("pubmed", "english")),
    "science": (
        ("pubmed", "english"),
        ("arxiv", "english"),
        ("openalex", "english"),
        ("wikipedia_vi", "subject"),
        ("wikipedia_en", "english"),
    ),
    "programming": (("stackoverflow", "english"),),
    "place": (("openstreetmap", "subject"),),
    "law": (),
    ANY: (),
}
TOPICS = tuple(ROUTES)


def read_sources(path=SOURCES_FILE):
    """The owner's lists of trusted sites and feeds."""
    body = json.loads(path.read_text(encoding="utf-8"))
    if body.get("schema") != 1:
        raise ValueError("search_sources_schema")
    return body["trust"], body["feeds"]


class SiteRanks:
    """PageRank positions of registered domains; without the table every site is unknown."""

    def __init__(self, path=None):
        """Open the table read-only when it exists."""
        path = path or Path.home() / RANKS_FILE
        self.store = None
        if path.is_file():
            self.store = sqlite3.connect(
                f"file:{path}?mode=ro&immutable=1", uri=True, check_same_thread=False
            )
            try:
                self.position("example.com")
            except sqlite3.Error:
                logger.warning("search_site_ranks_damaged")
                self.store = None
        logger.info("search_site_ranks ready=%s", self.store is not None)

    def position(self, host):
        """The position of the longest known domain a host belongs to."""
        if self.store is None:
            return None
        labels = host.split(".")
        names = [".".join(labels[i:]) for i in range(len(labels) - 1)]
        for name in names:
            if SHARED_ENDING.fullmatch(name):
                return None
            row = self.store.execute(
                "SELECT pagerank FROM ranks WHERE domain = ?", (name,)
            ).fetchone()
            if row:
                return row[0]
        return None


class SourceSearch:
    """The search port of the app: topic sites first, then Yandex, then Mwmbl."""

    def __init__(
        self,
        engines,
        *,
        open_sources: OpenSources | None = None,
        ranks: SiteRanks | None = None,
        trust=None,
        today: Callable[[], date] = date.today,
        clock=time.monotonic,
    ):
        """Bind the engine adapter and the open sites; ``read_topic`` is set once CORE is there."""
        lists, feeds = read_sources()
        self.engines, self.trust = engines, trust or lists
        self.open = open_sources or OpenSources(feeds)
        self.ranks = ranks or SiteRanks()
        self.today, self.clock = today, clock
        self.read_topic: Callable[[str, str], Awaitable[Topic]] | None = None
        # "law" or "studies" when the message was already found to ask for one (request_intent).
        self.take_need: Callable[[str], str] = lambda query: ""
        # The app reads the day a page writes in its title, text or address.
        self.read_day: Callable[[SearchHit], date | None] = lambda hit: None
        # Whether a question about a rule wants the rule of the past year it names.
        self.wants_year: Callable[[str, int], Awaitable[bool]] | None = None
        self.resting = {}

    async def search(self, *, query, max_results):
        """Return the best results of the sources this question needs."""
        start = self.clock()
        end = start + TOTAL_SECONDS
        topic, as_of = await self.topic(query), None
        if topic.name == "law":
            # Both questions share one limit, for the engines need the rest.
            left = TOPIC_SECONDS - (self.clock() - start)
            as_of = await self.asked_day(query, left)
        results, steps, engine_answered = [], [], False
        for name, seconds, asks in self.stages(topic, query, as_of):
            left = end - self.clock() - (0 if name == FALLBACK_ENGINE else KEPT_SECONDS)
            if not asks or left < KEPT_SECONDS / 2:
                continue
            batches = await asyncio.gather(
                *(self.ask(key, call, seconds, left) for key, call in asks)
            )
            if name in (PRIMARY_ENGINE, FALLBACK_ENGINE):
                engine_answered = engine_answered or batches[0] is not None
            results += [item for batch in batches for item in batch or ()]
            steps.append(f"{name}:{sum(map(len, filter(None, batches)))}")
            # What Yandex found is never worth the wait for the backup engine.
            if name == PRIMARY_ENGINE and batches[0]:
                break
            if self.enough(results, self.positions(results)):
                break
        # Feeds seldom hold a match, so their silence does not mean that nothing exists.
        if not results and not engine_answered:
            raise SourceError("search_sources_unavailable")
        today, fresh = self.today(), FRESH if topic.fresh else 0
        if topic.name == "law":
            today, fresh = as_of or today, RULE_FRESH
            results = [replace(item, day=rule_day(item, today)) for item in results]
        chosen = ranked(
            results,
            self.trust,
            self.positions(results),
            today,
            fresh,
            max_results,
            topic.needs,
            PLACES.get(topic.needs, 0),
        )
        # Audit: topic, steps with their counts and sites; never the question or a page's text.
        logger.info(
            "search_sources_completed topic=%s fresh=%s needs=%s steps=%s count=%d sites=%s",
            topic.name,
            topic.fresh,
            topic.needs or "-",
            ",".join(steps),
            len(chosen),
            ",".join(host_of(item.hit.url) for item in chosen),
        )
        if topic.needs:
            hits = (
                replace(i.hit, role=role_of(i, self.trust, topic.needs), as_of=as_of)
                for i in chosen
            )
        else:
            hits = (item.hit for item in chosen)
        return SearchBatch(PROVIDER_ID, tuple(hits))

    async def topic(self, query):
        """The topic of a question, or only what is known already when it is not told in time."""
        needed = self.take_need(query)
        known = Topic("law" if needed == "law" else ANY, studies=needed == "studies")
        if self.read_topic is None:
            return known
        try:
            async with asyncio.timeout(TOPIC_SECONDS):
                return await self.read_topic(query, needed)
        except Exception as error:
            logger.info("search_topic_unknown type=%s", type(error).__name__)
            return known

    async def asked_day(self, query, seconds=TOPIC_SECONDS):
        """The end of the past year whose rule is asked for, or None for the rule of today."""
        year = past_year(query, self.today())
        if year is None or self.wants_year is None:
            return None
        try:
            async with asyncio.timeout(max(0, seconds)):
                wanted = await self.wants_year(query, year)
        except Exception as error:
            logger.info("search_year_unknown type=%s", type(error).__name__)
            return None
        return date(year, 12, 31) if wanted else None

    def stages(self, topic, query, as_of=None):
        """The steps of one question: a name, a time limit and the sources asked together."""
        sites = ROUTES[topic.name]
        if topic.studies:
            # A question about teaching or work also has papers, whatever its topic.
            sites = dict.fromkeys(
                (*sites, *((site, "english") for site in PAPER_SITES))
            )
        direct = [
            (site, self.site(site, asked, query, field == "english"))
            for site, field in sites
            if (asked := getattr(topic, field))
        ]
        asked = topic.subject or query
        direct += [
            (url, self.feed(url, asked, query))
            for url in self.open.feeds.get(topic.name, ())
        ]
        # A long place name must not outweigh what is asked: rows are judged by the subject too, when
        # it is made of the question's own words.
        subject = topic.subject
        if not query_terms(subject) <= query_terms(query):
            subject = ""
        words = query
        if topic.name == "law":
            # Measured 2026-12-30: with the year, pages that speak of this year's rules went from
            # 15 to 34 of 60. Rows are still judged by the question's own words.
            # The year of a birth, of a purchase or of a law's name does not take its place.
            now = self.today().year
            named = any(int(year) >= now for year in YEAR.findall(query))
            if not (as_of or named) and len(query.encode()) < 480:
                words = f"{query} {now}"
            for name, within in LAW_REQUESTS.items():
                narrow = f"{words} {within}"
                if len(narrow.encode()) <= 512:
                    ask = self.engine(PRIMARY_ENGINE, narrow, query, subject)
                    direct.append((name, ask))
        yield "direct", DIRECT_SECONDS, direct
        for name in (PRIMARY_ENGINE, FALLBACK_ENGINE):
            ask = self.engine(name, words, query, subject)
            yield name, ENGINE_SECONDS, [(name, ask)]

    def site(self, name, asked, query, foreign):
        """One request to one open site."""

        async def call():
            results = await self.open.site(name, asked)
            question = "" if foreign else query
            return [
                replace(
                    item,
                    foreign=foreign,
                    question=question,
                    paper=name in PAPER_SITES,
                )
                for item in results
            ]

        return call

    def feed(self, url, asked, query):
        """One feed, its items about the subject judged by the question too."""

        async def call():
            results = await self.open.feed(url, asked)
            return [replace(item, question=query) for item in results]

        return call

    def engine(self, name, asked, query, subject):
        """One request to one engine, its rows judged by the question itself."""

        async def call():
            hits = await self.engines.ask(asked, name, topic=query, limit=ENGINE_ROWS)
            return [
                Found(hit, subject or query, self.read_day(hit), question=query)
                for hit in hits
            ]

        return call

    async def ask(self, key, call, seconds, left):
        """The results of one source, or None when it fails or is resting after a failure.

        A source rests only for its own failure, not when this search had too little time ``left``.
        """
        if self.resting.get(key, 0) > self.clock():
            return None
        try:
            async with asyncio.timeout(min(seconds, left)):
                return await call()
        except Exception as error:
            refused = isinstance(error, SourceError)
            code = str(error) if refused else getattr(error, "code", "")
            # Not the source's fault: too little time, a wait for its turn, or an engine answer
            # that this question's words or links made unusable.
            slow = isinstance(error, TimeoutError)
            cut_short = slow and (left < seconds or self.open.waits.get(key, 0) > 0.1)
            if not cut_short and code not in (WAITED, "searxng_response_invalid"):
                rest = REST_SECONDS if refused else SHORT_REST_SECONDS
                self.resting[key] = self.clock() + rest
            logger.warning(
                "search_source_failed source=%s type=%s code=%s",
                host_of(key) or key,
                type(error).__name__,
                code,
            )
            return None

    def positions(self, results):
        """The web graph position of every site in the results."""
        return {
            host: self.ranks.position(host)
            for host in {host_of(item.hit.url) for item in results}
        }

    def enough(self, results, positions):
        """Whether the good pages so far, at most two of one site, can carry an answer."""
        pages = {
            address_of(item.hit.url): host_of(item.hit.url)
            for item in results
            if good(item, self.trust, positions[host_of(item.hit.url)])
        }
        sites = Counter(pages.values())
        return sum(min(PER_SITE, count) for count in sites.values()) >= ENOUGH
