"""Look up what a file says about the real world, before it is written and after (ADR-243).

CORE wrote essays, lessons and decks from memory only. Measured 2026-12-29: a lesson put Hoàng
Hoa Thám into the Cần Vương movement and an essay made Lão Hạc a once rich man. Now a closed
question asks whether the file needs such facts and what to search; the pages found go to the
writer as evidence; the finished text is then read against the same pages, and a sentence the
pages contradict is corrected. The host accepts a correction only when the words it rests on
stand in a page.

A turn that already read a source keeps to that source. A story or a poem may invent.
"""

import asyncio
import difflib
import json
import logging
import math
import re
from dataclasses import dataclass, field
from functools import partial
from urllib.parse import quote, urlencode
from uuid import uuid4

from apps.harness import document_tools, search_pages
from apps.harness.core_pool import working
from src.application.services import plan_review, turn_record, writing_templates
from src.application.services.fetch_provenance import page_excerpt, request_terms
from src.application.services.file_claim_guard import CAPITALS, fold
from src.application.services.harness_settings import internet_on
from src.application.services.sheet_charts import NOT_DRAWN
from src.application.services.source_check import warns
from src.application.services.vietnamese_money import amounts

LOGGER = logging.getLogger(__name__)
NEED_SECONDS, SEARCH_SECONDS, CHECK_SECONDS = 30, 45, 240
# The owner's searches share four a minute with the chat.
MOST_SEARCHES, SOURCE_CHARS = 2, 6000
# Measured 2026-12-29: the first pages of a search were a course shop, a quiz and filler, while
# the encyclopedia had the article for all seven subjects tried, other spellings included.
ARTICLE = "https://vi.wikipedia.org/wiki/"
# The search of the same encyclopedia, as a page the bounded fetcher can read.
FINDER = "https://vi.wikipedia.org/w/api.php?"
TITLE = re.compile(r'"title" : ("(?:[^"\\]|\\.)*")')
# How many of the words of a title the request must have for it to be the article meant.
TITLE_SHARE = 0.6
MOST_ARTICLES, ARTICLE_BYTES, ARTICLE_SECONDS = 2, 14000, 12
# What is read again of a whole article beside its excerpt, for the statements of one question.
PASSAGE_BYTES, PASSAGE_CHARS, BEST_PASSAGES = 10000, 600, 3
# The passage shown beside a statement on a second look.
NEAR_CHARS = 420
# A mark of the question ("[Mục tiêu bài học] …") that came back inside a correction.
MARKED = re.compile(r"^\s*\[[^\]]*\]\s*")
ANSWERS = re.compile(r"\b(?:dap an|tra loi|loi giai)\b")
MASTHEAD = "Bách khoa toàn thư mở Wikipedia"
# The statements are read some at a time, each against all the pages; the rest is said to be unread.
PIECE_STATEMENTS, MOST_PIECES = 20, 10
SENTENCE = re.compile(r"(?<=[.!?…;])\s+")
LEAST_WORDS, MOST_OPEN = 5, 6
PRIVATE = re.compile(r"\d[\d .-]{7,}\d|@|https?:")
FIGURE = re.compile(r"\d+(?:[.,]\d+)*")
# The most characters between two days that make one stretch of time.
PERIOD = 24
DATE = re.compile(r"(?<![\d/])(\d{1,2})\s*(?:/|tháng)\s*(\d{1,2})(?!\d)")
# Two words or more with capitals: "Kim Lân", "Tôn Thất Thuyết".
NAME = re.compile(rf"(?<!\w)[{CAPITALS}][^\W\d_]*(?: [{CAPITALS}][^\W\d_]*)+(?!\w)")
# Measured 2026-12-29: the writer put the marks of the evidence into an essay ("[S1]") and
# "[Wikipedia]" behind ten points of a deck; on 2026-12-30 "[Outline]", the list of slides it
# was given, behind four.
SOURCE_MARK = re.compile(
    r"\s*\[(?:S?\d+(?:\s*,\s*S?\d+)*|(?:theo |nguồn:? ?)?wikipedia[^\]]*|nguồn[^\]]*"
    r"|(?:the )?(?:deck )?outline|dàn ý|host note)\]",
    re.I,
)
# How much of a quote its correction keeps: a sentence whose fact is mended, not another one.
KEPT_SHARE = 0.6
NEED_TASK = (
    "Host task: a file will be written for the request below. Decide whether it states facts "
    "about the real world that the user did not give and that must be right: history, people, "
    "works of literature, places, science, health, law, statistics. Reply with one JSON "
    "object.\n"
    "subject: what the file teaches, explains or warns about that exists outside the user's own "
    "life (a disease, a region, a book, a law), in a few words; empty when there is none.\n"
    "needed: true when there is such a subject, also in a lesson plan or a talk for a small "
    "group; false for a private matter (an application, a contract, minutes, a report on the "
    "user's own work, a letter), and for a story or poem that is made up.\n"
    "articles: when needed, the titles of one or two Vietnamese Wikipedia articles that hold "
    "those facts, the subject itself first (“Lão Hạc”, “Phong trào Cần Vương”, “Vịnh Hạ Long”).\n"
    "queries: when needed, one or two web searches in the language of the request for what the "
    "file has to tell beyond those articles, each a few words that name the subject in full "
    "(“phong trào Cần Vương nguyên nhân diễn biến lãnh đạo”).\n"
    "Never a private person, a phone number, an address or an amount of the user in either. "
    "Both empty when not needed."
)
NEED_SCHEMA = writing_templates.strict(
    {
        "subject": {"type": "string", "maxLength": 100},
        "needed": {"type": "boolean"},
        "articles": {
            "type": "array",
            "maxItems": MOST_ARTICLES,
            "items": {"type": "string", "maxLength": 80},
        },
        "queries": {
            "type": "array",
            "maxItems": MOST_SEARCHES,
            "items": {"type": "string", "maxLength": 100},
        },
    }
)
GUIDE = (
    "Trang web host đã tra cho tệp này, để viết đúng sự thật. Ngày tháng, con số, tên người, địa "
    "danh, sự kiện, cốt truyện phải theo các trang này; điều các trang không nói thì chỉ viết khi "
    "chắc chắn đúng, không thì bỏ. Trong bảng, dấu | ngăn các cột: số của cột nào là của bên ghi ở "
    "đầu cột đó. Khi hai chỗ ghi khác nhau hoặc câu trong trang hiểu được hai cách thì bỏ chi tiết ấy. "
    "Viết bằng lời của mình, không chép nguyên câu, không ghi mã "
    "nguồn vào tệp. Không đưa vào tệp tên, địa chỉ, cách liên hệ của bệnh viện, công ty, trường "
    "học đăng trang đó. Khi tệp giới thiệu hàng, dịch vụ hay nơi của chính người dùng thì giá, "
    "lịch trình, chính sách, năm thành lập, tên công ty trên trang là của nơi khác: chỉ lấy kiến "
    "thức chung về địa danh, sản phẩm; điều người dùng chưa cho về mình thì để “……”."
)
CHECK_TASK = (
    "Host task: compare the numbered statements of a file with the web pages in the evidence. "
    "Reply with one JSON object that has one entry for every number, in order.\n"
    "- page: the words of a page that speak of the same fact, copied letter for letter, at most "
    "25 words; empty when no page speaks of it.\n"
    "- verdict: “same” when the page says the same, in other words or with more detail; “silent” "
    "when the statement names a work, person, place, year, number or event and no page speaks "
    "of it; “no_fact” when it is a wish, a task, a question, a heading or an opinion that "
    "nobody could look up; “wrong” only "
    "when a year, number, direction, name, place, who did what, cause, order or result differs "
    "from the page, or belongs to someone else in the page, or contradicts another statement; "
    "“unclear” when two pages, or two places of a page, disagree.\n"
    "- fix: for “wrong”, the whole statement again with only the wrong words changed to what "
    "the page says; empty for every other verdict.\n"
    "Words in square brackets are the row and the column of a table cell, or the title of the "
    "slide a point stands under: they say of whom, or of which time, it speaks. A fix leaves "
    "them out.\n"
    "Better wording, another unit sign or an added detail is no reason for “wrong”.\n"
)
AGAIN_TASK = (
    "These statements hold a name, a figure or a date that stands on none of the pages; it is "
    "given behind each. Look for what the pages say of the same event, place or work: when they "
    "give another date, figure or name for it, the verdict is “wrong” and the fix holds that "
    "one. “silent” only when they do not speak of it.\n"
)
DOUBT_TASK = (
    "Another reader called these statements wrong and gave the words of the page, but no usable "
    "correction. Compare each with those words and with the pages again: “same” when nothing in "
    "it differs, “wrong” with a fix that changes only the differing words when something does.\n"
)
ANEW_TASK = (
    "Host task: each numbered line below stands in a slide deck and is wrong. In square brackets "
    "is the title of its slide. Write what must stand there instead, from the pages in the "
    "evidence alone. Reply with one JSON object that has one entry for every number.\n"
    "- page: the words of a page about the same thing and the same time, copied letter for "
    "letter, at most 40 words; empty when no page speaks of it.\n"
    "- line: a new line of at most 30 words that says what those words say, in the language of "
    "the old line and with the same heading before its colon; empty when page is empty. Do not "
    "repeat the old line.\n"
)
MOST_ANEW = 8
VERDICTS = ("same", "silent", "no_fact", "wrong", "unclear")


