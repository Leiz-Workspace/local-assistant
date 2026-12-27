"""ADR-233: an agent's search opens pages, keeps its query current and combines with calc."""

import asyncio
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from test_chat_tools import FakeFetcher, page, run, search_service, tools_for

from apps.harness import search_pages
from src.application.services.agent_loop import next_catalog_o3, with_unsearched
from src.application.services.fetch_provenance import nearest_target

TODAY = date(2026, 12, 27)
LONG = "Giá vàng SJC bán ra 135,3 triệu đồng một lượng. " * 20


def hit(url="https://a.vn/x", title="Tin", snippet="Giá vàng"):
    return SimpleNamespace(url=url, title=title, snippet=snippet)


@pytest.mark.parametrize(
    "query, words, kept",
    [
        ("Python mới nhất 2024", "Phiên bản Python mới nhất?", "Python mới nhất 2026"),
        ("Python 2024", "Python năm 2024 mới nhất có gì?", "Python 2024"),
        ("SEA Games 2021", "Ai vô địch SEA Games 31?", "SEA Games 2021"),
        ("lịch thi 2027 mới nhất", "lịch thi mới nhất", "lịch thi 2027 mới nhất"),
        ("giá vàng 25/12/2026", "giá vàng hôm nay", "giá vàng 25/12/2026"),
    ],
)
def test_a_question_about_now_is_not_searched_with_an_old_year(query, words, kept):
    assert search_pages.current_query(query, words, TODAY) == kept


def test_hits_that_show_this_year_are_tried_first_and_closed_sites_never():
    hits = [
        hit(title="Giá vàng 27/12"),
        hit("https://www.youtube.com/watch?v=1", "2026"),
        hit("https://a.vn/b.pdf", "2026"),
        hit(title="Giá vàng 26/12/2026"),
    ]
    assert search_pages.order(hits, TODAY) == [3, 0]


@pytest.mark.asyncio
async def test_two_pages_are_opened_and_marked_with_their_source():
    fetcher = FakeFetcher(page(LONG))
    blocks = await search_pages.opened_pages(fetcher, [hit()] * 3, "giá vàng", TODAY)
    assert len(blocks) == 2 == len(fetcher.urls)
    assert list(blocks) == [0, 1] and "135,3 triệu" in blocks[0]
    assert all(len(b.encode()) <= search_pages.PAGE_BYTES for b in blocks.values())


@pytest.mark.parametrize(
    "source, label",
    [
        (hit(snippet="Giá trần ngày 27/12"), "không rõ ngày, có thể đã cũ"),
        (
            hit("https://a.vn/ong-a-188251113161942265.chn"),
            "ngày 13/11/2025, đã cũ 13 tháng",
        ),
        (hit("https://a.vn/2026/11/gia"), "ngày 1/11/2026"),
        (hit(snippet="lúc 15:45 26/12/2026, dự báo 2/2/2027"), "ngày 26/12/2026"),
    ],
)
def test_a_source_says_how_recent_it_is(source, label):
    assert search_pages.age_label(source, "", TODAY) == label


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fetcher", [FakeFetcher(error=ValueError()), FakeFetcher(page("ngắn"))]
)
async def test_pages_that_fail_or_are_empty_are_left_out(fetcher):
    assert await search_pages.opened_pages(fetcher, [hit()], "q", TODAY) == {}


@pytest.mark.asyncio
async def test_a_slow_page_ends_with_the_time_left_and_a_cancel_goes_through():
    fetcher = FakeFetcher(page(LONG), block=asyncio.Event())
    blocks = await search_pages.opened_pages(fetcher, [hit()], "q", TODAY, left=0.01)
    assert blocks == {}
    task = asyncio.create_task(search_pages.opened_pages(fetcher, [hit()], "q", TODAY))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", [True, False])
