"""The first screen: the welcome box with the logo, tips and the real state of the server."""

import importlib.metadata
import os
import sys
from datetime import datetime
from pathlib import Path

from apps.cli.ui import words
from apps.cli.ui.art import emblem, portrait
from apps.cli.ui.cells import cut, cut_line, line_width, pad, visible, wrap
from apps.cli.ui.terminal import guess_dark, size_of
from apps.cli.ui.theme import Theme, colour_depth

# From this width on the box has two columns; below the second one only the facts.
WIDE, NARROW = 70, 46
# The logo itself as (its cells, the cells and the rows of a screen with room for it). The smallest
# box and the lines under it fill a screen of 24 rows exactly.
PICTURES = ((44, 100, 32), (34, 84, 27), (32, 76, 24))
# The cells beside the logo in the widest box, since the text there never fills more.
BESIDE_PICTURE = 56
LEFT = 36
# Cells of the mark, and the smaller one for a screen of few rows.
MARK, SMALL_MARK, FEW_ROWS = 18, 14, 30
TIPS = (
    ("/", "xem các lệnh"),
    ("/attach", "đính kèm tệp"),
    ("/docx", "tạo tệp Word"),
    ("/search", "tìm trên web"),
    ("Alt+Enter", "xuống dòng"),
    ("Esc", "dừng câu trả lời"),
    ("Ctrl+D", "thoát"),
    ("/context", "xem ngữ cảnh đã dùng"),
    ("/save", "lưu tệp Aevra tạo"),
)
START_SERVER = "aevra stack switch core"


def version():
    """The installed version, "" when the package has no metadata."""
    try:
        return importlib.metadata.version("aevra")
    except importlib.metadata.PackageNotFoundError:
        return ""


def user_name():
    """The full name of the account, else its login name."""
    import pwd

    try:
        entry = pwd.getpwuid(os.getuid())
    except KeyError:
        return ""
    return entry.pw_gecos.split(",")[0].strip() or entry.pw_name


def greeting(hour):
    """A greeting for the time of day."""
    if 4 <= hour < 11:
        return "Chào buổi sáng"
    if 11 <= hour < 13:
        return "Chào buổi trưa"
    return "Chào buổi chiều" if 13 <= hour < 18 else "Chào buổi tối"


def short_path(path, cells):
    """A folder with ~ for the home folder, its start cut away when it is too long."""
    text, home = visible(path), os.path.expanduser("~")
    if text == home or text.startswith(home + "/"):
        text = "~" + text[len(home) :]
    return text if len(text) <= cells else "…" + text[-(cells - 1) :]


class ServerState:
    """What the welcome box and /status know about the server."""

    def __init__(self, url, status=None, models=None, error=None):
        """Keep the answers of GET /status and GET /models, or the code they failed with."""
        self.url, self.error = url, error
        self.status = status if isinstance(status, dict) else {}
        rows = models.get("models") if isinstance(models, dict) else None
        active = models.get("active") if isinstance(models, dict) else None
        rows = [row for row in rows or [] if isinstance(row, dict)]
        self.model = next((row for row in rows if row.get("profile") == active), None)

    @property
    def model_name(self):
        """The model that answers, or the profile when the server did not say."""
        name = (self.model or {}).get("id") or self.status.get("profile")
        return visible(name) if name else "—"

    def server_line(self):
        """Whether the server answers."""
        if self.error == "server_unavailable":
            return [("● ", "danger"), ("Máy chủ chưa chạy", "")]
        if self.error:
            return [("● ", "danger"), (words.reason(self.error), "")]
        return [("● ", "ok"), ("Máy chủ đang chạy", "")]

    def model_line(self):
        """Whether the model answers; unknown stays unknown."""
        if self.model is None:
            return [("● ", "muted"), ("Model: chưa rõ tình trạng", "")]
        if self.model.get("online") is True and self.model.get("loaded") is True:
            return [("● ", "ok"), ("Model sẵn sàng", "")]
        return [("● ", "danger"), ("Model chưa phản hồi", "")]


