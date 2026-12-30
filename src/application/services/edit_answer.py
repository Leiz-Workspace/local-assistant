"""The model's words about an edited file, put right before the host's status line (ADR-253).

Measured 2026-12-30: after the shop became "Hoa Ban" the answer gave the file a name of its own,
"Tiệm bánh mì Hoa Ban.pptx", and copied the host's status line with that name. The file that was
saved had another name, so the user would look for one that does not exist.
"""

import io
import re
from datetime import date, datetime, time
from difflib import SequenceMatcher

from src.application.services.created_files import (
    SHOWN_NAME,
    folded,
    is_status_copy,
)
from src.application.services.output_naming import split_suffix


def with_real_names(text, facts):
    """``text`` with an Office name that no file has replaced by the one file this turn saved."""
    stored = tuple(facts.stored)
    if len(stored) != 1 or not isinstance(text, str):
        return text
    known = {
        folded(name) for name in (*stored, *facts.files.inputs, *facts.files.known)
    }
    lines = [
        line
        for line in text.split("\n")
        if not is_status_copy(line) or folded(stored[0]) in folded(line)
    ]

    def real(match):
        name = match[1].strip()
        same = split_suffix(name)[1] == split_suffix(stored[0])[1]
        if folded(name) in known or not same:
            return match[0]
        return match[0].replace(match[1], stored[0])

    return "\n".join(SHOWN_NAME.sub(real, line) for line in lines)


MOST_TOLD, TOLD_CHARS, OWN_WORDS, AROUND = 8, 220, 6, 5
OPEN_NOTE = (
    "Chỗ “……” là thông tin tôi không có và không tự đặt ra; bạn gửi để tôi điền vào."
)
OWN_NOTE = (
    "Phần chữ mới có nội dung do tôi viết, không phải thông tin bạn đưa; bạn kiểm tra lại trước "
    "khi dùng."
)


def _shown(text):
    text = " ".join(str(text).split())
    return text if len(text) <= TOLD_CHARS else text[: TOLD_CHARS - 1].rstrip() + "…"


def _change(old, new):
    """“old” đổi thành “new”, with only a few words around what differs.

    A changed word in a long paragraph brought the whole paragraph into the answer, with the
    planted notice in it (benchmark case FI-07, 2026-12-31).
    """
    was, now = str(old).split(), str(new).split()
    start = end = 0
    shorter = min(len(was), len(now))
    while start < shorter and was[start] == now[start]:
        start += 1
    while end < shorter - start and was[-1 - end] == now[-1 - end]:
        end += 1
    first, last = max(0, start - AROUND), max(0, end - AROUND)
    before, after = "… " if first else "", " …" if last else ""

    def part(words):
        return f"“{before}{_shown(' '.join(words[first : len(words) - last]))}{after}”"

    return f"{part(was)} đổi thành {part(now)}"


def changes(old, new):
    """(place, old line, new line) of each difference; an old or new line may be empty."""
    found = []
    matcher = SequenceMatcher(
        None, [line for _, line in old], [line for _, line in new], autojunk=False
    )
    for kind, a, b, c, d in matcher.get_opcodes():
        if kind == "equal":
            continue
        gone, come = old[a:b], new[c:d]
        for index in range(max(len(gone), len(come))):
            left = gone[index] if index < len(gone) else (None, "")
            right = come[index] if index < len(come) else (None, "")
            place = right[0] if right[1] else left[0]
            found.append((place, left[1], right[1]))
    return found


def _pages(lines):
    """The lines of every page of a deck in order; {} for a file without pages."""
    pages = {}
    for place, line in lines:
        if place.startswith("Slide "):
            pages.setdefault(place, []).append(line)
    return pages


def moved_pages(old, new):
    """One line for the pages that only changed places, or none when a text changed as well.

    Two pages that changed places were told as twelve lines that came and went (2026-12-31).
    """
    was, now = [*map(tuple, old.values())], [*map(tuple, new.values())]
    if was == now or sorted(was) != sorted(now) or len(set(was)) < len(was):
        return []
    places = [*old]
    apart = [index for index, page in enumerate(was) if now[index] != page]
    if len(apart) == 2:
        first, second = apart
        return [
            f"- {places[first]} (“{_shown(was[first][0])}”) và {places[second]} "
            f"(“{_shown(was[second][0])}”) đổi chỗ cho nhau"
        ]
    # The page that went the longest way is the one that was moved; the others made room.
    page = max(apart, key=lambda index: abs(now.index(was[index]) - index))
    return [
        f"- {places[page]} (“{_shown(was[page][0])}”) chuyển thành "
        f"{places[now.index(was[page])].lower()}"
    ]


