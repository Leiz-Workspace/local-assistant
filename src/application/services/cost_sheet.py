"""Workbooks that list costs or a quotation: CORE names the rows, the host writes the sums.

Measured 2026-12-28: five of eight such workbooks were wrong, each in its own way, because the
model wrote the formulas and laid out the table itself. Here it only lists the items and says
which rows follow them (ADR-233 §2.5). Every percentage is taken of the amount reached so far,
in the order the user names the rows, or of the one item the row names.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import copy
import re
import unicodedata

from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import column_letters
from src.application.services.plan_formulas import RATE
from src.application.services.vietnamese_money import AMOUNT, amounts

MOST_ITEMS, MOST_SECTIONS, MOST_ROWS = 60, 8, 12
TEXT_CHARS = 160
# What a row does to the amount reached so far.
ADDED = ("reserve", "profit", "service_fee", "tax", "extra_cost")
TAKEN = ("discount", "already_paid")
SHOWN = ("subtotal", "total")
OTHER = {
    "vi": ("Chi phí khác", "Khoản bổ sung"),
    "en": ("Other costs", "Additional item"),
}
# The texts the host writes itself.
WORDS = {
    "vi": ("STT", "Hạng mục", "Đơn vị", "Số lượng", "Đơn giá", "Thành tiền", "Số tiền")
    + ("Ghi chú", "Cộng", "Tổng cộng", "Còn phải trả", "Bảng tính"),
    "en": ("No.", "Item", "Unit", "Quantity", "Unit price", "Amount", "Amount")
    + ("Note", "Total of", "Total", "Still to pay", "Sheet"),
}
KINDS = (*SHOWN, *ADDED, *TAKEN, "per_unit")

TASK = (
    "Host task: prepare an Excel sheet for the user request below. The host draws the table "
    "and writes every formula; you only name what goes in it. Reply with one JSON object.\n"
    "fits: true only when the sheet is one list of items that each have an amount of money "
    "(costs, an estimate, a quotation, an invoice, a purchase), followed by rows such as a "
    "total, a reserve, a discount or a tax. Money already advanced, what is still owed and "
    "the share of each person are such rows too. false for anything else: wages of several "
    "people, months or periods beside each other, a loan or savings plan, a profit statement, "
    "debts of several people, the cost price of several products made of "
    "the same parts, stock levels, a list of people, a comparison, or when the user names another "
    "column than unit, quantity, unit price, amount and note. When false, leave sections and "
    "rows empty.\n"
    "language: the language of the user's own line. Write every text in it.\n"
    "title: a short file name, written like an ordinary sentence.\n"
    "item_title: the title of the column of items, such as 'Khoản chi' or 'Hạng mục'.\n"
    "priced: true when each item has a quantity and a unit price, false for one amount each.\n"
    "sections: the parts of the list. One part with an empty name unless the user asks for "
    "parts. Name each item after a real thing that such a list usually holds, as a person who "
    "knows the subject would, never 'Khoản 1' or 'Hạng mục 1'. Give exactly as many items as "
    "the user asks for, or 4 to 8 in each part when the user gives no number, and let them "
    "cover the whole subject, not one side of it. A reserve, a tax, a "
    "discount or a total is never an item. What one fund, event or trip takes in and spends "
    "is such a list too, when no months stand beside each other: two parts named after income "
    "('Phần thu') and spending ('Phần chi'), and a total named after what is left ('Còn "
    "lại'), which the host works out as income less spending.\n"
    "Numbers: a quantity, price or amount is null unless the user gave it. Never estimate. "
    "'65.000' in Vietnamese is 65000, '1,2 triệu' is 1200000. What every person gets (a drink, "
    "a meal, a gift) has the number of people as its quantity.\n"
    "note: what the user said about that item, or null. Only when the user asks for notes do "
    "you write them yourself, a few plain words each.\n"
    "rows: the rows under the list, in the order they are calculated, only those the user "
    "asks for. Each has a kind and a label in the user's language:\n"
    "- subtotal: the sum so far, before what follows;\n"
    "- reserve (dự phòng, phát sinh), profit, service_fee, tax (VAT), extra_cost (vận "
    "chuyển): added; discount (chiết khấu, giảm giá), already_paid (tạm ứng, đặt cọc): taken "
    "off. Give rate for a percentage (10 for 10%) or amount for a sum of money, the other is "
    "null. of: the exact name of an item when the percentage is of that item alone, as the "
    "waste of a material or a fee on one purchase is; null when it is of the whole sum;\n"
    "- total: the amount after the rows above it, such as 'Tổng cộng', 'Tổng thanh toán' or, "
    "after already_paid, 'Còn phải trả';\n"
    "- per_unit: the total divided among people or things, count says how many.\n"
    "A label holds the name of the row and its rate, no sum.\n"
)


def _open(kind):
    return {"anyOf": [{"type": kind}, {"type": "null"}]}


def _strict(**properties):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


_TEXT = {"type": "string", "maxLength": TEXT_CHARS}
SCHEMA = _strict(
    fits={"type": "boolean"},
    language={"enum": ["vi", "en"]},
    title=_TEXT,
    item_title=_TEXT,
    priced={"type": "boolean"},
    sections={
        "type": "array",
        "maxItems": MOST_SECTIONS,
        "items": _strict(
            name=_TEXT,
            items={
                "type": "array",
                "maxItems": MOST_ITEMS,
                "items": _strict(
                    name=_TEXT,
                    unit=_open("string"),
                    quantity=_open("number"),
                    price=_open("number"),
                    amount=_open("number"),
                    note=_open("string"),
                ),
            },
        ),
    },
    rows={
        "type": "array",
        "maxItems": MOST_ROWS,
        "items": _strict(
            kind={"enum": list(KINDS)},
            label=_TEXT,
            rate=_open("number"),
            of=_open("string"),
            amount=_open("number"),
            count=_open("number"),
        ),
    },
)

COUNTED = re.compile(
    r"(?<![\d.,])(\d{1,2}) (?:khoan|hang muc|mon|dich vu|mat hang|thiet bi|san pham|"
    r"noi dung|loai|muc|items?)\b"
)


PARTS = re.compile(r"\b(?:phan(?! tram)|nhom|giai doan|parts?|sections?|groups?)\b")
# Vietnamese typed without accents is ASCII too; none of these words is a syllable of it.
ENGLISH = re.compile(
    r"\b(?:with|for|and|make|create|please|items?|budget|costs?|total)\b"
)
# Read with its accents: "Công" is the work of a mechanic, "Cộng" is a sum.
SUM_NAME = re.compile(r"^(?:tổng|tong|tạm tính|tam tinh|total|subtotal)\b|^cộng$")


# The user wants a column of notes, so the model may suggest them.
NOTES_ASKED = re.compile(
    r"\b(?:ghi chu|dien giai|giai thich|thuyet minh|notes?|remarks?|comments?)\b"
)
RATED = re.compile(r"\s*\(?\s*\d+(?:[.,]\d+)?\s*%\s*\)?")
WAITING = {"vi": "chờ điền số tiền", "en": "amount to fill in"}


def row_name(label):
    """The name of a row without its rate: "Dự phòng (10%)" is "du phong"."""
    name = re.sub(r"\W*\d+(?:[.,]\d+)?\s*%\W*", " ", fold(label)).strip()
    return re.sub(r"^chi phi (?=\w)", "", name)


def cost_task(own_line, wording):
    """The one message CORE reads. The user's line wins over the wording made from it."""
    task = TASK + "\nThe user's own line: “" + own_line + "”"
    if wording and fold(wording) != fold(own_line):
        task += (
            "\nThe assistant's wording of it, which may add things the user did not ask for: "
            "“" + wording + "”"
        )
    return task


