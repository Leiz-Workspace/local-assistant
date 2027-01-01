"""Open the best pages of an agent's web search, so its answer rests on pages (ADR-233).

Measured 2026-12-27: after a search the model never opened a page (0 of 5 turns). It took the
gold price of another year from a snippet that named only "27/12" and called it today's.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from contextvars import ContextVar
from datetime import date

from apps.harness.gpu_turn import moving
from src.application.services.fetch_provenance import page_excerpt, request_terms
from src.application.services.file_claim_guard import fold
from src.application.services.source_ranking import (
    LAW,
    OFFICIAL,
    OTHER,
    PRESS,
    RULE_DAYS,
    STUDY,
    host_of,
    title_year,
)

LOGGER = logging.getLogger(__name__)
# Set by the tool registry for the agent's searches; an explicit /search stays snippets only.
OPEN_PAGES: ContextVar[bool] = ContextVar("open_search_pages", default=False)
PAGES, TRIES = 2, 4
ROLE_LABELS = {
    STUDY: "bài nghiên cứu",
    OFFICIAL: "cơ quan nhà nước",
    LAW: "trang luật",
    PRESS: "báo",
    OTHER: "trang khác",
}
STUDY_RULE = (
    "Người hỏi muốn biết các nghiên cứu nói gì. Trả lời trước hết bằng nguồn ghi “bài nghiên "
    "cứu” ({marks}): nêu nghiên cứu về ai hay về gì, thấy gì, và trích mã nguồn đó. Báo và trang "
    "khác chỉ để bổ sung."
)
LAW_RULE = (
    "Đây là câu hỏi về luật. Mức phạt, điều kiện, thời hạn và số văn bản lấy từ nguồn ghi “cơ "
    "quan nhà nước” hoặc “trang luật” ({marks}) và trích mã nguồn đó. Hai nguồn nêu hai "
    "mức hay hai nghị định thì lấy nguồn mới hơn; không lấy số từ nguồn đã cũ quá 24 tháng khi "
    "có nguồn mới hơn. Điều chỉ có ở báo hay trang khác thì nói rõ là nên kiểm tra lại. Câu cần "
    "tính thì tính xong rồi mới kết luận."
)
LAW_THEN_RULE = (
    "Đây là câu hỏi về quy định của năm {year}, không phải của hôm nay. Lấy mức, điều kiện và số "
    "văn bản áp dụng trong năm đó từ nguồn ghi “cơ quan nhà nước” hoặc “trang luật” ({marks}) và "
    "trích mã nguồn đó; không lấy mức của năm khác. Không nguồn nào ghi mức của năm đó thì nói rõ."
)
LAW_OLD_RULE = (
    "Đây là câu hỏi về luật, nhưng các trang nhà nước và trang luật tìm được đều đã cũ quá 24 "
    "tháng. Có nguồn khác mới hơn thì theo nguồn đó. Nói rõ với người hỏi rằng quy định có thể "
    "đã đổi, nên kiểm tra lại."
)
UNSURE_RULE = (
    "Không tìm được bài nghiên cứu hay trang nhà nước, trang luật nào cho câu này. Nói rõ với "
    "người hỏi rằng câu trả lời chỉ dựa trên báo và trang khác, nên kiểm tra lại."
)
SECONDS, PAGE_SECONDS = 9, 5
PAGE_BYTES = 3600
MIN_TEXT = 200
# A site that refused twice in a row, such as thuvienphapluat.vn, is not tried for an hour: each
# try costs a second of the search. Its snippets are still used.
REFUSALS, REFUSED_SECONDS, REFUSING = 2, 3600, (401, 403, 429)
CLOSED = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|zip|mp4|mp3)(?:$|\?)"
    r"|//(?:www\.|m\.)?(?:youtube|facebook|tiktok|instagram|x|twitter)\.com/|//youtu\.be/",
    re.IGNORECASE,
)
PRESENT = re.compile(
    r"\b(?:moi nhat|hom nay|hien (?:tai|nay|gio|dang)|bay gio|luc nay|dang la|gan day|vua qua|"
    r"tuan nay|thang nay|nam nay|toi nay|sang nay|chieu nay|latest|newest|current(?:ly)?|"
    r"today|now|recent)\b"
)
YEAR = re.compile(r"(?<![\d/.-])(?:19|20)\d{2}(?![\d/.-])")


TEXT_DATE = re.compile(
    r"(?<![\d/.-])(\d{1,2})(?:/|-|\.|\s+tháng\s+)(\d{1,2})(?:/|-|\.|\s*,?\s+năm\s+)(20\d{2})(?!\d)"
    r"|(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?!\d)",
    re.IGNORECASE,
)
# "/2026/11/", "/20261212/" and the article number of several Vietnamese papers, which holds
# the day it was published ("...-188251113161942265.chn").
URL_DATE = re.compile(
    r"/(20\d{2})/(\d{1,2})(?:/(\d{1,2}))?/|/(20\d{2})(\d{2})(\d{2})/"
    r"|-\d{2,3}(2\d)(\d{2})(\d{2})\d{9}(?!\d)"
)


# "Dec. 8, 2026", "December 8, 2026" and "8 December 2026". Measured 2026-12-27: a page with
# releases of that month was called two months old by its only other date.
MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
ENGLISH_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
ENGLISH_DATE = re.compile(
    rf"\b(?:({ENGLISH_MONTH})\.? (\d{{1,2}})(?:st|nd|rd|th)?|"
    rf"(\d{{1,2}})(?:st|nd|rd|th)? ({ENGLISH_MONTH})\.?),? (20\d{{2}})(?!\d)",
    re.IGNORECASE,
)
MONTH_DATE = re.compile(r"tháng (\d{1,2})(?:/| năm |, )(20\d{2})(?!\d)", re.IGNORECASE)


def newest_date(texts, url, today):
    """The latest whole date up to today that a source writes, or None."""
    parts = [
        (m[3], m[2], m[1]) if m[1] else (m[4], m[5], m[6])
        for text in texts
        for m in TEXT_DATE.finditer(text)
    ]
    for text in texts:
        for m in ENGLISH_DATE.finditer(text):
            month = MONTHS.index((m[1] or m[4])[:3].lower()) + 1
            parts.append((m[5], month, m[2] or m[3]))
    for m in URL_DATE.finditer(url):
        year, month, day = next(m.groups()[i : i + 3] for i in (0, 3, 6) if m[i + 1])
        parts.append((year if len(year) == 4 else f"20{year}", month, day or "1"))
    found = []
    for year, month, day in parts:
        with contextlib.suppress(ValueError):
            found.append(date(int(year), int(month), int(day)))
    if not found:
        # "Comex giao tháng 2/2023": a month is the only date the page writes.
        for text in texts:
            for m in MONTH_DATE.finditer(text):
                with contextlib.suppress(ValueError):
                    found.append(date(int(m[2]), int(m[1]), 1))
    return max((day for day in found if day <= today), default=None)


def page_age(page, today):
    """How recent an opened page says it is."""
    return age_of(
        newest_date([page.title or "", page.text], page.final_url, today), today
    )


def age_label(hit, page_text, today):
    """How recent a source says it is, for the line of the source itself."""
    return age_of(
        newest_date([hit.title, hit.snippet, page_text], hit.url, today), today
    )


def age_of(day, today):
    """A day as words, with how old it is."""
    if day is None:
        return "không rõ ngày, có thể đã cũ"
    months = (today - day).days // 30
    shown = f"{day.day}/{day.month}/{day.year}"
    return f"ngày {shown}" + (f", đã cũ {months} tháng" if months >= 2 else "")


def current_query(query, owner_words, today):
    """The query without a past year the model added to a question about the present.

    "Phiên bản Python mới nhất là bao nhiêu?" was searched as "... 2024" in December 2026.
    """
    if not PRESENT.search(fold(owner_words)) or YEAR.search(owner_words):
        return query
    fresh = YEAR.sub(
        lambda match: str(today.year) if int(match[0]) < today.year else match[0], query
    )
    # "2024 2025" becomes this year once.
    return re.sub(rf"\b({today.year})(?:\s+{today.year})+\b", r"\1", fresh)


class Refusals:
    """Sites that lately refused to be opened: how often in a row, and since when."""

    def __init__(self, clock=time.monotonic):
        """Start with no site known."""
        self.clock, self.seen = clock, {}

    def note(self, url, refused):
        """Count a refusal; a page that opened clears its site."""
        host = host_of(url)
        count = self.seen.pop(host, (0, 0))[0]
        if refused:
            self.seen[host] = count + 1, self.clock()

    def closed(self, url):
        """Whether the site of an address is left alone for now."""
        count, since = self.seen.get(host_of(url), (0, 0))
        return count >= REFUSALS and self.clock() - since < REFUSED_SECONDS


REFUSED = Refusals()


def names_this_year(hit, today):
    """Whether a result speaks of this year or the next one."""
    shown = f"{hit.title} {hit.snippet}"
    return any(str(year) in shown for year in (today.year, today.year + 1))


def outdated(hit, page_text, today):
    """Whether a page about a rule is too old to take the rule from."""
    if names_this_year(hit, today) or re.search(
        rf"\bnăm (?:{today.year}|{today.year + 1})\b", page_text, re.IGNORECASE
    ):
        return False
    day = newest_date([hit.title, hit.snippet, page_text], hit.url, today)
    if day is None and (year := title_year(hit.title, today)):
        # Most of these pages carry no date, only the year of their rule in the title.
        day = date(year, 12, 31)
    return day is not None and (today - day).days > RULE_DAYS


def order(hits, today):
    """Positions of the hits to try.

    Those that show this year come first, then sources of the kind a law question needs, then
    as ranked: a law site's article on a replaced decree misled the answer. A paper is not opened:
    its snippet is already its abstract.
    """
    usable = [
        i
        for i, hit in enumerate(hits)
        if not CLOSED.search(hit.url)
        and role(hit) != STUDY
        and not REFUSED.closed(hit.url)
    ]
    return sorted(
        usable,
        key=lambda i: (
            not names_this_year(hits[i], today),
            role(hits[i]) not in (OFFICIAL, LAW),
            i,
        ),
    )[:TRIES]


async def opened_pages(fetcher, hits, query, today, left=SECONDS):
    """{position: text} of up to PAGES opened hits; a failed or empty page is skipped."""
    terms, blocks = request_terms(query), {}
    asked = asked_day(hits, today)
    try:
        async with asyncio.timeout(min(SECONDS, max(left, 0))) as clock:
            with moving(clock):
                for index in order(hits, asked):
                    if len(blocks) == PAGES:
                        break
                    try:
                        async with asyncio.timeout(PAGE_SECONDS) as bound:
                            with moving(bound):
                                page = await fetcher.fetch(hits[index].url)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        # A refused address or a broken page leaves the snippet as it was.
                        if getattr(error, "status", 0) in REFUSING:
                            REFUSED.note(hits[index].url, True)
                        LOGGER.info(
                            "search_page_skipped error=%s",
                            getattr(error, "code", type(error).__name__),
                        )
                        continue
                    REFUSED.note(hits[index].url, False)
                    if len(page.text.strip()) < MIN_TEXT:
                        continue
                    text, _ = page_excerpt(page.text, PAGE_BYTES, (), terms)
                    blocks[index] = text
    except TimeoutError:
        LOGGER.info("search_pages_timeout opened=%d", len(blocks))
    LOGGER.info("search_pages_opened count=%d", len(blocks))
    return blocks


def role(hit):
    """What the host's lists say of a source, or nothing for most questions."""
    return getattr(hit, "role", "")