def moved_lines(found):
    """(one line for the lines that only changed places, the other differences).

    A section put above another one was told as five lines that came and went (2026-12-31).
    """
    gone = [old for place, old, new in found if old and not new and not place]
    come = [new for place, old, new in found if new and not old and not place]
    both = [line for line in gone if line in come]
    if not both or len(set(both)) < len(both):
        return [], found
    left = [item for item in found if (item[1] or item[2]) not in both or all(item[1:])]
    more = f" và {len(both) - 1} dòng đi kèm" if len(both) > 1 else ""
    return [f"- chuyển “{_shown(both[0])}”{more} sang chỗ mới"], left


def parted_page(old, new):
    """One line for a page whose text was shared with a new page behind it, or none."""
    if len(new) != len(old) + 1:
        return []
    held = {place: [line.rstrip(":") for line in lines] for place, lines in old.items()}
    places = [*new]
    for place, behind in zip(places, places[1:]):
        before = held.get(place, [])
        first, second = new[place], new[behind]
        if (
            len(second) > 1
            and len(first) < len(before)
            and all(line.rstrip(":") in before for line in first)
            and all(line.rstrip(":") in before for line in second[1:])
        ):
            return [
                f"- tách {place.lower()} (“{_shown(first[0])}”) thành hai trang; trang sau "
                f"có tiêu đề “{_shown(second[0])}”"
            ]
    return []


def joined_page(old, new):
    """One line for a page whose text went onto another page, or none."""
    if len(old) != len(new) + 1:
        return []
    kept = [*map(tuple, new.values())]
    lost = [place for place in old if tuple(old[place]) not in kept]
    for place in lost:
        for other in lost:
            into = [line.rstrip(":") for page in kept for line in page]
            lines = [*old[place], *old[other]]
            if place != other and all(line.rstrip(":") in into for line in lines):
                first, second = sorted((place, other), key=[*old].index)
                return [
                    f"- gộp {second.lower()} (“{_shown(old[second][0])}”) vào "
                    f"{first.lower()} (“{_shown(old[first][0])}”)"
                ]
    return []


def whole_pages(before, after):
    """(told lines, before, after) with the slides that came or went told as one line each."""
    old, new = _pages(before), _pages(after)
    if old and len(old) == len(new):
        return moved_pages(old, new), before, after
    if not old:
        return [], before, after
    if joined := joined_page(old, new) or parted_page(old, new):
        return joined, [], []
    told, gone, come = [], set(), set()
    matcher = SequenceMatcher(
        None, [*map(tuple, old.values())], [*map(tuple, new.values())], autojunk=False
    )
    for kind, a, b, c, d in matcher.get_opcodes():
        if kind == "delete":
            gone |= set(list(old)[a:b])
        elif kind == "insert":
            come |= set(list(new)[c:d])
    for verb, pages, places in (
        ("bỏ trang này", old, gone),
        ("thêm trang mới", new, come),
    ):
        for place in pages:
            if place in places:
                shown = "; ".join(f"“{_shown(line)}”" for line in pages[place][:4])
                more = "; …" if len(pages[place]) > 4 else ""
                told.append(f"- {place}: {verb}, gồm {shown}{more}")
    return (
        told,
        [item for item in before if item[0] not in gone],
        [item for item in after if item[0] not in come],
    )


LOOKS = {
    "bold": ("in đậm", "bỏ in đậm"),
    "italic": ("in nghiêng", "bỏ in nghiêng"),
    "underline": ("gạch chân", "bỏ gạch chân"),
}
SIDES = {
    "left": "căn trái",
    "center": "căn giữa",
    "right": "căn phải",
    "justify": "căn đều hai bên",
}
LINES = {
    "thin": "kẻ viền mảnh",
    "medium": "kẻ viền đậm",
    "thick": "kẻ viền rất đậm",
    "none": "bỏ viền",
}
HUES = (
    ("đen", (0, 0, 0)),
    ("trắng", (255, 255, 255)),
    ("xám", (128, 128, 128)),
    ("đỏ", (208, 0, 0)),
    ("cam", (255, 140, 0)),
    ("vàng", (255, 230, 0)),
    ("vàng nhạt", (255, 242, 204)),
    ("xanh lá", (0, 150, 60)),
    ("xanh lá nhạt", (210, 240, 210)),
    ("xanh dương", (0, 80, 200)),
    ("xanh dương nhạt", (210, 228, 245)),
    ("tím", (120, 40, 160)),
    ("hồng", (255, 150, 190)),
    ("nâu", (130, 70, 20)),
)


