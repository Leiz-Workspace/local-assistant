"""Amounts of a workbook written as they were said, without their unit (ADR-240 §6).

Live 2027-01-02: "phở 140 tô giá 45 nghìn" became a price of 45 with no word about thousands,
and the total said 12.250 for 12.250.000. Pure functions: no I/O.
"""

from __future__ import annotations

import copy
import re

from src.application.services.cost_sheet import (
    MONEY,
    SHOWN,
    asked_rates,
    items_of,
    numbers,
    plain_figures,
    shown_amounts,
)
from src.application.services.plain_math import with_plain_math
from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import column_number
from src.application.services.plan_charts import ORDER, title_row
from src.application.services.sheet_frame import formula_in, value_of
from src.application.services.stated_details import flat
from src.application.services.vietnamese_money import UNITS, amounts, with_units

SCALES = (10**3, 10**6, 10**9)
# A smaller figure may be a count, a year or a short amount.
IN_FULL = 10_000
FOREIGN = re.compile(
    r"(?<![^\W\d])(?:usd|eur|euro|dollars?|đô la|(?<!thủ )(?<!kinh )(?<!cố )đô(?! thị)"
    r"|nhân dân tệ|rmb|cny|jpy|krw)(?!\w)|\((?:tệ|yên|won|baht)\)|[$€£]",
    re.IGNORECASE,
)
# Beside a figure: "tỷ giá USD hôm nay" of an earlier turn says nothing of these prices.
FOREIGN_AMOUNT = re.compile(
    r"\d\s*(?:k|nghìn|ngàn|triệu|tỷ)?\s*(?:[$€£]|(?:usd|eur|euro|dollars?|đô(?! thị)|tệ|yên"
    r"|won|baht|rmb|cny|jpy|krw)(?!\w))|(?:[$€£]|(?<!\w)(?:usd|eur))\s*\d",
    re.IGNORECASE,
)
# "Tây Đô", "Đô Lương", "25 Yên Phụ" and the fuel "Euro 5" are no currencies.
PLACES = re.compile(r"(?<!\w)(?:Đô|Yên)(?!\w)|(?<!\w)[Ee]uro ?[2-6](?![\d.,])")
# "$3.500.000$ (A)" is a formula of a reply, "$45-$50" are two prices.
FORMULA_MARKS = re.compile(r"\$(?=[\d(\\])([^$\n]*[\d)}])\$(?!\d)")
# A sheet that says its unit is right as it is. "Tỷ lệ" and "tỷ trọng" are none.
UNIT_SAID = re.compile(
    r"(?<![^\W\d])(?:(?:nghìn|ngàn|nghin|ngan|triệu|trieu|tr|k|ng(?=\.?(?:đ|vn)))"
    r"(?:\.?(?:đồng|đ|vnđ|vnd))?|mil|m(?= ?(?:vnđ|vnd))|(?:thousand|million|billion)s?"
    r"|(?:tỷ|tỉ)(?! (?:lệ|trọng|số|suất|giá)))(?!\w)|(?<![\d.,])(?:1[.,]?)?000(?!\d)(?! ?(?!đ|vn)[^\W\d])",
    re.IGNORECASE,
)
UNIT_TITLE = re.compile(r"\((?:nghìn|ngàn|triệu|tỷ|tỉ)(?: (?:đồng|vnđ|vnd|đ))?\)", re.I)
# What a column counts, by the beginning of its title: "Số lượng", "Hạng", "Ngày công".
COUNTS = re.compile(
    r"(?:tong )?(?:so(?! (?:tien|du|no|phai|con|thu|chi|von|lai)\b)|sl|hang|thu tu|ngay|thang"
    r"|nam|gio|tuoi|size|co|qty|quantity|count|rank|days?|hours?)\b"
)
SHORT = re.compile(
    r"(?<![\w.,/])(\d{1,3}(?:\.\d{3})+|\d+(?:[.,]\d{1,2})?)\s*(nghìn|ngàn|k|triệu|trieu|tr|tỷ|tỉ|ty)(?![^\W\d])",
    re.IGNORECASE,
)
TYPED = re.compile(r"(?<![\w.$])\d+(?:\.\d+)?(?![\w.(%])")
UNACCENTED = re.compile(r"(?<=\d)\s*(?:nghin|ngan)(?!\w)", re.IGNORECASE)


