"""Take figures the model made up out of the request it wrote for a file (ADR-233).

Measured 2026-12-27: asked for the latest savings rates of five banks, the model searched the
web, found pages that list them, and then wrote a request with rates of its own ("ước lượng dựa
trên xu hướng"). The file was planned from that request and showed them as the banks' rates.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import re

from src.application.services.vietnamese_money import amounts

OPEN = "……"
# Not part of a date, a time, a name such as "E10" or an address.
NUMBER = re.compile(r"(?<![\w/:.,-])\d+(?:[.,]\d+)*(?![\w/:-])(?:\s?%)?")
GROUPED = re.compile(r"\d{1,3}(?:[.,]\d{3})+")
MARK = r"\[S\d{1,2}(?:\s*[,;]\s*S\d{1,2})*\]"
CITATION = re.compile(rf"[ \t]*{MARK}(?:\s*[,;]?\s*{MARK})*")
# "Nguồn số liệu: [S1], [S2]." with its marks taken out.
BARE_SOURCE = re.compile(
    r"^(?P<label>\W*(?:theo )?nguồn[^:\n]{0,40}):[\s,.;]*$",
    re.IGNORECASE | re.MULTILINE,
)
# "hai mươi triệu": amounts in words, which no figure can be compared with.
WORDED = re.compile(
    r"\b(?:một|hai|ba|bốn|tư|năm|sáu|bảy|tám|chín|mười|mươi|lăm|rưỡi|trăm)\s+"
    r"(?:trăm|nghìn|ngàn|triệu|tỷ|tỉ)\b|"
    r"\b(?:mot|hai|ba|bon|nam|sau|bay|tam|chin|muoi|lam|tram) (?:tram|nghin|ngan|trieu|ty)\b",
    re.IGNORECASE,
)
# A few derived figures are normal; a request made of unknown figures was made up.
FEWEST = 4


def figure_key(text):
    """What makes two spellings of one figure equal, or None for a plain count or a year."""
    number = text.rstrip("% \u00a0")
    if GROUPED.fullmatch(number):
        return "n" + re.sub(r"[.,]", "", number).rstrip("0")
    if re.fullmatch(r"\d+[.,]\d+", number):
        whole, part = re.split(r"[.,]", number)
        part = part.rstrip("0")
        return f"d{int(whole)}.{part}" if part else f"p{int(whole)}"
    if text != number:
        return f"p{int(number)}" if number.isdigit() else None
    if number.isdigit() and len(number) >= 4 and not 1900 <= int(number) <= 2100:
        return "n" + number.rstrip("0")
    return None


def unknown_figures(request, known):
    """Spans of the figures of ``request`` that ``known`` texts lack, and how many it has."""
    keys = {
        figure_key(match[0]) for text in known for match in NUMBER.finditer(str(text))
    }
    # "2 triệu" of the user is 2.000.000 in the file.
    for text in known:
        words = re.sub(r"\b(nghin|ngan)\b(?! hang)", "nghìn", str(text))
        keys |= {"n" + str(value).rstrip("0") for value in amounts(words)}
    # "131,5 triệu" is 131.500.000.
    keys |= {"n" + key[1:].replace(".", "") for key in keys if key and key[0] == "d"}
    spans, total = [], 0
    for match in NUMBER.finditer(request):
        key = figure_key(match[0])
        if key is None:
            continue
        total += 1
        if key not in keys:
            spans.append(match.span())
    return spans, total


def without_unknown_figures(request, known):
    """``request`` with open places for its figures when most of them come from nowhere."""
    spans, total = unknown_figures(request, known)
    if len(spans) < FEWEST or 2 * len(spans) < total:
        return request
    for start, end in reversed(spans):
        request = request[:start] + OPEN + request[end:]
    return request


def without_citations(text):
    """``text`` without the source marks of the chat ("[S3]"), which a file does not explain."""
    cleaned = CITATION.sub("", text)
    if cleaned == text:
        return text
    return BARE_SOURCE.sub(r"\g<label>: các trang web đã tìm", cleaned)
