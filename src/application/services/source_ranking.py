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
# Enough of the question for a place kept for official and law pages.
KEPT_TOPIC = 0.5
UNKNOWN_SITE = 0.15
# A page of a hosting platform is its writer's word, whatever the platform's own rank.
TRUST = {
    "official": 1.0,
    "reference": 0.9,
    # Hospitals and medical bodies, then those that explain the law.
    "expert": 0.8,
    "law": 0.8,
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
# How much the age of a page counts for a question about the present, and for one about a rule:
# an article on a decree that was replaced is wrong, however trusted its site.
FRESH, RULE_FRESH = 0.4, 0.8
# A page about a rule older than this is no place to take a fine or an amount from.
RULE_DAYS = 730
# An older year on a page is that of a birth, a purchase or a telephone number, not of its rule.
RULE_YEARS = 15
YEAR = re.compile(
    r"(?<![\d.,])(?:19\d\d|20[0-4]\d)(?![\d.,]\d)(?!\s*(?:đ\b|đồng|vnd|m2|m²|mét))",
    re.IGNORECASE,
)
# "Bộ luật Lao động 2019" and "45/2019/QH14" name a law that may still hold: no age of a page.
DECREE_NAME = re.compile(
    r"(?:nghị định|thông tư|nghị quyết|quyết định)\D{0,10}\d+\s*(?:/|năm\s)\s*\d{4}|\d/\d{4}/[a-zđ]",
    re.IGNORECASE,
)
LAW_NAME = re.compile(
    r"(?<!pháp )\bluật\b[^\d.,;:()]{0,40}20\d\d|\d/20\d\d/QH\d+", re.IGNORECASE
)
# What a source is to a question about studies or about law, and the roles such a question is to
# be answered from. A paper is told by where it was found, the others by the lists of trust.
STUDY, OFFICIAL, LAW, PRESS, OTHER = "study", "official", "law", "press", "other"
ROLES = {"official": OFFICIAL, "law": LAW, "press": PRESS}
LEADING = {"studies": (STUDY,), "law": (OFFICIAL, LAW)}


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
    review: bool = False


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


def names_subject(found):
    """Whether a page holds enough of the key words, wherever they stand and in the plural too.

    ``on_topic`` is too strict here: it asks for the words side by side and in the title.
    """
    asked, held = (
        {word.rstrip("s") for word in WORD.findall(plain(text))}
        for text in (found.asked, f"{found.hit.title} {found.hit.snippet}")
    )
    return bool(asked) and len(asked & held) / len(asked) >= PAPER_WORDS


def rank_trust(position):
    """Trust of a site by its PageRank position: 0.7 for the best ten thousand, falling to 0.2."""
    if position is None:
        return UNKNOWN_SITE
    return min(0.7, max(0.2, 0.7 - 0.15 * (math.log10(max(position, 1)) - 4)))


def listed_as(host, sites):
    """The list of trust a site is on, or None.

    The longest name decides, so the forum of a trusted site can be listed for itself.
    """
    listed = [
        (len(site), worth, name)
        for name, worth in TRUST.items()
        for site in sites.get(name, ())
        if belongs(host, (site,))
    ]
    return max(listed)[2] if listed else None


def site_trust(host, sites, position):
    """How far a site is trusted: the owner's lists first, its place in the web graph otherwise."""
    name = listed_as(host, sites)
    return TRUST[name] if name else rank_trust(position)


def role_of(found, sites, needs):
    """What a source is to a question that needs papers or the law itself."""
    if found.paper:
        return STUDY
    role = ROLES.get(listed_as(host_of(found.hit.url), sites), OTHER)
    # A page of the state or on the law is no source of what studies found.
    return role if needs == "law" or role == PRESS else OTHER


def recency(day, today):
    """1 for a page of the last month, falling to 0 over three years; a middle value unknown."""
    if day is None:
        return 0.3
    age = max(0, (today - day).days)
    return max(0.0, 1 - max(0, age - FRESH_DAYS) / 1095)


def years_in(text, today):
    """The years a text names, up to the next one."""
    return [year for year in map(int, YEAR.findall(text)) if year <= today.year + 1]


def past_year(query, today):
    """A past year the words of a question about a rule name, or None.

    Whether the rule of that year is wanted is not told by the words alone: "người sinh năm 1966"
    asks for the rule of today. The year in the name of a law or a decree never counts.
    """
    years = years_in(DECREE_NAME.sub(" ", LAW_NAME.sub(" ", query)), today)
    return max(years) if years and max(years) < today.year else None


def title_year(title, today):
    """The past year a title gives its rule, as "Mức phạt … năm 2021", or None.

    A decree that is named may still hold, so its year does not count.
    """
    years = years_in(DECREE_NAME.sub(" ", LAW_NAME.sub(" ", title)), today)
    newest = max(years, default=0)
    return newest if today.year - RULE_YEARS <= newest < today.year else None


def rule_day(found, today):
    """The day a page about a rule speaks for, told by the newest year it names, or None.

    Such pages seldom carry a date, but they name the year of the decree or of the change.
    """
    text = f"{found.hit.title} {found.hit.snippet}"
    years = years_in(text, today)
    if years and max(years) < today.year:
        years = years_in(LAW_NAME.sub(" ", text), today)
    newest = max(years, default=0)
    if newest < today.year - RULE_YEARS:
        return found.day
    named = today if newest >= today.year else date(newest, 12, 31)
    return max(named, found.day or named)


def score(found, sites, position, today, fresh):
    """The place of a result: how far it is on topic, raised by its trust and its recency.

    Trust and recency multiply and never add, so a government page about another decree cannot
    pass the page that answers the question. Recency counts by the weight ``fresh``, 0 for a
    question that is not about the present.
    """
    raised = 1 + 0.5 * site_trust(host_of(found.hit.url), sites, position)
    raised += fresh * recency(found.day, today)
    return on_topic(found) * raised * (FOREIGN if found.foreign else 1)


def good(found, sites, position):
    """Whether a result alone could carry an answer in the words of the asker."""
    host = host_of(found.hit.url)
    return (
        not found.foreign
        and on_topic(found) >= GOOD_TOPIC
        and site_trust(host, sites, position) >= GOOD_TRUST
    )


def leads(found, sites, needs, today):
    """Whether a result is of the kind the question needs and speaks of its subject."""
    if role_of(found, sites, needs) not in LEADING.get(needs, ()):
        return False
    if needs == "law" and found.day and (today - found.day).days > RULE_DAYS:
        return False
    return names_subject(found) or (not found.paper and on_topic(found) >= KEPT_TOPIC)


def title_of(found):
    """A title as it is compared: the same paper is spelled alike in every library."""
    return " ".join(WORD.findall(found.hit.title.casefold()))


def ranked(results, sites, positions, today, fresh, count, needs="", places=0):
    """Return the best results in order, one per address and at most two per site but for papers.

    ``positions`` maps a host to its PageRank position. Nothing is dropped for its words: every
    source has checked them its own way, and a title such as "Donald Trump" answers a question
    without repeating it. ``places`` are kept for the kind of source the question ``needs``, papers
    or the law itself, which other pages in the asker's own words would otherwise push out.
    """
    social = sites.get("social", ())
    if needs == "studies":
        # An engine's row of the same address would come first and hide that it is a paper.
        papers = {address_of(item.hit.url) for item in results if item.paper}
        results = [
            item
            for item in results
            if item.paper or address_of(item.hit.url) not in papers
        ]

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
            names.add(title_of(item))
        if not seen & names:
            rows.append(item)
        seen |= names
    chosen, used, foreign = [], Counter(), 0
    leading = [item for item in rows if leads(item, sites, needs, today)]
    # The first place goes to a systematic review: its title seldom has the asker's words, and
    # single studies with those words pushed out the one that weighs them all.
    # Only PubMed tells a review, and the row kept may be the copy of another library.
    reviews = {title_of(item) for item in results if item.review}
    best = next((item for item in leading if title_of(item) in reviews), None)
    for item in sorted(leading, key=lambda item: item is not best):
        host = host_of(item.hit.url)
        if len(chosen) == min(places, count - 1):
            break
        # Papers of one library are the work of different people; pages of one site are not.
        if item.paper or used[host] < PER_SITE:
            chosen.append(item)
            used[host] += 1
            foreign += item.foreign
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
    return sorted(chosen, key=lambda item: (item is not best, place(item)))
