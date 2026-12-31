"""A workbook worked out from single figures: CORE names the figures and steps, the host writes it.

"Nuôi gà 500 con, mỗi con ăn 0,1 kg cám một ngày, giá bán 90 nghìn một kg, …" is no list and no
template. Planned freely it came out as one hen a row with figures typed as text, or as a chart of
kilograms beside dong (2026-12-30). Here every figure stands once under its own name, every step
reads those cells, and how it is worked out is written beside it in words.

Pure functions: no store, no logging, no I/O.
"""

from __future__ import annotations

import ast
import math
import operator
import re

from src.application.services.file_claim_guard import fold

LEAST_FIGURES, MOST_GIVEN, MOST_STEPS = 3, 24, 16
TEXT_CHARS, FORMULA_CHARS = 90, 300
WORDS = {
    "vi": ("Nội dung", "Giá trị", "Đơn vị", "Cách tính", "Số liệu đã cho", "Bảng tính"),
    "en": ("Item", "Value", "Unit", "How it is worked out", "Given", "Sheet"),
}
TASK = (
    "Host task: decide whether the Excel sheet asked for below is one calculation from single "
    "figures, and if so name the figures and the steps. The host draws the sheet and writes "
    "the formulas. Reply with one JSON object.\n"
    "fits: true only when the user gives single figures about one thing (how many, how much "
    "each, a price, a rate, a duration) and the sheet has to work out results from them, such "
    "as a cost, an income, a profit or a quantity. false when the sheet needs a row for each of "
    "several people, goods, days, weeks or months, a schedule, a list to fill in, or two "
    "choices beside each other. When false, leave the lists empty.\n"
    "language: the language of the user's own line. Write every text in it. Names and units are "
    "read by people in the table: ordinary words with their accents and spaces, a capital first "
    "letter for a name, never an identifier with underscores.\n"
    "title: a short name for the sheet, written like an ordinary sentence.\n"
    "given: every figure the user gives, each once, with its id g1, g2, g3 and so on, a short "
    "name of its own that says what it is, its value and its unit. Money is in full: 12 nghìn is 12000 with the unit đồng. A "
    "percentage keeps its number, 3 with the unit %. Never add a figure the user did not give.\n"
    "steps: what is worked out, in order, each with its id s1, s2, s3 and so on, a short name, "
    "its unit and its formula. A formula holds the ids of figures and of earlier steps with "
    "+ - * / and brackets ( ). A figure in % is its number there, 3 for 3%, so it is "
    "divided by 100. Use the figures by their ids, never as numbers. Check that the units "
    "come out right: kilograms times dong for one kilogram are dong. Every figure given is "
    "needed in some step, and the last steps are what the user wants to know.\n"
)


def _strict(**properties):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


_TEXT = {"type": "string", "minLength": 1, "maxLength": TEXT_CHARS}
_UNIT = {"type": "string", "maxLength": 30}
_ID = {"type": "string", "minLength": 2, "maxLength": 4}
SCHEMA = _strict(
    fits={"type": "boolean"},
    language={"enum": ["vi", "en"]},
    title={"type": "string", "maxLength": TEXT_CHARS},
    given={
        "type": "array",
        "maxItems": MOST_GIVEN,
        "items": _strict(id=_ID, name=_TEXT, value={"type": "number"}, unit=_UNIT),
    },
    steps={
        "type": "array",
        "maxItems": MOST_STEPS,
        "items": _strict(
            id=_ID,
            name=_TEXT,
            unit=_UNIT,
            formula={"type": "string", "minLength": 1, "maxLength": FORMULA_CHARS},
        ),
    },
)
NAME = re.compile(r"\[([^\[\]]+)\]")
ID = re.compile(r"\b[a-z]\d{1,2}\b")
PLAIN = re.compile(r"[\d\s.+\-*/()]*")
# Numbers of a calendar or of a unit; any other in a formula is a figure without a name.
KNOWN = {0, 1, 2, 7, 10, 12, 24, 30, 52, 60, 100, 365, 1000, 10**6}
SIGNS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


def key(name):
    """A name without case and accents, as steps repeat it."""
    return " ".join(fold(name).split())


def is_rate(item):
    """Whether a figure is a percentage."""
    return item["unit"].strip().startswith("%")


def tidy(plan):
    """The plan with names as words ("số_lượng_gà" is "Số lượng gà") and formulas on names.

    CORE writes the formulas on short ids: with names in them it wrote names like variables, and
    misspelt them (measured 2026-12-30).
    """

    def words(name):
        text = " ".join(name.replace("_", " ").split())
        return text[:1].upper() + text[1:]

    items = {
        part: [{**item, "name": words(item["name"])} for item in plan[part]]
        for part in ("given", "steps")
    }
    names = {i["id"]: i["name"] for i in (*items["given"], *items["steps"])}
    for step in items["steps"]:
        step["formula"] = ID.sub(
            lambda one: f"[{names[one[0]]}]" if one[0] in names else one[0],
            NAME.sub(lambda name: name[1], step["formula"]),
        )
    return {**plan, **items}


