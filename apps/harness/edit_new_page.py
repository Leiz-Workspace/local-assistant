"""One new page in a deck: the model writes its words, the host copies, places and fills it.

The planner copied a page, deleted it again and wrote over its neighbour, because every step
moves the number of the pages after it (measured 2026-12-31).
"""

import io
import re

from apps.harness.edit_plan_checks import (
    COPIES,
    NEW_PAGE,
    PAGE_PLACE,
    TAKES_AWAY,
    THANKS,
    fold,
    real_thanks,
)

DECK_CHARS = 8000
MAX_LINES = 6
PAGE_TASK = (
    "A user wants a change in a slide deck (deck: its pages, counted from 1). Vietnamese may be "
    "typed without accents.\n"
    "one_new_page: true when the message asks to add exactly one new page and nothing else; "
    "false for several pages, a change of a page that is there, a picture, or a copy of a page.\n"
    "title: the title of the new page in the language of the deck, without a page number.\n"
    "lines: what stands on it, one short complete sentence or question each, 3 to 5 of them, "
    "written from what the deck and the message say; for a page of thanks or good-bye at most "
    "one. The words the user gives are used as they are. Never a price, date, name, address or "
    "phone number that neither the deck nor the message has; write …… for it.\n"
    "after: the number of the page that the new one follows; the last page when the message "
    "names no place."
)
PAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "one_new_page": {"type": "boolean"},
        "title": {"type": "string", "maxLength": 90},
        "lines": {
            "type": "array",
            "items": {"type": "string", "maxLength": 200},
            "maxItems": MAX_LINES,
        },
        "after": {"type": "integer"},
    },
    "required": ["one_new_page", "title", "lines", "after"],
    "additionalProperties": False,
}


def asks_for_page(said):
    """Whether a message may ask for one new page; the question to the model decides."""
    plain = fold(said)
    return bool(
        NEW_PAGE.search(plain)
        and not COPIES.search(plain)
        and not TAKES_AWAY.search(plain)
    )


def asks_for_thanks(facts, said):
    """Whether words of thanks are to go to a last page that has no list to take them.

    "Trang cuối cùng thêm lời cảm ơn" about a page of six cards had no place to be written
    (measured 2026-12-31).
    """
    plain, pages = fold(said), pages_of(facts)
    if len(pages) < 2 or not re.search(
        r"\b(?:them|bo sung|add)\b.*\b(?:cam on|thank)", plain
    ):
        return False
    last = pages[max(pages)]
    return (
        bool(re.search(r"\b(?:cuoi|last|ket)\b", plain))
        and list_boxes(last) != ["ph1"]
        and not THANKS.search(fold(" ".join(last.values())))
    )


THANKS_PAGE = {"one_new_page": True, "title": "Lời cảm ơn", "lines": [], "after": 0}


def pages_of(facts):
    """{page from 0: {label: text}} of the text boxes of a deck."""
    pages = {}
    for place, text in facts.places.items():
        if isinstance(place, tuple):
            pages.setdefault(place[0], {})[place[1]] = str(text)
    return pages


def deck_text(facts):
    """The pages as the model reads them."""
    return "\n".join(
        f"page {page + 1}: " + " | ".join(t for t in boxes.values() if t.strip())
        for page, boxes in sorted(pages_of(facts).items())
    )[:DECK_CHARS]


def has_list_layout(content):
    """Whether the deck has a layout with a title and one list."""
    import aevra_office
    import pptx

    return aevra_office.list_layout(pptx.Presentation(io.BytesIO(content))) is not None


def list_boxes(boxes):
    """The labels of the boxes besides the title."""
    return [label for label in boxes if label != "ph0"]


def model_page(facts, count, thanks, place, listed=False):
    """(page to copy, box for the lines), or None when no page of the deck fits.

    ``listed``: the deck has a layout for a list, which beats a page with a picture on it.
    """
    pages = pages_of(facts)
    if thanks and count > 1:
        rest = list_boxes(pages.get(0, {}))
        if "ph0" in pages.get(0, {}) and len(rest) == 1 and rest[0].startswith("ph"):
            return 0, rest[0]
    plain = [
        page
        for page, boxes in pages.items()
        if page and "ph0" in boxes and list_boxes(boxes) == ["ph1"]
    ]
    if listed and all(page in facts.pictured for page in plain):
        return min(max(place - 1, 0), count - 1), "ph1"
    if not plain:
        return None
    page = min(plain, key=lambda n: (n in facts.pictured, abs(n - place), n))
    return page, "ph1"


def new_page_plan(answer, facts, said, listed=False):
    """The operations of the page in ``answer``, or None to leave the wish to the planner."""
    if not answer or answer["one_new_page"] is not True:
        return None
    pages = pages_of(facts)
    count = max(pages, default=-1) + 1
    title = " ".join(answer["title"].split())
    lines = [" ".join(line.split()).strip("-•* ") for line in answer["lines"]]
    lines = [line for line in dict.fromkeys(lines) if line and line != title]
    if not count or not title:
        return None
    plain = fold(said)
    thanks = bool(THANKS.search(plain) and THANKS.search(fold(title)))
    if thanks:
        old = " | ".join(
            fold(text) for boxes in pages.values() for text in boxes.values()
        )
        lines = [
            line
            for line in lines
            if not re.search(r"…|\.{4}", line)
            and not all(part.strip(" .") in old for part in fold(line).split(":"))
        ][:1]
    elif not lines:
        return None
    place = answer["after"] if 0 < answer["after"] <= count else count
    if found := PAGE_PLACE.search(plain):
        named = {"cuoi": count, "last": count, "dau": 1, "first": 1}
        page = named.get(found["page"]) or int(found["page"])
        if not 1 <= page <= count:
            return None
        place = page if found["side"] in ("sau", "after") else page - 1
    elif re.search(
        r"\b(?:trang|slide|page) (?:moi )?cuoi\b|\blast (?:page|slide)\b", plain
    ):
        place = count
    chosen = model_page(facts, count, thanks, place, listed)
    if chosen is None:
        return None
    source, box = chosen
    page = {"op": "set_shape_text", "slide": source + 1}
    copied = (source, box) in facts.places and not (listed and source in facts.pictured)
    ops = [
        {"op": "duplicate_slide", "from": source}
        | ({} if copied or thanks else {"list": True}),
        {**page, "shape": "ph0", "text": title},
        {**page, "shape": box, "text": "\n".join(lines)},
    ]
    if place != source + 1:
        ops.append({"op": "move_slide", "from": source + 1, "to": place})
    return real_thanks(ops)
