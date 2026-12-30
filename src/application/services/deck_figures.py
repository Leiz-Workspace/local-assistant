"""The charts of a slide plan: their shape, and whether the user gave their figures (ADR-242).

A chart looks exact, so every figure in it comes from the user or from what the turn read. A row
nobody gave leaves the chart, and a chart without two rows left becomes a table to fill in.
Pure functions; the plan they return is a new one.
"""

import copy
import math
import re

from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import (
    SLIDE_CHART_ROWS,
    SLIDE_CHART_SERIES,
)
from src.application.services.read_figures import WORDED
from src.application.services.vietnamese_money import amounts

OPEN = "……"
KIND_NAMES = {
    "column": "biểu đồ cột",
    "bar": "biểu đồ thanh ngang",
    "line": "biểu đồ đường",
    "pie": "biểu đồ tròn",
}
FEWEST_ROWS, TABLE_ROWS, MOST_SLICES, LONG_NAME = 2, 9, 6, 16
# "10 năm kinh nghiệm quản lý" says more than its figure.
SHORT = 4
SCALES = {
    "nghìn": 1e3,
    "ngàn": 1e3,
    "nghin": 1e3,
    "triệu": 1e6,
    "trieu": 1e6,
    "tỷ": 1e9,
    "tỉ": 1e9,
    "ty": 1e9,
}
SCALE = re.compile(rf"(?<!\w)(?:{'|'.join(SCALES)})(?!\w)", re.IGNORECASE)
NUMBER = re.compile(r"\d(?:[\d.,]*\d)?")
TOTAL = re.compile(r"(?:tong|ca nam|toan nam)\b")
GROUPS = re.compile(r"\d{1,3}(?:[.,]\d{3})+")


def is_number(value):
    """True for a finite number that is no truth value."""
    return type(value) in (int, float) and math.isfinite(value)


def shown_number(value):
    """A figure as it is written in Vietnamese: 1.250,5."""
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return text.replace(",", " ").replace(".", ",").replace(" ", ".")


def right_kind(kind, series, rows):
    """The kind of chart that can show these figures."""
    values = [value for row in rows for value in row["values"]]
    if kind == "pie" and (
        len(series) > 1 or len(rows) > MOST_SLICES or min(values) < 0 or not sum(values)
    ):
        kind = "column"
    longest = max(len(row["name"]) for row in rows)
    if kind == "column" and longest > LONG_NAME and min(values) >= 0:
        # Long names stand beside the bars; under columns they would be turned or cut.
        kind = "bar"
    return kind


def as_table(slide, known=lambda value: True):
    """The slide of a chart as a table; a figure nobody gave is left open."""
    chart = slide["chart"]
    unit = f" ({chart['unit']})" if chart["unit"] else ""
    table = [["Mục", *(f"{name}{unit}" for name in chart["series"])]]
    for row in chart["rows"][:TABLE_ROWS]:
        cells = [
            shown_number(value) if is_number(value) and known(value) else OPEN
            for value in row["values"]
        ]
        cells += [OPEN] * (len(chart["series"]) - len(cells))
        table.append([row["name"], *cells])
    kept = {key: slide[key] for key in ("title", "notes") if key in slide}
    return dict(layout="table", table=table, **kept)


def sorted_out(chart):
    """The series and rows of a chart that came as one entry for every figure.

    Lists of series and of rows apart let the model write three of four quarters as series, and
    the deck of a café kept one quarter and the total (measured 2026-12-29).
    """
    chart = dict(chart)
    figures = [
        (str(one["name"]).strip(), str(one["series"]).strip(), one["value"])
        for one in chart.pop("figures")
    ]
    names, series = (list(dict.fromkeys(one[at] for one in figures)) for at in (0, 1))
    if len(names) == 1 or (len(names) == len(figures) == len(series)):
        # What is measured is one thing; the other name tells the figures apart.
        if len(names) == 1 and len(series) > 1:
            figures = [(other, name, value) for name, other, value in figures]
        else:
            figures = [(name, "", value) for name, _, value in figures]
        names, series = (
            list(dict.fromkeys(one[at] for one in figures)) for at in (0, 1)
        )
    values = {(name, kind): value for name, kind, value in figures}
    parts = [name for name in names if not TOTAL.match(fold(name))]
    if len(parts) >= FEWEST_ROWS:
        # A total beside its parts makes them all look small.
        names = parts
    series = series[:SLIDE_CHART_SERIES]
    rows = [
        dict(
            name=name,
            values=[values[name, one] for one in series if (name, one) in values],
        )
        for name in names[:SLIDE_CHART_ROWS]
    ]
    return chart | dict(series=series, rows=rows)


