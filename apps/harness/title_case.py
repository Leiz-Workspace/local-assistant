"""Titles with a capital on every word, written the Vietnamese way.

Measured 2026-12-30: each slide of a deck was named like "Lợi Ích Về Môi Trường Và Không Khí".
Only the names keep their capitals, and which words are names is for CORE to say. Its answer
stands only when it has the same letters, so no word of a title can change.
"""

from __future__ import annotations

import re

from apps.harness import request_intent

QUESTION = (
    "Each title below has a capital letter on every word. Write each one again by the rules of "
    "Vietnamese spelling: a capital on the first word, on proper names (people, places, "
    "organisations, brands, holidays) and on short forms such as AI; every other word in small "
    "letters. Change no word, sign or number, and keep the order. One answer for each title."
)
WORD = re.compile(r"[^\W\d_]+")
LEAST_WORDS, MOST_TITLES = 4, 30


def every_word_capital(title):
    """Whether a Vietnamese title has a capital on each word, and is not all in capitals."""
    words = WORD.findall(title)
    return (
        len(words) >= LEAST_WORDS
        and not title.isascii()
        and not title.isupper()
        and all(word[0].isupper() for word in words)
    )


async def right_titles(inference, titles, request):
    """{title: the same title with the right capitals}; one the user typed stays."""
    wrong = [
        title
        for title in dict.fromkeys(titles)
        if every_word_capital(title) and title not in request
    ][:MOST_TITLES]
    if not wrong:
        return {}
    schema = {
        "type": "object",
        "properties": {
            "titles": {
                "type": "array",
                "minItems": len(wrong),
                "maxItems": len(wrong),
                "items": {"type": "string", "maxLength": 200},
            }
        },
        "required": ["titles"],
        "additionalProperties": False,
    }
    answer = await request_intent.ask(
        inference, "title_case", QUESTION, schema, {"titles": wrong}
    )
    given = (answer or {}).get("titles") or []
    return {
        # The first word had its capital before; one answer of 2026-12-31 left it small.
        title: new[:1].upper() + new[1:]
        for title, new in zip(wrong, given)
        if isinstance(new, str) and new.casefold() == title.casefold()
    }


async def with_right_titles(inference, kind, decoded, request):
    """The plan with the titles of its slides or the headings of its text in the right case."""
    parts = decoded.get("slides" if kind == "pptx" else "blocks") or ()
    key = "title" if kind == "pptx" else "text"
    named = [part for part in parts if kind == "pptx" or part.get("type") == "heading"]
    titles = [decoded.get("title", ""), *(part.get(key) or "" for part in named)]
    right = await right_titles(inference, titles, request)
    if not right:
        return decoded
    fixed = [
        {**part, key: right[part[key]]}
        if any(part is one for one in named) and part.get(key) in right
        else part
        for part in parts
    ]
    title = decoded.get("title", "")
    return {
        **decoded,
        "title": right.get(title, title),
        "slides" if kind == "pptx" else "blocks": fixed,
    }
