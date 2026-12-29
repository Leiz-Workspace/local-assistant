"""Order search results of several sources: on topic first, then trusted, then recent (ADR-246)."""

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date
from itertools import pairwise
from urllib.parse import urlsplit

from src.application.ports.search import SearchHit
from src.application.services.search_pipeline import normalized, query_terms

PER_SITE = 2
WORD = re.compile(r"\w+")
# The phone and the desktop address of one site.
VARIANT = re.compile(r"^(?:www|m|amp)\.(?=[^.]+\.)")
# A page good enough to answer from: on topic and not an unknown blog or a social page.
GOOD_TOPIC, GOOD_TRUST = 0.65, 0.5
UNKNOWN_SITE = 0.15
# A page of a hosting platform is its writer's word, whatever the platform's own rank.
TRUST = {
    "official": 1.0,
    "reference": 0.9,
    # Hospitals, medical and law bodies, and firms that explain their own field.
    "expert": 0.8,
    "press": 0.75,
    "school": 0.6,
    "hosting": UNKNOWN_SITE,
    "social": 0.05,
}
# A foreign paper helps an answer but comes after an equal page in the asker's own words.
FOREIGN, FOREIGN_ROWS = 0.8, 2
# A paper must hold this share of the key words, in its title or abstract, for a kept place.
PAPER_WORDS = 0.6
FRESH_DAYS = 30


@dataclass(frozen=True, slots=True)
class Found:
    """One result, the words its source was asked, and the day its source gives it.

    ``question`` is the whole question when the source was asked about its subject only.
    """

    hit: SearchHit
    asked: str
    day: date | None = None
    foreign: bool = False
    question: str = ""
    paper: bool = False


def host_of(url):
    """The host of a result without a leading www or m."""
    return VARIANT.sub("", urlsplit(url).hostname or "")


def address_of(url):
    """What tells two pages apart: the site, the path and the query."""
    parts = urlsplit(url)
    return f"{host_of(url)}{parts.path.rstrip('/')}?{parts.query}"


def belongs(host, names):
    """Whether a host is one of the named sites or below one of them."""
    return any(host == name or host.endswith("." + name) for name in names)


def plain(text):
    """Text without Vietnamese accents, so that a question typed without them still matches."""
    text = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    return "".join(c for c in text if not unicodedata.combining(c))


def phrase_terms(text):
    """The words of a text and its neighbouring pairs.

    A Vietnamese word is often two syllables: "sản" of "thai sản" is also in "sản phẩm".
    """
    words = [word for part in normalized(text).split() for word in WORD.findall(part)]
    words = [word for word in words if word in query_terms(word)]
    return set(words) | set(pairwise(words)) | (query_terms(text) - set(words))


def share(asked, hit):
    """Share of the asked words and pairs a result has; half of it is what its title alone has."""
    terms = phrase_terms(asked)
    if not terms:
        return 1.0
    bare = plain(asked) == normalized(asked)
    texts = (hit.title, f"{hit.title} {hit.snippet}")
    title, whole = (phrase_terms(plain(t) if bare else t) for t in texts)
    return (len(terms & title) + len(terms & whole)) / (2 * len(terms))


def on_topic(found):
    """How far a result speaks of what its source was asked, and of the question itself."""
    asked = share(found.asked, found.hit)
    if not found.question:
        return asked
    return (asked + 2 * share(found.question, found.hit)) / 3


def names_subject(paper):
    """Whether a paper holds enough of the key words, wherever they stand and in the plural too.

    ``on_topic`` is too strict here: it asks for the words side by side and in the title.
    """
    asked, held = (
        {word.rstrip("s") for word in WORD.findall(plain(text))}
        for text in (paper.asked, f"{paper.hit.title} {paper.hit.snippet}")
    )
    return bool(asked) and len(asked & held) / len(asked) >= PAPER_WORDS


def rank_trust(position):
    """Trust of a site by its PageRank position: 0.7 for the best ten thousand, falling to 0.2."""
    if position is None:
        return UNKNOWN_SITE
    return min(0.7, max(0.2, 0.7 - 0.15 * (math.log10(max(position, 1)) - 4)))


def site_trust(host, sites, position):
    """How far a site is trusted: the owner's lists first, its place in the web graph otherwise.

    The longest name decides, so the forum of a trusted site can be listed for itself.
    """
    listed = [
        (len(site), worth)
        for name, worth in TRUST.items()
        for site in sites.get(name, ())
        if belongs(host, (site,))
    ]
    return max(listed)[1] if listed else rank_trust(position)


def recency(day, today):
    """1 for a page of the last month, falling to 0 over three years; a middle value unknown."""
    if day is None:
        return 0.3
    age = max(0, (today - day).days)
    return max(0.0, 1 - max(0, age - FRESH_DAYS) / 1095)


def score(found, sites, position, today, fresh):
    """The place of a result: how far it is on topic, raised by its trust and its recency.

    Trust and recency multiply and never add, so a government page about another decree cannot
    pass the page that answers the question. Recency counts only for questions about the present.
    """
    raised = 1 + 0.5 * site_trust(host_of(found.hit.url), sites, position)
    if fresh:
        raised += 0.4 * recency(found.day, today)
    return on_topic(found) * raised * (FOREIGN if found.foreign else 1)


def good(found, sites, position):
    """Whether a result alone could carry an answer in the words of the asker."""
    host = host_of(found.hit.url)
    return (
        not found.foreign
        and on_topic(found) >= GOOD_TOPIC
        and site_trust(host, sites, position) >= GOOD_TRUST
    )


def ranked(results, sites, positions, today, fresh, count, papers=0):
    """Return the best results in order, one per address and at most two per site.

    ``positions`` maps a host to its PageRank position. Nothing is dropped for its words: every
    source has checked them its own way, and a title such as "Donald Trump" answers a question
    without repeating it. ``papers`` places are kept for papers on the subject, which pages in the asker's
    own words would otherwise always push out.
    """
    social = sites.get("social", ())

    def place(item):
        """A social page can seldom be read, so it comes after everything else."""
        host = host_of(item.hit.url)
        return belongs(host, social), -score(
            item, sites, positions.get(host), today, fresh
        )

    rows, seen = [], set()
    for item in sorted(results, key=place):
        # The same paper stands at arXiv, PubMed and doi.org under three addresses.
        names = {address_of(item.hit.url)}
        if item.foreign:
            names.add(" ".join(WORD.findall(item.hit.title.casefold())))
        if not seen & names:
            rows.append(item)
        seen |= names
    on_subject = [item for item in rows if item.paper and names_subject(item)]
    chosen = on_subject[: min(papers, count - 1)]
    used = Counter(host_of(item.hit.url) for item in chosen)
    foreign = len(chosen)
    for item in rows:
        host = host_of(item.hit.url)
        if len(chosen) == count:
            break
        if any(item is other for other in chosen) or used[host] >= PER_SITE:
            continue
        if item.foreign and foreign >= FOREIGN_ROWS:
            continue
        foreign += item.foreign
        used[host] += 1
        chosen.append(item)
    return sorted(chosen, key=place)
