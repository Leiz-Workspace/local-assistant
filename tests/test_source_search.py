"""Search by topic: order of the sources, ranking, and what happens when one fails (ADR-246)."""

import asyncio
import gzip
import json
import logging
import sqlite3
import time
import unicodedata
from datetime import date
from itertools import product

import httpx
import pytest

from apps.harness.search_topics import (
    NEEDED,
    SCHEMA,
    TopicReader,
    YearReader,
    attach,
    take_need,
)
from src.application.ports.search import SearchHit
from src.application.services.source_ranking import TRUST as TRUST_WORTH
from src.application.services.source_ranking import (
    FRESH,
    RULE_FRESH,
    Found,
    host_of,
    on_topic,
    past_year,
    rank_trust,
    ranked,
    rule_day,
    site_trust,
)
from src.infrastructure import open_sources, source_search
from src.infrastructure.open_sources import CONTACT, OpenSources, SourceError, day_of
from src.infrastructure.searxng_search import SearxNGError
from src.infrastructure.source_search import (
    PROVIDER_ID,
    ROUTES,
    SiteRanks,
    SourceSearch,
    Topic,
    read_sources,
)

TODAY = date(2026, 12, 29)
TRUST = read_sources()[0]
QUERY = "mức phạt nồng độ cồn"


def hit(url, title=QUERY, snippet="chi tiết"):
    """One result of an engine."""
    return SearchHit(title, url, snippet)


class Engines:
    """Engines that answer from a table and note every request."""

    def __init__(self, yandex=(), mwmbl=(), gov=(), law=()):
        self.rows = {"yandex": yandex, "mwmbl": mwmbl, "gov": gov, "law": law}
        self.asked = []

    async def ask(self, query, engine, *, topic, limit):
        name = "gov" if "site:gov.vn" in query else engine
        name = "law" if "site:luatvietnam.vn" in query else name
        self.asked.append(name)
        assert topic == QUERY
        rows = self.rows[name]
        if isinstance(rows, Exception):
            raise rows
        return rows


class Open:
    """Topic sites that answer from a table."""

    def __init__(self, sites=None, feeds=None, rows=()):
        self.sites, self.feeds, self.rows = sites or {}, feeds or {}, rows
        self.asked, self.waits = [], {}

    async def site(self, name, asked):
        self.asked.append((name, asked))
        if name not in self.sites:
            raise SourceError("source_status_503")
        return [Found(row, asked) for row in self.sites[name]]

    async def feed(self, url, asked):
        self.asked.append((url, asked))
        return [Found(row, asked) for row in self.rows]


class NoRanks:
    def position(self, host):
        return None


def build(engines, opened=None, topic=None, clock=None):
    """A search over fakes; ``topic`` is what CORE would say."""
    search = SourceSearch(
        engines,
        open_sources=opened or Open(),
        ranks=NoRanks(),
        today=lambda: TODAY,
        **({"clock": clock} if clock else {}),
    )
    if topic:

        async def read(query, needed=""):
            return topic

        search.read_topic = read
    return search


def run(search):
    return asyncio.run(search.search(query=QUERY, max_results=5))


def official(count):
    return tuple(hit(f"https://so{i}.gov.vn/bai") for i in range(count))


def test_topic_sites_come_first_and_can_be_enough():
    engines = Engines(yandex=official(3))
    rows = [
        hit(f"https://{name}/a") for name in ("vtv.vn", "vnexpress.net", "tuoitre.vn")
    ]
    opened = Open(feeds={"news": ["https://feed.test/a"]}, rows=rows)
    batch = run(build(engines, opened, Topic("news", QUERY, "", True)))
    assert engines.asked == []
    assert batch.provider_id == PROVIDER_ID
    assert {host_of(row.url) for row in batch.hits} == {
        "vtv.vn", "vnexpress.net", "tuoitre.vn"
    }  # fmt: skip


def test_law_asks_gov_first_then_yandex_then_mwmbl():
    engines = Engines(gov=official(1), yandex=(), mwmbl=official(2))
    run(build(engines, topic=Topic("law", QUERY)))
    assert engines.asked == ["gov", "law", "yandex", "mwmbl"]


def test_a_failed_gov_request_does_not_stop_yandex():
    broken = SearxNGError("searxng_response_invalid")
    engines = Engines(gov=broken, yandex=official(3))
    assert len(run(build(engines, topic=Topic("law", QUERY))).hits) == 3
    assert engines.asked == ["gov", "law", "yandex"]


def test_enough_official_pages_stop_the_search():
    engines = Engines(gov=official(3))
    run(build(engines, topic=Topic("law", QUERY)))
    assert engines.asked == ["gov", "law"]


def test_many_pages_of_one_site_are_not_enough():
    pages = tuple(hit(f"https://vtv.vn/{i}") for i in range(9))
    engines = Engines(gov=pages, yandex=(pages[0],))
    batch = run(build(engines, topic=Topic("law", QUERY)))
    assert engines.asked == ["gov", "law", "yandex"]
    assert len(batch.hits) == 2


@pytest.mark.parametrize("count", (1, 10))
def test_mwmbl_is_not_asked_when_yandex_found_anything(count):
    rows = tuple(hit(f"https://blog{i}.example.net/a") for i in range(count))
    engines = Engines(yandex=rows, mwmbl=official(3))
    assert len(run(build(engines)).hits) == min(count, 5)
    assert engines.asked == ["yandex"]


@pytest.mark.parametrize("yandex", ((), SearxNGError("searxng_upstream_unavailable")))
def test_mwmbl_is_asked_when_yandex_has_nothing(yandex):
    engines = Engines(yandex=yandex, mwmbl=official(1))
    assert len(run(build(engines)).hits) == 1
    assert engines.asked == ["yandex", "mwmbl"]


