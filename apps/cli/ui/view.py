"""The bottom of the screen: the message being typed, the command menu and the status line."""

from apps.cli.ui import words
from apps.cli.ui.cells import cut, line_width, pad, visible, width, wrap
from apps.cli.ui.commands import split
from apps.cli.ui.usage import used_percent

PROMPT = "❯ "
PLACEHOLDER = "Hỏi Aevra, hoặc gõ / để xem các lệnh"
MENU_ROWS, INPUT_ROWS = 8, 10
# Rows of a sent message on the screen; the server gets all of it.
SHOWN_ROWS = 16
NAME_STYLE = "accent bold italic"
LABEL_CELLS = 34


def user_entry(text, files, name, cells):
    """A sent message on a tinted band; a command or skill shows its name without the slash."""
    shown = split(text)[1] if name else text
    spans = [(name, NAME_STYLE), (" ", "")] if name else []
    lines = wrap([*spans, (shown, "")], cells - 4)
    if len(lines) > SHOWN_ROWS:
        more = f"… và {len(lines) - SHOWN_ROWS + 1} dòng nữa"
        lines = [*lines[: SHOWN_ROWS - 1], [(more, "muted")]]
    rows = [
        [(PROMPT if not n else "  ", "accent bold"), *line]
        for n, line in enumerate(lines)
    ]
    for item in files:
        size = (
            words.tokens(None)
            if "content" not in item
            else f"{len(item['content'])} ký tự"
        )
        rows.append(
            [
                ("  ▪ ", "accent"),
                (cut(visible(item["name"]), cells - 20), ""),
                (f"  {size}", "muted"),
            ]
        )
    return [[], *(band(row, cells) for row in rows)]


def band(line, cells):
    """A line on the surface colour up to the full width."""
    return pad(
        [(text, f"{style} surface".strip()) for text, style in line], cells, "surface"
    )


def input_lines(editor, known, cells, rows):
    """The typed text with its prompt sign; returns the lines and the cursor as (row, cell)."""
    room = cells - len(PROMPT) - 1
    if not editor.text:
        return [[(PROMPT, "accent bold"), (cut(PLACEHOLDER, room), "faint")]], (
            0,
            len(PROMPT),
        )
    found = editor.rows(room)
    row, cell = editor.where(room)
    limit = max(1, min(INPUT_ROWS, rows // 3))
    first = min(max(0, row - limit + 1), max(0, len(found) - limit))
    name, _ = split(editor.text)
    named = len(name) + 1 if name and known(name) else 0
    lines = []
    for number, (start, end) in enumerate(found[first : first + limit], first):
        lead = PROMPT if number == 0 else "  "
        lines.append([(lead, "accent bold"), *typed_spans(editor, start, end, named)])
    return lines, (row - first, min(len(PROMPT) + cell, cells))


def typed_spans(editor, start, end, named):
    """One row of the editor: a known command in the accent colour, pastes as labels."""
    spans = []
    if start < named:
        spans.append((editor.text[start : min(named, end)], NAME_STYLE))
    for char in editor.text[max(start, min(named, end)) : end]:
        label = char in editor.pastes
        spans.append((editor.label(char) if label else char, "link" if label else ""))
    return spans


def menu_lines(items, active, cells, room=MENU_ROWS + 1):
    """The menu with the chosen line in the accent colour, a window around it when it is long.

    ``room`` is how many rows there are; the count under a long menu is left out first.
    """
    size = min(MENU_ROWS, max(room - 1, 1) if len(items) > room else room)
    first = min(max(0, active - size + 1), max(0, len(items) - size))
    shown = items[first : first + size]
    names = [visible(item.label) for item in items]
    label = min(max(map(width, names)) + 2, LABEL_CELLS, cells // 2)
    if not any(item.description for item in items):
        label = cells - 2
    lines = []
    for number, item in enumerate(shown, first):
        chosen = number == active
        left = [
            ("  ", ""),
            (cut(names[number], label - 1), "accent bold" if chosen else ""),
        ]
        about = cut(visible(item.description), max(cells - label - 4, 0))
        lines.append([*pad(left, label + 2), (about, "accent" if chosen else "muted")])
    if size < len(items) and size < room:
        lines.append([(f"  {active + 1}/{len(items)}", "faint")])
    return lines


def status_line(state, session, usage, hint, cells):
    """Model, preset, context, skill and waiting files; a hint takes the whole line."""
    if hint:
        return [("  " + cut(hint, cells - 2), "warn")]
    percent = used_percent(usage or {})
    full = percent is not None and percent >= 80
    parts = [
        [(cut(state.model_name, 28), "muted")],
        [(session.preset, "muted")],
        [
            (
                f"ngữ cảnh {percent}%" if percent is not None else "ngữ cảnh —",
                "warn" if full else "muted",
            )
        ],
    ]
    if state.error == "server_unavailable":
        parts[0] = [("máy chủ chưa chạy", "danger")]
    if session.skill:
        parts.append([(session.skill["name"], NAME_STYLE)])
    if session.attachments:
        parts.append([(f"{len(session.attachments)} tệp đính kèm", "accent")])
    line = [("  ", "")]
    for number, part in enumerate(parts):
        line += ([(" · ", "faint")] if number else []) + part
    right = "/help để xem phím tắt"
    if line_width(line) + width(right) + 3 <= cells:
        line = [*pad(line, cells - width(right)), (right, "faint")]
    return line


def help_lines(cells):
    """Keys and how messages are written; the commands are in the menu of "/"."""
    keys = (
        ("Enter", "gửi tin nhắn"),
        ("Alt+Enter, Ctrl+J", "xuống dòng; gõ \\ rồi Enter cũng được"),
        ("/", "mở danh sách lệnh, gõ tiếp để lọc"),
        ("Tab", "điền lệnh hoặc đường dẫn đang chọn"),
        ("↑ ↓", "tin nhắn đã gửi trước đó"),
        ("Esc", "dừng câu trả lời hoặc đóng danh sách lệnh"),
        ("Ctrl+C", "xóa dòng đang gõ; nhấn hai lần để thoát"),
        ("Ctrl+D", "thoát"),
        ("Ctrl+L", "vẽ lại màn hình"),
        ("Ctrl+A E U K W", "về đầu, về cuối, xóa trước, xóa sau, xóa một từ"),
    )
    lines = [[], [("  Phím tắt", "accent bold")]]
    for key, text in keys:
        lead = [(f"  {key:<20}", "")]
        first, *rest = wrap([(text, "muted")], cells - 22)
        lines += [[*lead, *first], *([(" " * 22, ""), *line] for line in rest)]
    lines += [[], [("  Lệnh", "accent bold"), ("  gõ / để xem và chọn", "muted")]]
    return lines