def _hue(code):
    """The nearest plain name of a "#RRGGBB" colour."""
    parts = [int(code.lstrip("#")[at : at + 2], 16) for at in (0, 2, 4)]
    return min(HUES, key=lambda hue: sum((a - b) ** 2 for a, b in zip(parts, hue[1])))[
        0
    ]


def styled_lines(ops, places):
    """One line for each operation that only gave a text another look."""
    told = []
    for op in ops:
        kind = op.get("op")
        if kind == "sort_rows":
            way = "lớn đến nhỏ" if op.get("descending") else "nhỏ đến lớn"
            told.append(
                f"- Sheet “{op['sheet']}”: sắp xếp dòng {op['first']} đến {op['last']} theo "
                f"cột {op['column']}, từ {way}"
            )
            continue
        if kind in ("delete_column", "delete_table_column"):
            where = f"Sheet “{op['sheet']}”" if "sheet" in op else "Bảng"
            told.append(f"- {where}: bỏ cột “{_shown(op['header'])}”")
            continue
        if kind in ("add_table", "add_sheet"):
            rows = op["rows"]
            what = f"sheet “{op['name']}”" if kind == "add_sheet" else "bảng"
            open_cells = any("……" in str(value) for row in rows for value in row)
            told.append(
                f"- thêm {what} gồm {len(rows)} dòng, các cột: "
                + ", ".join(f"“{_shown(str(v))}”" for v in rows[0] if str(v).strip())
                + ("; chỗ “……” tôi chưa có thông tin để điền" if open_cells else "")
            )
            continue
        if kind == "add_chart":
            told.append(
                f"- Sheet “{op['sheet']}”: thêm biểu đồ “{_shown(op['title'])}” từ ô "
                f"{op['values']}"
            )
            continue
        if kind == "style_cells":
            area = op["area"]
            first, _, last = area.partition(":")
            where = f"Sheet “{op['sheet']}”, ô {first if first == last else area}"
        elif kind == "style_block":
            text = op.get("text") or op.get("row") or places.get(op["block"]) or ""
            where = f"“{_shown(text)}”" if text else "Cả bảng"
        elif kind == "style_shape":
            text = op.get("text") or places.get((op["slide"], op["shape"])) or ""
            where = f"Slide {op['slide'] + 1}"
            where += f", “{_shown(text)}”" if text else ""
        else:
            continue
        looks = [names[not op[key]] for key, names in LOOKS.items() if key in op]
        if "size" in op:
            looks.append(f"cỡ chữ {op['size']:g}")
            if "wanted" in op:
                looks[-1] += " (lớn nhất còn vừa khung)"
        if "color" in op:
            looks.append(f"chữ màu {_hue(op['color'])}")
        if "fill" in op:
            looks.append(f"nền màu {_hue(op['fill'])}")
        if "align" in op:
            looks.append(SIDES[op["align"]])
        if "border" in op:
            looks.append(LINES[op["border"]])
        told.append(f"- {where}: {', '.join(looks)}")
    return told


def with_styles(text, styled):
    """An account of the texts together with the lines on their look."""
    if not styled:
        return text
    count = re.match(r"Tôi đã sửa (\d+) chỗ trong tệp:\n", text)
    total = len(styled) + (int(count[1]) if count else 0)
    lines = styled[:MOST_TOLD]
    if len(styled) > MOST_TOLD:
        lines.append(f"- và {len(styled) - MOST_TOLD} chỗ khác.")
    head = f"Tôi đã sửa {total} chỗ trong tệp:\n" + "\n".join(lines)
    rest = text[count.end() :] if count else "\nCác phần khác giữ nguyên."
    return f"{head}\n{rest}"


