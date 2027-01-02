"""Charts the user asks for on a template that has none of its own (ADR-240).

CORE answers one closed question: the kind of chart, the column of names, the columns of
values and, on a printed table, which part of its rows. The host draws it from the cells, so a
chart holds no figure of the model. Pure functions: no I/O.
"""

import re
import unicodedata

from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import MAX_CHARTS
from src.application.services.sheet_templates import Page, strict, workbook
from src.application.services.sheet_values import Results

ASKED = re.compile(r"\b(?:bieu do|do thi|charts?|graphs?)\b")
KINDS = {
    "column": "cột",
    "bar": "thanh ngang",
    "line": "đường",
    "pie": "tròn",
}
FIGURES = {"int", "number", "money", "percent", "rate"}
NAMES = {"text", "short", "choice", "date"}
MOST_CHARTS, MOST_VALUES, MOST_DRAWN = 4, 3, 6
ALL = "every part, one chart each"
KIND_WORDS = {
    # An English bar chart stands up unless it is called horizontal.
    "column": ("cot", "cot dung", "cot chong", "column", "bar"),
    "bar": ("thanh ngang", "cot ngang", "thanh", "horizontal bar"),
    "line": ("duong", "duong gap khuc", "line"),
    "pie": ("tron", "banh", "quat", "pie"),
}
KIND_OF = {word: kind for kind, words in KIND_WORDS.items() for word in words}
# "Cột tổng cộng" is a column of the table and "thành tiền" an amount, no kind of chart.
ALONE = r"(?= *(?:$|[.,;:)!?\"”+&]| (?:va|cho|theo|cua|so|the|de|trong|nhe|nua|ket) ))"
KIND = "(?:{})".format(
    "|".join(
        rf"{word}\b" + (ALONE if word in ("thanh", "banh") else "")
        for word in sorted(KIND_OF, key=len, reverse=True)
    )
)
SHAPE = r"(?:(?:hinh|dang|kieu|loai) )*"
AND = r"(?:, ?| va | and | ket hop | ?[&+/] ?)"
# "Biểu đồ cột, tròn" and "pie and bar charts": what stands beside a kind may be another one;
# "biểu đồ doanh thu dạng cột" names it later.
NAMED = re.compile(
    rf"\b(?:bieu do|do thi|chart)s?:? {SHAPE}{KIND}(?:{AND}{SHAPE}{KIND}{ALONE})*"
    rf"|\b(?:bieu do|do thi)(?: [^\W\d_]+){{1,6}} (?:dang|kieu|hinh|loai) {SHAPE}{KIND}"
    rf"|\b{KIND}(?:{AND}{KIND})* (?:charts?|graphs?)\b"
)
EITHER = re.compile(
    rf"\b(?:bieu do|do thi|charts?)\b[^.;]*\b{KIND}(?: \w+){{0,3}} (?:hoac|hay|or)"
    rf"(?: \w+){{0,3}} {KIND}|\b{KIND} charts? or (?:an? )?{KIND} charts?"
)
# Read with its accents: without them "đừng" (do not) is "dùng" (use).
REFUSED = re.compile(
    r"\b(?:không|đừng|khỏi|chẳng|khong|no|not|don't|without)(?: [^\W\d_]+){0,3}? "
    r"(?:biểu đồ|đồ thị|bieu do|do thi|charts?|graphs?)\b[^,.;!?\n]*",
    re.IGNORECASE,
)
PRODUCT = re.compile(r"\{(\w+)\}")
# How the line begins that tells the user of a chart that is not there.
NOT_DRAWN = "Tệp chưa có biểu đồ bạn xin"
NO_PLACE = (
    f"{NOT_DRAWN}: app không tìm được cột tên và cột số để vẽ. Bạn có thể mở tệp, chọn bảng "
    "rồi chèn biểu đồ, hoặc nói rõ cần vẽ cột nào."
)
NO_ANSWER = f"{NOT_DRAWN}: app chưa hỏi được model lúc này. Bạn có thể nhờ vẽ lại."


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


