"""Decide whether a model-chosen web.fetch URL came from the owner or from web.search.

ADR-203 §9 (audit 2026-12-04): a URL the model builds itself can carry memory, attachment or
evidence text to any public host in its path, query or even trailing punctuation. A fetch is
therefore allowed only when the exact request the fetcher would make (``public_url(...).url``
after ``tool_fetch``'s own steps: lower-case host, "/" for an empty path) equals the request
for a URL the owner typed or a URL a completed web.search step returned as a validated hit.
Comparing the sent bytes, not a loosened key, leaves the model no characters of its own to
choose; every allowed variant (trailing punctuation cut, a bare host's root page) is derived
from the owner's own text.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

# A pasted address in the owner's text: an http(s) URL, or a bare host with an optional path.
URL_TOKEN = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
BARE_TOKEN = re.compile(
    r"(?<![\w@./:%-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r"(/[^\s<>\"'`]*)?",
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


def fetch_target(url: Any) -> str | None:
    """The exact request URL ``ChatTools.tool_fetch`` would make for this argument, or None."""
    from apps.harness.chat_tools import fetch_address
    from src.application.services.web_fetch_policy import public_url

    if not isinstance(url, str):
        return None
    value = url.strip().strip("<>").strip()
    if not value:
        return None
    if value.lower().startswith("http://"):
        value = "https://" + value[7:]
    elif "://" not in value:
        value = "https://" + value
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