def centred(line, cells):
    """A line in the middle of a column."""
    line = cut_line(line, cells)
    return pad([(" " * ((cells - line_width(line)) // 2), ""), *line], cells)


def mark_lines(columns, flat):
    """The dragon head."""
    return [list(line) for line in emblem(columns, flat)]


def facts(state, session, folder, cells):
    """Model, preset and folder under the mark."""
    known = state.model_name != "—"
    name = [(cut(state.model_name, max(cells - 12, 8)), ""), (" · ", "muted")]
    return [
        [*(name if known else []), (session.preset, "accent")],
        [(short_path(folder, cells), "muted")],
    ]


def status_lines(state, session, cells):
    """The real state: server, model, address and waiting files."""
    lines = [state.server_line()]
    if state.error is None:
        lines.append(state.model_line())
    lines.append([(state.url.removeprefix("http://"), "muted")])
    if state.error == "server_unavailable":
        lines += wrap([("Khởi động: ", "muted"), (START_SERVER, "accent")], cells)
    if session.skill:
        lines.append(
            [("Skill: ", "muted"), (session.skill["name"], "accent bold italic")]
        )
    return lines


def boxed(title, lines, cells):
    """Lines inside a rounded box with a title in its top edge."""
    top = [("╭─ ", "brand"), *title, (" ", "")]
    top.append(("─" * (cells - line_width(top) - 1) + "╮", "brand"))
    body = [[("│", "brand"), *pad(line, cells - 2), ("│", "brand")] for line in lines]
    return [top, *body, [("╰" + "─" * (cells - 2) + "╯", "brand")]]


def title_spans():
    """The name and version."""
    number = version()
    return [("Aevra", "accent bold"), *([(f" v{number}", "muted")] if number else [])]


def block(lines, cells):
    """Lines that stay aligned with each other, in the middle as a whole."""
    lead = max(cells - max(map(line_width, lines)), 0) // 2
    return [pad([(" " * lead, ""), *line], cells) for line in lines]


def welcome(state, session, folder, hour, rows, depth, cells):
    """The whole box for a screen of some rows and colours, at a width."""
    hello = [(f"{greeting(hour)}, {cut(visible(user_name()), 20)}!", "bold")]
    for size, least_cells, least_rows in PICTURES if depth >= 8 else ():
        if cells >= least_cells and rows >= least_rows:
            box = min(cells, size + BESIDE_PICTURE)
            return pictured(hello, state, session, folder, size, box)
    cells = min(cells, 118)
    if cells < NARROW:
        rows = [
            hello,
            *facts(state, session, folder, cells - 4),
            *status_lines(state, session, cells - 4),
        ]
        rows = [[(" ", ""), *cut_line(row, cells - 4)] for row in rows]
        return boxed(title_spans(), rows, cells)
    left = [
        [],
        hello,
        [],
        *mark_lines(SMALL_MARK if rows < FEW_ROWS else MARK, depth < 24),
        [],
        *facts(state, session, folder, LEFT - 2),
        [],
    ]
    if cells < WIDE:
        status = status_lines(state, session, cells - 4)
        rows = [centred(row, cells - 2) for row in left]
        rows += block(status, cells - 2)
        return boxed(title_spans(), [*rows, []], cells)
    return boxed(title_spans(), columns(left, state, session, cells), cells)


def tips_and_state(state, session, room, height):
    """What to type and how the server is; the last tips give way when the height is short."""
    status = status_lines(state, session, room)
    tips = TIPS[: max(height - len(status) - 3, 3)]
    return [
        [("Bắt đầu", "accent bold")],
        *([(f"{key:<11}", ""), (text, "muted")] for key, text in tips),
        [("─" * room, "border")],
        [("Tình trạng", "accent bold")],
        *status,
    ]


def pictured(hello, state, session, folder, size, cells):
    """The logo on the left; the greeting, the facts, tips and state beside it."""
    room = cells - size - 9
    left = [list(line) for line in portrait(size)]
    right = [hello, *facts(state, session, folder, room), [("─" * room, "border")]]
    right += tips_and_state(state, session, room, len(left) - len(right))
    height = max(len(left), len(right))
    rows = []
    for one, two in zip(middle(left, height), middle(right, height)):
        rows.append([(" " * 2, ""), *pad(one, size + 3), *cut_line(two, room)])
    return boxed(title_spans(), rows, cells)


def middle(lines, height):
    """Lines with empty ones above and below, so that they stand in the middle of a height."""
    above = (height - len(lines)) // 2
    return [[]] * above + lines + [[]] * (height - len(lines) - above)


def columns(left, state, session, cells):
    """The mark on the left, tips and state on the right."""
    room = cells - LEFT - 7
    right = tips_and_state(state, session, room, len(left))
    above = max((len(left) - len(right)) // 2, 0)
    right = [[]] * above + right
    rows = []
    for number in range(max(len(left), len(right))):
        one = left[number] if number < len(left) else []
        two = right[number] if number < len(right) else []
        rows.append([*centred(one, LEFT + 1), ("│  ", "border"), *cut_line(two, room)])
    return rows


def start_failure(code):
    """The message of a chat that could not start, for a person instead of JSON."""
    theme = Theme(colour_depth(os.environ), None, guess_dark(os.environ))
    lines = [[("● ", "danger"), (words.start_reason(code), "")]]
    if code == "private_token_file_required":
        lines.append([("  Đăng nhập: ", "muted"), ("aevra auth login", "accent")])
        lines.append(
            [("  Tạo mã mới trên máy này: ", "muted"), ("aevra init", "accent")]
        )
    return "\n".join(map(theme.paint, lines))


def logo_lines(columns_, rows, depth):
    """The logo for a screen: the whole picture, or the dragon head where it has no room or colour."""
    size = min(64, columns_ - 2, 2 * (rows - 4))
    if depth >= 8 and size >= 30:
        return [list(line) for line in portrait(size // 2 * 2)], size // 2 * 2
    size = min(28, columns_ - 2)
    return mark_lines(size, depth < 24), size


def print_logo(stream):
    """`aevra logo` on a terminal."""
    theme = Theme(colour_depth(os.environ), None, guess_dark(os.environ))
    lines, size = logo_lines(*size_of(stream), theme.depth)
    lines += [[], centred(title_spans(), size)]
    print("\n".join(theme.paint(line) for line in lines), file=stream or sys.stdout)


def working_folder():
    """The folder the chat runs in, "—" when it was deleted meanwhile."""
    try:
        return Path.cwd()
    except OSError:
        return "—"


def welcome_entry(state, session, depth, screen):
    """The box as an entry of the transcript; its facts are those of now.

    ``screen`` tells how many rows there are when the box is drawn, also after a new size.
    """
    folder, hour = working_folder(), datetime.now().hour
    return lambda cells: welcome(
        state, session, folder, hour, screen.rows, depth, cells
    )