def check_schema(count):
    """One entry for each statement, so none is passed over.

    Asked for a list of what is wrong, CORE filled its twelve places with better wording ("km
    vuông" to "km²") and said nothing of the rest (measured 2026-12-29).
    """
    entry = writing_templates.strict(
        {
            "page": {"type": "string", "maxLength": 220},
            "verdict": {"enum": list(VERDICTS)},
            "fix": {"type": "string", "maxLength": 500},
        }
    )
    return writing_templates.strict(
        {f"s{number}": entry for number in range(1, count + 1)}
    )


@dataclass
class Found:
    """What was looked up for one file."""

    text: str = ""
    sources: list = field(default_factory=list)
    articles: list = field(default_factory=list)
    pages: list = field(default_factory=list)
    # The articles in full; ``text`` has only the part of each that fits the writing.
    whole: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    # Statements the pages do not agree on, or that no sound correction was found for.
    open: list = field(default_factory=list)
    # What the page says of such a statement, where the check copied it.
    says: dict = field(default_factory=dict)
    # Facts from the memory of the model that no page speaks of: "Người mẹ của Kim Lân".
    unseen: list = field(default_factory=list)
    checked: bool = False
    # The points of a deck by the title they stand under; only these can be written anew.
    alone: dict = field(default_factory=dict)
    # Pieces of the text that were read against the pages, and how many there are.
    read: int = 0
    pieces: int = 0


def searchable(query):
    """A query that names no phone number, address of a person or link of the user."""
    query = " ".join(query.split())
    return query if len(query) >= 4 and not PRIVATE.search(query) else ""


