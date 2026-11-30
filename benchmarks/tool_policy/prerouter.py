"""Deterministic pre-router used as an evaluation arm, never as execution."""


def route(prompt: str) -> tuple[str, ...]:
    value = prompt.casefold()
    tools: list[str] = []
    if any(
        word in value
        for word in ("search", "tìm", "latest", "mới nhất", "weather", "thời tiết")
    ):
        tools.append("web.search")
    if (
        "http://" in value
        or "https://" in value
        or "fetch" in value
        or "trang" in value
    ):
        tools.append("web.fetch")
    if any(word in value for word in ("read", "đọc", "file", "tệp")):
        tools.append("file.read_range")
    if (
        any(word in value for word in ("date", "today", "hôm nay", "ngày nào"))
        and not tools
    ):
        tools.append("time.now")
    return tuple(dict.fromkeys(tools))
