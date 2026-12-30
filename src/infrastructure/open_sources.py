"""Ask public knowledge sites directly, without a search engine in between (ADR-246).

Every address is fixed here or in configs/search-sources.json; a question only fills one query
parameter. No key, cookie or account is used. Nothing about the owner is sent, except the contact
line Wikipedia asks of every program, which the owner writes in ASSISTANT_SEARCH_CONTACT; without
it Wikipedia is not asked.
"""

import asyncio
import html
import json
import logging
import math
import os
import re
import time
import zlib
import xml.etree.ElementTree as ElementTree
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from itertools import islice

import httpx

from src.application.ports.search import SearchBatch, SearchHit
from src.application.services.search_pipeline import (
    SearchPipelineError,
    query_terms,
    validate_batch,
)
from src.application.services.source_ranking import (
    GOOD_TOPIC,
    Found,
    on_topic,
    plain,
)

logger = logging.getLogger(__name__)
AGENT = "aevra-sources/1.0"
SECONDS = 4
MAX_BYTES = 4 << 20
FEED_SECONDS = 600
ROWS = 5
CONTACT = "ASSISTANT_SEARCH_CONTACT"
CONTACT_SHAPE = re.compile(r"[A-Za-z0-9._~/@+:?=&%#-]{5,120}")
# Seconds a service wants between two requests; the two Wikipedias share one limit.
GAPS = {"arxiv": 3, "openstreetmap": 1, "wikipedia": 0.2}
# The kinds of paper PubMed marks that weigh many studies together.
REVIEWS = {"Systematic Review", "Meta-Analysis"}
PUBMED = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
ATOM = "{http://www.w3.org/2005/Atom}"
SNIPPET_BYTES = 1500
# No field needs more, and no feed holds more news of use.
FIELD_CHARS, FEED_ITEMS = 20_000, 1500
# A tag starts with a letter, so "P<0.05" stays; each match ends at the next "<" at the latest.
TAGS = re.compile(r"<[/!]?[A-Za-z-][^<>]*>")
# Waiting longer than this for one's turn is not worth it, and not the service's fault.
WAIT_SECONDS = 1
WAITED = "source_turn_not_reached"


class SourceError(Exception):
    """A source that could not answer; the message is a finite code."""


def text_of(value):
    """Plain text of a field that may carry markup, on one line."""
    if type(value) is not str:
        return ""
    return " ".join(html.unescape(TAGS.sub(" ", value[:FIELD_CHARS])).split())


def cut(text):
    """Text within the byte budget of one snippet."""
    return text.encode()[:SNIPPET_BYTES].decode("utf-8", "ignore")


def found(title, url, snippet, asked, day=None, review=False):
    """A result, or None when the row is not usable as evidence."""
    title = text_of(title)[:200]
    try:
        hit = SearchHit(title, url, cut(text_of(snippet)) or title)
        validate_batch(SearchBatch("open", (hit,)), "open")
    except (SearchPipelineError, TypeError, ValueError):
        return None
    return Found(hit, asked, day, review=review)


def contact():
    """The contact line of the owner, or None when it is missing or not one."""
    value = os.environ.get(CONTACT, "").strip()
    return value if CONTACT_SHAPE.fullmatch(value) else None


def day_of(value):
    """The day of an ISO, RFC 822 or month/day/year time, or None."""
    text = (value or "").strip().replace("\u202f", " ")
    for read in (
        lambda: date.fromisoformat(text[:10]),
        lambda: parsedate_to_datetime(text).date(),
        lambda: datetime.strptime(text.split(" ")[0], "%m/%d/%Y").date(),
    ):
        try:
            return read()
        except (ValueError, TypeError, IndexError):
            continue
    return None


def unpack(raw):
    """Undo one gzip layer within the size limit."""
    stream = zlib.decompressobj(wbits=31)
    try:
        body = stream.decompress(raw, MAX_BYTES + 1)
    except zlib.error:
        raise SourceError("source_encoding_refused") from None
    if len(body) > MAX_BYTES:
        raise SourceError("source_too_large")
    if not stream.eof:
        raise SourceError("source_cut_short")
    return body


def xml_of(raw):
    """The root of an XML answer in UTF-8; one that defines entities is refused."""
    try:
        text = raw.decode("utf-8-sig").strip()
        if "<!ENTITY" in text:
            raise SourceError("source_feed_refused")
        return ElementTree.fromstring(text)
    except (UnicodeDecodeError, ElementTree.ParseError):
        raise SourceError("source_feed_invalid") from None


def read_wikipedia(raw, asked):
    """Results of one Wikipedia search, best first."""
    pages = json.loads(raw).get("query", {}).get("pages", [])
    return [
        found(page["title"], page["canonicalurl"], page.get("extract"), asked)
        for page in sorted(pages, key=lambda page: page["index"])
    ]