def filled(template, values, today=None):
    """({sheet id: the columns that show something}, whether any figure is there yet).

    All columns count while the whole form is empty.

    Measured 2026-12-28: a pie was drawn from “Thực tế”, which the user had not given yet, and
    live 2027-01-02 bars of months without a day were all 0. So the cells are worked out.
    """
    bare = {key: value for key, value in values.items() if key != "charts"}
    plan = workbook(template, {"sheets": {}, **bare})
    cells, shown, figures = Results(plan, today), {}, False
    for sheet in template["sheets"]:
        page = Page(sheet, {"sheets": {}, **bare})
        held = shown[sheet["id"]] = []
        for place, column in enumerate(sheet["columns"], 1):
            found = [
                cells.shown(sheet["name"], row, place)
                for row in range(page.first, page.last + 1)
            ]
            if column.get("kind") not in FIGURES:
                if any(value not in (None, "") for value in found):
                    held.append(column)
            elif any(isinstance(v, (int, float)) and v for v in found):
                held.append(column)
                figures = True
    if not figures:
        shown = {sheet["id"]: sheet["columns"] for sheet in template["sheets"]}
    return shown, figures


def choices(template, values, today=None):
    """What a chart may show: {"names": {label: (sheet, key)}, "values": …, "parts": …}."""
    names, shown, runs, factors = {}, {}, {}, {}
    held, _ = filled(template, values, today)
    for sheet in template["sheets"]:
        columns = held[sheet["id"]]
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
            place = sheet["id"], column["key"]
            shown[f"{sheet['name']} › {column['title']}"] = place
            if made := factors_of(column):
                factors[place] = made
        for title, first, last in found:
            runs[f"{sheet['name']} › {title}"] = (sheet["id"], first, last)
    return dict(names=names, values=shown, parts=runs, factors=factors)


def factors_of(column):
    """The columns a line total multiplies: a count and the price of one."""
    formula = column.get("formula") or ""
    if "*" not in formula or re.search(r"[+-]", formula):
        return set()
    return {*PRODUCT.findall(formula)}


def wished(request):
    """The words without what the user refuses: "không vẽ biểu đồ tròn"."""
    return REFUSED.sub(" ; ", request)


def is_refused(request):
    """Whether these words speak of a chart only to refuse it."""
    return about_chart(request) and not about_chart(wished(request))


def named_kinds(request):
    """The kinds of chart these words name: "biểu đồ cột và tròn" are two.

    None of "biểu đồ cột hoặc đường": either will do, so nothing of them can be missing.
    """
    text = fold(wished(request))
    if EITHER.search(text):
        return ()
    named = " ; ".join(match[0] for match in NAMED.finditer(text))
    return tuple(
        dict.fromkeys(KIND_OF[word] for word in re.findall(rf"\b{KIND}", named))
    )


def open_kinds(request):
    """The kinds CORE may answer: those named, and one that only follows later.

    "Biểu đồ cột cho doanh thu, tròn cho số lượng": whether "tròn" is a chart is for CORE.
    """
    kinds = named_kinds(request)
    later = re.findall(r"\b(?:tron|banh|duong|pie|line)\b", fold(wished(request)))
    return tuple(dict.fromkeys((*kinds, *(KIND_OF[w] for w in later)))) if kinds else ()


def right_kinds(charts, wanted):
    """(The charts in the kind the user names, the kinds named that none of them has).

    A template with bars that lie is still right for "biểu đồ cột": only its bars stand up.
    """
    charts = [dict(chart) for chart in charts]
    for kind, other in (("column", "bar"), ("bar", "column")):
        if kind in wanted and not any(chart["type"] == kind for chart in charts):
            for chart in charts:
                if chart["type"] == other and other not in wanted:
                    chart["type"] = kind
    return charts, tuple(k for k in wanted if k not in {c["type"] for c in charts})


WANTED = (
    "Host task: the user asks for an Excel file. Say which charts they ask for in it. Reply "
    "with one JSON object.",
    "wanted: true when the user wants a chart in this file; false when they want none, or "
    "will draw it on their own.",
)


def schema(held, kinds=()):
    """Only what the tables hold, in the kinds the user names, can be answered."""
    if not held["values"]:
        return strict({"wanted": {"type": "boolean"}})
    chart = {
        "type": {"enum": [*(kinds or KINDS)]},
        "names": {"enum": [*held["names"]]},
        "values": {
            "type": "array",
            "minItems": 1,
            "maxItems": MOST_VALUES,
            "items": {"enum": [*held["values"]]},
        },
    }
    if held["parts"]:
        chart["part"] = {"enum": [ALL, *held["parts"]]}
    listed = {"type": "array", "maxItems": MOST_CHARTS, "items": strict(chart)}
    return strict({"wanted": {"type": "boolean"}, "charts": listed})


