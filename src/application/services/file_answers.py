"""What the chat says about a file made from a template, written by the host (ADR-240).

Live 2026-12-28 the model described columns a loan table did not have and called parts of a
lesson plan empty that were written. Here every statement is read from the values that went into
the file. Pure functions: no I/O.
"""

from src.application.services.sheet_templates import (
    asked_columns,
    asked_inputs,
    goods_column,
    shown_value,
    waiting,
    without_count,
)
from src.application.services.sheet_charts import told as told_charts

MOST_NAMES, MOST_WAITING, MOST_COLUMNS, MOST_RESULTS = 6, 10, 16, 8


def listed(names, most):
    """Names in one line, with how many more there are."""
    more = len(names) - most
    return "; ".join(names[:most]) + (f" và {more} mục khác" if more > 0 else "")


def printed_rows(sheet, rows):
    """What went into the rows a sheet always has: "Ăn uống, đi chợ 7.000.000 đồng"."""
    columns = [c for c in sheet["columns"] if c.get("ask", True)]
    names = {
        row["id"]: str(next(iter(row.get("cells", {}).values()), row["id"]))
        for row in sheet["rows"]["fixed"]
        if row.get("id")
    }
    told = []
    for row in rows:
        values = [
            shown_value(c, row[c["key"]])
            for c in columns
            if row.get(c["key"]) is not None
        ]
        if values:
            told.append(f"{names.get(row.get('row'), '')} {', '.join(values)}".strip())
    return told


def open_rows(sheet, rows):
    """How many rows the user gave and which of their columns are filled."""
    columns = [
        c["title"]
        for c in asked_columns(sheet)
        if any(row.get(c["key"]) is not None for row in rows)
    ]
    name = goods_column(sheet)
    named = [row[name["key"]] for row in rows if name and row.get(name["key"])]
    distinct = len(set(named)) == len(rows)
    shown = f" ({listed(named, MOST_NAMES)})" if distinct else ""
    return f"{len(rows)} dòng{shown}, đã ghi các cột {listed(columns, MOST_COLUMNS)}"


def sheet_answer(template, values, lost=(), doubtful=(), results=(), reply=""):
    """The answer about a workbook, after the line that names the file."""
    lines = [f"{reply}\n"] if reply else []
    for sheet in template["sheets"]:
        part = (values.get("sheets") or {}).get(sheet["id"]) or {}
        given, rows = part.get("inputs") or {}, part.get("rows") or []
        told = [
            f"{item['label']}: {shown_value(item, given[item['key']])}"
            for item in asked_inputs(sheet)
            if given.get(item["key"]) is not None
        ]
        if rows and "fixed" in sheet["rows"]:
            told += printed_rows(sheet, rows)
        elif rows:
            told.append(open_rows(sheet, rows))
        if told:
            lines.append(f"- Đã ghi vào bảng “{sheet['name']}”: {listed(told, 12)}.")
    sums = [
        column["title"]
        for sheet in template["sheets"]
        for column in sheet["columns"]
        if column.get("formula")
    ]
    sums += [
        next(iter(row["cells"].values()))
        for sheet in template["sheets"]
        for row in sheet["rows"].get("fixed", ())
        if row.get("sum") and row.get("cells")
    ]
    if sums := list(dict.fromkeys(sums)):
        lines.append(f"- Excel tự tính: {listed(sums, MOST_COLUMNS)}.")
    if results:
        told = [f"{name}: {value}" for name, value in results]
        lines.append(f"- Kết quả hiện tại: {listed(told, MOST_RESULTS)}.")
    about = values.get("about_charts") or {}
    if charts := [*dict.fromkeys(told_charts(about.get("asked", ())))]:
        later = "" if about.get("figures") else " (hiện hình khi bạn điền số)"
        lines.append(f"- Đã vẽ theo yêu cầu: {'; '.join(charts)}{later}.")
    if charts := told_charts(about.get("others", ())):
        lines.append(f"- Biểu đồ có sẵn của mẫu: {'; '.join(charts)}.")
    lines += [f"- {line}" for line in about.get("missing", ())]
    if left := values.get("left"):
        lines.append(
            "- **Mẫu không có ô riêng cho:** "
            + "; ".join(f"“{text}”" for text in left)
            + ". Các thông tin này chưa nằm trong phần tính, bạn xem lại giúp."
        )
    if lost:
        lines.append(
            f"- **Chưa đưa được vào bảng:** {'; '.join(lost)}. Bạn điền thêm giúp."
        )
    if doubtful:
        lines.append(
            "- **Có thể đang nằm sai ô:** "
            + "; ".join(f"“{text}”" for text in doubtful)
            + ". Bạn kiểm tra giúp."
        )
    if rows := without_count(template, values):
        lines.append(f"- **Chưa có trong tổng:** {listed(rows, MOST_WAITING)}.")
    if names := waiting(template, values):
        lines.append(f"- Còn trống, bạn điền khi có: {listed(names, MOST_WAITING)}.")
    if template.get("check"):
        lines.append(f"- Lưu ý: {template['check']}")
    return "\n".join(lines)


def work_answer(count, chapters, verses, headings, empty, notes):
    """The answer about a written work, after the line that names the file."""
    size = f"khoảng {count} chữ"
    if chapters:
        size = f"{chapters} chương, {size}"
    if verses:
        size = f"{verses} câu thơ"
    lines = [f"- Độ dài: {size}."]
    if headings:
        lines.append(f"- Các phần: {listed(headings, MOST_COLUMNS)}.")
    if empty:
        lines.append(f"- Còn để dòng chấm, bạn điền thêm: {listed(empty, 12)}.")
    return "\n".join([*lines, *(f"- {note}" for note in notes)])


def with_name(name, template, text):
    """The whole answer: the file, the template it follows, then what stands in it."""
    return f"Đã tạo tệp **{name}** theo mẫu “{template}”.\n\n{text}"