def asked_rates(request):
    """The percentages of a request, as numbers."""
    return {float(rate.replace(",", ".")) for rate in RATE.findall(request)}


def items_of(bill):
    """Every item of every section."""
    return [item for section in bill["sections"] for item in section["items"]]


def numbers(text):
    """The decimal figures of a text ("2,5"), which are neither money nor counts."""
    found = re.findall(r"(?<![\d.,])\d+[.,]\d{1,2}(?![.,]?\d)", text)
    return {float(figure.replace(",", ".")) for figure in found}


def asked_count(request):
    """How many items the user asks for, or None."""
    wanted = {int(number) for number in COUNTED.findall(fold(request))}
    return wanted.pop() if len(wanted) == 1 else None


def is_english(request):
    """Whether the user writes in English."""
    return request.isascii() and len(set(ENGLISH.findall(request.lower()))) > 1


def list_schema(request):
    """The schema of the list this request asks for.

    Measured 2026-12-28: "6 khoản" came back as six parts of six items, twice in a row. The
    number of items and a single part are therefore set here, not only asked for.
    """
    schema = copy.deepcopy(SCHEMA)
    schema["properties"]["language"] = {"enum": ["en" if is_english(request) else "vi"]}
    if not PARTS.search(fold(request)):
        sections = schema["properties"]["sections"]
        sections["maxItems"] = 1
        # With a name to fill in, the model wrote the first of several parts: six costs of a
        # tour were all costs of its bus.
        sections["items"]["properties"]["name"] = {"enum": [""]}
        if of_a_fund(request):
            named = (
                ["Income", "Spending"]
                if is_english(request)
                else ["Phần thu", "Phần chi"]
            )
            sections["maxItems"] = 2
            sections["items"]["properties"]["name"] = {"enum": ["", *named]}
        count = asked_count(request)
        if count and sections["maxItems"] == 1:
            limits = {"minItems": count, "maxItems": count}
            sections["items"]["properties"]["items"] |= limits
    return schema