async def test_only_the_agents_search_opens_pages(agent):
    fetcher = FakeFetcher(page(LONG))
    clock = lambda: datetime(2026, 12, 27)  # noqa: E731
    tools = tools_for(search=search_service(), fetcher=fetcher, clock=clock)
    token = search_pages.OPEN_PAGES.set(agent)
    try:
        outcome = await run(tools, "search", "giá vàng")
    finally:
        search_pages.OPEN_PAGES.reset(token)
    text = outcome.evidence.decode()
    assert outcome.state == "done" and bool(fetcher.urls) is agent
    assert ("Hôm nay là 27/12/2026" in text) is agent
    assert ("Nội dung trang [S1] đã mở" in text) is agent


CATALOG = tuple(
    dict(name=name, effect=effect)
    for name, effect in {
        "web.search": "R",
        "web.fetch": "R",
        "calc": "R",
        "time.now": "R",
        "file.grep": "R",
        "doc.create_docx": "A",
    }.items()
)


def offered(*tools, private=False):
    history = [dict(tool=tool, state="completed") for tool in tools]
    return {item["name"] for item in next_catalog_o3(CATALOG, history, private=private)}


def test_web_calc_and_clock_stay_together_within_their_counts():
    web = {"web.search", "web.fetch", "calc", "time.now"}
    assert offered("web.search") == web | {"doc.create_docx"}
    assert offered("time.now") == (web - {"time.now"}) | {"doc.create_docx"}
    assert "web.search" not in offered(*["web.search"] * 3)
    assert "file.grep" not in offered("web.search")


def test_no_new_web_query_after_private_data():
    assert "web.search" not in offered("file.grep", "web.fetch")
    assert "web.search" not in offered("web.search", private=True)
    assert "calc" in offered("web.search", private=True)


def test_an_answer_says_when_the_web_never_answered():
    failed, done = (dict(tool="web.search", state=s) for s in ("failed", "completed"))
    assert "không thành công" in with_unsearched("Python 3.14.", [failed])
    assert with_unsearched("Python 3.14.", [failed, done]) == "Python 3.14."
    assert with_unsearched("Chào bạn.", [dict(tool="calc", state="failed")]) == (
        "Chào bạn."
    )
    assert with_unsearched("", [failed]) == ""


PAGE_URL = (
    "https://vietnamnet.vn/gia-xang-giam-gan-550-dong-lit-e5-duoi-18000-dong-c52.html"
)


@pytest.mark.parametrize(
    "asked, found",
    [
        (PAGE_URL.replace("e5-duoi", "e5-xuong-duoi"), PAGE_URL),
        (PAGE_URL, None),
        (PAGE_URL.replace("vietnamnet.vn", "vietnamnet.com"), None),
        ("https://vietnamnet.vn/tin-khac.html", None),
        ("not a url", None),
    ],
)
def test_a_mistyped_address_is_the_result_it_nearly_is(asked, found):
    trusted = {PAGE_URL, "https://a.vn/x"}
    assert nearest_target(asked, trusted) == found


def test_two_equally_near_results_are_not_guessed_between():
    trusted = {
        "https://a.vn/gia-vang-ngay-26.html",
        "https://a.vn/gia-vang-ngay-27.html",
    }
    assert nearest_target("https://a.vn/gia-vang-ngay-25.html", trusted) is None


def test_a_page_that_only_writes_a_month_is_dated_by_it():
    old = page(
        "Comex giao tháng 2/2023 tăng 4,7 USD một ounce.", title="Giá vàng 27/12"
    )
    assert "ngày 1/2/2023, đã cũ" in search_pages.page_age(old, TODAY)


@pytest.mark.asyncio
async def test_the_agents_fetched_page_says_how_old_it_is():
    clock = lambda: datetime(2026, 12, 27)  # noqa: E731
    tools = tools_for(fetcher=FakeFetcher(page("Tin ngày 26/12/2022.")), clock=clock)
    token = search_pages.OPEN_PAGES.set(True)
    try:
        outcome = await run(tools, "fetch", "https://a.vn/x")
    finally:
        search_pages.OPEN_PAGES.reset(token)
    assert (
        "Ngày của trang: ngày 26/12/2022, đã cũ 48 tháng" in outcome.evidence.decode()
    )