def test_yandex_down_uses_mwmbl_and_rests_a_minute():
    now = [100.0]
    engines = Engines(yandex=SearxNGError("searxng_timeout"), mwmbl=official(1))
    search = build(engines, clock=lambda: now[0])
    assert len(run(search).hits) == 1
    run(search)
    assert engines.asked == ["yandex", "mwmbl", "mwmbl"]
    now[0] += 61
    run(search)
    assert engines.asked[-2:] == ["yandex", "mwmbl"]


def test_a_site_that_refuses_rests_longer_than_a_slow_one():
    search = build(Engines(), clock=lambda: 0)

    async def fail(error):
        raise error

    search.open.waits = {"waited": 0.8, "slow": 0}
    unusable = SearxNGError("searxng_response_invalid")
    for key, error in (
        ("slow", TimeoutError()),
        ("refuses", SourceError("x")),
        ("offline", ConnectionError()),
        ("engine", SearxNGError("searxng_timeout")),
        # Neither its turn in the queue nor the words of one question are the source's fault.
        ("waited", TimeoutError()),
        ("yandex", unusable),
    ):
        asyncio.run(search.ask(key, lambda error=error: fail(error), 1, 5))
    assert search.resting == {"slow": 60, "refuses": 300, "offline": 60, "engine": 60}


def test_every_source_down_is_an_error_not_an_empty_answer():
    down = SearxNGError("searxng_timeout")
    with pytest.raises(SourceError, match="search_sources_unavailable"):
        run(build(Engines(yandex=down, mwmbl=down)))


def test_silent_feeds_do_not_hide_that_the_engines_are_down():
    down = SearxNGError("searxng_timeout")
    opened = Open(feeds={"news": ["https://feed.test/a"]})
    search = build(Engines(yandex=down, mwmbl=down), opened, Topic("news", QUERY))
    with pytest.raises(SourceError, match="search_sources_unavailable"):
        run(search)


def test_the_same_page_twice_counts_once():
    page, other = hit("https://so.gov.vn/a"), hit("https://vtv.vn/b")
    again = hit("https://so.gov.vn/a/")
    third = hit("https://so1.gov.vn/c")
    engines = Engines(gov=(page, again, other), yandex=(third,))
    batch = run(build(engines, topic=Topic("law", QUERY)))
    assert engines.asked == ["gov", "law", "yandex"]
    assert len(batch.hits) == 3


def test_slow_sources_leave_time_for_the_engines(monkeypatch):
    module = "src.infrastructure.source_search."
    for name, value in dict(
        TOTAL_SECONDS=0.9, TOPIC_SECONDS=0.1, DIRECT_SECONDS=0.1,
        ENGINE_SECONDS=0.5, KEPT_SECONDS=0.1,
    ).items():  # fmt: skip
        monkeypatch.setattr(module + name, value)

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    class SlowGov(Engines):
        async def ask(self, query, engine, *, topic, limit):
            if "site:gov.vn" in query or engine == "yandex":
                self.asked.append(engine)
                await hang()
            return await super().ask(query, engine, topic=topic, limit=limit)

    engines = SlowGov(mwmbl=official(1))
    opened = Open(feeds={"law": ["https://feed.test/a"]})
    opened.feed = hang
    search = build(engines, opened, Topic("law", QUERY))
    assert len(run(search).hits) == 1
    assert engines.asked == ["yandex", "yandex", "yandex", "mwmbl"]
    slow = {"yandex", "yandex_gov", "yandex_law", "https://feed.test/a"}
    assert slow == set(search.resting)
    # A source cut short by the search itself is not at fault.
    search.resting.clear()
    assert asyncio.run(search.ask("x", hang, 0.5, 0.01)) is None
    assert search.resting == {}


def test_no_topic_when_core_fails_or_is_slow(monkeypatch):
    monkeypatch.setattr("src.infrastructure.source_search.TOPIC_SECONDS", 0.01)
    for wait in (0, 1):
        engines, opened = Engines(yandex=official(3)), Open()
        search = build(engines, opened)

        async def read(query, wait=wait):
            await asyncio.sleep(wait)
            raise ValueError("no")

        search.read_topic = read
        assert len(run(search).hits) == 3
        assert opened.asked == []


def test_cancelling_a_search_is_not_a_failed_source():
    search = build(Engines())

    async def slow(query, engine, *, topic, limit):
        await asyncio.sleep(30)

    search.engines.ask = slow

    async def main():
        task = asyncio.create_task(search.search(query=QUERY, max_results=5))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert search.resting == {}


def test_foreign_papers_help_but_do_not_stop_the_search():
    papers = [
        hit(f"https://arxiv.org/abs/{i}", f"solid state battery {i}") for i in range(5)
    ]
    engines = Engines(yandex=official(3))
    opened = Open({"arxiv": papers})
    topic = Topic("science", "pin thể rắn", "solid state battery")
    batch = run(build(engines, opened, topic))
    assert engines.asked == ["yandex"]
    assert ("arxiv", "solid state battery") in opened.asked
    assert host_of(batch.hits[0].url).endswith("gov.vn")
    assert sum(host_of(row.url) == "arxiv.org" for row in batch.hits) == 2


def order(*items, fresh=0, positions=None):
    results = ranked(items, TRUST, positions or {}, TODAY, fresh, 5)
    return [host_of(item.hit.url) for item in results]


def test_trusted_page_beats_an_unknown_one_and_off_topic_comes_last():
    assert order(
        Found(hit("https://blog-la.vn/a"), QUERY),
        Found(hit("https://www.chinhphu.vn/a"), QUERY),
        Found(hit("https://vtv.vn/b", "Giá vàng", "hôm nay"), QUERY),
    ) == ["chinhphu.vn", "blog-la.vn", "vtv.vn"]


def test_a_title_that_is_the_answer_is_kept():
    page = hit("https://a.vn/x", "Donald Trump", "Donald Trump là tổng thống Mỹ")
    assert order(Found(page, "ai là tổng thống Mỹ")) == ["a.vn"]