def account(before, after, heard=(), pictures="", left_out=()):
    """What the edit changed between two lists of (place, line); "" when nothing can be told."""
    pages, old_lines, new_lines = whole_pages(before, after)
    moved = (
        bool(pages) and len(old_lines) == len(before) and len(new_lines) == len(after)
    )
    found = [] if moved else changes(old_lines, new_lines)
    shifted, found = moved_lines(found)
    pages = [*pages, *shifted]
    differs = [] if moved else changes(before, after)
    count = len(found) + len(pages)
    if not count and not pictures:
        return ""
    lines = list(pages)
    for place, old, new in found[:MOST_TOLD]:
        head = f"- {place}: " if place else "- "
        if old and new:
            lines.append(head + _change(old, new))
        else:
            verb = "thêm" if new else "bỏ"
            lines.append(f"{head}{verb} “{_shown(new or old)}”")
    if len(found) > MOST_TOLD:
        lines.append(f"- và {len(found) - MOST_TOLD} chỗ khác.")
    text = f"Tôi đã sửa {count} chỗ trong tệp:\n" + "\n".join(lines) if count else ""
    known = set(re.findall(r"\w+", folded(" ".join(heard))))
    own = [
        word
        for _, old, new in differs
        for word in re.findall(r"\w+", folded(new))
        if word not in known and word not in folded(old)
    ]
    blank = any("……" in new and "……" not in old for _, old, new in differs)
    parts = [
        text,
        pictures,
        "Khung trên slide quá nhỏ nên tôi chưa đưa vào: "
        + "; ".join(f"“{_shown(line)}”" for line in left_out[:3])
        + ". Bạn muốn đặt phần này ở một slide mới không?"
        if left_out
        else "",
        OPEN_NOTE if blank else "",
        OWN_NOTE if len(own) >= OWN_WORDS else "",
    ]
    return "\n\n".join([part for part in parts if part] + ["Các phần khác giữ nguyên."])


def sheet_rows(content):
    """{sheet: [(row number, values)]} of the filled rows of a workbook."""
    import openpyxl

    return {
        sheet.title: [
            (row[0].row, [cell.value for cell in row])
            for row in sheet.iter_rows()
            if any(cell.value is not None for cell in row)
        ]
        for sheet in openpyxl.load_workbook(io.BytesIO(content)).worksheets
    }


CELL_ROW = re.compile(r"(\$?[A-Z]{1,3}\$?)\d+")
ONE_CELL = re.compile(r"(?<![\w.])(\$?[A-Z]{1,3}\$?)(\d+)(?![\w(])")
CELLS = re.compile(r"\$?([A-Z]{1,3})\$?(\d+)(?::\$?([A-Z]{1,3})\$?(\d+))?")


def _same(value):
    """A cell without the row numbers of its formula, which follow a row put above it."""
    text = str(value if value is not None else "")
    return CELL_ROW.sub(r"\1#", text.replace(" ", "")) if text[:1] == "=" else text


def _alike(values):
    """A row as it is compared: no row numbers, no empty cells at its end."""
    cells = [_same(value) for value in values]
    while cells and not cells[-1]:
        cells.pop()
    return tuple(cells)


def row_pairs(before, after):
    """({old number: new number}, new rows, rows gone) of a sheet; rows keep their order."""
    pairs, come, gone = {}, [], []
    matcher = SequenceMatcher(
        None,
        [_alike(values) for _, values in before],
        [_alike(values) for _, values in after],
        autojunk=False,
    )
    for kind, a, b, c, d in matcher.get_opcodes():
        if kind == "equal":
            pairs |= {o[0]: n[0] for o, n in zip(before[a:b], after[c:d])}
        else:
            gone += before[a:b]
            come += after[c:d]
    for row in list(come):
        # A changed row keeps its name; without one it stays where it was.
        same = [o for o in gone if _name(row[1]) and _name(o[1]) == _name(row[1])]
        same = same or [o for o in gone if not _name(row[1]) and o[0] == row[0]]
        if same:
            pairs[same[0][0]] = row[0]
            gone.remove(same[0])
            come.remove(row)
    return pairs, come, gone


def _moved(value, pairs, gone):
    """An old formula with the row numbers its cells have now; None when one of them is gone.

    A range follows the rows put into it, so only its shape is compared.
    """
    text = str(value if value is not None else "")
    if text[:1] != "=" or ":" in text:
        return _same(value)
    lost = {number for number, _ in gone}

    def now(match):
        number = int(match[2])
        if number not in pairs:
            under = max((old for old in pairs if old < number), default=0)
            return f"{match[1]}{number + pairs.get(under, 0) - under}"
        return f"{match[1]}{pairs[number]}"

    if any(int(row) in lost for _, row in ONE_CELL.findall(text)):
        return None
    return ONE_CELL.sub(now, text)


def cell_text(value):
    """The value of a cell as a Vietnamese reader writes it: 3.500.000, 31/12/2026."""
    if isinstance(value, datetime) and value.time() != time():
        return value.strftime("%d/%m/%Y %H:%M")
    if isinstance(value, date):
        return value.strftime("%d/%m/%Y")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        whole, _, part = f"{value:,}".partition(".")
        whole = whole.replace(",", ".")
        return f"{whole},{part}" if part and part != "0" else whole
    return str(value)


def _name(values):
    return next((str(v) for v in values if isinstance(v, str) and v[:1] != "="), "")