def question(held, request, wording="", drawn=()):
    """The closed question about the charts; ``drawn`` are the kinds the file has already."""
    if len(request) > 2000:
        # The wish for a chart often stands last.
        request = f"{request[:1000]} … {request[-1000:]}"
    said = [f"\nThe user's words: “{request}”"]
    if wording and wording != request:
        said.append(f"The assistant's wording of them: “{wording[:1000]}”")
    if not held["values"]:
        return "\n".join([*WANTED, *said])
    lines = [
        *WANTED,
        "charts: one entry for each chart the user asks for, usually one. When they want a "
        "chart for every part, one for each part. Empty when none is wanted, or when no "
        "column below holds the figures the user wants to see.",
        "type: “pie” for the shares of a whole (biểu đồ tròn), “line” for a change over time "
        "(biểu đồ đường), “bar” or “column” to compare (thanh ngang, cột).",
        "names: the column whose texts name the parts of the chart.",
        "values: the column or columns of figures the user wants to see, of one unit and on "
        "the same sheet as the names; one for a pie. What the user names comes first. "
        "Otherwise an amount of money comes before a count or the price of one piece.",
    ]
    if held["parts"]:
        lines.append(
            f"part: which rows the chart shows. “{ALL}” unless the user means one of them, or "
            "the chart is on a sheet without parts."
        )
    if drawn:
        lines.append(f"The file has this already, leave it out: {', '.join(drawn)}.")
    lines += [
        "\nColumns of names: " + "; ".join(held["names"]),
        "Columns of figures: " + "; ".join(held["values"]),
    ]
    if held["parts"]:
        lines.append("Parts: " + "; ".join(held["parts"]))
    return "\n".join([*lines, *said])


def told_columns(request):
    """The words after the first chart the user names, up to the end of the sentence."""
    found = re.search(r"\b(?:bieu do|do thi|charts?)\b([^.;]*)", fold(wished(request)))
    return f" {' '.join(re.findall(r'\w+', found[1]))} " if found else ""


def named_things(request):
    """The things listed after the first chart the user names."""
    found = re.search(r"\b(?:bieu do|do thi|charts?)\b([^.;]*)", fold(wished(request)))
    parts = re.split(r",|\b(?:va|voi|and|with)\b", found[1]) if found else []
    return [part for part in parts if re.search(r"\w", part)]


def is_told(label, words):
    """Whether the words name this column: "tồn cuối" is “Tồn cuối kỳ”."""
    title = re.findall(r"\w+", fold(label.split(" › ")[-1]))[:2]
    return bool(title) and f" {' '.join(title)} " in words


def sum_is_told(label, request):
    """Whether the words name what this column sums: "lương từng người" is “Tổng lương”.

    Read with its accents where the user writes them: "số lượng" is no "lương".
    """
    # “Tổng lương (nghìn)” names its unit too.
    title = re.sub(r"\([^()]*\)", " ", label.split(" › ")[-1])
    title = " ".join(unicodedata.normalize("NFC", title).lower().split())
    spoken = unicodedata.normalize("NFC", wished(request)).lower()
    if spoken.isascii():
        title = fold(title)
    summed = re.match(r"(?:tổng|tong|total)(?: (?:số|cộng|so|cong))? (.+)", title)
    after = re.search(r"\b(?:biểu đồ|đồ thị|bieu do|do thi|charts?)\b([^.;]*)", spoken)
    if not summed or not after:
        return False
    thing = " ".join(re.findall(r"\w+", summed[1])[:2])
    return f" {thing} " in f" {' '.join(re.findall(r'\w+', after[1]))} "


def told_among(labels, request):
    """The columns the user names for the chart, or else the sums of what they name."""
    words, labels = told_columns(request), [*labels]
    told = [label for label in labels if is_told(label, words)]
    return told or [label for label in labels if sum_is_told(label, request)]


