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
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import quote
from uuid import uuid4

from apps.harness import document_tools, search_pages
from src.application.services import plan_review, writing_templates
from src.application.services.fetch_provenance import page_excerpt, request_terms
from src.application.services.file_claim_guard import fold

LOGGER = logging.getLogger(__name__)
NEED_SECONDS, SEARCH_SECONDS, CHECK_SECONDS = 30, 45, 240
# The owner's searches share four a minute with the chat.
MOST_SEARCHES, SOURCE_CHARS = 2, 6000
# Measured 2026-12-29: the first pages of a search were a course shop, a quiz and filler, while
# the encyclopedia had the article for all seven subjects tried, other spellings included.
ARTICLE = "https://vi.wikipedia.org/wiki/"
MOST_ARTICLES, ARTICLE_BYTES, ARTICLE_SECONDS = 2, 14000, 12
MASTHEAD = "Bách khoa toàn thư mở Wikipedia"
# A long work is read in pieces, each against all the pages; the rest is said to be unread.
PIECE_CHARS, MOST_PIECES = 9000, 10
PRIVATE = re.compile(r"\d[\d .-]{7,}\d|@|https?:")
FIGURE = re.compile(r"\d+(?:[.,]\d+)*")
# Measured 2026-12-29: with thinking the writer put the marks of the evidence into an essay.
SOURCE_MARK = re.compile(r"\s*\[S\d+\]")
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
    "chắc chắn đúng, không thì bỏ. Viết bằng lời của mình, không chép nguyên câu, không ghi mã "
    "nguồn vào tệp. Không đưa vào tệp tên, địa chỉ, cách liên hệ của bệnh viện, công ty, trường "
    "học đăng trang đó."
)
CHECK_TASK = (
    "Host task: compare the text of a file with the web pages in the evidence. Reply with one "
    "JSON object.\n"
    "wrong: every statement in the text that a page contradicts, and every statement that "
    "contradicts itself or another one in the text. Look at each year, number, name, place, "
    "who did what, cause and result. For each:\n"
    "- quote: the wrong words copied letter for letter from the text, one whole sentence or "
    "clause;\n"
    "- evidence: the words of the page that show it, copied letter for letter, at most 30 "
    "words; empty when the text only contradicts itself;\n"
    "- fix: the whole quote again with only the wrong words changed to what the page says; "
    "never empty, never a part of the quote alone.\n"
    "A statement the pages do not mention is not wrong. A difference in wording is not wrong. "
    "Usually the list is short, and it may be empty.\n"
)
CHECK_SCHEMA = writing_templates.strict(
    {
        "wrong": {
            "type": "array",
            "maxItems": 12,
            "items": writing_templates.strict(
                {
                    "quote": {"type": "string", "maxLength": 500},
                    "evidence": {"type": "string", "maxLength": 300},
                    "fix": {"type": "string", "maxLength": 600},
                }
            ),
        }
    }
)


@dataclass
class Found:
    """What was looked up for one file."""

    text: str = ""
    sources: list = field(default_factory=list)
    articles: list = field(default_factory=list)
    pages: list = field(default_factory=list)
    changed: list = field(default_factory=list)
    checked: bool = False
    # Pieces of the text that were read against the pages, and how many there are.
    read: int = 0
    pieces: int = 0


def searchable(query):
    """A query that names no phone number, address of a person or link of the user."""
    query = " ".join(query.split())
    return query if len(query) >= 4 and not PRIVATE.search(query) else ""


async def gathered(tools, owner, call, inference, now):
    """The pages for a file that needs facts, or None; they join the evidence of the call."""
    if getattr(call, "read", False) or getattr(call, "sources", None) is not None:
        return None
    state = getattr(getattr(tools, "app", None), "state", None)
    if getattr(state, "web_search_service", None) is None:
        return None
    request = plan_review.read_words(document_tools.owner_request(call))
    try:
        async with asyncio.timeout(document_tools.seconds_left(call, NEED_SECONDS)):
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
    await asyncio.gather(
        articles(tools, call, names, request, found),
        searched(tools, owner, call, queries, found),
    )
    found.text = "\n\n".join([*found.articles, *found.pages])
    if not found.text:
        return None
    call.pages = (f"{GUIDE}\n\n{found.text}".encode(),)
    return found