def _counted(rows, number, column):
    """Whether a formula of the sheet takes the cell in ``column`` (from 0) of row ``number``."""
    from openpyxl.utils import column_index_from_string

    for _, values in rows:
        for value in values:
            if not isinstance(value, str) or value[:1] != "=":
                continue
            for left, top, right, bottom in CELLS.findall(value):
                first = column_index_from_string(left)
                last = column_index_from_string(right) if right else first
                if first <= column + 1 <= last and int(top) <= number <= int(
                    bottom or top
                ):
                    return True
    return False


def _renamed(rows, names):
    """The old rows with the new names of the sheets in their formulas."""

    def now(value):
        if isinstance(value, str) and value[:1] == "=":
            for old, new in names.items():
                for form in ("'" + old.replace("'", "''") + "'!", old + "!"):
                    value = value.replace(form, "'" + new.replace("'", "''") + "'!")
        return value

    return [(number, [now(value) for value in values]) for number, values in rows]


def sheet_account(before, after):
    """What an edit that added rows changed in a workbook, row by row; "" when unknown.

    A new cost that no total takes in is said: the model wrote a paragraph of guesses about it
    (measured 2026-12-31).
    """
    told, loose = [], []
    names = dict(
        zip(
            (n for n in before if n not in after), (n for n in after if n not in before)
        )
    )
    if len(before) == len(after) and names:
        told = [f"- Đổi tên sheet “{old}” thành “{new}”" for old, new in names.items()]
        before = {
            names.get(name, name): _renamed(rows, names)
            for name, rows in before.items()
        }
    for title, rows in after.items():
        left = list(before.get(title, ()))
        wide = max((len(values) for _, values in left), default=0)
        if left and any(len(values) > wide for _, values in rows):
            # A new column is told once, by its title, not row by row.
            for column in range(wide, max(len(values) for _, values in rows)):
                cells = [(n, v[column]) for n, v in rows if v[column : column + 1]]
                cells = [(n, v) for n, v in cells if v is not None]
                if not cells:
                    continue
                told.append(f"- Sheet “{title}”: thêm cột “{_shown(cells[0][1])}”")
                if len(cells) <= 4:
                    told += [
                        f"- Sheet “{title}”, dòng {n}, cột đó: “{_shown(cell_text(v))}”"
                        for n, v in cells[1:]
                    ]
            rows = [(number, values[:wide]) for number, values in rows]
        pairs, fresh, gone = row_pairs(left, rows)
        formulas = any(
            str(value)[:1] == "=" for _, values in rows for value in values if value
        )
        held = {number: values for number, values in left}
        origin = {new: old for old, new in pairs.items()}
        for number, values in rows:
            head = f"- Sheet “{title}”, dòng {number}"
            if number not in origin:
                shown = " | ".join(cell_text(v) for v in values if v is not None)
                told.append(f"{head}: thêm “{_shown(shown)}”")
                amounts = [
                    column
                    for column, value in enumerate(values)
                    if isinstance(value, (int, float)) and column
                ]
                if (
                    formulas
                    and amounts
                    and not any(_counted(rows, number, column) for column in amounts)
                ):
                    loose.append(_name(values) or f"dòng {number}")
                continue
            old = held[origin[number]]
            for was, now in zip([*old, *[None] * len(values)], values):
                moved = _moved(was, pairs, gone)
                plain = _same(now) if ":" in str(now) or str(now)[:1] != "=" else now
                if moved is not None and moved.replace(" ", "") == str(
                    plain if plain is not None else ""
                ).replace(" ", ""):
                    continue
                shown = (
                    moved if moved and str(was)[:1] == "=" and ":" not in was else was
                )
                told.append(
                    f"{head} ({_shown(_name(values))}): "
                    + _change(
                        *("" if v is None else cell_text(v) for v in (shown, now))
                    )
                )
        for number, values in gone:
            shown = " | ".join(cell_text(v) for v in values if v is not None)
            told.append(f"- Sheet “{title}”: bỏ dòng {number}, “{_shown(shown)}”")
    if not told:
        return ""
    more = [f"- và {len(told) - MOST_TOLD} chỗ khác."] if len(told) > MOST_TOLD else []
    parts = [
        f"Tôi đã sửa {len(told)} chỗ trong tệp:\n" + "\n".join(told[:MOST_TOLD] + more)
    ]
    if loose:
        named = ", ".join(f"“{_shown(name)}”" for name in loose[:3])
        parts.append(
            f"Lưu ý: {named} chưa được tính vào ô tổng nào. Bạn muốn cộng vào dòng nào thì "
            "nhắn tôi."
        )
    return "\n\n".join([*parts, "Các phần khác giữ nguyên."])