def read_pubmed(raw, asked):
    """Papers of PubMed with the start of their abstract."""
    results = []
    for paper in xml_of(raw).iterfind("PubmedArticle"):
        title = paper.find(".//ArticleTitle")
        abstract = [
            "".join(part.itertext()) for part in paper.iterfind(".//AbstractText")
        ]
        entered = paper.find(".//PubMedPubDate[@PubStatus='pubmed']")
        day = None
        if entered is not None:
            parts = [int(entered.findtext(name)) for name in ("Year", "Month", "Day")]
            day = date(*parts)
        kinds = {kind.text for kind in paper.iterfind(".//PublicationType")}
        results.append(
            found(
                "" if title is None else "".join(title.itertext()),
                f"https://pubmed.ncbi.nlm.nih.gov/{paper.findtext('.//PMID')}/",
                " ".join(abstract),
                asked,
                day,
                bool(kinds & REVIEWS),
            )
        )
    return results


def pubmed_papers(raw):
    """The second request of PubMed: the papers whose numbers its search returned, or None."""
    numbers = [n for n in json.loads(raw)["esearchresult"]["idlist"] if n.isdecimal()]
    if not numbers:
        return None
    return f"{PUBMED}efetch.fcgi", dict(
        db="pubmed", id=",".join(numbers[:ROWS]), retmode="xml"
    )


def read_arxiv(raw, asked):
    """Papers of arXiv."""
    return [
        found(
            entry.findtext(f"{ATOM}title"),
            (entry.findtext(f"{ATOM}id") or "").replace("http://", "https://", 1),
            entry.findtext(f"{ATOM}summary"),
            asked,
            day_of(entry.findtext(f"{ATOM}published")),
        )
        for entry in xml_of(raw).iterfind(f"{ATOM}entry")
    ]


def read_openalex(raw, asked):
    """Papers of OpenAlex; its abstracts come as word positions."""
    results = []
    for paper in json.loads(raw)["results"]:
        places = [
            (place, word)
            for word, spots in (paper.get("abstract_inverted_index") or {}).items()
            for place in spots
        ]
        abstract = " ".join(word for _, word in sorted(places))
        url = paper.get("doi") or paper["id"]
        day = day_of(paper.get("publication_date"))
        results.append(found(paper.get("title"), url, abstract, asked, day))
    return results


def read_stackoverflow(raw, asked):
    """Questions of Stack Overflow that have an answer."""
    return [
        found(
            row["title"],
            row["link"],
            row.get("body"),
            asked,
            datetime.fromtimestamp(row["last_activity_date"], UTC).date(),
        )
        for row in json.loads(raw)["items"]
        if row.get("is_answered")
    ]


def read_map(raw, asked):
    """Places of OpenStreetMap, with their address, site and coordinates."""
    results = []
    for place in json.loads(raw):
        extra = place.get("extratags") or {}
        parts = [
            place["display_name"],
            f"Toạ độ {place['lat']}, {place['lon']}",
            *(
                f"{name}: {extra[key]}"
                for key, name in (
                    ("opening_hours", "Giờ mở cửa"),
                    ("phone", "Điện thoại"),
                    ("website", "Trang web"),
                )
                if extra.get(key)
            ),
        ]
        url = f"https://www.openstreetmap.org/{place['osm_type']}/{place['osm_id']}"
        name = place.get("name") or place["display_name"]
        results.append(found(name, url, ". ".join(parts), asked))
    return results


def wikipedia(language):
    """The search of one Wikipedia."""
    return (
        f"https://{language}.wikipedia.org/w/api.php",
        lambda asked: dict(
            action="query",
            generator="search",
            gsrsearch=asked,
            gsrlimit=ROWS,
            prop="extracts|info",
            exintro=1,
            explaintext=1,
            exlimit="max",
            exchars=700,
            inprop="url",
            format="json",
            formatversion=2,
        ),
        read_wikipedia,
    )


# name: address, parameters for the words asked, reader of the answer.
SITES = {
    "wikipedia_vi": wikipedia("vi"),
    "wikipedia_en": wikipedia("en"),
    "pubmed": (
        f"{PUBMED}esearch.fcgi",
        lambda asked: dict(
            db="pubmed",
            term=f"{asked} AND hasabstract",
            retmax=ROWS,
            retmode="json",
            sort="relevance",
        ),
        read_pubmed,
    ),
    "arxiv": (
        "https://export.arxiv.org/api/query",
        lambda asked: dict(
            search_query=" AND ".join(
                f"all:{word}" for word in re.findall(r"[A-Za-z0-9]+", asked)
            ),
            max_results=ROWS,
            sortBy="relevance",
        ),
        read_arxiv,
    ),
    "openalex": (
        "https://api.openalex.org/works",
        lambda asked: {
            "search": asked,
            "per-page": ROWS,
            "select": "id,doi,title,publication_date,abstract_inverted_index",
        },
        read_openalex,
    ),
    "stackoverflow": (
        "https://api.stackexchange.com/2.3/search/advanced",
        lambda asked: dict(
            order="desc",
            sort="relevance",
            q=asked,
            site="stackoverflow",
            pagesize=ROWS,
            filter="withbody",
        ),
        read_stackoverflow,
    ),
    "openstreetmap": (
        "https://nominatim.openstreetmap.org/search",
        lambda asked: dict(
            q=asked,
            format="jsonv2",
            limit=ROWS,
            extratags=1,
            **{"accept-language": "vi"},
        ),
        read_map,
    ),
}