async def articles(tools, call, names, request, found):
    """The articles of the encyclopedia, through the same bounded fetcher as /fetch."""
    from apps.harness.chat_tools import fetch_enabled

    fetcher = getattr(tools, "fetcher", None)
    if fetcher is None or not fetch_enabled():
        return
    terms = request_terms(request)
    for name in names:
        address = ARTICLE + quote(name.replace(" ", "_"), safe="")
        try:
            async with asyncio.timeout(
                document_tools.seconds_left(call, ARTICLE_SECONDS)
            ):
                page = await fetcher.fetch(address)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            LOGGER.info(
                "file_knowledge_article_failed code=%s",
                getattr(error, "code", type(error).__name__),
            )
            continue
        if page.final_url in {row["url"] for row in found.sources}:
            continue
        # The list of languages stands before the masthead, the text after it.
        body = page.text.partition(MASTHEAD)[2] or page.text
        text, _ = page_excerpt(body.strip(), ARTICLE_BYTES, (), terms)
        title = " ".join((page.title or name).split())
        found.articles.append(f"[{title}]\nURL: {page.final_url}\n{text}")
        found.sources.append(dict(title=title, url=page.final_url))
    LOGGER.info(
        "file_knowledge_articles asked=%d found=%d", len(names), len(found.articles)
    )


async def searched(tools, owner, call, queries, found):
    """What the searches find, with the best pages opened; one that fails is skipped."""
    from apps.harness.chat_tools import ToolCall

    texts = found.pages
    opening = search_pages.OPEN_PAGES.set(True)
    try:
        async with asyncio.timeout(document_tools.seconds_left(call, SEARCH_SECONDS)):
            for query in queries:
                try:
                    text, result, _ = await tools.tool_search(
                        owner, ToolCall("search", query), uuid4()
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


def plain(text):
    """A text as it is compared: no marks, capitals or punctuation."""
    return " ".join(re.findall(r"\w+", fold(text)))


def sound(item, text, pages):
    """Whether the host accepts one correction.

    Measured 2026-12-29: a deck on Hạ Long lost its right area and number of islands because
    the correction was empty, and "335 km vuông" alone stood where a sentence had been.
    """
    old, fix, proof = item["quote"].strip(), item["fix"].strip(), item["evidence"]
    if len(old) < 8 or old not in text or plain(fix) == plain(old):
        return False
    before, after = plain(old).split(), plain(fix).split()
    same = difflib.SequenceMatcher(None, before, after, False).get_matching_blocks()
    if sum(block.size for block in same) < KEPT_SHARE * max(len(before), len(after)):
        return False
    if proof.strip() and plain(proof) not in pages:
        return False
    # A figure in the correction comes from the page or stood there before.
    known = set(FIGURE.findall(old + " " + proof))
    return set(FIGURE.findall(fix)) <= known


def corrected(value, changes):
    """A copy of a JSON value with each wrong passage replaced in every text."""
    if isinstance(value, str):
        for old, new in changes:
            if not old.endswith((".", ";", ",")):
                new = new.rstrip(" .;,")
            value = value.replace(old, new)
        return SOURCE_MARK.sub("", value)
    if isinstance(value, list):
        return [corrected(item, changes) for item in value]
    if isinstance(value, dict):
        return {key: corrected(item, changes) for key, item in value.items()}
    return value


def split(text):
    """A text in pieces that end with a line."""
    pieces = [""]
    for line in text.split("\n"):
        if pieces[-1] and len(pieces[-1]) + len(line) > PIECE_CHARS:
            pieces.append("")
        pieces[-1] += line + "\n"
    return pieces


async def checked(call, inference, found, text, now):
    """The corrections for a finished text, each held up by a page or by the text itself."""
    if found is None:
        return []
    pages, pieces, stated = plain(found.text), split(text), 0
    found.pieces = len(pieces)
    try:
        async with asyncio.timeout(document_tools.seconds_left(call, CHECK_SECONDS)):
            for piece in pieces[:MOST_PIECES]:
                raw, _ = await inference.plan(
                    [
                        dict(
                            role="user",
                            content=f"{CHECK_TASK}\nThe text of the file:\n{piece}",
                        )
                    ],
                    schema=CHECK_SCHEMA,
                    evidence=(found.text.encode(),),
                    now=now,
                )
                items = document_tools.decode_plan(raw)["wrong"]
                stated, found.read = stated + len(items), found.read + 1
                found.changed += [
                    (item["quote"].strip(), item["fix"].strip())
                    for item in items
                    if sound(item, text, pages)
                ]
    except asyncio.CancelledError:
        raise
    except Exception as error:
        # What was found before stays; a file is never lost over its check.
        LOGGER.warning("file_knowledge_check_failed error=%s", type(error).__name__)
    found.checked = found.read == found.pieces
    LOGGER.info(
        "file_knowledge_checked read=%d of=%d wrong=%d kept=%d",
        found.read,
        found.pieces,
        stated,
        len(found.changed),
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
    if not found.read:
        lines.append("Chưa đối chiếu lại được bản viết xong với nguồn, hãy đọc kỹ.")
    elif not found.checked:
        lines.append(
            f"Mới đối chiếu với nguồn {found.read}/{found.pieces} phần đầu của bài, phần còn "
            "lại hãy đọc kỹ."
        )
    return lines