def squared(plan):
    """A decoded plan whose charts have one figure for every name and series.

    The grammar of the planner can not count, so a row may be short. Anything that is no chart
    at all is left for the validator to refuse.
    """
    if type(plan) is not dict or type(plan.get("slides")) is not list:
        return plan
    plan = copy.deepcopy(plan)
    for place, slide in enumerate(plan["slides"]):
        chart = slide.get("chart") if type(slide) is dict else None
        try:
            if "figures" in chart:
                chart = slide["chart"] = sorted_out(chart)
            series = [str(name).strip() for name in chart["series"]] or [""]
            if len(series) == 1:
                series[0] = series[0] or str(slide["title"]).strip()
            rows = [
                dict(name=str(row["name"]).strip(), values=row["values"][: len(series)])
                for row in chart["rows"]
                if str(row["name"]).strip()
            ]
            if not rows:
                continue
            if len(series) > 1 and all(len(row["values"]) == 1 for row in rows):
                # Each row got a series of its own name (measured 2026-12-29, 4 of 5 charts).
                series = [str(slide["title"]).strip()]
            chart |= dict(series=series, rows=rows, unit=str(chart.get("unit") or ""))
            whole = [
                row
                for row in rows
                if len(row["values"]) == len(series)
                and all(map(is_number, row["values"]))
            ]
            if len(whole) < FEWEST_ROWS:
                plan["slides"][place] = as_table(slide)
                continue
            chart |= dict(rows=whole, kind=right_kind(chart["kind"], series, whole))
        except (AttributeError, KeyError, TypeError):
            continue
    return plan


def readings(figure):
    """What a written figure can mean: 1.250 is 1250 or 1,25."""
    found = set()
    if GROUPS.fullmatch(figure):
        found.add(float(re.sub(r"[.,]", "", figure)))
    if len(re.findall(r"[.,]", figure)) <= 1:
        found.add(float(figure.replace(",", ".")))
    return found


class Given:
    """The figures a text gives, to compare those of a chart with."""

    def __init__(self, text):
        self.worded = bool(WORDED.search(text))
        self.money = {float(value) for value in amounts(text)}
        self.plain = set()
        self.scales = {SCALES[word.lower()] for word in SCALE.findall(text)}
        for found in NUMBER.findall(text):
            self.plain |= readings(found)

    def gives(self, text):
        """True when a short text such as "435 triệu" holds figures, all of them given."""
        figures = NUMBER.findall(text)
        return (
            bool(figures)
            and len(text.split()) <= SHORT
            and all(
                any(self.holds(value, text) for value in readings(figure))
                for figure in figures
            )
        )

    def holds(self, value, unit=""):
        """True when the text gives this figure, in its unit or written out."""
        value = abs(float(value))
        if not value or self.worded:
            # Zero is said without a figure, and amounts in words can not be compared.
            return True
        found = SCALE.search(unit)
        scale = SCALES[found.group(0).lower()] if found else 1.0

        def among(wanted, figures):
            return any(math.isclose(wanted, one, rel_tol=1e-6) for one in figures)

        return (
            among(value, self.plain)
            or among(value * scale, self.money)
            or any(among(value / other, self.plain) for other in self.scales)
        )


