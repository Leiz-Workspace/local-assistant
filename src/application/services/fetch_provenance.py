"""Decide whether a model-chosen web.fetch URL came from the owner or from web.search.

ADR-203 §9 (audit 2026-12-04): a URL the model builds itself can carry memory, attachment or
evidence text to any public host in its path, query or even trailing punctuation. A fetch is
therefore allowed only when the exact request the fetcher would make (``public_url(...).url``
after ``tool_fetch``'s own steps: lower-case host, "/" for an empty path) equals the request
for a URL the owner typed or a URL a completed web.search step returned as a validated hit.
Comparing the sent bytes, not a loosened key, leaves the model no characters of its own to
choose; every allowed variant (trailing punctuation cut, a bare host's root page) is derived
from the owner's own text.

The second half bounds a fetched page for the agent loop (audit round 13, finding 9): the
head of the page, then the part a URL fragment or the request's words point at, never the
tail, which on a web page is mostly references and footers.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import unquote, urlsplit

# A pasted address in the owner's text: an http(s) URL, or a bare host with an optional path.
# A token stops before "](", so the label and the target of a markdown link
# "[https://a/b](https://a/b)" are two tokens; "(" alone (Wikipedia titles) stays inside.
URL_TOKEN = re.compile(r"https?://(?:(?!\]\()[^\s<>\"'`])+", re.IGNORECASE)
BARE_TOKEN = re.compile(
    r"(?<![\w@./:%-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r"(/(?:(?!\]\()[^\s<>\"'`])*)?",
    re.IGNORECASE,
)
MAX_TOKENS = 64
MAX_TRIMS = 8


def message_text(message: Any) -> str:
    """The text of one chat message, including the text parts of a list content."""
    content = message.get("content") if isinstance(message, Mapping) else None
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(
            part.get("text", "")
            for part in content
            if isinstance(part, Mapping) and isinstance(part.get("text"), str)
        )
    return ""


def owner_text(messages: Any) -> str:
    """Text the owner typed in this request (user turns only, never assistant or tool text)."""
    if not isinstance(messages, (list, tuple)):
        return ""
    return "\n".join(
        message_text(item)
        for item in messages
        if isinstance(item, Mapping) and item.get("role") == "user"
    )


def https_request(url: str) -> tuple[str, bool] | None:
    """The fetch argument as ``tool_fetch`` sends it, before ``fetch_address``; None if empty.

    Shared by ``tool_fetch`` and ``fetch_target`` so provenance compares exactly the bytes
    the tool sends. Surrounding whitespace and the <...> of a pasted link are dropped. The
    scheme is matched without case ("Https://" from a phone keyboard), http is upgraded to
    https (the flag is True then) and a bare host gets "https://". Any other scheme is kept
    as written, so the strict policy check refuses it.
    """
    value = url.strip().strip("<>").strip()
    if not value:
        return None
    scheme, separator, rest = value.partition("://")
    if not separator:
        return "https://" + value, False
    if scheme.lower() == "http":
        return "https://" + rest, True
    if scheme.lower() == "https":
        return "https://" + rest, False
    return value, False


def fetch_target(url: Any) -> str | None:
    """The exact request URL ``ChatTools.tool_fetch`` would make for this argument, or None."""
    from apps.harness.chat_tools import fetch_address
    from src.application.services.web_fetch_policy import public_url

    if not isinstance(url, str):
        return None
    request = https_request(url)
    if request is None:
        return None
    value = request[0]
    try:
        # BoundedWebFetcher requests public_url(...).url, so that is what is compared.
        return public_url(fetch_address(value)).url
    except Exception:
        return None


def trims(token: str) -> list[str]:
    """The token and its forms with trailing sentence punctuation cut, one character at a time."""
    forms = [token]
    while len(forms) <= MAX_TRIMS and forms[-1]:
        last = forms[-1][-1]
        if not unicodedata.category(last).startswith("P"):
            break
        forms.append(forms[-1][:-1])
    return [form for form in forms if form]


def newest(tokens: Iterable[str]) -> list[str]:
    """The last MAX_TOKENS distinct tokens: the owner's latest messages come last."""
    kept: dict[str, None] = {}
    for token in reversed(list(tokens)):
        if len(kept) >= MAX_TOKENS:
            break
        kept.setdefault(token, None)
    return list(kept)


def owner_targets(text: str) -> set[str]:
    """Every request the owner's own text names, in the exact form the fetcher sends.

    The caps keep the newest distinct tokens, so earlier turns full of file names or links
    never push out the address the latest message asks for.
    """
    tokens = newest(match[0] for match in URL_TOKEN.finditer(text))
    bare = newest(
        match[1] + (match[2] or "")
        for match in BARE_TOKEN.finditer(URL_TOKEN.sub(" ", text))
    )
    forms = []
    for token in bare:
        forms.append(token)
        if "/" not in token and not token.lower().startswith("www."):
            # A bare host also names its root page with "www.".
            forms.append("www." + token)
    targets = set()
    for token in [*tokens, *forms]:
        for form in trims(token):
            target = fetch_target(form)
            if target is not None:
                targets.add(target)
    return targets