def test_syllables_of_other_words_do_not_match():
    asked = "chế độ thai sản"
    other = hit("https://a.vn/x", "Chế độ thù lao đối với các sản phẩm")
    same = hit("https://b.vn/x", "Quy định về chế độ thai sản")
    assert on_topic(Found(other, asked)) < 0.65 < on_topic(Found(same, asked))


def test_the_subject_keeps_a_long_place_name_from_winning():
    question = "thưởng Tết 2027 ở Thành phố Hồ Chí Minh"
    place = hit("https://a.vn/x", "Thông tin liên hệ Thành phố Hồ Chí Minh")
    bonus = hit("https://b.vn/x", "Mức thưởng Tết 2027 của các doanh nghiệp")
    results = [
        Found(page, "thưởng Tết 2027", question=question) for page in (place, bonus)
    ]
    assert order(*results)[0] == "b.vn"


def test_a_new_page_about_something_else_does_not_win():
    question = "thưởng Tết 2027 ở Thành phố Hồ Chí Minh"
    office = hit("https://thuvienphapluat.vn/a", "Liên hệ BHXH Thành phố Hồ Chí Minh")
    bonus = hit("https://site-nho.vn/a", "Thưởng Tết 2027 ở Thành phố Hồ Chí Minh")
    assert (
        order(Found(office, question, TODAY), Found(bonus, question), fresh=FRESH)[0]
        == "site-nho.vn"
    )


def test_two_foreign_papers_and_social_pages_last():
    papers = [
        Found(hit(f"https://p{i}.org/a", f"dengue {i}"), "dengue", foreign=True)
        for i in range(4)
    ]
    social = Found(hit("https://www.tiktok.com/a"), QUERY)
    page = Found(hit("https://blog-la.vn/a", "Mức phạt"), QUERY)
    names = order(*papers, social, page)
    assert names[-1] == "tiktok.com" and "blog-la.vn" in names
    assert sum(name.endswith(".org") for name in names) == 2


def paper(address, title, text="", asked="coffee heart disease risk", **more):
    return Found(
        hit(f"https://{address}", title, text or title),
        asked,
        foreign=True,
        paper=True,
        **more,
    )


def kept(*items, count=5, papers=2, fresh=0):
    rows = ranked(items, TRUST, {}, TODAY, fresh, count, "studies", papers)
    return [host_of(item.hit.url) for item in rows]


PAGES = [Found(hit(f"https://b{i}.vn/a", QUERY), QUERY) for i in range(6)]
BEST = [f"b{i}.vn" for i in range(6)]


def test_papers_keep_their_places_behind_the_pages():
    one = paper("p0.org/a", "Coffee and heart disease risk")
    two = paper("p1.org/a", "Coffee, risk and the heart")
    other = paper("p2.org/a", "Cats")
    assert kept(*PAGES, one, other) == [*BEST[:4], "p0.org"]
    assert kept(*PAGES, one, two) == [*BEST[:3], "p0.org", "p1.org"]
    assert kept(*PAGES, one, two, papers=0) == BEST[:5]
    # A paper already among the first five is not pushed out by the second one.
    assert kept(*PAGES[:4], one, two) == [*BEST[:3], "p0.org", "p1.org"]
    # Free places may still go to a paper that would not earn a kept one.
    assert kept(PAGES[0], one, other) == ["b0.vn", "p0.org", "p2.org"]
    # The one place of a single result goes to a page.
    assert kept(*PAGES, one, count=1) == ["b0.vn"]


def test_a_kept_place_needs_the_key_words_anywhere_in_the_paper():
    spread = paper(
        "p0.org/a",
        "Consumption of coffee and cardiovascular mortality",
        "Coffee and the risks of heart disease in adults",
    )
    half = paper("p1.org/a", "Kidney disease risk", day=TODAY)
    also = paper("p2.org/a", "Liver disease risk", day=TODAY)
    # New papers about something else do not use up the places of the older one on the subject.
    assert kept(*PAGES, half, also, spread, fresh=FRESH) == [*BEST[:4], "p0.org"]


def test_one_paper_at_two_addresses_takes_one_place():
    copies = [
        paper(address, "Coffee and heart disease: risk")
        for address in ("arxiv.org/abs/2401.1v2", "doi.org/10.48550/arxiv.2401.1")
    ]
    second = paper("p1.org/a", "Coffee, risk and the heart")
    assert set(kept(*PAGES, *copies, second)) == {*BEST[:3], "arxiv.org", "p1.org"}


def test_an_encyclopedia_does_not_take_the_place_of_a_paper():
    english = "coffee heart disease"
    opened = Open(
        {
            "wikipedia_en": [
                hit(f"https://en.wikipedia.org/{i}", f"{english} {i}") for i in range(2)
            ],
            "arxiv": [hit("https://arxiv.org/abs/1", "Disease of the heart, coffee")],
        }
    )
    search = build(
        Engines(yandex=official(6)),
        opened,
        Topic("science", "x", english, studies=True),
    )
    assert "arxiv.org" in [host_of(row.url) for row in run(search).hits]


def test_only_a_question_about_studies_keeps_places_for_papers():
    papers = [
        hit(f"https://pubmed.ncbi.nlm.nih.gov/{i}", f"dengue child {i}")
        for i in range(3)
    ]
    for name, studies in product(("science", "health"), (True, False)):
        opened = Open({"pubmed": papers})
        engines = Engines(yandex=official(6))
        batch = run(
            build(engines, opened, Topic(name, "sốt", "dengue child", studies=studies))
        )
        hosts = [host_of(row.url) for row in batch.hits]
        assert hosts.count("pubmed.ncbi.nlm.nih.gov") == 3 * studies
        assert hosts[0].endswith("gov.vn")
        papers_told = [row.role == "study" for row in batch.hits]
        assert papers_told == [studies and "ncbi" in host for host in hosts]


