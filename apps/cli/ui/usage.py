"""The /context view: how full the model's window is and what fills it."""

from apps.cli.ui import words
from apps.cli.ui.cells import pad

TITLES = {
    "messages": "Tin nhắn",
    "evidence": "Tệp và kết quả công cụ",
    "system": "Chỉ dẫn hệ thống",
    "instructions": "Chỉ dẫn của bạn",
    "memory": "Bộ nhớ",
    "skills": "Skill",
    "summary": "Tóm tắt hội thoại cũ",
    "tools": "Công cụ",
    "mcp": "Công cụ MCP",
}
COLOURS = {"mcp": "muted"}


def used_percent(usage):
    """The share of the window in use as whole percent, or None when nobody counted."""
    used, size = usage.get("input_tokens"), usage.get("context_size")
    if type(used) is not int or type(size) is not int or size <= 0:
        return None
    return round(100 * used / size)


def categories(usage):
    """The counted parts as (id, tokens), the largest first."""
    rows = usage.get("categories") if isinstance(usage.get("categories"), list) else []
    found = [
        (row["id"], row["tokens"])
        for row in rows
        if isinstance(row, dict)
        and row.get("id") in TITLES
        and type(row.get("tokens")) is int
        and row["tokens"] > 0
        and row.get("in_request") is not False
    ]
    return sorted(found, key=lambda row: -row[1])


def bar(parts, size, cells):
    """One line of coloured segments; every part that exists gets at least one cell."""
    spans, used = [], 0
    for name, count in parts:
        share = min(max(1, round(cells * count / size)), cells - used)
        if share > 0:
            spans.append(("━" * share, COLOURS.get(name, name)))
            used += share
    return [*spans, ("━" * (cells - used), "border")]


def context_lines(usage, model, preset, cells):
    """The panel for a width."""
    cells = min(cells - 4, 62)
    used, size = usage.get("input_tokens"), usage.get("context_size")
    percent = used_percent(usage)
    head = [
        (f"{percent}% đã dùng" if percent is not None else "Chưa đo được", "bold"),
    ]
    total = f"{words.tokens(used)} / {words.tokens(size)}"
    lines = [
        [("Ngữ cảnh", "accent bold"), (f"  {model} · {preset}", "muted")],
        [],
        [*pad(head, cells - len(total)), (total, "muted")],
    ]
    if percent is None:
        return [[], *([("  ", ""), *line] for line in lines)]
    parts = categories(usage)
    lines += [bar(parts, size, cells), []]
    rows = [(COLOURS.get(n, n), TITLES[n], count) for n, count in parts]
    free = usage.get("free")
    if type(free) is int:
        # What is neither used nor free is held back for the answer.
        if (kept := size - used - free) > 0:
            rows.append(("muted", "Dành cho câu trả lời", kept))
        rows.append(("border", "Còn trống", free))
    for colour, title, count in rows:
        share = words.percent(count, size)
        left = [("■ ", colour), (title, "" if colour != "border" else "muted")]
        right = f"{words.tokens(count):>8}"
        lines.append(
            [
                *pad(left, cells - len(right) - 9),
                (right, "muted"),
                (f"{share:>9}", "" if colour != "border" else "muted"),
            ]
        )
    if usage.get("exact") is False:
        lines += [[], [("Số ước lượng, không đo được chính xác.", "muted")]]
    dropped = usage.get("trimmed_pairs")
    if type(dropped) is int and dropped > 0:
        lines += [[], [(f"{dropped} cặp hỏi đáp cũ nhất không còn được gửi.", "muted")]]
    return [[], *([("  ", ""), *line] for line in lines)]