def without_surplus(bill, request):
    """The list cut to the number of items asked for, from its longest part.

    The schema counts the items of one part only: nine in two parts came back as ten, twice.
    Only a suggestion of the model goes, never an item with a figure.
    """
    surplus = len(items_of(bill)) - (asked_count(request) or MOST_ITEMS)
    for _ in range(surplus):
        items = max((section["items"] for section in bill["sections"]), key=len)
        if any(items[-1][key] is not None for key in ("quantity", "price", "amount")):
            break
        items.pop()
    return bill


def without_repeated_rows(bill):
    """The list with "Dự phòng" among its items turned into other costs, once.

    Asked twice for ten items and a reserve, the model kept the reserve as the tenth item.
    """
    below = {row_name(row["label"]) for row in bill["rows"]}
    items = items_of(bill)
    names = {row_name(item["name"]) for item in items}
    spare = [name for name in OTHER[bill["language"]] if row_name(name) not in names]
    repeated = [item for item in items if row_name(item["name"]) in below]
    if len(repeated) != 1 or not spare:
        return bill
    if repeated[0]["amount"] is None and repeated[0]["price"] is None:
        repeated[0].update(name=spare[0], note=None)
    return bill


# What may be spent, and the far end of a range, is the amount of no item.
LIMIT_WORD = re.compile(
    r"\b(?:ngân sách|kinh phí|tối đa|không quá|khoảng|tầm|dưới|từ|đến|tới|budget)"
    r"\W*(?:là )?\W*$|\d\s*(?:triệu|tr|nghìn|k|đồng|đ)?\s*[-–]\s*$"
)


def told_amounts(text):
    """The amounts of money a request states, one for each time: "5 triệu", "200k"."""
    found = []
    for match in AMOUNT.finditer(text):
        values, figure = amounts(match[0]), match[1]
        bare = not match[2] and not match[4]
        if not values or (bare and max(values) < 10_000):
            # 2027 is a year and 1.200 a number of guests.
            continue
        if bare and (figure[0] == "0" or (figure.isdigit() and len(figure) > 8)):
            # A telephone number or a tax code.
            continue
        if not LIMIT_WORD.search(text[: match.start()].lower()):
            found.append(values)
    return found