def test_a_question_about_studies_asks_the_paper_sites_whatever_its_topic():
    opened = Open({"openalex": [hit("https://doi.org/1", "homework and grades")]})
    topic = Topic("other", "bài tập", "homework grades", studies=True)
    batch = run(build(Engines(yandex=official(1)), opened, topic))
    assert [name for name, _ in opened.asked] == ["pubmed", "arxiv", "openalex"]
    assert [row.role for row in batch.hits if "doi" in row.url] == ["study"]
    science = Topic("science", "bài tập", "homework grades", studies=True)
    run(build(Engines(), again := Open({"openalex": []}), science))
    assert [name for name, _ in again.asked].count("pubmed") == 1


def test_law_keeps_places_for_the_law_and_tells_what_each_source_is():
    pages = [Found(hit(f"https://tin{i}.vn/a", QUERY, QUERY), QUERY) for i in range(6)]
    # A law page answers in its text; a page about another decree gets no kept place.
    law = [
        Found(hit(f"https://{site}/a", "Nghị định 168", QUERY), QUERY)
        for site in ("congan.gov.vn", "luatvietnam.vn", "thuvienphapluat.vn")
    ]
    off = Found(hit("https://moet.gov.vn/a", "Tuyển sinh", "lớp 10"), QUERY)
    names = [
        host_of(item.hit.url)
        for item in ranked([*pages, off, *law], TRUST, {}, TODAY, False, 5, "law", 3)
    ]
    assert {"congan.gov.vn", "luatvietnam.vn", "thuvienphapluat.vn"} < set(names)
    assert "moet.gov.vn" not in names and len(names) == 5

    rows = [hit(f"https://{site}/a") for site in ("vnexpress.net", "tin1.vn")]
    rows += [item.hit for item in law[:2]]
    batch = run(build(Engines(gov=rows), topic=Topic("law", QUERY)))
    roles = {host_of(row.url): row.role for row in batch.hits}
    assert roles == {
        "vnexpress.net": "press",
        "tin1.vn": "other",
        "congan.gov.vn": "official",
        "luatvietnam.vn": "law",
    }


def test_the_newer_of_two_law_pages_comes_first():
    rows = [
        hit(f"https://{site}/{year}", QUERY, f"Ngày 1/2/{year}")
        for site, year in (("luatvietnam.vn", 2022), ("hieuluat.vn", 2026))
    ]
    search = build(Engines(law=rows), topic=Topic("law", QUERY))
    search.read_day = lambda row: date(int(row.url[-4:]), 2, 1)
    assert [host_of(row.url) for row in run(search).hits] == [
        "hieuluat.vn",
        "luatvietnam.vn",
    ]


def test_other_questions_say_nothing_of_the_kind_of_source():
    batch = run(build(Engines(yandex=official(3)), topic=Topic("other", QUERY)))
    assert [row.role for row in batch.hits] == ["", "", ""]


def test_recency_counts_only_for_questions_about_now():
    old = Found(hit("https://vnexpress.net/a"), QUERY, date(2019, 1, 1))
    new = Found(hit("https://site-nho.vn/a"), QUERY, date(2026, 12, 28))
    assert order(old, new)[0] == "vnexpress.net"
    assert order(old, new, fresh=FRESH)[0] == "site-nho.vn"


def test_same_address_once():
    page = Found(hit("https://vtv.vn/a"), QUERY)
    again = Found(hit("https://vtv.vn/a/#x"), QUERY)
    assert order(page, again) == ["vtv.vn"]


def test_phone_and_www_addresses_are_the_same_site():
    addresses = ("www.vtv.vn/a", "vtv.vn/a", "m.vtv.vn/a", "vtv.vn/b", "m.vtv.vn/c")
    rows = [Found(hit(f"https://{address}"), QUERY) for address in addresses]
    assert order(*rows) == ["vtv.vn", "vtv.vn"]
    chosen = ranked(rows, TRUST, {}, TODAY, False, 5)
    assert [item.hit.url[-1] for item in chosen] == ["a", "b"]
    assert host_of("https://m.vn/a") == "m.vn"
    search = build(Engines())
    same = [*rows[:3], Found(hit("https://tuoitre.vn/a"), QUERY)]
    assert not search.enough(same, dict.fromkeys(("vtv.vn", "tuoitre.vn")))


def test_words_without_accents_match_accented_pages():
    page = hit("https://vtv.vn/a", "Mức phạt nồng độ cồn")
    assert on_topic(Found(page, "muc phat nong do con")) == 1
    # Accents that were typed count: "cồn" is not "con".
    assert on_topic(Found(hit("https://vtv.vn/a", "con", "con"), "cồn")) == 0


def test_trust_lists_and_web_graph():
    assert site_trust("hatinh.gov.vn", TRUST, None) == 1
    assert site_trust("notgov.vn", TRUST, None) < 0.2
    sites, _ = read_sources()
    assert site_trust("benhvienk.vn", sites, None) > site_trust("a.vn", sites, 1)
    # A forum below a trusted site is its members' word, and Threads has two addresses.
    assert site_trust("danluat.thuvienphapluat.vn", sites, 1) < 0.2
    assert site_trust("connect.mayoclinic.org", sites, 1) < 0.2
    assert site_trust("www.threads.com", sites, 59) < 0.1
    assert site_trust("ai-do.wordpress.com", TRUST, 5) < 0.2
    assert rank_trust(1) == 0.7 and rank_trust(10**9) == 0.2