def read_feed(raw):
    """(title, address, text, day) of every item of an RSS feed."""
    return [
        (
            text_of(item.findtext("title")),
            (item.findtext("link") or "").strip(),
            text_of(item.findtext("description")),
            day_of(item.findtext("pubDate")),
        )
        for item in islice(xml_of(raw).iterfind(".//item"), FEED_ITEMS)
    ]


def matching(items, asked):
    """The items of a feed that speak of the words asked, best first.

    A feed is only the news of the day, so an item must hold nearly every word: "thưởng Tết 2027"
    brought every article with "Tết 2027".
    """
    # Most items share no word at all; those are dropped before the slower full check.
    words, results = query_terms(plain(asked)), []
    for title, address, text, day in items:
        if words & query_terms(plain(f"{title} {text}")):
            item = found(title, address, text, asked, day)
            if item is not None and on_topic(item) >= GOOD_TOPIC:
                results.append(item)
    return sorted(results, key=lambda item: -on_topic(item))[:ROWS]


class OpenSources:
    """The sites and feeds of one topic, asked together within a few seconds."""

    def __init__(self, feeds, *, transport=None, clock=time.monotonic):
        """Bind the feed addresses by topic without contacting any site."""
        self.feeds, self.transport, self.clock = feeds, transport, clock
        self.kept, self.turns, self.asked_at = {}, {}, {}
        # Seconds the last request to a site waited for its turn, which are not the site's own.
        self.waits = {}
        # httpx writes whole addresses at INFO, and the words of a question are in them.
        logging.getLogger("httpx").setLevel(logging.WARNING)

    async def load(self, url, params=None, agent=AGENT):
        """The bounded body of one fixed address; a redirect or an error status is a failure."""
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(SECONDS, connect=3),
            headers={"User-Agent": agent, "Accept-Encoding": "gzip"},
            transport=self.transport,
        ) as client:
            async with client.stream("GET", url, params=params) as response:
                if response.status_code != 200:
                    raise SourceError(f"source_status_{response.status_code}")
                raw = bytearray()
                # The body is unpacked here, once and within the limit: a small answer packed
                # twice would otherwise fill the memory before it could be measured.
                async for chunk in response.aiter_raw():
                    raw.extend(chunk)
                    if len(raw) > MAX_BYTES:
                        raise SourceError("source_too_large")
                packed = response.headers.get("content-encoding", "identity").lower()
                if packed == "identity":
                    return bytes(raw)
                if packed != "gzip":
                    raise SourceError("source_encoding_refused")
                return await asyncio.to_thread(unpack, bytes(raw))

    async def site(self, name, asked):
        """Results of one site for the words asked."""
        address, params, read = SITES[name]
        service, agent = name.partition("_")[0], AGENT
        if service == "wikipedia":
            if contact() is None:
                raise SourceError("source_contact_missing")
            agent = f"{AGENT} ({contact()})"
        # One request at a time to a service, as far apart as it wants.
        turn = self.turns.setdefault(service, asyncio.Lock())
        came = self.clock()
        self.waits[name] = math.inf
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                await turn.acquire()
        except TimeoutError:
            raise SourceError(WAITED) from None
        try:
            last = self.asked_at.get(service)
            if last is not None:
                pause = last + GAPS.get(service, 0) - self.clock()
                if pause > WAIT_SECONDS:
                    raise SourceError(WAITED)
                await asyncio.sleep(max(0, pause))
            self.asked_at[service] = self.clock()
            self.waits[name] = self.asked_at[service] - came
            raw = await self.load(address, params(asked), agent)
            if service == "pubmed":
                papers = pubmed_papers(raw)
                if papers is None:
                    return []
                raw = await self.load(*papers)
        finally:
            turn.release()
        return [item for item in read(raw, asked) if item is not None]

    async def feed(self, url, asked):
        """Items of one feed that speak of the words asked; the feed is read again after 10 minutes."""
        read_at, items = self.kept.get(url, (None, None))
        if read_at is None or self.clock() - read_at > FEED_SECONDS:
            raw = await self.load(url)
            items = await asyncio.to_thread(read_feed, raw)
            self.kept[url] = self.clock(), items
        return await asyncio.to_thread(matching, items, asked)