def search_targets(urls: Iterable[Any]) -> set[str]:
    """The exact fetch addresses of the validated hit URLs a web.search step returned."""
    return {target for target in map(fetch_target, urls) if target is not None}


def fetch_url_trusted(url: Any, trusted: set[str]) -> bool:
    """True when the fetch tool would send exactly one of the trusted addresses."""
    target = fetch_target(url)
    return target is not None and target in trusted


NEAR = 0.85


def nearest_target(url: Any, trusted: set[str]) -> str | None:
    """The one trusted address a mistyped address stands for, or None (ADR-233).

    Live 2026-12-27 the model copied two search results with a wrong ending and was refused
    twice. Only an address the turn already trusts is returned, and only for the same site.
    """
    target = fetch_target(url)
    if target is None or target in trusted:
        return None
    host = urlsplit(target).netloc
    ranked = sorted(
        (
            (SequenceMatcher(None, target, known, autojunk=False).ratio(), known)
            for known in trusted
            if urlsplit(known).netloc == host
        ),
        reverse=True,
    )
    if not ranked or ranked[0][0] < NEAR:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.05:
        return None
    return ranked[0][1]


# Bounding a fetched page for the agent loop (audit round 13, finding 9).
PAGE_GAP = "\n[… part of the web page omitted; the part matching the request follows]\n"
PAGE_END = "\n[rest of the web page cut to fit; use the text shown]"
# The head keeps the title, the URL lines and the lead; the request's part gets the rest.
HEAD_SHARE = 3 / 8
# A match this close to the end of the plain head is not shown well enough by the head alone.
MIN_SHOWN = 2048
FRAGMENT_WEIGHT = 10.0
MIN_SCORE = 0.5
MAX_FRAGMENTS = 4
MAX_TERMS = 32
# A term found more often than this cannot point at one part of the page.
MAX_HITS = 64
MAX_FRAGMENT_HITS = 4096
BACK_OFF = 300
# Words that ask for a read rather than name what to look for.
REQUEST_WORDS = frozenset(
    "trang này đó kia đọc xem giúp mình tôi tớ bạn cho biết hãy theo của và là với về tóm tắt "
    "nói gì nào thế bao nhiêu có không được nhé nha ạ link web bài viết url "
    "the this that page site read tell me please what which how many much about from with "
    "according summarize summary show find give".split()
)


# The page_focus of the web.fetch step the agent loop is running. The loop's tool call carries
# only the URL, so this tells tool_fetch which part of a page longer than its 32 KB slot to
# keep. It only steers which bytes are kept; it never decides what is fetched or trusted.
FETCH_FOCUS: ContextVar[tuple[tuple[str, ...], tuple[str, ...]] | None] = ContextVar(
    "fetch_focus", default=None
)


def latest_owner_text(messages: Any) -> str:
    """The text of the newest user message only."""
    if not isinstance(messages, (list, tuple)):
        return ""
    for item in reversed(messages):
        if isinstance(item, Mapping) and item.get("role") == "user":
            return message_text(item)
    return ""


def fold(text: str) -> str:
    """NFC and lower case, so typed words and page text compare alike."""
    return unicodedata.normalize("NFC", text).lower()


def fragment_phrase(url: str) -> str | None:
    """The words a URL's #fragment names ("#Dân_số" -> "dân số"), or None."""
    fragment = url.partition("#")[2]
    phrase = " ".join(unquote(fragment).replace("_", " ").split())
    if not 2 <= len(phrase) <= 100 or not any(ch.isalnum() for ch in phrase):
        return None
    return fold(phrase)


def request_terms(text: str) -> tuple[str, ...]:
    """Distinctive words of a request: word pairs and long words, minus addresses and asks."""
    text = BARE_TOKEN.sub(" ", URL_TOKEN.sub(" ", text))
    words = re.findall(r"\w+", fold(text))
    terms: dict[str, None] = {}
    for first, second in zip(words, words[1:]):
        if first not in REQUEST_WORDS and second not in REQUEST_WORDS:
            terms.setdefault(f"{first} {second}", None)
    for word in words:
        if len(word) >= 4 and word not in REQUEST_WORDS:
            terms.setdefault(word, None)
    return tuple(terms)[:MAX_TERMS]