def test_ranks_table(tmp_path):
    path = tmp_path / "ranks.sqlite"
    with sqlite3.connect(path) as store:
        store.execute(
            "CREATE TABLE ranks (domain TEXT PRIMARY KEY, centrality, pagerank)"
        )
        store.execute("INSERT INTO ranks VALUES ('vnexpress.net', 1, 42)")
    ranks = SiteRanks(path)
    assert ranks.position("sohoa.vnexpress.net") == 42
    assert ranks.position("la.vn") is None
    with sqlite3.connect(path) as store:
        store.executemany(
            "INSERT INTO ranks VALUES (?, 1, 5)", [("co.uk",), ("com.vn",)]
        )
    assert ranks.position("la.co.uk") is None and ranks.position("la.com.vn") is None
    path.write_bytes(b"junk" * 2000)
    assert SiteRanks(path).position("vnexpress.net") is None
    assert SiteRanks(tmp_path / "none").position("vnexpress.net") is None


def served(body, status=200, seen=None):
    """Open sources whose every request gets one answer."""

    def answer(request):
        if seen is not None:
            seen.append(request)
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return httpx.Response(status, stream=httpx.ByteStream(content))

    return OpenSources({}, transport=httpx.MockTransport(answer))


def test_wikipedia_needs_the_contact_line(monkeypatch):
    page = {
        "title": "Lỗ đen", "index": 1, "extract": "Vùng không thời gian",
        "canonicalurl": "https://vi.wikipedia.org/wiki/L%E1%BB%97_%C4%91en",
    }  # fmt: skip
    seen = []
    source = served({"query": {"pages": [page]}}, seen=seen)
    for bad in ("", "a b", "xxxxx\r\ny: z"):
        monkeypatch.setenv(CONTACT, bad)
        with pytest.raises(SourceError, match="contact_missing"):
            asyncio.run(source.site("wikipedia_vi", "lỗ đen"))
    assert seen == []
    monkeypatch.setenv(CONTACT, "https://example.org/bot")
    assert asyncio.run(source.site("wikipedia_vi", "lỗ đen"))[0].hit.title == "Lỗ đen"
    assert seen[0].headers["user-agent"].endswith("(https://example.org/bot)")


def test_contact_goes_to_wikipedia_only(monkeypatch):
    monkeypatch.setenv(CONTACT, "https://example.org/bot")
    seen = []
    assert asyncio.run(served([], seen=seen).site("openstreetmap", "x")) == []
    assert "example.org" not in seen[0].headers["user-agent"]


@pytest.mark.parametrize(
    "name, body, url, day",
    [
        (
            "openalex",
            {"results": [{"id": "https://openalex.org/W1", "doi": None, "title": "T", "publication_date": None, "abstract_inverted_index": {"b": [1], "A": [0]}}]},
            "https://openalex.org/W1",
            None,
        ),
        (
            "arxiv",
            b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/1</id><title>T</title><summary>A b</summary><published>2026-01-02T00:00:00Z</published></entry></feed>',
            "https://arxiv.org/abs/1",
            date(2026, 1, 2),
        ),
        (
            "stackoverflow",
            {"items": [{"title": "T", "link": "https://stackoverflow.com/q/1", "body": "<p>A b</p>", "is_answered": True, "last_activity_date": 0}, {"is_answered": False}]},
            "https://stackoverflow.com/q/1",
            date(1970, 1, 1),
        ),
        (
            "openstreetmap",
            [{"display_name": "A b", "name": "T", "lat": "1", "lon": "2", "osm_type": "way", "osm_id": 3, "extratags": None}],
            "https://www.openstreetmap.org/way/3",
            None,
        ),
    ],
)  # fmt: skip
def test_readers(name, body, url, day):
    (item,) = asyncio.run(served(body).site(name, "a"))
    assert (item.hit.title, item.hit.url, item.day) == ("T", url, day)
    assert item.hit.snippet.startswith("A b")


def test_pubmed_searches_then_reads_the_papers():
    paper = (
        b"<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>9</PMID><Article>"
        b"<ArticleTitle>Dengue <i>in</i> children</ArticleTitle><Abstract>"
        b"<AbstractText>Fever</AbstractText><AbstractText>and rash</AbstractText></Abstract>"
        b"<PublicationTypeList><PublicationType>Journal Article</PublicationType>"
        b"<PublicationType>Meta-Analysis</PublicationType></PublicationTypeList>"
        b"</Article></MedlineCitation><PubmedData><History>"
        b'<PubMedPubDate PubStatus="pubmed"><Year>2024</Year><Month>5</Month><Day>2</Day>'
        b"</PubMedPubDate></History></PubmedData></PubmedArticle></PubmedArticleSet>"
    )
    numbers, seen = ["9", "x&retmax=1"], []

    def answer(request):
        seen.append(str(request.url))
        if "esearch" in seen[-1]:
            found = json.dumps({"esearchresult": {"idlist": numbers}}).encode()
            return httpx.Response(200, stream=httpx.ByteStream(found))
        return httpx.Response(200, stream=httpx.ByteStream(paper))

    source = OpenSources({}, transport=httpx.MockTransport(answer))
    (item,) = asyncio.run(source.site("pubmed", "dengue"))
    assert item.hit == SearchHit(
        "Dengue in children", "https://pubmed.ncbi.nlm.nih.gov/9/", "Fever and rash"
    )
    assert item.day == date(2024, 5, 2) and "id=9&" in seen[1]
    assert item.review is True
    numbers.clear()
    assert asyncio.run(source.site("pubmed", "dengue")) == []


def test_the_page_that_answers_passes_an_official_page_about_something_else():
    asked = "mức phạt nồng độ cồn xe máy"
    decree = hit("https://so.gov.vn/a", "6 điểm mới luật giao thông", asked)
    answer = hit(
        "https://luat-nho.vn/a", "Nồng độ cồn xe máy phạt bao nhiêu 2026", asked
    )
    assert order(Found(decree, asked), Found(answer, asked))[0] == "luat-nho.vn"


