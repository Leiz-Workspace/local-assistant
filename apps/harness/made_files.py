"""What a message wants with a file the assistant made earlier (ADR-253).

2026-12-30: the owner sent a screenshot of a deck the app had just made with "sửa lại đúng chữ đi"
and got a text; "Gửi lại slide cho tôi đi" was answered "Đã gửi lại" without a file. The rules on
words saw neither, so CORE answers one closed question and the host does the rest: it mounts the
file for the edit tool, or puts the stored file into the answer itself.
"""

import logging
from dataclasses import dataclass

from apps.harness import request_intent
from apps.harness.edit_choices import NOTHING_SAVED
from src.application.services.agent_loop import AgentResult
from src.application.services.courtesy import only_courtesy
from src.application.services.created_files import (
    CONVERTS,
    folded,
    may_mean_file,
    names_file,
    newest_versions,
)

LOGGER = logging.getLogger(__name__)
MESSAGE_CHARS, SAID_CHARS, PICTURE_CHARS = 1500, 700, 500
CHANGE, SEND, ADD, ABOUT = "change", "send", "add", "question"
KINDS = {
    CHANGE: "the user wants a file listed in files_made changed or put right: its text, numbers, "
    "order, look or a picture in it; its open places filled or text written for one of its "
    "pages; its cover or another picture of it drawn again; also "
    "when they only say or show what is wrong in it, give the right time, number or name for "
    "something in it, or ask something besides",
    ADD: "the user wants one more slide, page, row, column or passage inside such a file (tạo "
    "thêm slide về ..., viết thêm một đoạn), never a file on another subject",
    SEND: "the user wants such a file itself once more, asks where it is, or says that they did "
    "not get it or can not see it",
    ABOUT: "the user asks something about it and wants an answer in words: what is in it, "
    "what it means, who has to sign it, where its facts come from; or praises it",
    "new_file": "the user wants another whole file (làm file ..., tạo file ...), its content as another kind of file, or a picture "
    "or song of its own that is no part of the file",
    "other": "anything else, such as a request to write or explain something that has no "
    "place in the file",
}
ATTACHED = (
    " A picture the user attached now often shows a page of that file. Choose other when they "
    "want that attached picture itself changed."
)


@dataclass(frozen=True)
class Wish:
    """The one stored file a message means, and what is to happen with it."""

    kind: str
    identifier: object = None
    name: str = ""


def question(names, attached=False):
    """(task, schema) of the closed question about the files ``names``."""
    task = (
        "An assistant made the files in files_made for the user earlier in this chat. Choose "
        "what the user's new message wants. Vietnamese may be typed without accents.\n"
        + "\n".join(f"{kind}: {meaning}." for kind, meaning in KINDS.items())
        + "\nfile: the file meant, the newest one when the message does not say."
        + (ATTACHED if attached else "")
    )
    properties = {
        "wants": {"type": "string", "enum": list(KINDS)},
        "file": {"type": "string", "enum": list(names)},
    }
    return task, {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def office_rows(store, owner, identifiers, readable):
    """(id, kind, name) of the owner's created files that still exist, newest first."""
    rows = []
    for identifier in identifiers or ():
        try:
            row = store.get(owner, identifier, "artifacts")
        except Exception:
            continue
        if readable(row["name"]) is not None:
            rows.append((identifier, "artifacts", row["name"], row["created_at"]))
    rows.sort(key=lambda row: row[3], reverse=True)
    return [row[:3] for row in rows]


async def read_wish(inference, rows, messages, attached=()):
    """The Wish of the last message about the created files ``rows``, or None.

    ``attached`` is what the pictures of this message show. Only a message near the answer that
    gave a file, or one with a word for a file or a part of one, is asked about.
    """
    text = messages[-1]["content"] if messages else ""
    if not rows or not text.strip() or only_courtesy(text):
        return None
    said = [m["content"] for m in messages[:-1] if m["role"] == "assistant"]
    rows = newest_versions(rows, text)
    names = [row[2] for row in rows]
    near = any(names_file(answer, name) for answer in said[-2:] for name in names)
    # The host's own question about the file does not name it, and the reply is about it too.
    near = near or bool(said) and NOTHING_SAVED in said[-1]
    if not (near or attached or may_mean_file(text)):
        return None
    task, schema = question(names, bool(attached))
    data = {
        "files_made": names,
        "assistant_said_last": said[-1][-SAID_CHARS:] if said else "",
        "pictures_attached_now": [item[:PICTURE_CHARS] for item in attached],
        "user_message": text[:MESSAGE_CHARS],
    }
    answer = await request_intent.ask(inference, "made_file", task, schema, data)
    kind = answer["wants"] if answer else ""
    LOGGER.info("request_intent kind=made_file wanted=%s", kind or "-")
    # Adding to a file is a change; asked as a kind of its own it is not taken for a new file.
    kind = CHANGE if kind == ADD else kind
    if kind not in (CHANGE, SEND, ABOUT):
        return None
    if kind == CHANGE and CONVERTS.search(folded(text)):
        # "chuyển thành file word" asks for another kind of file, which no edit gives.
        return None
    for identifier, _, name in rows:
        if name == answer["file"]:
            return Wish(kind, identifier, name)
    return None


def sent_again(row):
    """The finished turn that puts a stored file into the answer once more.

    The host does it without the model, which said "Đã gửi lại" and sent nothing.
    """
    answer = (
        f"Tệp **{row['name']}** nằm ngay trong câu trả lời này; bạn bấm Tải về hoặc Xem trước. "
        "Đây là bản mới nhất, tôi chỉ gửi lại và không sửa gì thêm. Nếu còn chỗ cần sửa, bạn "
        "nói rõ chỗ đó để tôi sửa trong tệp."
    )
    return AgentResult(answer, artifacts=[row], final_text=True, exit="final_text")