def role_label(hit):
    """The words before the age of a source, when the question needs a kind of source."""
    return f"{ROLE_LABELS[role(hit)]}, " if role(hit) in ROLE_LABELS else ""


def asked_day(hits, today):
    """The day the question is about: a page of a past year is not outdated when it asks for it."""
    return next(filter(None, (getattr(hit, "as_of", None) for hit in hits)), today)


def role_rule(hits, pages, today):
    """How to answer a question that needs papers or the law itself, or None.

    ``pages`` holds the text of the opened hits by position.
    """
    asked = asked_day(hits, today)
    roles = [role(hit) for hit in hits]
    if not any(roles):
        return None

    def marks(*wanted):
        return ", ".join(f"[S{i}]" for i, r in enumerate(roles, 1) if r in wanted)

    if STUDY in roles:
        return STUDY_RULE.format(marks=marks(STUDY))
    if marks(OFFICIAL, LAW) and asked < today:
        return LAW_THEN_RULE.format(year=asked.year, marks=marks(OFFICIAL, LAW))
    if marks(OFFICIAL, LAW):
        roles = [
            "" if outdated(hit, pages.get(i, ""), today) else role(hit)
            for i, hit in enumerate(hits)
        ]
        current = marks(OFFICIAL, LAW)
        return LAW_RULE.format(marks=current) if current else LAW_OLD_RULE
    return UNSURE_RULE


def date_warning(today):
    """What the model must know before it calls a found figure or person today's."""
    return (
        f"Hôm nay là {today.day}/{today.month}/{today.year}. Trong ngoặc sau mã nguồn là ngày mới "
        "nhất mà nguồn đó ghi. Khi hỏi về hiện tại, trả lời theo nguồn mới nhất nói đúng về điều "
        "được hỏi và nêu ngày của nguồn; không dùng số liệu của nguồn đã cũ hoặc không rõ ngày "
        "làm số liệu hôm nay. Nếu không có nguồn mới thì nói rõ là chưa tìm được."
    )