WORKED = re.compile(
    r"(?<![\w.,])[(\d][\d.,()\s+*×x/-]*=\s*(?=\d[\d.,]*\s*(?:nghìn|ngàn|k|triệu|tr|tỷ|tỉ)(?!\w))",
    re.IGNORECASE,
)
# A day or a number of people in the message is no price.
NO_PRICE = re.compile(
    r"\d[\d.,]*\s*%|(?<!\w)(?:ngày|tháng|năm|quý|tuần|thứ|phòng|lớp|trước|cho)\s+\d+(?:/\d+)*"
    r"|\d+\s+(?:người|bạn|nhân viên|học sinh|thành viên|hộ|ngày|tháng|năm|phần)(?!\w)",
    re.IGNORECASE,
)
# The host works these rows out itself.
WORKED_OUT = (*SHOWN, "per_unit")


def bare_formulas(text):
    """The text without the marks of its formulas: "$650 + 300 = 3.550$ nghìn đồng"."""
    return FORMULA_MARKS.sub(r"\1", with_plain_math(text))


def readable(text):
    """The text with a unit after every amount: "45, 50 và 20 nghìn", "45 nghin"."""
    return with_units(UNACCENTED.sub(" nghìn", bare_formulas(text)))


def figure_of(match):
    """The figure before the unit: 3500 of "3.500 nghìn", 2.5 of "2,5 triệu"."""
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", match[1]):
        return float(match[1].replace(".", ""))
    return float(match[1].replace(",", "."))


def of_short(match):
    return round(figure_of(match) * UNITS[match[2].lower()])


def money_of(text):
    """The amounts of a text, "3.500 nghìn" as 3.500.000 and not as 3.500."""
    grouped = rf"(?=\d{{1,3}}(?:\.\d{{3}})+\s*[^\W\d]){SHORT.pattern}"
    return amounts(
        re.sub(grouped, lambda m: f"{of_short(m)} đồng", text, flags=re.IGNORECASE)
    )


def said_amounts(text):
    """Every amount of money of a text, in full."""
    text = flat(readable(text))
    # "45 nghìn 140 tô" is read as 45.140 too.
    return money_of(text) | {of_short(match) for match in SHORT.finditer(text)}


def short_amounts(text):
    """The amounts said with a word for their zeros: "45 nghìn", and not "2.000.000"."""
    text = flat(readable(text))
    written = re.findall(r"(?<![\w.,/])\d+(?:[.,]\d{3})*(?![\d]|[.,]\d)", text)
    plain = {int(re.sub(r"[.,]", "", figure)) for figure in written}
    return (money_of(text) - plain) | {of_short(m) for m in SHORT.finditer(text)}


def said_figures(text):
    """The figures the amounts are written with: 45 of "45 nghìn"."""
    return {
        figure_of(match)
        for match in SHORT.finditer(flat(readable(text)).replace("*", ""))
    }


def without_dong(said, short, text):
    """The amounts without those that only look like one: "3.500 < 4.750" counts thousands."""
    plain = flat(text).lower()
    return {
        value
        for value in said
        if value >= IN_FULL
        or not scales_of(value, short)
        or re.search(
            # "500 đồng" too.
            rf"(?<![\d.,]){format(value, ',').replace(',', '[.]?')}\s*(?:đồng|đ|vnđ|vnd)(?!\w)",
            plain,
        )
    }


def spelled_out(text):
    """The text with "1,2 triệu" as 1200000, for a reader of bare figures."""
    return re.sub(
        rf"{SHORT.pattern}(?!\s*(?:\d|rưỡi))",
        lambda match: str(of_short(match)),
        text,
        flags=re.IGNORECASE,
    )


def is_foreign(source, request=""):
    """Whether the amounts are in another currency. A formula of a reply has "$" signs too."""
    found = FOREIGN_AMOUNT.search(PLACES.sub(" ", bare_formulas(source)))
    return bool(FOREIGN.search(PLACES.sub(" ", request)) or found)


def counted(text):
    """The numbers of a text that are no money: counts, rates and decimals."""
    # "650 * 5 + 300 = 3550 nghìn" counts thousands all along.
    text = WORKED.sub(" ", bare_formulas(text))
    bare = MONEY.sub(" ", plain_figures(readable(text)))
    whole = {float(figure) for figure in re.findall(r"\d+", bare)}
    return whole | numbers(bare) | asked_rates(text)


def scales_of(value, short):
    """What a figure lacks: 45 lacks 1000 where "45 nghìn" was said."""
    if type(value) not in (int, float) or value < 0.1 or value in short:
        return []
    return [scale for scale in SCALES if round(value * scale) in short]