def worked_out(formula, values):
    """The number a formula comes to, or None; ``values`` are named by ``key``."""

    def number(node):
        if isinstance(node, ast.BinOp) and type(node.op) in SIGNS:
            return SIGNS[type(node.op)](number(node.left), number(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -number(node.operand)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value
        raise ValueError("unknown_part")

    plain = NAME.sub(lambda name: f"({values[key(name[1])]!r})", formula)
    try:
        found = float(number(ast.parse(plain.strip(), mode="eval").body))
    except (ValueError, SyntaxError, ZeroDivisionError, OverflowError, RecursionError):
        return None
    return found if math.isfinite(found) else None


def results(plan):
    """The value of every figure and step by its key, not a number for a bad step."""
    values = {key(item["name"]): item["value"] for item in plan["given"]}
    for step in plan["steps"]:
        known = all(key(name) in values for name in NAME.findall(step["formula"]))
        plain = PLAIN.fullmatch(NAME.sub("", step["formula"]))
        found = worked_out(step["formula"], values) if known and plain else None
        values[key(step["name"])] = math.nan if found is None else found
    return values


def faults(plan, held, asked):
    """What is wrong with a plan, in words for CORE.

    ``held`` are the figures of the user in every way they may be read, ``asked`` those that
    have to stand in the sheet.
    """
    names = [key(item["name"]) for item in (*plan["given"], *plan["steps"])]
    found = [
        f"the name “{name}” is used twice"
        for name in dict.fromkeys(names)
        if names.count(name) > 1
    ]
    if not plan["given"] or not plan["steps"]:
        return ["there are no figures or no steps"]
    whole = " ".join(item["name"] for item in (*plan["given"], *plan["steps"]))
    if plan["language"] == "vi" and whole.isascii():
        found.append("the names are identifiers, not words with accents and spaces")
    rates = {key(i["name"]) for i in (*plan["given"], *plan["steps"]) if is_rate(i)}
    found += [
        f"“{step['name']}” takes a percentage without dividing it by 100"
        for step in plan["steps"]
        if not is_rate(step)
        and rates & {key(name) for name in NAME.findall(step["formula"])}
        and not re.search(r"\b100\b", NAME.sub("", step["formula"]))
    ]
    found += [
        f"the user never gave {item['value']:g} for “{item['name']}”"
        for item in plan["given"]
        if float(item["value"]) not in held
    ]
    stated = {float(item["value"]) for item in plan["given"]}
    found += [f"the figure {one:g} is missing" for one in sorted(asked - stated)]
    values = results(plan)
    for step in plan["steps"]:
        if math.isnan(values[key(step["name"])]):
            found.append(f"the formula of “{step['name']}” cannot be read")
        loose = re.findall(r"\d+(?:\.\d+)?", NAME.sub("", step["formula"]))
        if strange := [one for one in loose if float(one) not in KNOWN]:
            found.append(
                f"“{step['name']}” holds the number {strange[0]} instead of a name"
            )
    used = {key(n) for step in plan["steps"] for n in NAME.findall(step["formula"])}
    found += [
        f"no step uses “{item['name']}”"
        for item in plan["given"]
        if key(item["name"]) not in used
    ]
    return found


def spoken(formula):
    """A formula in words: "[Số gà] * (1 - [Tỷ lệ chết])" is "Số gà × (1 − Tỷ lệ chết)"."""
    text = NAME.sub(lambda name: f"\0{name[1].strip()}\0", formula)
    parts = text.split("\0")
    for place in range(0, len(parts), 2):
        signs = parts[place].replace("*", "×").replace("/", "÷").replace("-", "−")
        parts[place] = re.sub(r"\s*([×÷−+])\s*", r" \1 ", signs)
    return " ".join("".join(parts).split())


def shown_format(value):
    """The number format of one value."""
    return "#,##0" if float(value).is_integer() or abs(value) >= 1000 else None


def workbook(plan):
    """The decoded workbook plan: a figure or a step a row, formulas on the cells of column B."""
    words = WORDS[plan["language"]]
    values, rows, cells = results(plan), [list(words[:4])], {}
    for item in plan["given"]:
        value = values[key(item["name"])]
        cells[key(item["name"])] = f"B{len(rows) + 1}"
        cell = {"value": value, "number_format": shown_format(value)}
        rows.append([item["name"].strip(), cell, item["unit"].strip(), words[4]])
    for place, step in enumerate(plan["steps"]):
        formula = NAME.sub(lambda name: cells[key(name[1])], step["formula"])
        value = values[key(step["name"])]
        cells[key(step["name"])] = f"B{len(rows) + 1}"
        bold = {"bold": True} if place + 1 == len(plan["steps"]) else {}
        shown = shown_format(value)
        rows.append(
            [
                {"value": step["name"].strip(), **bold},
                {"formula": "=" + formula.strip(), "number_format": shown, **bold},
                step["unit"].strip(),
                {"value": spoken(step["formula"]), "wrap": True},
            ]
        )
    sheet = {"name": words[5], "header": True, "rows": rows}
    sheet["column_widths"] = [34, 18, 16, 52]
    return {"title": plan["title"].strip() or words[5], "sheets": [sheet]}


def told(plan):
    """The results in words for the answer."""
    values = results(plan)
    lines = []
    for step in plan["steps"]:
        value = values[key(step["name"])]
        text = f"{value:,.2f}".rstrip("0").rstrip(".")
        if plan["language"] == "vi":
            text = text.replace(",", "\0").replace(".", ",").replace("\0", ".")
        lines.append(f"{step['name'].strip()}: {text} {step['unit'].strip()}".strip())
    return lines
