"""Readable names in a workbook the model planned: its sheets and its joined-up titles.

Measured 2026-12-30: sheets were called "LichChayBo", "Doanh_Sau" and "Bang Luong", and a column
"Khoảng_lượng_km". The words of the request and of the workbook give the accents back.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import copy
import re

from src.application.services import plan_review
from src.application.services.unaccented_request import is_unaccented

JOINED = re.compile(r"[^\W_]+(?:_[^\W_]+)+")
REFUSED = re.compile(r"[\[\]:*?/\\']")
MOST_CHARS = 31


def spaced(name):
    """ "LichChayBo" and "Doanh_Sau" as separate words."""
    return " ".join(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name.replace("_", " ")).split())


def in_known_words(name, texts):
    """``name`` in the accented words of ``texts``, or None; a name with accents only parts."""
    if not name.isascii():
        return spaced(name)
    return plan_review.in_words_of(spaced(name), texts)


def sheet_title(name, texts, title, alone):
    """A name for a sheet, or the same one when it reads well or nothing better is known."""
    if not name.isascii() and "_" not in name:
        return name
    words = spaced(name)
    known = in_known_words(name, texts)
    if known is None and alone and len(words.split()) > 1 and not title.isascii():
        known = title
    known = REFUSED.sub(" ", known or words)
    if len(known) > MOST_CHARS:
        known = known[: MOST_CHARS + 1].rsplit(" ", 1)[0]
    return " ".join(known.split()) or name


def renamed(text, names, titles):
    """A formula or a range with the new names of the sheets and the columns it reads."""
    for old, new in names.items():
        text = re.sub(
            rf"(?:'{re.escape(old)}'|(?<![\w'.]){re.escape(old)})!",
            lambda _, new=new: f"'{new}'!",
            text,
        )
    for old, new in titles.items():
        text = text.replace(f"{old}]", f"{new}]")
    return text


def with_readable_names(decoded, request):
    """The decoded workbook plan with names a reader of Vietnamese can read.

    A request that has such names itself, is not in Vietnamese or was typed without accents
    keeps what was planned.
    """
    if "_" in request or request.isascii() or is_unaccented(request.lower()):
        return decoded
    fixed = copy.deepcopy(decoded)
    title = plan_review.readable_title(str(fixed.get("title") or ""), request)
    cells = [
        (row, place, cell.get("value") if type(cell) is dict else cell)
        for sheet in fixed["sheets"]
        for row in sheet["rows"]
        for place, cell in enumerate(row)
    ]
    shown = [value for _, _, value in cells if type(value) is str]
    texts = [text for text in (request, title, *shown) if not text.isascii()]
    titles = {}
    for value in dict.fromkeys(shown):
        if JOINED.fullmatch(value.strip()):
            titles[value] = in_known_words(value.strip(), texts) or spaced(value)
    names, taken = {}, {sheet["name"].casefold() for sheet in fixed["sheets"]}
    for sheet in fixed["sheets"]:
        new = sheet_title(sheet["name"], texts, title, len(fixed["sheets"]) == 1)
        if new != sheet["name"] and new.casefold() not in taken:
            taken.add(new.casefold())
            names[sheet["name"]] = new
    if not names and not titles:
        return decoded
    for row, place, value in cells:
        cell = row[place]
        if type(cell) is dict and type(cell.get("formula")) is str:
            row[place] = {**cell, "formula": renamed(cell["formula"], names, titles)}
        elif type(value) is str:
            new = titles.get(value, value)
            if value.startswith("="):
                new = renamed(value, names, titles)
            row[place] = {**cell, "value": new} if type(cell) is dict else new
    for sheet in fixed["sheets"]:
        sheet["name"] = names.get(sheet["name"], sheet["name"])
        for chart in sheet.get("charts") or ():
            for key in ("data", "categories", "anchor"):
                if type(chart.get(key)) is str:
                    chart[key] = renamed(chart[key], names, {})
    return fixed