def page_focus(url: Any, messages: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What a fetched page's cut should keep: fragment phrases and the request's words.

    The fragments come from the fetch argument and from every owner-typed URL that names
    the same request; the words come from the newest user message.
    """
    phrases: dict[str, None] = {}
    target = fetch_target(url)
    if target is not None:
        candidates = [url]
        for token in newest(
            match[0] for match in URL_TOKEN.finditer(owner_text(messages))
        ):
            if "#" in token:
                candidates.extend(
                    form for form in trims(token) if fetch_target(form) == target
                )
        for candidate in candidates:
            phrase = fragment_phrase(candidate)
            if phrase is not None:
                phrases.setdefault(phrase, None)
    return (
        tuple(phrases)[:MAX_FRAGMENTS],
        request_terms(latest_owner_text(messages)),
    )


def cut_bytes(text: str, limit: int) -> str:
    """At most limit UTF-8 bytes of text, never splitting a character."""
    return text.encode("utf-8")[: max(0, limit)].decode("utf-8", "ignore")


def page_hits(
    folded: str, phrases: Iterable[str], terms: Iterable[str]
) -> list[tuple[int, str, float]]:
    """Sorted (position, term, weight) of every bounded match; a fragment outweighs words.

    A fragment names a section, so it is kept however often its words recur there.
    """
    found = []
    for fixed, cap in ((FRAGMENT_WEIGHT, MAX_FRAGMENT_HITS), (None, MAX_HITS)):
        for term in phrases if fixed else terms:
            pattern = re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)")
            positions = []
            for match in pattern.finditer(folded):
                positions.append(match.start())
                if len(positions) > cap:
                    break
            if not positions or len(positions) > cap:
                continue
            # Each term adds the share of its matches a window holds: a term gathered in one
            # section points there, a term spread over the page points nowhere.
            weight = (fixed or 1.0) / len(positions)
            found.extend((position, term, weight) for position in positions)
    found.sort()
    return found


# The line web_pdf.page_text writes above each page.
PDF_PAGE = re.compile(r"^\[Trang \d+\]$", re.MULTILINE)


def best_window(found, low, high, span, end):
    """Best (score, start) of windows that start at a match in [low, high), counted to end.

    A window scores the weights of the matches in [start, start + span) before end; two
    pointers keep this linear in the number of matches.
    """
    best: tuple[float, int | None] = (0.0, None)
    score, right = 0.0, 0
    for left, (start, _, weight) in enumerate(found):
        if start >= high:
            break
        right = max(right, left)
        while right < len(found) and found[right][0] < min(start + span, end):
            score += found[right][2]
            right += 1
        if start >= low and right > left and score > best[0]:
            best = (score, start)
        if right > left:
            score -= weight
    return best


def page_excerpt(
    text: str, limit: int, phrases: Iterable[str] = (), terms: Iterable[str] = ()
) -> tuple[str, bool]:
    """Cut a fetched page to at most limit UTF-8 bytes; True when anything was cut.

    The plain cut is the head. When the fragment or the request's words score better
    beyond what the head shows than inside it, the head shrinks to HEAD_SHARE and the rest
    of the budget starts at the sentence before the best match. The tail is never kept.
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    # A page tool_fetch already cut to its slot ends with PAGE_END; it gets one marker.
    text = text.removesuffix(PAGE_END)
    raw = text.encode("utf-8")
    room = max(0, limit - len(PAGE_END.encode()))
    head = cut_bytes(text, room)
    phrases, terms = tuple(phrases), tuple(terms)
    folded = fold(text)
    if not (phrases or terms) or len(folded) != len(text):
        # Offsets found in the folded text must index the page itself.
        return head + PAGE_END, True
    found = page_hits(folded, phrases, terms)
    split = cut_bytes(text, int(room * HEAD_SHARE))
    window = room - len(split.encode()) - len(PAGE_GAP.encode())
    # Character spans of the byte budgets, by the page's own bytes per character.
    ratio = len(raw) / len(text)
    span = int(window / ratio)
    shown = max(len(split), len(head) - int(MIN_SHOWN / ratio))
    inside = best_window(found, len(split), shown, span, len(head))
    if not phrases:
        # Words alone are a weak signal. A part of the plain head that repeats them keeps the
        # head (live 2026-12-05: the request's words picked a later pinnacle-height table
        # over the main table near the top), but a term the head names only once, such as a
        # table-of-contents or menu label, does not count against the section it names.
        counts = Counter(term for position, term, _ in found if position < len(head))
        repeated = [hit for hit in found if hit[0] >= len(head) or counts[hit[1]] > 1]
        inside = max(
            inside,
            best_window(repeated, 0, shown, span, len(head)),
            key=lambda best: best[0],
        )
    outside = best_window(found, shown, len(text), span, len(text))
    if outside[1] is None or outside[0] < MIN_SCORE or outside[0] <= inside[0]:
        return head + PAGE_END, True
    start = outside[1]
    before = text[max(len(split), start - BACK_OFF) : start]
    stop = max(before.rfind(". "), before.rfind("\n"))
    if stop >= 0:
        start -= len(before) - stop - 1
    elif before.rfind(" ") >= 0:
        start -= len(before) - before.rfind(" ") - 1
    part = text[start:].lstrip()
    # A PDF passage keeps the number of the page it is on; web pages have no such lines.
    labels = PDF_PAGE.findall(text[:start])
    if labels and not PDF_PAGE.match(part):
        part = f"{labels[-1]}\n{part}"
    part = cut_bytes(part, window)
    # A part that reaches the end of the page leaves its unused bytes to the head.
    spare = window - len(part.encode())
    split = cut_bytes(text[:start], len(split.encode()) + spare)
    return split + PAGE_GAP + part + PAGE_END, True