def shown_amounts(bill):
    """The one amount the sheet takes from each item: its price, or else its whole amount."""
    if bill.get("priced", True):
        return [
            i["amount"] if i["price"] is None else i["price"] for i in items_of(bill)
        ]
    return [item["amount"] for item in items_of(bill)]


def unpriced(bill, request):
    """Whether the amounts the user gave stand with no item.

    "Thuê sân 5 triệu, đồ ăn 12 triệu" came as three names with empty cells (live 2027-01-02).
    """
    if any(amount is not None for amount in shown_amounts(bill)):
        return False
    held = {row["amount"] for row in bill["rows"]}
    return len([values for values in told_amounts(request) if not values & held]) > 1


LEFT_OVER = re.compile(
    r"\b(?:con lai|con du|con thua|tien con|so du|du cuoi|ket du|chenh lech|loi nhuan|ton quy|"
    r"ton cuoi|balance|remaining|left over|profit)\b"
)
EARNED = re.compile(r"\b(?:thu|thu nhap|doanh thu|income|revenue|receipts?)\b")
SPENT = re.compile(r"\b(?:chi|chi phi|chi tieu|spending|expenses?|costs?)\b")


def of_a_fund(request):
    """Whether the user tells of what comes in and what goes out.

    "Thứ Bảy" and "chi tiết" are neither, which only the accents tell.
    """
    if request.isascii():
        said = fold(request)
        return bool(EARNED.search(said) and SPENT.search(said))
    said = unicodedata.normalize("NFC", request).lower()
    return bool(
        re.search(r"\b(?:thu|doanh thu|income|revenue)\b", said)
        and re.search(r"\b(?:chi(?! tiết| nhánh)|spending|expenses?)\b", said)
    )


def spent_parts(bill):
    """The names of the parts that lessen what the others bring in, for "Còn lại".

    Live 2027-01-02: what is left of a fund was its income and its spending added up.
    """
    shown = [row["label"] for row in bill["rows"] if row["kind"] in SHOWN]
    names = [s["name"] for s in bill["sections"] if s["items"]]
    spent = [n for n in names if SPENT.search(fold(n)) and not EARNED.search(fold(n))]
    earned = [n for n in names if EARNED.search(fold(n)) and not SPENT.search(fold(n))]
    if spent and earned and len(spent) + len(earned) == len(names):
        return spent
    kinds = {row["kind"] for row in bill["rows"]}
    if kinds & {*TAKEN, "profit"} or not shown:
        return None
    return [] if LEFT_OVER.search(fold(shown[-1])) else None


def faults(bill, request):
    """What the list has wrong, in words for a second try."""
    found, items = [], items_of(bill)
    if not items:
        return ["the list has no items"]
    count = asked_count(request)
    if count and len(items) != count:
        change = f"remove {len(items) - count}" if len(items) > count else "add more"
        found.append(
            f"the user asked for {count} items in all and got {len(items)}: {change}"
        )
    bare = [re.sub(r"\W*\d+\W*$", "", fold(item["name"])) for item in items]
    if len(items) > 1 and len(set(bare)) == 1:
        found.append("the items are only numbered; name a real thing for each")
    below = {row_name(row["label"]) for row in bill["rows"]}
    summed = [
        item["name"]
        for item in items
        if row_name(item["name"]) in below
        or SUM_NAME.search(item["name"].strip().lower())
    ]
    if summed:
        found.append(
            "these are rows under the list, put another real item in their place: "
            + "; ".join(summed)
        )
    names = [fold(item["name"]) for item in items]
    if any(names.count(name) > 2 for name in names):
        found.append("the same item is repeated")
    if any(not item["name"].strip() for item in items):
        found.append("an item has no name")
    if unpriced(bill, request):
        found.append("no item has its amount, and the user gave them")
    if spent_parts(bill) == []:
        found.append(
            "what is left needs something taken off: name one part after income ('Phần thu') "
            "and one after spending ('Phần chi'), or add the row that is taken off"
        )
    rates = [row["rate"] for row in bill["rows"] if row["rate"] is not None]
    missing = sorted(asked_rates(request) - set(rates))
    if missing:
        found.append(
            "no row takes "
            + ", ".join(f"{rate:g}%" for rate in missing)
            + " of the amount"
        )
    for row in bill["rows"]:
        if row["kind"] == "per_unit" and not (row["count"] or 0) > 0:
            found.append(f"“{row['label']}” does not say how many share the total")
    return found


