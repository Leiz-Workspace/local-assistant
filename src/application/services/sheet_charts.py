"""Charts the user asks for on a template that has none of its own (ADR-240).

CORE answers one closed question: the kind of chart, the column of names, the columns of
values and, on a printed table, which part of its rows. The host draws it from the cells, so a
chart holds no figure of the model. Pure functions: no I/O.
"""

import re

from src.application.services.file_claim_guard import fold
from src.application.services.sheet_templates import strict

ASKED = re.compile(r"\b(?:bieu do|do thi|charts?|graphs?)\b")
KINDS = {
    "column": "cột",
    "bar": "thanh ngang",
    "line": "đường",
    "pie": "tròn",
}
FIGURES = {"int", "number", "money", "percent", "rate"}
NAMES = {"text", "short", "choice", "date"}
NONE, MOST_VALUES = "none", 3


def about_chart(text):
    """Whether these words name a chart."""
    return bool(ASKED.search(fold(text)))


def parts(sheet):
    """(name, first place, last place) of the runs of plain rows of a printed table.

    A total or the title of a section inside a chart would count everything twice.
    """
    found, title, start = [], sheet["name"], None
    rows = [*sheet["rows"].get("fixed", ()), {"section": True}]
    for place, row in enumerate(rows):
        plain = not row.get("section") and not row.get("sum")
        if plain and start is None:
            start = place
        if not plain and start is not None:
            if place - start > 1:
                found.append((title, start, place - 1))
            start = None
        if row.get("section") and row.get("cells"):
            title = str(next(iter(row["cells"].values())))
    return found


def filled(sheet, values):
    """The columns that show something: every one while the table is empty.

    Measured 2026-12-28: a pie was drawn from “Thực tế”, which the user had not given yet.
    """
    rows = (values.get("sheets", {}).get(sheet["id"]) or {}).get("rows") or []
    given = {key for row in rows for key, value in row.items() if value is not None}
    return [
        column
        for column in sheet["columns"]
        if not rows
        or column["key"] in given
        or (column.get("formula") and set(column.get("when") or ()) <= given)
        or any(
            column["key"] in r.get("cells", {}) for r in sheet["rows"].get("fixed", ())
        )
    ]


def choices(template, values):
    """What a chart may show: {"names": {label: (sheet, key)}, "values": …, "parts": …}."""
    names, shown, runs = {}, {}, {}
    for sheet in template["sheets"]:
        columns = filled(sheet, values)
        own = [c for c in columns if c.get("kind", "text") in NAMES]
        figures = [c for c in columns if c.get("kind") in FIGURES]
        printed = "fixed" in sheet["rows"]
        found = parts(sheet)
        if not figures or (printed and not found):
            continue
        # The number of a period names the rows of a schedule: "Kỳ 1, 2, 3".
        own = own or figures[:1]
        for column in own:
            names[f"{sheet['name']} › {column['title']}"] = (sheet["id"], column["key"])
        for column in figures:
            shown[f"{sheet['name']} › {column['title']}"] = (
                sheet["id"],
                column["key"],
            )
        for title, first, last in found:
            runs[f"{sheet['name']} › {title}"] = (sheet["id"], first, last)
    return dict(names=names, values=shown, parts=runs)


def schema(held):
    """Only what the table holds can be answered."""
    fields = {
        "type": {"enum": [*KINDS, NONE]},
        "names": {"enum": [*held["names"]]},
        "values": {
            "type": "array",
            "minItems": 1,
            "maxItems": MOST_VALUES,
            "items": {"enum": [*held["values"]]},
        },
    }
    if held["parts"]:
        fields["part"] = {"enum": [*held["parts"]]}
    return strict(fields)


def question(template, held, request):
    """The closed question about the chart."""
    lines = [
        "Host task: the user asks for an Excel file with a chart. Say what the chart shows. "
        "Reply with one JSON object.",
        "type: “pie” for the shares of a whole (biểu đồ tròn), “line” for a change over time "
        "(biểu đồ đường), “bar” or “column” to compare (thanh ngang, cột); the kind the user "
        "names comes first; “none” when the user wants no chart.",
        "names: the column whose texts name the parts of the chart.",
        "values: the column or columns of figures the user wants to see; one for a pie.",
    ]
    if held["parts"]:
        lines.append("part: which rows of the table the chart shows.")
    lines += [
        f"\nThe table “{template['name']}”.",
        "Columns of names: " + "; ".join(held["names"]),
        "Columns of figures: " + "; ".join(held["values"]),
    ]
    if held["parts"]:
        lines.append("Parts: " + "; ".join(held["parts"]))
    return "\n".join(lines) + f"\n\nThe user's words: “{request[:2000]}”"


def specs(template, held, answer):
    """{sheet id: [chart]} of the answer, or {} when no chart can be drawn from it."""
    kind = answer["type"]
    if kind not in KINDS:
        return {}
    sheet_id, names = held["names"][answer["names"]]
    keys = [held["values"][label] for label in dict.fromkeys(answer["values"])]
    keys = [key for home, key in keys if home == sheet_id and key != names]
    run = held["parts"].get(answer.get("part"))
    sheet = next(s for s in template["sheets"] if s["id"] == sheet_id)
    if not keys or ("fixed" in sheet["rows"] and (not run or run[0] != sheet_id)):
        return {}
    titles = {column["key"]: column["title"] for column in sheet["columns"]}
    places = {column["key"]: place for place, column in enumerate(sheet["columns"])}
    keys = sorted(keys[:1] if kind == "pie" else keys, key=places.get)
    groups = [[keys[0]]]
    for before, key in zip(keys, keys[1:]):
        # A chart reads one block of columns; columns apart get a chart each.
        # On a printed table the titles do not stand over the part, so each is named alone.
        if not run and places[key] == places[before] + 1:
            groups[-1].append(key)
        else:
            groups.append([key])
    charts = []
    for group in groups:
        shown = " và ".join(titles[key] for key in group)
        chart = dict(
            type=kind,
            title=f"{shown} theo {titles[names][:1].lower()}{titles[names][1:]}",
            names=names,
            values=group,
        )
        charts.append(chart | (dict(rows=run[1:]) if run else {}))
    return {sheet_id: charts}


def told(charts):
    """What the answer says about the charts that were drawn."""
    return [
        f"biểu đồ {KINDS[chart['type']]} “{chart['title']}”"
        for drawn in charts.values()
        for chart in drawn
    ]