def in_full(values, short):
    """{figure: the amount it stands for}, those with two readings like most others."""
    found = {value: scales_of(value, short) for value in values}
    sure = [scales[0] for scales in found.values() if len(scales) == 1]
    usual = max(SCALES, key=sure.count)
    return {
        value: round(value * (usual if usual in scales else scales[0]))
        for value, scales in found.items()
        if scales
    }


def said_beside(name, value, source):
    """The first amount after a name that is written with this figure, or None.

    "Nước giá 5 nghìn, thuê sân 5 triệu": both stand as 5 in the list.
    """
    text = flat(readable(source)).lower()
    words = {*re.findall(r"\w+", flat(name).lower())}
    name = re.escape(flat(name).lower())
    found = [*re.finditer(rf"(?<!\w){name}(?!\w)", text)] if name else []
    if not found:
        # “Thuê sân bóng” for "sân bóng thuê 5 triệu".
        for part in re.split(r"[,;.]\s|\n", text) if words else ():
            if words <= {*re.findall(r"\w+", part)}:
                for match in SHORT.finditer(part):
                    if figure_of(match) == value:
                        return of_short(match)
        return None
    # "5 triệu thuê sân, 5 nghìn một chai nước": within its own part of the sentence first.
    ends = [0, *(m.end() for m in re.finditer(r"[,;.]\s|\n", text)), len(text)]
    for place in found:
        start = max(end for end in ends if end <= place.start())
        stop = min(end for end in ends if end >= place.end())
        for match in SHORT.finditer(text, start, stop):
            if figure_of(match) == value:
                return of_short(match)
    for match in SHORT.finditer(text, found[-1].end()):
        if figure_of(match) == value:
            return of_short(match)
    return None


def answered(name, reply):
    """The result a reply gives in the one line about a name: "Hãng B: … = 4.750.000 đồng"."""
    # "Hãng B đắt hơn: … = 1.250.000" and "Tổng (chưa tính trà đá) = …" tell something else.
    own = re.compile(rf"[\W\d_]*{re.escape(flat(name).lower())}[^\w(]*:")
    lines = [
        line
        for line in bare_formulas(reply).splitlines()
        if own.match(flat(line).lower())
    ]
    if len(lines) != 1 or "=" not in lines[0]:
        return None
    found = said_amounts(readable(lines[0].rpartition("=")[2]))
    return found.pop() if len(found) == 1 else None


def with_answers(bill, reply):
    """The cost list with the one amount the reply gives where the model wrote another.

    Measured 2027-01-02: two of three totals stood, and the third cell was empty. Only when
    every amount that stands is the one of its own line.
    """
    left = [item for item in items_of(bill) if item["amount"] is None]
    held = [item for item in items_of(bill) if item["amount"] is not None]
    if (
        bill["priced"]
        or not left
        or not held
        or any(answered(item["name"], reply) != item["amount"] for item in held)
    ):
        return bill
    return {
        **bill,
        "sections": [
            {
                **section,
                "items": [
                    {**item, "amount": answered(item["name"], reply)}
                    if item["amount"] is None
                    else item
                    for item in section["items"]
                ],
            }
            for section in bill["sections"]
        ],
    }


def bill_without_unit(bill, named, said, source):
    """The cost list in full where one unit, named or not, makes every amount one that was said.

    3.500.000 of the reply stood as 3500 under such a label, which is no figure the user has
    seen, so its cell was left empty (measured 2027-01-02).
    """
    units = {
        unit[0].lower().strip("()").split()[0]
        for text in named
        for unit in UNIT_TITLE.finditer(str(text or ""))
    }
    left = [UNIT_TITLE.sub("", str(text or "")) for text in named]
    values = [value for value in shown_amounts(bill) if value]
    values += [
        r["amount"] for r in bill["rows"] if r["amount"] and r["kind"] not in WORKED_OUT
    ]
    if len(units) > 1 or not values or any(map(UNIT_SAID.search, left)):
        return bill
    if {*values} & (counted(source) | said_figures(source)):
        # "45" under "(nghìn đồng)" is what was said.
        return bill
    scales = {"nghìn": 10**3, "ngàn": 10**3, "triệu": 10**6}
    tried = [scales.get(*units, 10**9)] if units else SCALES
    fits = [u for u in tried if all(round(value * u) in said for value in values)]
    if not fits or (not units and said & {*values}):
        return bill
    unit = fits[0]

    def bare(text):
        return " ".join(UNIT_TITLE.sub(" ", text).split()) if text else text

    bill = copy.deepcopy(bill)
    bill["title"], bill["item_title"] = bare(bill["title"]), bare(bill["item_title"])
    for section in bill["sections"]:
        section["name"] = bare(section["name"])
    for row in bill["rows"]:
        row["label"] = bare(row["label"])
    for one in (*items_of(bill), *bill["rows"]):
        for key in ("price", "amount"):
            if one.get(key):
                one[key] = round(one[key] * unit)
    return bill