def plain_figures(text):
    """The text with "250.000" and "250,000" written as 250000."""
    return re.sub(r"(?<=\d)[.,](?=\d{3}(?!\d))", "", text)


def without_own_notes(bill, request, source):
    """The list without the remarks that nobody asked for.

    Measured 2026-12-28: unasked, the model filled a column of notes, and some made no sense
    ("trầu" among the drinks of the organisers). A remark in the user's own words stays.
    """
    if NOTES_ASKED.search(fold(request)):
        return bill
    told = set(re.findall(r"\w+", fold(source)))
    for item in items_of(bill):
        if not set(re.findall(r"\w+", fold(item["note"] or ""))) <= told:
            item["note"] = None
    return bill


MONEY = re.compile(
    r"\d+(?:[.,]\d+)?\s*(?:nghìn|ngàn|nghin|ngan|triệu|trieu|tỷ|tỉ|đồng|dong|vnd|tr|k|đ|%)"
    r"(?:\d+|(?!\w))",
    re.IGNORECASE,
)


def counts(text):
    """The numbers of a text that count something: "30 nghìn một ly" counts no thirty cups.

    Measured 2026-12-29: 35 people were given 30 cups at "30 nghìn".
    """
    return set(map(int, re.findall(r"\d+", MONEY.sub(" ", plain_figures(text)))))


def with_given_numbers(bill, given, request, rates, counted=None):
    """The list without the figures that the user never gave.

    A price nobody gave looks like a fact in a quotation; an empty cell asks for one. A row
    with a rate or an amount of the model's own (a VAT of 10% on a birthday party) goes, unless
    the user named it: it then waits for its amount. ``counted`` are the numbers that may be a
    quantity, when they are fewer than ``given``.
    """
    counted = given if counted is None else counted

    def held(value):
        return value if value is not None and float(value) in given else None

    def told(note):
        """A note stays unless it states a figure of its own ("Nhất: 5tr")."""
        figures = [int(figure) for figure in re.findall(r"\d+", plain_figures(note))]
        return note if all(figure in given for figure in figures) else None

    sections = [
        dict(
            section,
            items=[
                dict(
                    item,
                    price=held(item["price"]),
                    amount=held(item["amount"]),
                    note=told(item["note"] or "") or None,
                    quantity=item["quantity"]
                    if item["quantity"] == 1 or item["quantity"] in counted
                    else None,
                )
                for item in section["items"]
            ],
        )
        for section in bill["sections"]
    ]
    rows, asked = [], fold(request)
    for row in bill["rows"]:
        if row["kind"] in (*ADDED, *TAKEN):
            rate = row["rate"] if row["rate"] in rates and row["rate"] > 0 else None
            row = dict(row, rate=rate, amount=None if rate else held(row["amount"]))
            if rate is None and row["amount"] is None:
                if row_name(row["label"]) not in asked:
                    continue
                # "Thuế VAT (10%)" beside an empty cell would still state the rate.
                label = RATED.sub("", row["label"]).strip()
                row["label"] = f"{label} ({WAITING[bill['language']]})"
        rows.append(row)
    return dict(bill, sections=sections, rows=rows)