async def gathered(tools, owner, call, inference, now):
    """The pages for a file that needs facts, or None; they join the evidence of the call."""
    if getattr(call, "read", False):
        return None
    app = getattr(tools, "app", None)
    state = getattr(app, "state", None)
    if getattr(state, "web_search_service", None) is None or not internet_on(app):
        return None
    request = plan_review.read_words(document_tools.owner_request(call))
    try:
        async with working(document_tools.seconds_left(call, NEED_SECONDS)):
            raw, _ = await inference.plan(
                [
                    dict(
                        role="user",
                        content=f"{NEED_TASK}\n\nThe user's words: “{request[:3000]}”",
                    )
                ],
                schema=NEED_SCHEMA,
                now=now,
            )
        answer = document_tools.decode_plan(raw)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.warning("file_knowledge_need_failed error=%s", type(error).__name__)
        return None
    names, queries = (
        list(dict.fromkeys(filter(None, map(searchable, answer[key]))))
        for key in ("articles", "queries")
    )
    if not answer["needed"] or not (names or queries):
        return None
    found = Found()
    # One after the other: both read pages through one fetcher that takes a single page at a
    # time, and a deck lost all eight pages of its searches to it (live 2026-12-29).
    subject = searchable(answer.get("subject") or "")
    await articles(tools, call, names, subject, request, found)
    await searched(tools, owner, call, queries, found)
    found.text = "\n\n".join([*found.articles, *found.pages])
    if not found.text:
        return None
    call.pages = (f"{GUIDE}\n\n{found.text}".encode(),)
    return found


async def opened(tools, call, address):
    """One page of the encyclopedia through the same bounded fetcher as /fetch, or None."""
    if not internet_on(getattr(tools, "app", None)):
        return None
    try:
        async with working(document_tools.seconds_left(call, ARTICLE_SECONDS)):
            return await tools.fetcher.fetch(address)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        LOGGER.info(
            "file_knowledge_article_failed code=%s",
            getattr(error, "code", type(error).__name__),
        )
    return None


async def title_for(tools, call, words):
    """The title of the article on these words, as the encyclopedia finds it, or "".

    Measured 2026-12-29: CORE named an article on the battle of 938 that does not exist, and the
    deck was written from memory: stakes pulled out and set again with the tide.
    """
    asked = dict(action="query", list="search", srsearch=words, srlimit=3, srprop="")
    page = await opened(tools, call, FINDER + urlencode({**asked, "format": "jsonfm"}))
    said = set(plain(words).split())
    for match in TITLE.findall(page.text) if page else ():
        title = json.loads(match)
        parts = re.findall(r"\w+", plain(title))
        if parts and len(said.intersection(parts)) >= TITLE_SHARE * len(parts):
            return title
    return ""


def on_subject(page, subject):
    """False for an article that never names what the file is about.

    A deck on Hà Giang gave "Đường Hồ Chí Minh trên biển" as a source (2026-12-30). Only a
    subject with a proper name is looked for: other words come in every form.
    """
    named = [plain(name) for name in NAME.findall(subject)]
    text = f" {plain(page.title or '')} {plain(page.text)} "
    return not named or any(f" {name} " in text for name in named)


async def articles(tools, call, names, subject, request, found):
    """The articles of the encyclopedia: the one on the subject, then those CORE named."""
    if getattr(tools, "fetcher", None) is None:
        return
    terms, seen = request_terms(request), set()
    if subject and plain(subject) not in map(plain, names[:1]):
        names = [*filter(None, [await title_for(tools, call, subject)]), *names]
    for name in names:
        if len(found.articles) >= MOST_ARTICLES:
            break
        for title in (name, None):
            title = title or await title_for(tools, call, name)
            if not title or plain(title) in seen:
                break
            seen.add(plain(title))
            address = ARTICLE + quote(title.replace(" ", "_"), safe="")
            if page := await opened(tools, call, address):
                if not on_subject(page, subject):
                    LOGGER.info("file_knowledge_article_off_subject")
                    break
                add_article(found, page, title, terms)
                break
    LOGGER.info(
        "file_knowledge_articles asked=%d found=%d", len(names), len(found.articles)
    )


def add_article(found, page, name, terms):
    """Keep an article, whole and as the excerpt for the writer; one under two names counts once."""
    if page.final_url in {row["url"] for row in found.sources}:
        return
    # The list of languages stands before the masthead, the text after it.
    body = page.text.partition(MASTHEAD)[2] or page.text
    text, _ = page_excerpt(body.strip(), ARTICLE_BYTES, (), terms)
    title = " ".join((page.title or name).split())
    found.whole.append(body)
    found.articles.append(f"[{title}]\nURL: {page.final_url}\n{text}")
    found.sources.append(dict(title=title, url=page.final_url))