def may_be_meant(titles, request):
    """Whether the user may have asked for the figures under these titles.

    “Số lượng bằng biểu đồ cột” names them before the chart, and "a chart of cups sold" names
    the quantity in other words.
    """
    words = told_columns(request)
    if BY_CHART.search(fold(request)):
        return True
    if len(titles) == 1 and words.strip() and not ANY_CHART.fullmatch(words):
        return True
    shown = {*re.findall(r"\w+", fold(" ".join(titles)))}
    return bool(shown & {*re.findall(r"\w+", words)})


def with_results(values, held, request):
    """What a count and a price come to, where only those two were chosen and none was named.

    "Có dòng tổng và biểu đồ cột" drew cups beside prices, not the sales (measured 2027-01-02).
    """
    places = [held["values"][value] for value in values if value in held["values"]]
    titles = [value.split(" › ")[-1] for value in values]
    if not places or may_be_meant(titles, request):
        return values
    home = places[0][0]
    for label, place in held["values"].items():
        made = held["factors"].get(place, set())
        if (
            place[0] == home
            and len(made) > 1
            and all(one[0] == home and one[1] in made for one in places)
        ):
            return [label]
    return values


def as_told(answer, request, held=None):
    """The answer with only the columns the user names, where they name some of them.

    “Biểu đồ tồn cuối” came with what went in and out as well (live 2027-01-02).
    """
    words, charts = told_columns(request), []
    for chart in answer["charts"]:
        told = told_among(chart["values"], request)
        if told and held and not any(is_told(label, words) for label in told):
            # "Biểu đồ thu chi" is no “Tổng thu” alone; the wage of a day is part of the wage.
            made = {
                (place[0], at)
                for place in (held["values"].get(label) for label in told)
                if place
                for at in held["factors"].get(place, ())
            }
            rest = (held["values"].get(v) for v in chart["values"] if v not in told)
            told = told if all(place in made for place in rest) else []
        # "Kế hoạch và thực hiện": the second may have another title in the table.
        if len(told) == 1 and re.search(r" (?:va|voi|so sanh|and|versus|vs) ", words):
            told = []
        if told and len(named_things(request)) > len(told):
            # "Lương cơ bản, phụ cấp và thực lĩnh": the first is “Lương tháng” here.
            told = []
        values = told or chart["values"]
        if held and not told:
            values = with_results(values, held, request)
        charts.append({**chart, "values": values})
    return {**answer, "charts": charts}


def places_of(held, chart):
    """(Home, place of the names, places of the figures, the part or None), or None.

    The figures say which table is meant; a name taken from another one is set right.
    """
    shown = [held["values"][v] for v in chart["values"] if v in held["values"]]
    if not shown:
        return None
    home = shown[0][0]
    names = held["names"].get(chart["names"])
    if names is None or names[0] != home:
        names = next((n for n in held["names"].values() if n[0] == home), None)
    if names is None:
        return None
    figures = [at for where, at in dict.fromkeys(shown) if where == home]
    figures = [at for at in figures if at != names[1]]
    for at in list(figures):
        # A count and a price beside what they come to: only the line total is worth seeing.
        made = held["factors"].get((home, at), set())
        if made and made <= {*figures}:
            figures = [other for other in figures if other not in made]
    part = held["parts"].get(chart.get("part"))
    part = part if part and part[0] == home else None
    return (home, names[1], figures, part) if figures else None


def in_turn(asked, room):
    """(The charts that have room, how many have none), one of each list after the other.

    Columns and pies for seven parts: both kinds are there when only some have room.
    """
    found = []
    for place in range(max(map(len, asked), default=0)):
        for charts in asked:
            if place < len(charts) and charts[place] not in found:
                found.append(charts[place])
    return found[: max(room, 0)], max(len(found) - max(room, 0), 0)


