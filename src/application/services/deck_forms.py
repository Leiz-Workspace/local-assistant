"""How each slide of a plan is shown: list, cards, steps, big numbers, a quotation (ADR-236).

The planner writes the same few layouts as before. The host reads the shape of the points
("Head: text", "Bước 1: ...", "Doanh thu: 120 tỷ") and picks the form that suits them, so the
pages of one deck differ although the model knows nothing about it.

Pure functions; the worker uses them to draw a deck and again to check it.
"""

import re

from src.application.services.file_claim_guard import fold

HEAD_CHARS, CARD_CHARS, TILE_CHARS = 48, 190, 110
NUMBER_CHARS = 16
HEADED = re.compile(r"^([^:]{2,%d}?)\s*:\s+(\S.*)$" % HEAD_CHARS, re.S)
# "Bước 1", "Tháng 3", "Năm 2010", "08:00", "15/3", "2010-2015".
MOMENT = re.compile(
    r"^(?:(?:buoc|giai doan|tuan|ngay|thang|quy|nam|chang|vong|phase|step|week|day|month)"
    r"\s+[\divx]+\b|(?:buoi )?(?:sang|trua|chieu|toi)\b|thu (?:hai|ba|tu|nam|sau|bay)\b|"
    r"chu nhat\b|(?:19|20)\d\d\b|\d{1,2}(?::|h|g|/)\d{0,2}\b)"
)
CLOCK = re.compile(
    r"^(\d{1,2}(?::\d{2}|[hg]\d{0,2})(?:\s*[-–]\s*\d{1,2}(?::\d{2}|[hg]\d{0,2}))?)"
    r"\s*[:\-–]?\s+(\S.*)$"
)
# The answers of a question: numbered tiles made "2" of the answer "A".
ANSWER = re.compile(r"^[A-Da-d]\s?[.)]\s+\S")
IN_ORDER = re.compile(
    r"\b(?:quy trinh|cac buoc|lo trinh|lich trinh|trinh tu|tien do|cac giai doan|"
    r"timeline|roadmap|process|steps)\b"
)
FIGURE = re.compile(r"^(?:khoảng |hơn |gần |trên |dưới |~|≈|[<>+\-–]\s?)?\d[\d.,]*")
UNIT = r"(?:%|\s?(?:tỷ|triệu|nghìn|người|lượt|hộ|ngày|giờ|năm|km|m2|m²|ha|kg|tấn)\b(?: đồng)?)"
LEADING = re.compile(rf"^(\d[\d.,]*{UNIT})\s+(\S.*)$")
QUOTED = re.compile(r"^[“\"«](.{8,280})[”\"»]\s*(?:[-–—]\s*(.{2,80}))?$", re.S)
LISTS = ("tiles", "split", "checks", "list")


def headed(item):
    """("Head", "text") of a point, or ("", point)."""
    clock = CLOCK.match(item)
    if clock:
        return clock.group(1), clock.group(2)
    found = HEADED.match(item)
    # "https://…" and "Hạn: ……" are no heading with its explanation.
    if found and "//" not in found.group(1) and len(found.group(1).split()) <= 9:
        return found.group(1).strip(), found.group(2).strip()
    return "", item


def figures(pairs, items):
    """(number, label) of every point when each one is a figure, else None."""
    found = []
    for (head, text), item in zip(pairs, items):
        lead = LEADING.match(item)
        if head and FIGURE.match(text) and len(text) <= NUMBER_CHARS:
            found.append((text, head))
        elif lead and len(lead.group(1)) <= NUMBER_CHARS and len(lead.group(2)) <= 80:
            found.append((lead.group(1), lead.group(2)))
        else:
            return None
    return found


def points_form(title, items, turn):
    """(form, pairs) of a list of points; ``turn`` counts the plain lists before it."""
    if sum(bool(ANSWER.match(item)) for item in items) >= 2:
        return "list", [("", item) for item in items]
    pairs = [headed(item) for item in items]
    count, heads = len(items), sum(bool(head) for head, _ in pairs)
    longest = max(map(len, items))
    if count == 1 or (count == 2 and re.match(r"^[-–—]", items[1])):
        quoted = QUOTED.match(items[0])
        if quoted:
            by = quoted.group(2) or (items[1].lstrip("-–— ") if count == 2 else "")
            return "quote", [(by, quoted.group(1).strip())]
    numbers = figures(pairs, items) if 2 <= count <= 4 else None
    if numbers:
        return "numbers", numbers
    timed = heads == count and all(MOMENT.match(fold(head)) for head, _ in pairs)
    if 3 <= count <= 6 and (timed or IN_ORDER.search(fold(title))):
        return "steps", pairs
    if heads == count and 2 <= count <= 6 and longest <= CARD_CHARS:
        return ("rows" if turn % 2 and count <= 5 else "cards"), pairs
    whole = [("", item) for item in items]
    if count < 2 or longest > TILE_CHARS:
        return ("split" if turn % 2 == 0 and count <= 6 else "list"), whole
    choice = LISTS[turn % len(LISTS)]
    if choice == "tiles" and not 3 <= count <= 6:
        choice = "checks" if count > 6 else "split"
    if choice == "checks" and count < 5:
        choice = "list"
    if choice == "split" and count > 6:
        choice = "checks"
    return choice, whole


def chart_figures(chart):
    """(names, [(series, values)], number format) of the chart of a slide."""
    names = [row["name"] for row in chart["rows"]]
    series = [
        (name, [row["values"][place] for row in chart["rows"]])
        for place, name in enumerate(chart["series"])
    ]
    values = [round(value, 2) for _, column in series for value in column]
    places = 0
    if any(value != int(value) for value in values):
        places = 1 if all(round(value, 1) == value for value in values) else 2
    return names, series, "#,##0" + ("." + "0" * places if places else "")


def deck_forms(slides):
    """[(form, pairs)] of the slides; pairs is empty for forms that show the plan as it is."""
    forms, lists, headed_lists, pictures = [], 0, 0, 0
    for slide in slides:
        layout = slide["layout"]
        if layout != "bullets":
            forms.append((layout, []))
        elif "image" in slide:
            forms.append(("picture_left" if pictures % 2 else "picture_right", []))
            pictures += 1
        else:
            alike = all(headed(item)[0] for item in slide["bullets"])
            turn = headed_lists if alike else lists
            form, pairs = points_form(slide["title"], slide["bullets"], turn)
            if form in LISTS:
                lists += 1
            elif form in ("cards", "rows"):
                headed_lists += 1
            forms.append((form, pairs))
    return forms


def shown_texts(slide, form, pairs):
    """The texts of a slide in the order they are drawn, without its title."""
    if form in ("numbers", "steps", "cards", "rows"):
        return [part for pair in pairs for part in pair if part]
    if form == "quote":
        return [part for part in reversed(pairs[0]) if part]
    texts = slide.get("subtitle", "").split("\n")
    for key in ("bullets", "left", "right", "points"):
        texts += slide.get(key, [])
    return texts + [cell for row in slide.get("table", ()) for cell in row if cell]