class Table:
    """The rows of the sheet while they are written, and the amount reached so far."""

    def __init__(self, titles, amount):
        self.titles, self.rows, self.amount = titles, [list(titles)], amount
        self.letters = column_letters(titles.index(amount) + 1)
        self.reached, self.items, self.count = "", {}, 0

    def add(self, cells):
        """Write one row; ``cells`` are named by the titles of their columns."""
        self.rows.append([cells.get(title) for title in self.titles])

    def line(self, label, amount=None, bold=False):
        """Write a row that has only a name and an amount."""
        name = {"value": label, "bold": True} if bold else label
        self.add({self.titles[1]: name, self.amount: amount})

    def cell(self):
        """The amount cell of the last row."""
        return f"{self.letters}{len(self.rows)}"

    def base(self):
        """The amount reached so far, ready to be multiplied or divided."""
        plain = re.fullmatch(r"[A-Z]+\d+|SUM\([^()]*\)", self.reached)
        return self.reached if plain else f"({self.reached})"


def money(formula=None, value=None, bold=False):
    """An amount cell."""
    cell = {"formula": "=" + formula} if formula else {"value": value}
    return {**cell, "number_format": "#,##0", **({"bold": True} if bold else {})}


# "Công thợ 6 triệu" was one "triệu" at 6.000.000.
MONEY_WORDS = {"dong", "vnd", "d", "nghin", "ngan", "k", "trieu", "ty", "ti", "usd"}


def unit_of(item):
    """The unit of an item; the unit of its price is none."""
    unit = item["unit"]
    return None if unit and fold(unit).strip(" .") in MONEY_WORDS else unit


def workbook(bill):
    """The decoded workbook plan of a checked list, with every formula written here."""
    items, priced = items_of(bill), bill["priced"]
    words = WORDS[bill["language"]]
    order, item_title, unit, quantity, price, product, single, note, part = words[:9]
    item_title = bill["item_title"].strip() or item_title
    amount = product if priced else single
    titles = [order, item_title]
    # "đơn vị" as the unit of everything says nothing.
    units = {fold(unit_of(item) or "") for item in items} - {"", fold(unit)}
    titles += [unit] if units else []
    titles += [quantity, price] if priced else []
    titles.append(amount)
    titles += [note] if any(item["note"] for item in items) else []
    if len(set(titles)) < len(titles):
        # The model named the first column like one of the host's own.
        item_title = titles[1] = words[1]
    table, number, parts = Table(titles, amount), 0, []
    spent = spent_parts(bill) or []
    sections = [section for section in bill["sections"] if section["items"]]
    for section in sections:
        name = section["name"].strip()
        if len(sections) > 1:
            table.line(name, bold=True)
        first = len(table.rows) + 1
        for item in section["items"]:
            number += 1
            table.count = number
            cells = {
                order: {"value": number, "align": "center"},
                item_title: item["name"].strip(),
            }
            cells |= {unit: unit_of(item), note: item["note"]}
            if priced:
                count, each = item["quantity"], item["price"]
                if each is None and item["amount"] is not None:
                    count, each = 1, item["amount"]
                cells |= {quantity: count, price: money(value=each)}
                pair = [
                    column_letters(titles.index(title) + 1) + str(len(table.rows) + 1)
                    for title in (quantity, price)
                ]
                cells[amount] = money("*".join(pair))
            else:
                cells[amount] = money(value=item["amount"])
            table.add(cells)
            table.items[fold(item["name"]).strip()] = table.cell()
        whole = f"SUM({table.letters}{first}:{table.letters}{len(table.rows)})"
        if len(sections) > 1:
            if fold(name).startswith(("phan ", "nhom ", "hang muc ")):
                name = name[0].lower() + name[1:]
            table.line(f"{part} {name}".strip(), money(whole, bold=True), bold=True)
            whole = table.cell()
        parts.append(("-" if section["name"] in spent else "+") + whole)
    # What comes in stands first: "=C7-C12".
    table.reached = "".join(sorted(parts, key=lambda part: part[0] == "-"))[1:]
    outlay = "+".join(part[1:] for part in parts if spent and part[0] == "-")
    outlay = f"({outlay})" if "+" in outlay else outlay
    write_summary(table, bill["rows"], words, outlay)
    return {
        "title": bill["title"].strip() or words[11],
        "sheets": [{"name": words[11], "header": True, "rows": table.rows}],
    }


