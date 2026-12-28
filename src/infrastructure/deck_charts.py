"""Draw a native chart on a slide, without the workbook python-pptx puts inside (ADR-242).

A file with an embedded workbook is refused by the checks of this app when it is sent back to be
read or edited, so the chart keeps its figures and its colors and has no "Edit data" sheet.
"""

from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.dml import MSO_THEME_COLOR
from pptx.util import Emu, Pt

from src.application.services.deck_forms import chart_figures

KINDS = {
    "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
    "bar": XL_CHART_TYPE.BAR_CLUSTERED,
    "line": XL_CHART_TYPE.LINE_MARKERS,
    "pie": XL_CHART_TYPE.PIE,
}
ACCENTS = (
    MSO_THEME_COLOR.ACCENT_1,
    MSO_THEME_COLOR.ACCENT_2,
    MSO_THEME_COLOR.ACCENT_3,
    MSO_THEME_COLOR.ACCENT_4,
    MSO_THEME_COLOR.ACCENT_5,
    MSO_THEME_COLOR.ACCENT_6,
)
TEXT, LABEL = 18, 16
NEAR = 60
LIGHTER = 0.4


def told_apart(colors):
    """The accents of a palette: first the ones that differ from each other and the paper.

    One design has the same red twice, and two shares of a pie looked like one (seen
    2026-12-29). Without a palette the order of the theme stays.
    """
    if not colors:
        return ACCENTS

    def far(first, second):
        """True when two colors are easy to tell apart."""
        parts = [
            int(first[at : at + 2], 16) - int(second[at : at + 2], 16)
            for at in (0, 2, 4)
        ]
        return sum(part * part for part in parts) ** 0.5 >= NEAR

    kept, rest, seen = [], [], [colors["lt1"]]
    for number, accent in enumerate(ACCENTS, 1):
        value = colors[f"accent{number}"]
        if all(far(value, other) for other in seen):
            seen.append(value)
            kept.append(accent)
        else:
            rest.append(accent)
    return tuple(kept or rest)


def without_workbook(chart):
    """Take the embedded workbook out of a chart; its figures stay in the chart itself."""
    space = chart._chartSpace
    for data in space.xpath("c:externalData"):
        chart.part.drop_rel(data.rId)
        space.remove(data)


def paint(format, accents, place):
    """Fill one bar, slice or marker with its color; a second round of colors is lighter."""
    round_, place = divmod(place, len(accents))
    format.fill.solid()
    format.fill.fore_color.theme_color = accents[place]
    if round_:
        format.fill.fore_color.brightness = LIGHTER if round_ == 1 else -LIGHTER


def draw_chart(slide, chart, box, ink=MSO_THEME_COLOR.TEXT_1, colors=None):
    """Place the chart of a validated plan inside a box of a slide."""
    accents = told_apart(colors)
    names, series, shown = chart_figures(chart)
    unit = chart["unit"].strip()
    if unit == "%":
        shown += '"%"'
    data = CategoryChartData(number_format=shown)
    data.categories = names
    for name, values in series:
        data.add_series(name, values)
    kind = chart["kind"]
    drawn = slide.shapes.add_chart(KINDS[kind], *map(Emu, box), data).chart
    drawn.font.size, drawn.font.color.theme_color = Pt(TEXT), ink
    drawn.has_title = bool(unit)
    if unit:
        frame = drawn.chart_title.text_frame
        frame.text = f"Đơn vị: {unit}"
        font = frame.paragraphs[0].runs[0].font
        font.size, font.bold, font.italic = Pt(LABEL), False, True
        font.color.theme_color = ink
        drawn.chart_title.include_in_layout = False
    drawn.has_legend = kind == "pie" or len(series) > 1
    if drawn.has_legend:
        drawn.legend.include_in_layout = False
        drawn.legend.position = (
            XL_LEGEND_POSITION.RIGHT if kind == "pie" else XL_LEGEND_POSITION.BOTTOM
        )
        drawn.legend.font.size = Pt(TEXT)
        drawn.legend.font.color.theme_color = ink
    plot = drawn.plots[0]
    plot.has_data_labels = True
    labels = plot.data_labels
    labels.font.size, labels.font.color.theme_color = Pt(LABEL), ink
    labels.number_format, labels.number_format_is_linked = shown, False
    if kind == "pie":
        labels.position = XL_LABEL_POSITION.OUTSIDE_END
        labels.show_value = True
        # Amounts also get their share of the whole; Excel works it out.
        labels.show_percentage = unit != "%"
        for place in range(len(names)):
            point = plot.series[0].points[place]
            paint(point.format, accents, place)
            point.format.line.color.theme_color = MSO_THEME_COLOR.BACKGROUND_1
    else:
        plot.vary_by_categories = False
        labels.position = (
            XL_LABEL_POSITION.ABOVE if kind == "line" else XL_LABEL_POSITION.OUTSIDE_END
        )
        for place, item in enumerate(plot.series):
            if kind == "line":
                item.smooth = False
                color = accents[place % len(accents)]
                item.format.line.color.theme_color = color
                item.format.line.width = Pt(3)
                paint(item.marker.format, accents, place)
            else:
                paint(item.format, accents, place)
        if kind != "line":
            plot.gap_width = 60
        # The figures stand on the bars: the axis of values would only repeat them.
        drawn.value_axis.visible = False
        drawn.value_axis.has_major_gridlines = False
        drawn.category_axis.tick_labels.font.size = Pt(TEXT)
        drawn.category_axis.format.line.color.theme_color = ink
        if kind == "bar":
            drawn.category_axis.reverse_order = True
        if all(value >= 0 for _, values in series for value in values):
            drawn.value_axis.minimum_scale = 0
    without_workbook(drawn)
    return drawn


def shows(shape, chart):
    """True when a reopened shape is the chart of the plan, with the same names and figures."""
    if not getattr(shape, "has_chart", False) or not shape.has_chart:
        return False
    names, series, _ = chart_figures(chart)
    plot = shape.chart.plots[0]
    return list(plot.categories) == names and [
        (item.name, list(item.values)) for item in plot.series
    ] == [(name, [float(value) for value in values]) for name, values in series]


def with_points(box, gap, share=0.64):
    """The box of a chart and the one of the points beside it."""
    left, top, width, height = box
    wide = int(width * share)
    return (left, top, wide, height), (
        left + wide + gap,
        top,
        width - wide - gap,
        height,
    )