def test_a_redirect_is_not_followed():
    seen = []

    def answer(request):
        seen.append(request.url.host)
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": "https://other.test/"})
        return httpx.Response(200, stream=httpx.ByteStream(b"[]"))

    source = OpenSources({}, transport=httpx.MockTransport(answer))
    with pytest.raises(SourceError, match="source_status_302"):
        asyncio.run(source.site("openstreetmap", "x"))
    assert seen == ["nominatim.openstreetmap.org"]


def test_entities_and_other_encodings_are_refused():
    bomb = '<!DOCTYPE r [<!ENTITY a "b">]><rss><item/></rss>'
    with pytest.raises(SourceError, match="source_feed_refused"):
        asyncio.run(served(bomb.encode()).feed("https://feed.test/", "x"))
    with pytest.raises(SourceError, match="source_feed_invalid"):
        asyncio.run(served(bomb.encode("utf-16")).feed("https://feed.test/", "x"))


def packed(body, encoding):
    """Open sources whose answer is sent with this content encoding."""

    def answer(request):
        return httpx.Response(
            200,
            headers={"Content-Encoding": encoding},
            stream=httpx.ByteStream(body),
        )

    return OpenSources({}, transport=httpx.MockTransport(answer))


def test_a_body_is_unpacked_once_and_within_the_limit(monkeypatch):
    assert (
        asyncio.run(packed(gzip.compress(b"[]"), "gzip").site("openstreetmap", "x"))
        == []
    )
    monkeypatch.setattr(open_sources, "MAX_BYTES", 1000)
    zeros = gzip.compress(bytes(100_000))
    for body, encoding, code in (
        (zeros, "gzip", "too_large"),
        (gzip.compress(zeros), "gzip, gzip", "encoding_refused"),
        (zeros, "br", "encoding_refused"),
        (b"[]", "gzip", "encoding_refused"),
        (zeros[:-9], "gzip", "too_large"),
        (gzip.compress(b"[]")[:-4], "gzip", "cut_short"),
        (bytes(1001), "identity", "too_large"),
    ):
        with pytest.raises(SourceError, match=code):
            asyncio.run(packed(body, encoding).site("openstreetmap", "x"))


def test_text_keeps_its_numbers_and_hostile_text_is_quick():
    text = "Mortality fell (P<0.05) but not above >65 years"
    assert open_sources.text_of(text) == text
    assert open_sources.text_of("<h4>A</h4><!-- x --> b<br/>c") == "A b c"
    start = time.monotonic()
    for hostile in ("<", "<a", "&", "<!-"):
        open_sources.text_of(hostile * 200_000)
    assert time.monotonic() - start < 1


def test_waiting_for_a_turn_is_not_a_failure():
    now = [0.0]
    source = served(b'<feed xmlns="http://www.w3.org/2005/Atom"/>')
    source.clock = lambda: now[0]
    search = build(Engines(), source)
    asyncio.run(source.site("arxiv", "a"))
    now[0] = 0.5
    call = search.site("arxiv", "a", "a", True)
    assert asyncio.run(search.ask("arxiv", call, 1, 1)) is None
    assert search.resting == {}
    now[0] = 3.5
    assert asyncio.run(search.ask("arxiv", call, 1, 1)) == []
    assert source.waits["arxiv"] == 0


def test_the_question_is_never_in_the_log(caplog):
    caplog.set_level(logging.INFO)
    engines = Engines(yandex=official(1))
    opened = served([])
    asyncio.run(opened.site("openstreetmap", "bimat"))
    run(build(engines, opened, Topic("place", "bimat")))
    assert "search_sources_completed" in caplog.text
    assert "bimat" not in caplog.text and QUERY not in caplog.text


def test_feed_is_kept_ten_minutes_and_bad_links_are_dropped():
    now, seen = [0.0], []
    body = (
        "<rss><channel>"
        "<item><title>Thưởng Tết 2027</title><link>https://vtv.vn/a</link>"
        "<description>&lt;b&gt;Mức&lt;/b&gt; thưởng</description>"
        "<pubDate>12/29/2026 2:47:00\u202fPM</pubDate></item>"
        "<item><title>Thưởng Tết</title><link>javascript:x</link></item>"
        "<item><title>Giá vàng</title><link>https://vtv.vn/b</link></item>"
        "</channel></rss>"
    ).encode()
    source = served(body, seen=seen)
    source.clock = lambda: now[0]
    (item,) = asyncio.run(source.feed("https://feed.test/", "thưởng tết"))
    assert asyncio.run(source.feed("https://feed.test/", "du lịch tết")) == []
    assert (item.day, item.hit.snippet) == (TODAY, "Mức thưởng")
    asyncio.run(source.feed("https://feed.test/", "tết"))
    assert len(seen) == 1
    now[0] = 601
    asyncio.run(source.feed("https://feed.test/", "tết"))
    assert len(seen) == 2


def test_dates_of_the_feeds():
    for text in ("Tue, 29 Dec 26 15:56:00 +0700", "Tue, 29 Dec 2026 15:12:00 +07"):
        assert day_of(text) == TODAY
    assert day_of("hôm qua") is None and day_of(None) is None


def test_core_reads_the_topic():
    class Core:
        async def plan(self, messages, *, schema):
            assert schema is SCHEMA and "lỗ đen" in messages[0]["content"]
            answer = dict(
                topic="general",
                subject=" lỗ  đen ",
                english="black hole",
                fresh=False,
                studies=True,
            )
            return json.dumps(answer), None

    topic = asyncio.run(TopicReader(Core())("lỗ đen"))
    assert topic == Topic("general", "lỗ đen", "black hole", False, True)