def bill_in_full(bill, source, request=""):
    """The cost list with every price and amount in full: each of them is money.

    A list that names its unit, is in another currency, or would mix two units stays as it
    is. ``request`` is the message the list is made for, ``source`` all there is to read.
    """
    named = [bill["title"], bill["item_title"]]
    named += [section["name"] for section in bill["sections"]]
    named += [row["label"] for row in bill["rows"]]
    if is_foreign(source, request):
        return bill
    said, short = said_amounts(source), short_amounts(source)
    if bill["priced"] and any(
        (one["quantity"] or 0) > 1 and (one["price"] or 0) * one["quantity"] in said
        for one in items_of(bill)
    ):
        # "10 cuốn vở hết 150 nghìn": 15.000 is what one costs, and no unit is missing.
        return bill
    fixed = bill_without_unit(bill, named, said, source)
    if fixed is not bill or any(map(UNIT_SAID.search, named)):
        return fixed
    said = without_dong(said, short, source)
    bill = copy.deepcopy(bill)
    places = [(one, key) for one in items_of(bill) for key in ("price", "amount")]
    places += [(row, "amount") for row in bill["rows"]]
    values = {one[key] for one, key in places if one[key]}
    whole = any(value in said and value >= IN_FULL for value in values)
    # "In 1000 tờ giá 500, loa 500 nghìn": beside a full amount 500 is what was said.
    bare = counted(NO_PRICE.sub(" ", source if whole else request))
    now = short if whole else short_amounts(request)
    kept = {
        value
        for value in values - said
        if value in bare and (whole or not scales_of(value, now))
    }
    # 15.000 beside 15 triệu is the price of one, worked out from a sum.
    apart = {v for v in values if whole and v >= 1000} - said_figures(source)
    full = in_full(values - said - kept - apart, short)
    # What the host works out itself may stand in any unit: a formula takes its place.
    given = {*shown_amounts(bill)}
    given |= {
        row["amount"]
        for row in bill["rows"]
        if row["kind"] not in WORKED_OUT and not row["rate"]
    }
    unsure = {v for v in given - said - kept - {*full} if v and v < IN_FULL}
    if unsure or (kept & given and not whole):
        return bill
    untouched = copy.deepcopy(bill)
    for one, key in places:
        value = one[key]
        if value not in full:
            continue
        one[key] = full[value]
        if len(scales_of(value, short)) > 1:
            name = one.get("name") or one.get("label")
            amount = said_beside(name, value, source)
            if amount is None and name and one.get("kind") not in WORKED_OUT:
                # 5 nghìn or 5 triệu: nothing tells which.
                return untouched
            one[key] = amount or full[value]
    return bill


def is_rate(cell, title, rates=(), figures=()):
    """Whether a figure is a share: 0,1 as 10%, where nobody said "0,1 triệu"."""
    shown = str(cell.get("number_format") or "") if type(cell) is dict else ""
    value = value_of(cell)
    asked = type(value) is float and value < 1
    asked = asked and (round(value * 100, 4) in rates or value not in figures)
    return asked or "%" in shown or "%" in title


def short_cells(sheet, short_said, plain, rates=(), figures=()):
    """[(row, place, figure)] of the amounts of a sheet without their unit.

    None when a figure may be read in two ways: one amount in full beside another in
    thousands would make every sum wrong.
    """
    top = title_row(sheet["rows"])
    if top is None or sheet.get("pivot"):
        # Without titles nothing tells a count from money.
        typed = (value_of(cell) for row in sheet["rows"] for cell in row)
        return None if any(scales_of(value, short_said) for value in typed) else []
    titles = [str(value_of(cell) or "").strip() for cell in sheet["rows"][top]]
    found = []
    for at in range(max(map(len, sheet["rows"]))):
        title = titles[at] if at < len(titles) else ""
        held = [
            (row, value_of(row[at]))
            for row in sheet["rows"]
            if at < len(row)
            and type(value_of(row[at])) in (int, float)
            and value_of(row[at])
            and not is_rate(row[at], title, rates, figures)
        ]
        if not held or ORDER.match(title) or COUNTS.match(fold(title)):
            continue
        short = [bool(scales_of(value, short_said)) for _, value in held]
        known = [value in plain for _, value in held]
        if all(short) and not all(known):
            found += [(row, at, value) for row, value in held]
        elif any(short) and not all(known):
            return None
        elif all(short) or not all(
            one or value < 1 for one, (_, value) in zip(known, held)
        ):
            # 3 may be a day or 3 triệu, and 6300 a sum in thousands.
            return None
    return found