async def searched(tools, owner, call, queries, found):
    """What the searches find, with the best pages opened; one that fails is skipped."""
    from apps.harness.chat_tools import ToolCall

    texts = found.pages
    opening = search_pages.OPEN_PAGES.set(True)
    try:
        async with working(document_tools.seconds_left(call, SEARCH_SECONDS)):
            for query in queries:
                try:
                    # Each is kept by itself: a file that is made again needs no new search.
                    text, result, _ = await turn_record.read(
                        "search",
                        [query, True],
                        partial(
                            tools.tool_search,
                            owner,
                            ToolCall("search", query),
                            uuid4(),
                        ),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    LOGGER.info(
                        "file_knowledge_search_failed code=%s",
                        getattr(error, "code", type(error).__name__),
                    )
                    continue
                if result.get("sources"):
                    texts.append(text[:SOURCE_CHARS])
                    found.sources += result["sources"][:3]
    except TimeoutError:
        LOGGER.info("file_knowledge_search_timeout found=%d", len(texts))
    finally:
        search_pages.OPEN_PAGES.reset(opening)
    LOGGER.info("file_knowledge_searched queries=%d found=%d", len(queries), len(texts))


def ranked(found, rows):
    """The parts of the whole articles, and for each statement the numbers of its best ones.

    Measured 2026-12-29: the article gives the days and the aim of every attack at Điện Biên
    Phủ, but the excerpt went by the words of the request and had none of them, so three decks
    of three kept days CORE had made up.
    """
    parts = []
    for body in found.whole:
        for line in body.split("\n"):
            if len(line.split()) < LEAST_WORDS or line in found.text:
                continue
            piece = ""
            for sentence in SENTENCE.split(line):
                if piece and len(piece) + len(sentence) > PASSAGE_CHARS:
                    parts.append(piece)
                    piece = ""
                piece = f"{piece} {sentence}".strip()
            parts.append(piece)
    words = [f" {plain(part)} " for part in parts]
    wanted, best = [], []
    for said in rows:
        terms = {plain(one) for one in [*request_terms(said), *NAME.findall(said)]}
        terms |= digits(said)
        wanted.append([term for term in terms if len(term) > 1])
    held = {
        term: [number for number, one in enumerate(words) if f" {term} " in one]
        for term in {term for terms in wanted for term in terms}
    }
    for terms in wanted:
        points = {}
        for term in terms:
            for number in held[term]:
                # "đợt 2" says more than "30" and "1954", which stand all over.
                rare = math.log(1 + len(parts) / len(held[term])) * (1 + (" " in term))
                points[number] = points.get(number, 0) + rare
        best.append(sorted(points, key=points.get, reverse=True)[:BEST_PASSAGES])
    return parts, best


def passages(found, rows):
    """What the whole articles say of these statements, in the order of the articles."""
    parts, best = ranked(found, rows)
    places = {}
    for numbers in best:
        for place, number in enumerate(numbers):
            places[number] = min(places.get(number, place), place)
    chosen, room = [], PASSAGE_BYTES
    # The best passage of every statement comes before the second best of any.
    for number in sorted(places, key=places.get):
        if (size := len(parts[number].encode())) <= room:
            room -= size
            chosen.append(number)
    return "\n".join(parts[number] for number in sorted(chosen))


def nearest(found, rows):
    """The one passage that speaks most of each statement, for a second look at a few."""
    parts, best = ranked(found, rows)
    return [parts[numbers[0]][:NEAR_CHARS] if numbers else "" for numbers in best]


def evidence_for(found, rows):
    """What a question on these statements is asked with."""
    more = passages(found, rows)
    return f"{found.text}\n\n[Các đoạn khác của bài]\n{more}" if more else found.text


def plain(text):
    """A text as it is compared: no marks, capitals or punctuation."""
    return " ".join(re.findall(r"\w+", fold(text)))


def around(proof, evidence):
    """The sentences about a quoted one: the year stood in the sentence after it."""
    start, sentences = plain(proof)[:60], SENTENCE.split(evidence)
    for number in range(len(sentences)) if len(start) > 12 else ():
        if start in plain(" ".join(sentences[number : number + 2])):
            return " ".join(sentences[max(0, number - 1) : number + 4])[:1200]
    return ""


# "Đợt 1", "Giai đoạn 2": what is said of one stage is not said of the whole.
STAGE = re.compile(r"\b(dot|giai doan|thoi ky|chang|hiep|lan|buoc) (\d{1,2})\b")
ORDINALS = {
    1: "1|i|nhat|dau|mot|mo dau",
    2: "2|ii|hai|nhi",
    3: "3|iii|ba",
    4: "4|iv|tu",
}


def of_its_stage(label, proof):
    """Whether words about a numbered stage are held up by words about that very stage.

    Measured 2026-12-29: the days of "Đợt 1" were put right with the last day of the campaign.
    """
    proof = plain(proof)
    return all(
        re.search(
            rf"\b{word}\b(?: \w+){{0,4}}? (?:{ORDINALS.get(int(number), number)})\b",
            proof,
        )
        for word, number in STAGE.findall(plain(label))
    )


DENIES = re.compile(r"(?:không|đừng|chớ|tránh|chưa)\b", re.I)


def sound(item, text, pages, evidence="", mark=""):
    """Whether the host accepts one correction; ``mark``: the row or title it stands under.

    Measured 2026-12-29: a deck on Hạ Long lost its right area and number of islands because
    the correction was empty, and "335 km vuông" alone stood where a sentence had been.
    """
    old, fix, proof = item["quote"].strip(), item["fix"].strip(), item["evidence"]
    if len(old) < 4 or old not in text or plain(fix) == plain(old):
        return False
    if mark.startswith("[") and bool(DENIES.match(old)) != bool(DENIES.match(fix)):
        # "Không ngủ mùng" under "Không nên làm" became "Ngủ mùng" (measured 2026-12-29): with
        # no subject, only the heading says whether such a line is a cause, a fault or advice.
        return False
    before, after = plain(old).split(), plain(fix).split()
    same = difflib.SequenceMatcher(None, before, after, False).get_matching_blocks()
    if sum(block.size for block in same) < KEPT_SHARE * max(len(before), len(after)):
        return False
    if proof.strip() and plain(proof) not in pages:
        return False
    # A name or a figure in the correction comes from the page or stood there before: "sông Ô
    # Lâu" became "sông Kim Long" on the word of a page about a wall (measured 2026-12-29).
    near = f"{proof} {around(proof, evidence)}"
    known = f"{old} {near}"
    if (days := periods(fix)) and days <= periods(evidence):
        # "Đợt 1 (13/3 - 17/3)": the article has the two days as one stretch of time.
        known += " " + " ".join(match[0] for match in DATE.finditer(fix))
        parts = SENTENCE.split(evidence)
        near = " ".join(part for part in parts if days & periods(part))
    if strangers(fix, known):
        return False
    if digits(fix) - digits(old) or dates(fix) - dates(old):
        if not of_its_stage(f"{mark} {old}", near):
            return False
    known = set(FIGURE.findall(known))
    return set(FIGURE.findall(fix)) <= known


def corrected(value, changes):
    """A copy of a JSON value with each wrong passage replaced in every text."""
    if isinstance(value, str):
        for old, new in changes:
            if len(old.split()) < LEAST_WORDS and value.strip() != old:
                # "1954" is one cell of a table, not every 1954 of the file.
                continue
            if not old.endswith((".", ";", ",")):
                new = new.rstrip(" .;,")
            value = value.replace(old, new)
        return SOURCE_MARK.sub("", value)
    if isinstance(value, list):
        return [corrected(item, changes) for item in value]
    if isinstance(value, dict):
        return {key: corrected(item, changes) for key, item in value.items()}
    return value


def digits(text):
    """The figures of a text without the marks inside them: 1.969 and 1969 are the same."""
    return {re.sub(r"[.,]", "", one) for one in FIGURE.findall(text)}


def dates(text):
    """The days of a text as (day, month): "30/4" and "30 tháng 4" are the same."""
    found = {(int(day), int(month)) for day, month in DATE.findall(text)}
    return {(day, month) for day, month in found if 0 < day < 32 and 0 < month < 13}


def periods(text):
    """The stretches of days of a text: two days with a few words between them, as pairs."""
    days = [
        (match.start(), match.end(), one)
        for match in DATE.finditer(text)
        for one in dates(match[0])
    ]
    return {
        (one, two)
        for (_, end, one), (start, _, two) in zip(days, days[1:])
        if start - end <= PERIOD and not re.search(r"[;\n]|\. ", text[end:start])
    }


def strangers(said, known):
    """The names, figures and dates of a statement that nothing the turn read has.

    CORE called every sentence of an essay the same as its pages, one on "Người mẹ của Kim Lân"
    among them, which no page names; and "Đợt 2 (30/4 - 16/5/1954)", whose numbers each stand
    somewhere on the page while the days do not (measured 2026-12-29).
    """
    folded, found = f" {plain(known)} ", []
    words = re.findall(r"[^\W\d_]+", said)
    # "Giá Rẻ - Trải Nghiệm Đầy Đủ": where every word has a capital, none marks a name.
    titled = len(words) > 5 and all(word[0].isupper() for word in words)
    for match in () if titled else NAME.finditer(said):
        name = plain(match[0])
        # The first word of a sentence has its capital from its place.
        short = name.partition(" ")[2] if not match.start() else name
        if f" {name} " not in folded and f" {short} " not in folded:
            found.append(match[0])
    if "phân số" in f"{said} {known}".lower():
        # In a lesson on fractions "1/2" is no day.
        return found
    days = sorted(dates(said) - dates(known))
    found += [f"{day}/{month}" for day, month in days]
    if not days:
        # Both days stand on the page, the end of one battle and the start of another.
        found += [
            f"{one[0]}/{one[1]} - {two[0]}/{two[1]}"
            for one, two in sorted(periods(said) - periods(known))
        ]
    return found + sorted(one for one in digits(said) - digits(known) if len(one) > 1)


def statements(text):
    """The sentences of a text that say something, each once and as it stands there."""
    said = []
    for line in text.split("\n"):
        for number, part in enumerate(SENTENCE.split(line.strip())):
            if number and part[:1].islower():
                # "TP. nào", "v.v. và": no sentence starts here.
                said[-1] = line[line.find(said[-1]) :].partition(part)[0] + part
            else:
                said.append(part)
    return [
        part
        for part in dict.fromkeys(said)
        if len(part.split()) >= LEAST_WORDS and not part.endswith("?")
    ]


def cells(value):
    """The cells of every table in a plan with a figure or a name, each with row and column.

    A cell alone says nothing: "~10.800 người" stood under the wrong army (measured 2026-12-29).
    """
    if isinstance(value, dict):
        table = value.get("table")
        rows = table if isinstance(table, list) else []
        found = {
            cell: f"{row[0]} | {head}"
            for row in rows[1:]
            if isinstance(row, list) and isinstance(rows[0], list)
            for head, cell in list(zip(rows[0], row))[1:]
            if isinstance(cell, str) and (FIGURE.search(cell) or NAME.search(cell))
        }
        heads = value.get("heads")
        if isinstance(heads, list) and len(heads) == 2:
            # "Quân chiến đấu: ~40.000" got the figure of the other army (2026-12-29).
            for head, side in zip(heads, ("left", "right")):
                found |= {
                    point: str(head)
                    for point in value.get(side) or ()
                    if isinstance(point, str) and FIGURE.search(point)
                }
        for item in value.values():
            found |= cells(item)
        return found
    if isinstance(value, list):
        return {key: said for item in value for key, said in cells(item).items()}
    return {}


def titles(deck):
    """The titles of a deck that state a figure or a day; the rest of a title states nothing.

    Measured 2026-12-29: "Diễn biến: Đợt 2 (30/4 - 16/5/1954)" stood in four decks out of four;
    the check read what is under a title and never the title.
    """
    rows = [row.get("title") for row in deck.get("slides", ()) if isinstance(row, dict)]
    return [row for row in rows if isinstance(row, str) and FIGURE.search(row)]


def advice(slide):
    """The points of two headed columns that name nothing a page could be asked about.

    What stands under "Không nên" is wrong on purpose; read alone it was put right.
    """
    if not slide.get("heads"):
        return []
    points = [*(slide.get("left") or ()), *(slide.get("right") or ())]
    return [
        point
        for point in points
        if isinstance(point, str)
        and not (FIGURE.search(point) or NAME.search(point[1:]))
    ]


def points_under(deck):
    """The title each point of a deck stands under: "Mục tiêu: …" is said of one attack.

    An answer stands under its question. "Năm 43" alone was taken for the year of another event
    (measured 2026-12-29); answers that cannot be told apart get no title and are passed over.
    """
    under, asked = {}, []
    for row in deck.get("slides", ()):
        under |= dict.fromkeys(advice(row), "")
        title, points = row.get("title"), row.get("bullets") or ()
        points = [point for point in points if isinstance(point, str)]
        if not isinstance(title, str) or not points:
            continue
        if ANSWERS.search(plain(title)):
            paired = len(points) == len(asked)
            under |= dict(zip(points, asked)) if paired else dict.fromkeys(points, "")
            continue
        if all(point.rstrip().endswith("?") for point in points):
            asked = points
        under |= dict.fromkeys(points, title)
    return under


def pieces_of(rows):
    """The statements in pieces that one question can hold."""
    return [
        rows[start : start + PIECE_STATEMENTS]
        for start in range(0, len(rows), PIECE_STATEMENTS)
    ]


def read_row(row, said):
    """One entry of the answer as a correction, without a mark of the question in it."""
    fix = row["fix"].strip()
    if not MARKED.match(said):
        fix = MARKED.sub("", fix)
    return dict(quote=said, evidence=row["page"], fix=fix)


async def looked_again(call, inference, found, rows, listed, now):
    """The statements with something no page has, asked once more with that named.

    What the pages give in its place is put right; the rest is told to the user. ``rows``: the
    statements with their strangers, ``listed``: how each is shown.
    """
    for piece in pieces_of(list(rows.items()))[:1]:
        evidence = evidence_for(found, [listed(said) for said, _ in piece])
        known, pages = f"{evidence}\n{_asked(call)}", plain(evidence)
        close = nearest(found, [listed(said) for said, _ in piece])
        shown = "\n".join(
            f"s{number}: {listed(said)} (on no page: {', '.join(missing)}; the article nearest "
            f"to it: “{near}”)"
            for number, ((said, missing), near) in enumerate(zip(piece, close), 1)
        )
        raw, _ = await inference.plan(
            [
                dict(
                    role="user",
                    content=f"{CHECK_TASK}{AGAIN_TASK}\nThe statements:\n{shown}",
                )
            ],
            schema=check_schema(len(piece)),
            evidence=(evidence.encode(),),
            now=now,
        )
        answer = document_tools.decode_plan(raw)
        for number, (said, missing) in enumerate(piece, 1):
            row = answer[f"s{number}"]
            item = read_row(row, said)
            if (
                row["verdict"] == "wrong"
                and sound(item, said, pages, evidence, listed(said))
                and len(strangers(item["fix"], known)) < len(missing)
            ):
                found.changed.append((said, item["fix"]))
                del rows[said]
    await written_anew(call, inference, found, rows, listed, now)
    found.unseen += rows


async def doubted(call, inference, found, rows, listed, now):
    """The statements called wrong whose correction could not be used, asked once more.

    Measured 2026-12-29: "Không bỏ muối hoặc dầu vào bát nước kê chân chạn" is the reverse of
    its page; the fix was the statement itself, and nobody told the user. ``rows``: the first
    answer for each statement.
    """
    for piece in pieces_of(list(rows.items()))[:1]:
        evidence = evidence_for(found, [listed(said) for said, _ in piece])
        pages = plain(evidence)
        close = nearest(found, [listed(said) for said, _ in piece])
        shown = "\n".join(
            f"s{number}: {listed(said)} (the page: {first['evidence']}; the correction given: "
            f"{first['fix']}; the article nearest to it: “{near}”)"
            for number, ((said, first), near) in enumerate(zip(piece, close), 1)
        )
        raw, _ = await inference.plan(
            [
                dict(
                    role="user",
                    content=f"{CHECK_TASK}{DOUBT_TASK}\nThe statements:\n{shown}",
                )
            ],
            schema=check_schema(len(piece)),
            evidence=(evidence.encode(),),
            now=now,
        )
        answer = document_tools.decode_plan(raw)
        for number, (said, _) in enumerate(piece, 1):
            row = answer[f"s{number}"]
            item = read_row(row, said)
            if row["verdict"] in ("same", "no_fact"):
                del rows[said]
            elif row["verdict"] == "wrong" and sound(
                item, said, pages, evidence, listed(said)
            ):
                found.changed.append((said, item["fix"]))
                del rows[said]
    await written_anew(call, inference, found, rows, listed, now)
    _tell(found, {said: first["evidence"] for said, first in rows.items()})


def holds(line, said, mark, page, evidence):
    """Whether a new line for a wrong one says only what the quoted words of a page say."""
    head, _, rest = said.partition(":")
    if rest and plain(line.partition(":")[0]) != plain(head):
        return False
    if len(page.split()) < LEAST_WORDS or plain(page) not in plain(evidence):
        return False
    near = f"{page} {around(page, evidence)}"
    known = f"{near} {head if rest else ''} {mark}"
    return (
        plain(line) != plain(said)
        and len(line.split()) >= LEAST_WORDS
        and not strangers(line, known)
        and digits(line) <= digits(known)
        and of_its_stage(f"{mark} {line}", near)
    )


async def written_anew(call, inference, found, rows, listed, now):
    """The points of a deck that stay wrong, written from the page instead of mended.

    Measured 2026-12-29: five points on the second attack at Điện Biên Phủ told of the first;
    asked for a correction CORE gave each back as it was, twice. ``rows`` loses what is settled.
    """
    # A cell of a table is no point: "0 chiếc" of one army got the tanks of the other, and a
    # hospital its phone number. The title of a stage carries days and may be written anew.
    piece = [
        said
        for said in rows
        if found.alone.get(said)
        or (found.alone and listed(said) == said and STAGE.search(plain(said)))
    ][:MOST_ANEW]
    if not piece:
        return
    evidence = evidence_for(found, [listed(said) for said in piece])
    shown = "\n".join(
        f"s{number}: {listed(said)}" for number, said in enumerate(piece, 1)
    )
    entry = writing_templates.strict(
        {
            "page": {"type": "string", "maxLength": 320},
            "line": {"type": "string", "maxLength": 260},
        }
    )
    names = [f"s{number}" for number in range(1, len(piece) + 1)]
    raw, _ = await inference.plan(
        [dict(role="user", content=f"{ANEW_TASK}\nThe lines:\n{shown}")],
        schema=writing_templates.strict(dict.fromkeys(names, entry)),
        evidence=(evidence.encode(),),
        now=now,
    )
    answer, lines = document_tools.decode_plan(raw), {}
    for name, said in zip(names, piece):
        line = MARKED.sub("", answer[name]["line"].strip())
        shown = listed(said)
        mark = "" if shown == said else shown[1:].partition("] ")[0]
        if holds(line, said, mark, answer[name]["page"], evidence):
            lines[said] = (f"[{mark}] {line}" if mark else line, line)
    if not lines:
        return
    # What CORE wrote is read against the pages like any other statement.
    shown = "\n".join(
        f"s{number}: {line}" for number, (line, _) in enumerate(lines.values(), 1)
    )
    raw, _ = await inference.plan(
        [dict(role="user", content=f"{CHECK_TASK}\nThe statements:\n{shown}")],
        schema=check_schema(len(lines)),
        evidence=(evidence.encode(),),
        now=now,
    )
    answer = document_tools.decode_plan(raw)
    for number, (said, (_, line)) in enumerate(lines.items(), 1):
        if answer[f"s{number}"]["verdict"] == "same":
            found.changed.append((said, line))
            del rows[said]


def _tell(found, rows):
    """Leave statements to the user, each with the words of the page where they are its own."""
    pages = plain("\n".join([found.text, *found.whole]))
    for said, page in rows.items():
        found.open.append(said)
        if page.strip() and plain(page) in pages:
            found.says[said] = page.strip()


def own_price(said, request):
    """Whether every amount of a statement is one the user gave.

    The price of the user's own tour was held against that of another company (2026-12-30).
    """
    held = {one for one in amounts(said) if one >= 1000}
    return bool(held) and held <= set(amounts(request))


def _asked(call):
    """The words of the user, from which a fact of the file may come too."""
    return document_tools.owner_request(call)


async def checked(call, inference, found, text, now, tables=None, under=None):
    """The corrections for a finished text, each held up by a page or by the text itself.

    ``tables`` has the row and column of a cell, ``under`` the title a point stands under; one
    that stands under nothing it could be checked with is passed over.
    """
    if found is None:
        return []
    tables, strange, refused = tables or {}, {}, {}
    marks = {**(under or {}), **tables}
    found.alone = {} if under is None else under | {"": ""}

    def listed(said):
        return (f"[{marks[said]}] " if said in marks else "") + said

    rows = [
        said
        for said in dict.fromkeys([*tables, *statements(text)])
        if marks.get(said) != "" and not own_price(said, _asked(call))
    ]
    pieces = pieces_of(rows)
    found.pieces, counts = len(pieces), dict.fromkeys(VERDICTS, 0)
    try:
        async with working(document_tools.seconds_left(call, CHECK_SECONDS)):
            for piece in pieces[:MOST_PIECES]:
                evidence = evidence_for(found, [listed(said) for said in piece])
                known, pages = f"{evidence}\n{_asked(call)}", plain(evidence)
                shown = "\n".join(
                    f"s{number}: {listed(said)}" for number, said in enumerate(piece, 1)
                )
                raw, _ = await inference.plan(
                    [
                        dict(
                            role="user",
                            content=f"{CHECK_TASK}\nThe statements:\n{shown}",
                        )
                    ],
                    schema=check_schema(len(piece)),
                    evidence=(evidence.encode(),),
                    now=now,
                )
                answer = document_tools.decode_plan(raw)
                found.read += 1
                for number, said in enumerate(piece, 1):
                    row = answer[f"s{number}"]
                    counts[row["verdict"]] += 1
                    item = read_row(row, said)
                    if row["verdict"] == "wrong" and sound(
                        item, text, pages, evidence, listed(said)
                    ):
                        found.changed.append((said, item["fix"]))
                    elif row["verdict"] == "wrong":
                        refused[said] = item
                    elif row["verdict"] == "unclear":
                        _tell(found, {said: row["page"]})
                    elif missing := strangers(said, known):
                        # A task of a lesson, which no page has either, names nothing to look up.
                        strange[said] = missing
            if refused:
                await doubted(call, inference, found, refused, listed, now)
            if strange:
                await looked_again(call, inference, found, strange, listed, now)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        settled = {*found.open, *(said for said, _ in found.changed)}
        left = [one for one in refused if one not in settled]
        _tell(found, {one: refused[one]["evidence"] for one in left})
        found.unseen += [
            said for said in strange if said not in {*found.unseen, *settled}
        ]
        # What was found before stays; a file is never lost over its check.
        LOGGER.warning("file_knowledge_check_failed error=%s", type(error).__name__)
    found.checked = found.read == found.pieces
    LOGGER.info(
        "file_knowledge_checked read=%d of=%d verdicts=%s kept=%d open=%d unseen=%d",
        found.read,
        found.pieces,
        counts,
        len(found.changed),
        len(found.open),
        len(found.unseen),
    )
    return found.changed


def notes(found):
    """What the answer says about the search, with the links."""
    if found is None:
        return []
    links = "; ".join(
        f"{row['title']} ({row['url']})"
        for row in {row["url"]: row for row in found.sources}.values()
    )
    lines = [f"Đã tra web khi viết, nguồn: {links}."]
    if found.changed:
        lines.append(
            f"Đối chiếu với nguồn đã sửa {len(found.changed)} chỗ trong bản nháp."
        )
    if found.open:
        shown = "; ".join(
            f"“{said.rstrip(' .;')}”"
            + (f" (trang ghi: “{page.rstrip(' .;')}”)" if page else "")
            for said in found.open[:MOST_OPEN]
            for page in [found.says.get(said, "")]
        )
        lines.append(f"Nguồn nói khác nhau hoặc chưa rõ, bạn xem lại: {shown}.")
    if found.unseen:
        shown = "; ".join(
            f"“{said.rstrip(' .;')}”" for said in found.unseen[:MOST_OPEN]
        )
        more = len(found.unseen) - MOST_OPEN
        lines.append(
            f"Các trang đã đọc không nói tới, model viết theo trí nhớ, bạn kiểm tra lại: {shown}"
            + (f" và {more} câu khác." if more > 0 else ".")
        )
    if not found.read:
        lines.append("Chưa đối chiếu lại được bản viết xong với nguồn, hãy đọc kỹ.")
    elif not found.checked:
        lines.append(
            f"Mới đối chiếu với nguồn {found.read}/{found.pieces} phần đầu của bài, phần còn "
            "lại hãy đọc kỹ."
        )
    return lines


# How the lines of ``notes`` begin that the user must see, whoever words the answer.
SHOWN_NOTES = (
    "Đã tra web khi viết, nguồn: ",
    "Nguồn nói khác nhau hoặc chưa rõ, ",
    "Các trang đã đọc không nói tới, ",
    "Chưa đối chiếu lại được bản viết xong",
    "Mới đối chiếu với nguồn ",
    plan_review.UNSOURCED_PEOPLE,
    NOT_DRAWN,
)


# One source in the first of these lines, and how many of them the answer names.
SOURCE = re.compile(r"(?:nguồn: |; )(.+?) \((https?://[^\s;]+)\)(?=;|\.?$)")
MOST_SHOWN = 4


def linked(sources):
    """The sources as links to press; eight bare addresses filled half the screen."""
    shown = ", ".join(
        f"[{re.sub(r'[][]', '', title)}]({address})"
        for title, address in sources[:MOST_SHOWN]
    )
    more = len(sources) - MOST_SHOWN
    return f"Nguồn đã tra khi viết: {shown}" + (
        f" và {more} trang khác." if more > 0 else "."
    )


def warned_of(answer, names):
    """True when the answer itself says of each of these people that they have to be checked.

    A warning about a price, or about one of two people, leaves the others unsaid; telling them
    twice does less harm than not telling them.
    """
    warned = " ".join(
        plain(sentence)
        for sentence in re.split(r"(?<=[.!?…;])\s+|\n+", answer)
        if warns(re.sub(r"(?i)không cần (?:phải )?kiểm tra", " ", sentence))
    )
    return all(plain(name) in warned for name in names)


def with_notes(answer, told):
    """The answer with the notes of the check it left out, or None when it has them all.

    Live 2026-12-29: CORE described a deck slide by slide and named none of its sources, so the
    statements to look at again would have been lost with them. ``told``: what the file tools
    gave back.
    """
    if not answer.strip():
        return None
    said, left = plain(answer), []
    for line in dict.fromkeys(told.split("\n")):
        if not line.startswith(SHOWN_NOTES) or plain(line) in said:
            continue
        links = SOURCE.findall(line)
        if links:
            enough = min(MOST_SHOWN, len(links))
            if sum(address in answer for _, address in links) < enough:
                left.append(linked(links))
            continue
        quotes = re.findall(r"“([^”]+)”", re.sub(r"\(trang ghi: “[^”]*”\)", "", line))
        # A person named in the answer is not yet a person the user was told to check.
        silent = line.startswith(plan_review.UNSOURCED_PEOPLE) and not warned_of(
            answer, quotes
        )
        if silent or not quotes or not all(plain(quote) in said for quote in quotes):
            left.append(line)
    return "\n\n".join([answer.rstrip(), *left]) if left else None