@pytest.mark.parametrize(
    ("needed", "topic", "studies"),
    [("", "general", False), ("law", "law", False), ("studies", "general", True)],
)
def test_the_kind_of_the_message_outweighs_the_search_words(needed, topic, studies):
    class Core:
        async def plan(self, messages, schema, **limits):
            answer = dict(
                topic="general", subject="x", english="x", fresh=False, studies=False
            )
            if "studied" in schema["required"]:
                answer |= dict(studied="car seats", outcome="injury")
            assert set(answer) == set(schema["required"])
            return json.dumps(answer), None

    read_topic = asyncio.run(TopicReader(Core())("ghế trẻ em", needed))
    assert (read_topic.name, read_topic.studies) == (topic, studies)
    # Papers are asked for by the thing studied and its outcome, with no other word.
    assert read_topic.english == ("car seats injury" if studies else "x")


def test_the_kind_of_the_message_counts_for_the_first_search_only():
    """A turn may ask for a wage rule and then for the price of gold."""

    async def turn(*searches):
        NEEDED.set([("law", "lương tối thiểu 2022")])
        # Each tool runs in a task of its own, with a copy of the context.
        return [await asyncio.create_task(one(words)) for words in searches]

    async def one(words):
        return take_need(words)

    # The host puts this year in the place of an old one.
    wage = "lương tối thiểu 2026"
    assert asyncio.run(turn(wage, wage)) == ["law", ""]
    split = unicodedata.normalize("NFD", wage)
    assert asyncio.run(turn(split)) == ["law"]
    # The host's search never came here: the next one is the model's own.
    assert asyncio.run(turn("giá vàng", wage)) == ["", ""]


@pytest.mark.parametrize("needed", ["law", "studies"])
def test_the_kind_of_the_message_is_kept_when_core_is_late(needed):
    search = build(Engines(gov=official(3)))

    async def late(query, needed):
        raise TimeoutError

    search.read_topic, search.take_need = late, lambda query: needed
    topic = asyncio.run(search.topic(QUERY))
    assert (topic.name == "law", topic.studies) == (
        needed == "law",
        needed == "studies",
    )


def test_a_page_that_is_no_paper_is_no_source_of_what_studies_found():
    rows = (
        hit("https://vinmec.com/a"),
        hit("https://a.gov.vn/b"),
        hit("https://vnexpress.net/c"),
    )
    batch = run(build(Engines(yandex=rows), topic=Topic("health", QUERY, studies=True)))
    assert {host_of(h.url): h.role for h in batch.hits} == {
        "vinmec.com": "other",
        "a.gov.vn": "other",
        "vnexpress.net": "press",
    }


def test_an_engine_row_does_not_hide_that_the_address_is_a_paper():
    url = "https://pubmed.ncbi.nlm.nih.gov/1/"
    paper = Found(hit(url), QUERY, foreign=True, paper=True)
    chosen = ranked([Found(hit(url), QUERY), paper], {}, {}, TODAY, 0, 5, "studies", 3)
    assert chosen == [paper]


@pytest.mark.parametrize(
    ("query", "year"),
    [
        ("lương tối thiểu vùng năm 2022", 2022),
        ("luật đất đai năm 1993", 1993),
        ("lương hưu từ 1/7/2022", 2022),
        ("nghỉ hưu của người sinh năm 1966", 1966),
        ("mức phạt pháp luật về lao động năm 2022", 2022),
        ("lương tối thiểu vùng năm 2026", None),
        ("lương tối thiểu vùng", None),
        ("thuế đất ở 2000m2", None),
        # The name of a law or a decree is not the year asked about.
        ("nghỉ phép theo Bộ luật Lao động 2019", None),
        ("nghị định 100/2019 nồng độ cồn", None),
        ("mức phạt nghị định 168 năm 2024 vượt đèn đỏ", None),
        ("quyết định số 595 năm 2017 đóng bhxh", None),
        ("mức phạt theo 100/2019/NĐ-CP", None),
    ],
)
def test_the_past_year_a_question_names(query, year):
    assert past_year(query, TODAY) == year


@pytest.mark.parametrize(
    ("answer", "words", "as_of"),
    [
        (True, "lương năm 2022", date(2022, 12, 31)),
        (False, "lương năm 2022 2026", None),
        (TimeoutError(), "lương năm 2022 2026", None),
        (None, "lương năm 2022 2026", None),
    ],
    ids=["that-year", "today", "core-is-late", "no-core"],
)
def test_the_rule_of_a_past_year_is_wanted_only_when_core_says_so(answer, words, as_of):
    """Otherwise the newest pages are asked for: a birth year is not the year of the rule."""
    asked, query = [], "lương năm 2022"

    class Noting:
        async def ask(self, words, engine, *, topic, limit):
            asked.append(words)
            return [hit("https://a.gov.vn/x", query)] if "site:gov.vn" in words else []

    async def wants(text, year):
        assert (text, year) == (query, 2022)
        if isinstance(answer, Exception):
            raise answer
        return answer

    search = build(Noting(), topic=Topic("law", query))
    search.wants_year = None if answer is None else wants
    batch = asyncio.run(search.search(query=query, max_results=5))
    assert [row.as_of for row in batch.hits] == [as_of]
    assert all(one.startswith(words) for one in asked)
    assert ("2026" in asked[0]) is (as_of is None)


def test_the_two_questions_to_core_share_one_limit(monkeypatch):
    monkeypatch.setattr(source_search, "TOPIC_SECONDS", 0.05)
    query, asked = "lương năm 2022", []

    async def slow(*_):
        asked.append(1)
        await asyncio.sleep(5)

    search = build(Engines())
    search.read_topic = search.wants_year = slow
    search.take_need = lambda _: "law"
    search.stages = lambda *_: ()
    begun = time.monotonic()
    with pytest.raises(SourceError):
        asyncio.run(search.search(query=query, max_results=5))
    assert time.monotonic() - begun < 1 and len(asked) <= 2


