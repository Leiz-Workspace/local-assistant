"""Write a real PivotTable with openpyxl from the plan the host made (ADR-243).

The cache holds no records and is marked to be refreshed on load, the form Excel itself writes
when "Save source data with file" is off. The cells of the table are ordinary cells, written
before this runs.
"""


def add_pivot(worksheet, source, spec):
    """Put the PivotTable of ``spec`` over the cells that already hold its figures."""
    from openpyxl.pivot.cache import (
        CacheDefinition,
        CacheField,
        CacheSource,
        SharedItems,
        WorksheetSource,
    )
    from openpyxl.pivot.fields import Missing, Number, Text
    from openpyxl.pivot.table import (
        DataField,
        FieldItem,
        Location,
        PivotField,
        PivotTableStyle,
        RowColField,
        RowColItem,
        TableDefinition,
    )

    head = source[spec["range"].partition(":")[0]].row
    first, last = spec["range"].split(":")
    wide = source[last].column
    listed = {spec["row"]: spec["rows"]}
    if spec["column"] is not None:
        listed[spec["column"]] = spec["columns"]

    cached, shown = [], []
    for place in range(wide):
        title = str(source.cell(row=head, column=place + 1).value)
        names = listed.get(place)
        if names is None:
            cached.append(CacheField(name=title, numFmtId=0, sharedItems=SharedItems()))
            data = place == spec["value"]
            shown.append(PivotField(dataField=data or None, showAll=False))
            continue
        numbers = spec["numbers"] and place == spec["column"]
        items = [Number(v=int(name)) if numbers else Text(v=name) for name in names]
        drawn = [FieldItem(x=number) for number in range(len(names))]
        if spec["blank"]:
            items.append(Missing())
            drawn.append(FieldItem(x=len(names), h=True))
        cached.append(
            CacheField(
                name=title,
                numFmtId=0,
                sharedItems=SharedItems(
                    _fields=items, containsBlank=spec["blank"] or None
                ),
            )
        )
        shown.append(
            PivotField(
                axis="axisRow" if place == spec["row"] else "axisCol",
                showAll=False,
                # A name typed later must appear although the blank one is hidden.
                includeNewItemsInFilter=True,
                items=[*drawn, FieldItem(t="default")],
            )
        )

    def lines(count):
        # openpyxl writes <x/> for item 0 and <x v="n"/> for the others.
        found = [RowColItem(x=[_index(number)]) for number in range(count)]
        return [*found, RowColItem(t="grand", x=[_index(0)])]

    cache = CacheDefinition(
        saveData=False,
        refreshOnLoad=True,
        refreshedBy="Aevra",
        createdVersion=6,
        refreshedVersion=6,
        minRefreshableVersion=3,
        cacheSource=CacheSource(
            type="worksheet",
            worksheetSource=WorksheetSource(ref=spec["range"], sheet=spec["source"]),
        ),
        cacheFields=cached,
    )
    cache.records = None
    across = spec["column"] is not None
    table = TableDefinition(
        name="PivotTable1",
        cacheId=1,
        dataCaption="Values",
        applyNumberFormats=False,
        updatedVersion=6,
        minRefreshableVersion=3,
        createdVersion=6,
        useAutoFormatting=True,
        itemPrintTitles=True,
        indent=0,
        outline=True,
        outlineData=True,
        multipleFieldFilters=False,
        rowHeaderCaption=cached[spec["row"]].name,
        colHeaderCaption=cached[spec["column"]].name if across else None,
        grandTotalCaption="Tổng cộng",
        location=Location(
            ref=spec["at"],
            firstHeaderRow=1,
            firstDataRow=2 if across else 1,
            firstDataCol=1,
        ),
        pivotFields=shown,
        rowFields=[RowColField(x=spec["row"])],
        rowItems=lines(len(spec["rows"])),
        colFields=[RowColField(x=spec["column"])] if across else (),
        colItems=lines(len(spec["columns"])) if across else [RowColItem()],
        dataFields=[
            DataField(
                name=spec["caption"],
                fld=spec["value"],
                baseField=0,
                baseItem=0,
                numFmtId=3,
            )
        ],
        pivotTableStyleInfo=PivotTableStyle(
            name="PivotStyleLight16",
            showRowHeaders=True,
            showColHeaders=True,
            showRowStripes=False,
            showColStripes=False,
            showLastColumn=True,
        ),
    )
    table.cache = cache
    worksheet.add_pivot(table)


def _index(number):
    """The place of an item in a row or a column of the table."""
    from openpyxl.pivot.fields import Index

    return Index(v=number)
