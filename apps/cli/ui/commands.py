"""Slash commands: the menu, its filter and path completion."""

import os
from pathlib import Path
from typing import NamedTuple

from apps.cli.tools import COMMAND
from apps.cli.ui import words
from src.application.services import capabilities

MAX_PATHS = 50


class Item(NamedTuple):
    """One line of the menu; ``fill`` is what choosing it writes, ``run`` whether it is complete."""

    label: str
    description: str
    fill: str
    run: bool = True


LOCAL = (
    ("help", "", "Các lệnh và phím tắt"),
    ("attach", "<tệp>", "Đính kèm tệp vào tin nhắn tới"),
    ("detach", "", "Bỏ các tệp đang chờ gửi"),
    ("save", "[số] [thư mục]", "Tải tệp Aevra vừa tạo về máy"),
    ("preset", "<mức>", "Đổi mức trả lời: fast, balanced, deep"),
    ("skill", "<tên>", "Chọn skill dùng cho mọi tin nhắn"),
    ("context", "", "Xem ngữ cảnh đã dùng bao nhiêu"),
    ("status", "", "Tình trạng máy chủ và model"),
    ("clear", "", "Bắt đầu hội thoại mới"),
    ("exit", "", "Thoát"),
)
LOCAL_NAMES = {name for name, _, _ in LOCAL} | {"quit", "file"}
NEEDS_TEXT = {"attach", "preset", "skill"}


def split(text):
    """The (name, rest) of a message that starts with /name, or (None, text)."""
    first, newline, more = text.partition("\n")
    match = COMMAND.match(first)
    if match is None:
        return None, text
    rest = first[match.end() :].strip()
    return match[1], rest + newline + more


class Commands:
    """The commands of this chat: local ones, the server's tools and the user's skills."""

    def __init__(self, status=None, skills=()):
        """Take the tools from GET /status and the skills from GET /skills."""
        tools = ((status or {}).get("chat_tools") or {}).get("tools")
        tools = tools if isinstance(tools, dict) else {}
        self.tools = [
            name
            for name in capabilities.COMMAND_ORDER
            # Without an answer from the server every tool is offered; it refuses what it lacks.
            if not tools or tools.get(name) is True
        ]
        self.skills = [
            row
            for row in skills or []
            if isinstance(row, dict)
            and row.get("state") == "ok"
            and isinstance(row.get("name"), str)
            and not row.get("shadowed_by")
        ]

    def skill(self, name):
        """The selection of a skill by name, or None."""
        for row in self.skills:
            if row["name"] == name:
                return {"scope": row.get("scope") or "user", "name": name}
        return None

    def knows(self, name):
        """Whether /name is a command, a tool of the registry or a skill."""
        return (
            name in LOCAL_NAMES
            or name in capabilities.BY_COMMAND
            or self.skill(name) is not None
        )

    def all(self):
        """Every menu line."""
        items = [
            Item(
                f"/{name} {usage}".strip(),
                text,
                f"/{name}" + (" " if name in NEEDS_TEXT else ""),
                name not in NEEDS_TEXT,
            )
            for name, usage, text in LOCAL
        ]
        for name in self.tools:
            item = capabilities.BY_COMMAND[name]
            items.append(
                Item(
                    item.ui.usage or f"/{name}",
                    item.ui.menu_description or item.ui.command_title or item.ui.title,
                    f"/{name}" + (" " if item.needs_argument else ""),
                    not item.needs_argument,
                )
            )
        for row in self.skills:
            text = row.get("description") or ""
            items.append(
                Item(f"/{row['name']}", f"Skill · {text}", f"/{row['name']} ", False)
            )
        return items

    def menu(self, text, session):
        """The lines offered for what is typed so far."""
        if not text.startswith("/") or "\n" in text:
            return []
        name, space, rest = text[1:].partition(" ")
        if not space:
            return self.matching(name)
        if name == "preset":
            return [
                Item(
                    value,
                    about + (" (đang dùng)" if value == session.preset else ""),
                    f"/preset {value}",
                )
                for value, about in words.PRESETS.items()
                if value.startswith(rest.strip())
            ]
        if name == "skill":
            return self.skill_choices(rest.strip(), session)
        if name in {"attach", "file"}:
            return [
                Item(
                    path,
                    "thư mục" if path.endswith("/") else "",
                    f"/{name} {path}",
                    not path.endswith("/"),
                )
                for path in paths(rest)
            ]
        return []

    def matching(self, query):
        """Commands that start with the query, then those that contain it."""
        items, query = self.all(), query.lower()
        names = [item.fill.strip()[1:] for item in items]
        first = [item for item, name in zip(items, names) if name.startswith(query)]
        if len(query) < 2:
            return first
        return first + [
            item
            for item, name in zip(items, names)
            if query in name and not name.startswith(query)
        ]

    def skill_choices(self, query, session):
        """The skills for /skill, and how to turn the chosen one off."""
        chosen = (session.skill or {}).get("name")
        items = [
            Item(
                row["name"],
                (row.get("description") or "")
                + (" (đang dùng)" if row["name"] == chosen else ""),
                f"/skill {row['name']}",
            )
            for row in self.skills
            if row["name"].startswith(query)
        ]
        if chosen and "off".startswith(query):
            items.append(Item("off", "Không dùng skill nữa", "/skill off"))
        return items


def paths(typed):
    """Files and folders that go on from a typed path; hidden ones only when asked for."""
    if typed.startswith("~") and "/" not in typed:
        # The home folder alone, or the name of another user that is not finished.
        return ["~/"] if typed == "~" else []
    folder, _, start = os.path.expanduser(typed).rpartition("/")
    shown, _, _ = typed.rpartition("/")
    base = Path(folder or ("/" if typed.startswith("/") else "."))
    try:
        names = sorted(
            os.scandir(base), key=lambda item: (not item.is_dir(), item.name.lower())
        )
    except (OSError, ValueError):
        return []
    found = []
    for entry in names:
        if (
            not entry.name.lower().startswith(start.lower())
            or not entry.name.isprintable()
        ):
            continue
        if entry.name.startswith(".") and not start.startswith("."):
            continue
        lead = shown + "/" if "/" in typed else ""
        found.append(lead + entry.name + ("/" if entry.is_dir() else ""))
        if len(found) == MAX_PATHS:
            break
    return found