def specs(template, held, answer):
    """({sheet id: [chart]}, how many had no room) of the answer."""
    asked = []
    for one in answer["charts"]:
        found = places_of(held, one)
        if one["type"] not in KINDS or found is None:
            continue
        sheet_id, names, keys, part = found
        sheet = next(s for s in template["sheets"] if s["id"] == sheet_id)
        runs = (
            [part] if part else [p for p in held["parts"].values() if p[0] == sheet_id]
        )
        whole = (sheet_id, 0, len(sheet["rows"].get("fixed", ())) - 1)
        if "fixed" in sheet["rows"] and not runs:
            continue
        asked.append(
            [
                (sheet_id, chart)
                # Twelve months without a total are drawn as an open table is.
                for run in ([None] if runs in ([], [whole]) else runs)
                for chart in sheet_specs(sheet, one["type"], names, keys, run)
            ]
        )
    own = sum(len(sheet.get("charts", ())) for sheet in template["sheets"])
    found, left = in_turn(asked, min(MOST_DRAWN, MAX_CHARTS - own))
    drawn = {}
    for sheet_id, chart in found:
        drawn.setdefault(sheet_id, []).append(chart)
    return drawn, left


def sheet_specs(sheet, kind, names, keys, run):
    """The charts of one answer on one run of rows, or on a whole open table."""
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
    return charts


# "Một biểu đồ cột" names a kind and nothing to show.
ANY_CHART = re.compile(
    r"(?: (?:hinh|dang|cot|thanh|ngang|dung|doc|tron|banh|duong|mien|minh|hoa|nhe|nha|nua|"
    r"bar|column|line|pie|too|please))* "
)


# "Vẽ số còn lại bằng biểu đồ cột" names the figures before the chart.
BY_CHART = re.compile(
    r"\b(?:bang|qua|duoi dang|tren|thanh|as an?|in an?) (?:mot |1 )?"
    r"(?:bieu do|do thi|(?:\w+ )?charts?)\b"
    r"|\b(?:ve|the hien|minh hoa|bieu dien) (?!them |mot |1 |bieu do|do thi)\w+[^.;,]*"
    r"\b(?:bieu do|do thi)\b"
)


def own_first(template, drawn, request):
    """The charts to draw, showing what the template shows where the user names nothing.

    "Có biểu đồ cột" drew counts of pieces beside prices, next to the sales the template
    draws anyway (live 2027-01-02).
    """
    words = told_columns(request)
    if not words or not ANY_CHART.fullmatch(words) or BY_CHART.search(fold(request)):
        return drawn
    drawn = {key: list(charts) for key, charts in drawn.items()}
    for sheet in template["sheets"]:
        new = drawn.get(sheet["id"], [])
        for place, chart in enumerate(sheet.get("charts", ())[: len(new)]):
            if new[place]["type"] == "pie" and len(chart["values"]) > 1:
                continue
            if "rows" not in new[place]:
                new[place] = {**chart, "type": new[place]["type"]}
    return drawn


def without_own(template, drawn):
    """(The template with its charts in the kinds asked for, the charts to add, those asked
    for, the others the template has).

    A chart of its own over the same columns as one asked for is that chart.
    """
    drawn, asked = {key: list(charts) for key, charts in drawn.items()}, []
    others, sheets = [], []
    for sheet in template["sheets"]:
        charts = []
        for chart in map(dict, sheet.get("charts", ())):
            new = drawn.get(sheet["id"], [])
            same = [
                one
                for one in new
                if "rows" not in one
                and (
                    one["values"] == chart["values"]
                    # A pie shows one column only.
                    or (one["type"] != "pie" and {*one["values"]} <= {*chart["values"]})
                )
            ]
            if same:
                chart["type"] = same[0]["type"]
                new.remove(same[0])
            (asked if same else others).append(chart)
            charts.append(chart)
        sheets.append(dict(sheet, charts=charts))
    drawn = {key: charts for key, charts in drawn.items() if charts}
    asked += [chart for charts in drawn.values() for chart in charts]
    return dict(template, sheets=sheets), drawn, asked, others


def undrawn(kinds, charts, left=0):
    """What the user must read about the kinds they named and the charts without room."""
    lines = []
    if kinds := [KINDS[k] for k in kinds if k not in {c["type"] for c in charts}]:
        lines.append(f"{NOT_DRAWN}: còn thiếu biểu đồ {' và '.join(kinds)}.")
    if left:
        lines.append(
            f"{NOT_DRAWN} cho mọi phần: còn {left} biểu đồ không đủ chỗ. Bạn có thể nhờ vẽ "
            "riêng từng phần."
        )
    return lines


def told(charts):
    """What the answer says about the charts that were drawn."""
    return [f"biểu đồ {KINDS[chart['type']]} “{chart['title']}”" for chart in charts]