def workbook_in_full(decoded, source, request=""):
    """The plan with the amounts that stand in thousands or millions, unsaid, in full.

    All of them or none, and only where every other figure is one the user counted.
    """
    texts = [decoded.get("title") or ""]
    for sheet in decoded["sheets"]:
        cells = [cell for row in sheet["rows"] for cell in row]
        top = title_row(sheet["rows"])
        for place, row in enumerate(sheet["rows"]):
            said = [v for cell in row if type(v := value_of(cell)) is str]
            if top is not None and place > top:
                # "Tivi 4K" and "Bồn 1000 lít" are goods.
                said = [
                    re.sub(r"\d[\d.,]*\s?k?(?!\w)", " ", v, flags=re.I) for v in said
                ]
            texts += said
        texts.append(sheet["name"])
        texts += [str(c.get("number_format") or "") for c in cells if type(c) is dict]
    short, plain, rates = short_amounts(source), counted(source), asked_rates(source)
    said = said_amounts(source)
    figures = (
        value_of(cell)
        for sheet in decoded["sheets"]
        for row in sheet["rows"]
        for cell in row
    )
    if (
        not short
        or is_foreign(source, request)
        or any(map(FOREIGN.search, texts))
        or any(map(UNIT_SAID.search, texts))
        # Prices that stand in full already: 1, 2 and 3 beside them are ranks or counts.
        or any(type(v) in (int, float) and v >= IN_FULL and v in said for v in figures)
    ):
        return decoded
    fixed = copy.deepcopy(decoded)
    places = []
    for sheet in fixed["sheets"]:
        typed = [
            float(figure)
            for row in sheet["rows"]
            for cell in row
            for figure in TYPED.findall(formula_in(cell) or "")
        ]
        if any(v >= IN_FULL and v in said for v in typed):
            # "=B2*120000" holds the price in full.
            return decoded
        found = short_cells(sheet, short, plain, rates, said_figures(source))
        if found is None or any(
            v in SCALES or (v >= 1 and scales_of(v, short)) for v in typed
        ):
            # "=B2*C2+30" would add 30 đồng to a price in full, "*1000" puts it in full.
            return decoded
        places += found
    values = [value for _, _, value in places]
    if any(values.count(v) > 1 and len(scales_of(v, short)) > 1 for v in {*values}):
        # 5 nghìn here and 5 triệu there.
        return decoded
    full = in_full({*values}, short)
    for row, at, value in places:
        cell, amount = row[at], full[value]
        row[at] = {**cell, "value": amount} if type(cell) is dict else amount
    return fixed if places else decoded


PRODUCT = re.compile(r"=\s*\$?([A-Z]{1,3})\$?\d+\s*\*\s*\$?([A-Z]{1,3})\$?\d+\s*")


def with_units_told(decoded):
    """The plan where what comes of a price in thousands says so in its title too.

    “Tổng lương” showed 8.000 beside “Lương ngày (nghìn đồng)” (measured 2027-01-02).
    """
    sheets = []
    for sheet in decoded["sheets"]:
        top = None if sheet.get("pivot") else title_row(sheet["rows"])
        if top is None:
            sheets.append(sheet)
            continue
        rows = [list(row) for row in sheet["rows"]]
        titles = [str(value_of(cell) or "").strip() for cell in rows[top]]
        changed = False
        for at, title in enumerate(titles):
            cells = [row[at] for row in rows[top + 1 :] if at < len(row)]
            made = [PRODUCT.fullmatch(formula_in(cell) or "") for cell in cells]
            read = {match.groups() for match in made if match}
            if not title or "(" in title or UNIT_SAID.search(title) or len(read) != 1:
                continue
            units = [
                unit[0]
                for letters in next(iter(read))
                if (place := column_number(letters) - 1) < len(titles)
                and (unit := UNIT_TITLE.search(titles[place]))
            ]
            if len(units) == 1:
                cell, text = rows[top][at], f"{title} {units[0]}"
                rows[top][at] = {**cell, "value": text} if type(cell) is dict else text
                changed = True
        sheets.append({**sheet, "rows": rows} if changed else sheet)
    if all(new is old for new, old in zip(sheets, decoded["sheets"])):
        return decoded
    return {**decoded, "sheets": sheets}