def only_order(chart):
    """True for a chart whose figures only count its rows: 1, 2, 3, 4.

    The stages of a butterfly were drawn as four rising columns (measured 2026-12-30).
    """
    values = [row["values"] for row in chart["rows"]]
    return len(values) >= FEWEST_ROWS + 1 and values == [
        [number] for number in range(1, len(values) + 1)
    ]


def with_given_figures(plan, text, sample=False, read=""):
    """(plan, lines for the answer): only figures the text gives stay in a chart.

    ``read``: the web pages of this turn; the losses at Điện Biên Phủ, read there, were emptied
    because the user had not said them (measured 2026-12-29).
    ``sample``: the user allowed made-up figures; they stay, and the answer says what they are.
    """
    given, pages, lines = Given(text), Given(read), []
    # An amount in words somewhere on a page must not let every figure through.
    pages.worded = False
    plan = copy.deepcopy(plan)
    for place, slide in enumerate(plan["slides"]):
        if slide["layout"] != "chart":
            continue
        chart = slide["chart"]
        unit, where = chart.get("unit", ""), f"Slide {place + 1} “{slide['title']}”"

        def known(value):
            return given.holds(value, unit) or (read and pages.holds(value, unit))

        for row in chart["rows"]:
            # "Tháng 10: 0" for a month the user never named is "not known", drawn as a fall
            # to nothing (measured 2026-12-29, in both decks of a shop).
            if (
                not sample
                and not any(row["values"])
                and fold(row["name"]) not in fold(text + read)
            ):
                row["values"] = [None] * len(row["values"])
        rows = [
            row
            for row in chart["rows"]
            if None not in row["values"] and all(map(known, row["values"]))
        ]
        if only_order(chart) and not all(
            given.holds(row["values"][0], unit) for row in chart["rows"]
        ):
            kept = {key: slide[key] for key in ("title", "notes") if key in slide}
            names = [row["name"] for row in chart["rows"]]
            plan["slides"][place] = dict(layout="bullets", bullets=names, **kept)
            continue
        whole = sum(row["values"][0] or 0 for row in chart["rows"])
        if not any(value for row in chart["rows"] for value in row["values"]):
            # Nothing but zeros is how the model writes "not known" (measured 2026-12-29).
            rows = []

            def known(value):
                return False

        if (
            len(chart["rows"]) - len(rows) == 1
            and unit.strip() == "%"
            and len(chart["series"]) == 1
            and math.isclose(whole, 100, abs_tol=0.05)
        ):
            # "Còn lại": what is left of a hundred per cent.
            rows = chart["rows"]
        if len(rows) == len(chart["rows"]):
            continue
        if sample:
            lines.append(
                f"{where}: số trong biểu đồ là số minh họa do app đặt theo yêu cầu, không phải "
                "số thật. Hãy nói rõ điều này."
            )
        elif len(rows) >= FEWEST_ROWS:
            left = [row["name"] for row in chart["rows"] if row not in rows]
            chart["rows"] = rows
            lines.append(
                f"{where}: biểu đồ chỉ vẽ các mục người dùng đã cho số; chưa có số của: "
                f"{', '.join(left[:6])}. Hãy nói rõ."
            )
        else:
            # The caller names every slide that is left open.
            plan["slides"][place] = as_table(slide, known)
    return plan, lines


def chart_texts(plan):
    """The figures of the charts of a plan with their unit, as the user would write them."""
    return [
        f"{shown_number(value)} {slide['chart'].get('unit', '')}".strip()
        for slide in plan["slides"]
        if "chart" in slide
        for row in slide["chart"]["rows"]
        for value in row["values"]
    ]


def chart_words(slide):
    """What the chart of a slide shows, in one line for the answer."""
    chart = slide["chart"]
    unit = f" ({chart['unit']})" if chart["unit"] else ""
    rows = "; ".join(
        f"{row['name']}: {' / '.join(map(shown_number, row['values']))}"
        for row in chart["rows"]
    )
    names = " / ".join(chart["series"])
    return f"{KIND_NAMES[chart['kind']]} {names}{unit}: {rows}"