@pytest.mark.parametrize(
    ("query", "added"),
    [
        ("mức phạt vượt đèn đỏ", True),
        ("nồng độ cồn theo nghị định 100/2019", True),
        ("nghỉ phép Bộ luật Lao động 2019", True),
        ("nghỉ tết năm 2027", False),
        ("lương tối thiểu 2026", False),
    ],
)
def test_this_year_is_added_unless_the_question_names_it(query, added):
    search = build(Engines())
    steps = search.stages(Topic("law", query), query)
    asked = []
    search.engine = lambda name, words, *_: asked.append(words)
    for _ in steps:
        pass
    assert asked and all((f"{query} 2026" in words) is added for words in asked)


@pytest.mark.parametrize("kind", ["rule", "event", "name"])
def test_core_tells_what_a_past_year_is_the_year_of(kind):
    class Core:
        async def plan(self, messages, *, schema):
            assert kind in schema["properties"]["year_of"]["enum"]
            text = messages[0]["content"]
            assert "1966" in text and "{year}" not in text
            return json.dumps({"year_of": kind}), None

    wanted = asyncio.run(YearReader(Core())("người sinh năm 1966", 1966))
    assert wanted is (kind == "rule")


@pytest.mark.parametrize(
    ("title", "day"),
    [
        ("Theo Bộ luật Dân sự 2015 là 30 năm", None),
        ("Luật số 45/2019/QH14 quy định", None),
        ("Bộ luật Lao động 2019, áp dụng năm 2025", date(2025, 12, 31)),
        ("Mức phạt năm 2022", date(2022, 12, 31)),
        ("Nghị định 144/2021/NĐ-CP", date(2021, 12, 31)),
        ("Phí gửi xe 2000 đồng", None),
        ("Nam sinh năm 1966 nghỉ hưu vào năm 2028", None),
        ("Gọi tổng đài 1900 6192 để hỏi mức phạt", None),
    ],
)
def test_the_name_of_a_law_is_not_the_age_of_a_page(title, day):
    assert rule_day(Found(hit("https://moj.gov.vn/x", title), QUERY), TODAY) == day


def test_a_systematic_review_comes_first_whatever_library_it_is_kept_from():
    def paper(url, title, review=False):
        return Found(
            hit(url, title),
            "blue light glasses eye strain",
            foreign=True,
            paper=True,
            review=review,
        )

    title = "Blue-light filtering glasses for eye health: many trials"
    single = [
        paper(f"https://doi.org/{i}", f"Blue light glasses eye strain, trial {i}")
        for i in range(4)
    ]
    rows = [
        *single,
        paper("https://doi.org/review", title),
        paper("https://pubmed.ncbi.nlm.nih.gov/9/", title, True),
    ]
    chosen = ranked(rows, {}, {}, TODAY, 0, 5, "studies", 3)
    assert chosen[0].hit.title == title
    assert sum(item.hit.title == title for item in chosen) == 1


def test_attach_only_touches_the_search_by_topic():
    class Holder:
        pass

    attach(None, "core")
    for provider in (object(), build(Engines())):
        service = Holder()
        service.pipeline = Holder()
        service.pipeline.provider = provider
        attach(service, "core")
    assert provider.read_topic.inference == "core"
    assert provider.take_need is take_need
    assert provider.wants_year.inference == "core"
    assert provider.read_day(hit("https://a.vn/x", "Giá vàng 28/12/2026")) == date(
        2026, 12, 28
    )


def test_every_feed_topic_and_site_is_known():
    trust, feeds = read_sources()
    assert set(feeds) <= set(ROUTES)
    assert {site for route in ROUTES.values() for site, _ in route} <= set(
        open_sources.SITES
    )
    for address in (url for urls in feeds.values() for url in urls):
        assert host_of(address) in trust["press"] + trust["reference"]
    # A name that is misspelt or listed twice would silently count for nothing.
    assert set(trust) == set(TRUST_WORTH)
    names = [name for group in trust.values() for name in group]
    assert len(names) == len(set(names))


@pytest.mark.parametrize(
    ("title", "day", "speaks_for"),
    [
        ("Từ 01/01/2027, lương tối thiểu vùng tăng", None, TODAY),
        (f"Mức phạt mới nhất năm {TODAY.year}", date(2020, 5, 1), TODAY),
        ("Nghị định 144/2021/NĐ-CP về xử phạt", None, date(2021, 12, 31)),
        ("Phạt 2.020.000 đồng", None, None),
        ("Không ghi năm nào", date(2024, 3, 1), date(2024, 3, 1)),
        ("Kế hoạch đến năm 2045", None, None),
    ],
)
def test_a_page_about_a_rule_speaks_for_the_newest_year_it_names(
    title, day, speaks_for
):
    page = Found(hit("https://luatvietnam.vn/a", title), QUERY, day)
    assert rule_day(page, TODAY) == speaks_for


def test_an_article_on_a_replaced_decree_comes_after_the_new_one():
    question = "mức phạt không đăng ký tạm trú"
    old = hit(
        "https://thuvienphapluat.vn/a", "Mức phạt không đăng ký tạm trú", "144/2021"
    )
    new = hit("https://bao-nho.vn/a", "Mức phạt không đăng ký tạm trú", str(TODAY.year))
    rows = [
        Found(page, question, rule_day(Found(page, question), TODAY))
        for page in (old, new)
    ]
    assert order(*rows, fresh=RULE_FRESH)[0] == "bao-nho.vn"


def test_no_place_is_kept_for_a_law_page_on_an_old_rule():
    question = "mức phạt không đăng ký tạm trú"
    others = [Found(hit(f"https://bao{i}.vn/a", question), question) for i in range(6)]
    old, new = (
        Found(
            hit(f"https://thuvienphapluat.vn/{day}", "Đăng ký tạm trú"), question, day
        )
        for day in (date(2021, 12, 31), TODAY)
    )
    chosen = ranked([*others, old, new], TRUST, {}, TODAY, RULE_FRESH, 5, "law", 3)
    assert new in chosen
    assert old not in chosen