AVERAGE = re.compile(r"\b(?:trung binh|binh quan|average)\b")
WHOLE = re.compile(r"SUM(\([A-Z]+\d+:[A-Z]+\d+\))")
ENDS = {"least": "MIN", "most": "MAX"}


def as_average(row, item_title):
    """A total that is called the average or the least of the items, as that.

    "Trung bình mỗi hãng" and "Giá rẻ nhất" stood beside the sum of the three (measured
    2027-01-02). "Tổng chi phí trung bình mỗi tháng" and "cần ít nhất" are sums.
    """
    label = fold(row["label"]).strip()
    if row["kind"] not in SHOWN or re.search(r"\btong\b", label):
        return row
    words = {*re.findall(r"\w+", fold(item_title))} | {"khoan", "muc", "mon", "item"}
    each = re.search(r"\bmoi (?:mot )?(\w+)", label)
    if AVERAGE.search(label) and each and each[1] in words:
        return {**row, "kind": "average"}
    if re.fullmatch(r"(?:\w+ )?(?:re|thap) nhat", label):
        return {**row, "kind": "least"}
    if re.fullmatch(r"(?:\w+ )?(?:dat|cao) nhat", label):
        return {**row, "kind": "most"}
    return row


def write_summary(table, rows, words, outlay=""):
    """The rows under the list: each percentage is of the amount reached above it.

    ``outlay`` is the spending of a fund: what is added to it lessens what is left.
    """
    table.whole = table.reached
    if all(row["kind"] in SHOWN for row in rows) and WHOLE.fullmatch(table.whole):
        # Beside a tax or a discount such a row may be anything.
        rows = [as_average(row, table.titles[1]) for row in rows]
    last = [
        place
        for place, row in enumerate(rows)
        if row["kind"] not in ("per_unit", "average", *ENDS)
    ][-1:]
    if last and rows[last[0]]["kind"] not in SHOWN:
        label = words[10] if rows[last[0]]["kind"] == "already_paid" else words[9]
        rows.insert(last[0] + 1, dict(kind="total", label=label))
    # "Tạm tính" right above "Tổng cộng" says the same amount twice: the last one stays.
    rows = [
        row
        for place, row in enumerate(rows)
        if row["kind"] not in SHOWN
        or place + 1 == len(rows)
        or rows[place + 1]["kind"] not in SHOWN
    ]
    for row in rows:
        kind, label = row["kind"], row["label"].strip()
        if kind == "average":
            table.line(label, money(f"{table.base()}/{table.count}"))
            continue
        if kind in ENDS:
            table.line(label, money(ENDS[kind] + WHOLE.fullmatch(table.whole)[1]))
            continue
        if kind in SHOWN:
            table.line(label, money(table.reached, bold=True), bold=True)
            table.reached = table.cell()
        elif kind == "per_unit":
            table.line(label, money(f"{table.base()}/{row['count']:g}"))
        elif row["rate"] is None:
            table.line(label, money(value=row["amount"]))
            table.reached += ("-" if kind in TAKEN or outlay else "+") + table.cell()
        else:
            rate = f"{row['rate']:g}%"
            if not RATE.search(label):
                shown = rate.replace(".", ",") if words is WORDS["vi"] else rate
                label += f" ({shown})"
            of = table.items.get(fold(row.get("of") or "").strip()) or outlay
            table.line(label, money(f"{of or table.base()}*{rate}"))
            table.reached += ("-" if kind in TAKEN or outlay else "+") + table.cell()
