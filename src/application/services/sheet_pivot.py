"""The PivotTable sheet of a summary template (ADR-243).

The host adds the figures up and writes them into the cells, so a preview, a print and another
office program show them. Excel builds the table again from the data sheet when the file is
opened, and the user can then drag the fields. Nothing here comes from CORE.
"""

from collections import defaultdict

from src.application.services.office_plan_contract import column_letters

KEYS = {"id", "name", "title", "data", "row", "column", "value", "note", "period"}
# More columns than this can not be read on one screen: the second field is left to the user.
MOST_ACROSS, MOST_DOWN = 8, 200
TOTAL = "Tổng cộng"
HEAD_FILL, SUM_FILL = "D9E1F2", "F2F2F2"
FIRST = 4


def distinct(rows, key):
    """The names of one field once each, whatever their capitals, in the order of the alphabet."""
    named = {}
    for row in rows:
        named.setdefault(str(row[key]).casefold(), str(row[key]))
    # Months stand in the order of the year, not of the alphabet.
    return [
        named[name]
        for name in sorted(
            named, key=lambda name: name.zfill(4) if name.isdigit() else name
        )
    ]


def with_months(pivot, rows):
    """The rows with the month Excel works out in the ``period`` field, where it is known."""
    month, day = pivot["period"]["month"], pivot["period"]["day"]
    found = []
    for row in rows:
        said = str(row.get(day) or "")[:10].split("-")
        known = int(said[1]) if len(said) == 3 else row.get(month)
        found.append(row | ({pivot["period"]["field"]: known} if known else {}))
    return found


def fields(pivot, rows):
    """Which fields stand down and across for these rows; None when no table can be made."""
    down, across, value = pivot["row"], pivot["column"], pivot["value"]
    paid = [row for row in rows if row.get(value) is not None]
    if not paid or any(not row.get(down) for row in paid):
        return None
    period = pivot["period"]["field"]
    if any(not row.get(across) for row in paid):
        across = None
    elif (
        len(distinct(paid, across)) == 1
        and all(row.get(period) for row in paid)
        and len(distinct(paid, period)) > 1
    ):
        # Asked for "theo khu vực và tháng", with "Doanh thu" as the only goods (2026-12-29).
        across = period
    elif len(distinct(paid, across)) > MOST_ACROSS:
        down, across = (
            (across, down) if len(distinct(paid, down)) <= MOST_ACROSS else (down, None)
        )
    if len(distinct(paid, down)) > MOST_DOWN:
        return None
    return down, across


def pivot_sheet(pivot, page):
    """The decoded sheet of one PivotTable over the rows of a page, or None without data."""
    given = [row["cells"] for row in page.rows if row.get("cells")]
    given = with_months(pivot, given)
    chosen = fields(pivot, given)
    if chosen is None:
        return None
    (down, across), value = chosen, pivot["value"]
    rows = [row for row in given if row.get(value) is not None]
    titles = {column["key"]: column["title"] for column in page.columns}
    downs = distinct(rows, down)
    acrosses = distinct(rows, across) if across else []
    sums = defaultdict(float)
    for row in rows:
        side = str(row[down]).casefold()
        top = str(row[across]).casefold() if across else None
        for key in {(side, top), (side, None), (None, top), (None, None)}:
            sums[key] += row[value]

    def money(side, top, **style):
        if (side, top) not in sums:
            return {"value": None, **style}
        total = sums[side, top]
        total = int(total) if float(total).is_integer() else total
        return {"value": total, "number_format": "#,##0", **style}

    caption = f"Tổng {titles[value][:1].lower()}{titles[value][1:]}"
    head = {"bold": True, "fill": HEAD_FILL}
    tops = [top.casefold() for top in acrosses] + [None]
    lines = []
    if across:
        lines.append([{"value": caption, **head}, {"value": titles[across], **head}])
        numbers = across == pivot["period"]["field"]
        names = [*(map(int, acrosses) if numbers else acrosses), TOTAL]
    else:
        names = [caption]
    lines.append([{"value": name, **head} for name in (titles[down], *names)])
    for side in downs:
        cells = [money(side.casefold(), top) for top in tops]
        lines.append([{"value": side}, *cells])
    total = {"bold": True, "fill": SUM_FILL}
    lines.append(
        [{"value": TOTAL, **total}, *(money(None, top, **total) for top in tops)]
    )
    wide = len(tops) + 1
    table = [line + [{"value": None, **head}] * (wide - len(line)) for line in lines]
    empty = [{"value": None}] * (wide - 1)
    above = [
        [{"value": pivot["title"], "bold": True}, *empty],
        [{"value": pivot["note"]}, *empty],
        [{"value": None}, *empty],
    ]
    last = FIRST + len(table) - 1
    places = [column["key"] for column in page.columns]
    return dict(
        name=pivot["name"],
        header=False,
        rows=above + table,
        column_widths=[30.0] + [16.0] * (wide - 1),
        pivot=dict(
            source=page.sheet["name"],
            range=f"A{page.header[1]}:{column_letters(page.wide)}{page.last}",
            at=f"A{FIRST}:{column_letters(wide)}{last}",
            row=places.index(down),
            column=places.index(across) if across else None,
            value=places.index(value),
            rows=downs,
            columns=acrosses,
            # Months are numbers in the data, and Excel matches them as such.
            numbers=across == pivot["period"]["field"],
            caption=caption,
            # The empty lines under the data are for more rows; their blank name is hidden.
            blank=len(given) < len(page.rows),
        ),
    )
