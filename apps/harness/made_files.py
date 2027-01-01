"""What a message wants with a file the assistant made earlier (ADR-253).

2026-12-30: the owner sent a screenshot of a deck the app had just made with "sửa lại đúng chữ đi"
and got a text; "Gửi lại slide cho tôi đi" was answered "Đã gửi lại" without a file. The rules on
words saw neither, so CORE answers one closed question and the host does the rest: it mounts the
file for the edit tool, or puts the stored file into the answer itself.
"""

import logging
from dataclasses import dataclass

from apps.harness import request_intent
from src.application.services.agent_loop import AgentResult
from src.application.services.courtesy import only_courtesy
from src.application.services.created_files import (
    CONVERTS,
    folded,
    newest_versions,
)

LOGGER = logging.getLogger(__name__)
MESSAGE_CHARS, SAID_CHARS, PICTURE_CHARS = 1500, 700, 500
MOST_SENT = 20
CHANGE, SEND, ADD, ABOUT = "change", "send", "add", "question"
FROM = "from_file"
# About a file the user sent: nothing is done with a made one.
OWN = "own_file"
KINDS = {
    CHANGE: "the user wants a file listed in files_made changed or put right: its text, numbers, "
    "order, look or a picture in it; its open places filled or text written for one of its "
    "pages; its cover or another picture of it drawn again; a chart drawn from its numbers (vẽ "
    "biểu đồ ...); also "
    "when they only say or show what is wrong in it, give the right time, number or name for "
    "something in it, or ask something besides",
    ADD: "the user wants one more slide, page, row, column or passage inside such a file (tạo "
    "thêm slide về ..., viết thêm một đoạn), never a file on another subject",
    SEND: "the user wants such a file itself once more, asks where it is, or says that they did "
    "not get it or can not see it",
    ABOUT: "the user asks something about it and wants an answer in words: what is in it, "
    "what it means, who has to sign it, where its facts come from, what is still missing in it or "
    "what they should look at or put right themselves before they use it (tôi cần sửa gì nữa không?); "
    "or praises it",
    FROM: "the user wants a new file made out of what such a file says: slides from the plan "
    "(từ kế hoạch này làm slide), a report from the table, or the same content as another kind of "
    "file (chuyển thành file word)",
    "new_file": "the user wants another whole file (làm file ..., tạo file ...) that is not made "
    "out of one listed, or a picture or song of its own that is no part of the file",
    "other": "anything else, such as a request to write or explain something that has no "
    "place in the file",
}
ATTACHED = (
    " A picture the user attached now often shows a page of that file. Choose other when they "
    "want that attached picture itself changed."
)
NEWEST = "file: the file meant, the newest one when the message does not say."
LAST_ANSWER, NO_FILE = "last_answer", "none"
READ_AGAIN = "read_again"
CHECKED = (
    f"{READ_AGAIN}: the user doubts a number, a name or what a page says and wants it looked up or "
    "checked again in what they sent (đọc lại trang ..., xem lại đi, coi lại tệp); also when they "
    "say that it is wrong and do not give the right one, which is then still to be read. Not a "
    "wish on how a page looks, nor one that names the file in files_made to be put right.\n"
)
# Only asked in a chat where the user sent files: "Trang 5 sai số tiền rồi, xem lại đi" about a
# scan was taken for an edit of the Word file made from it (2026-12-31).
ABOUT_WHICH = (
    "The user sent the files in user_sent_files; a file in files_made may be made out of one.\n"
    'words: the words of the message that say what it is about, copied exactly, or "".\n'
    "file: what the message is about.\n"
    "- a file of user_sent_files: the user asks what it, or a page, picture, number or name in "
    "it, says; wants it read again, checked or translated, also because the assistant read it "
    "wrongly; or wants that file itself changed.\n"
    "- a file of files_made: the user wants it changed, added to, sent or explained, also with "
    "facts taken from a file they sent. The newest one when the message only names a part to "
    "change and no file.\n"
    f"- {LAST_ANSWER}: what the assistant said in the chat is to be explained, shortened or "
    "said again.\n"
    f"- {NO_FILE}: none of these."
)


@dataclass(frozen=True)
class Wish:
    """The one stored file a message means, and what is to happen with it."""

    kind: str
    identifier: object = None
    name: str = ""


def question(names, attached=False, sent=()):
    """(task, schema) of the closed question about the files ``names``.

    ``sent`` are the names of the user's own files, if any.
    """
    task = (
        "An assistant made the files in files_made for the user earlier in this chat. Choose "
        "what the user's new message wants. Vietnamese may be typed without accents.\n"
        + (CHECKED if sent else "")
        + "\n".join(f"{kind}: {meaning}." for kind, meaning in KINDS.items())
        + f"\n{ABOUT_WHICH if sent else NEWEST}"
        + (ATTACHED if attached else "")
    )
    properties = {
        "wants": {"type": "string", "enum": list(KINDS)},
        "file": {"type": "string", "enum": list(names)},
    }
    if sent:
        which = [*sent, *names, LAST_ANSWER, NO_FILE]
        properties = {
            "words": {"type": "string", "maxLength": 200},
            "wants": {"type": "string", "enum": [READ_AGAIN, *KINDS]},
            "file": {"type": "string", "enum": which},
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


async def read_wish(inference, rows, messages, attached=(), sent=()):
    """The Wish of the last message about the created files ``rows``, or None.

    ``attached`` is what the pictures of this message show, ``sent`` the names of the files
    the user sent earlier; the kind is OWN when the message is about one of those. Every
    message is asked about: "Xóa phòng 5 đi, phòng đó trống" three messages behind the file had
    no word for one, and was answered "Tôi đã xóa" without a file (2026-12-31).
    """
    text = messages[-1]["content"] if messages else ""
    if not rows or not text.strip() or only_courtesy(text):
        return None
    said = [m["content"] for m in messages[:-1] if m["role"] == "assistant"]
    rows = newest_versions(rows, text)
    names = [row[2] for row in rows]
    sent = [name for name in dict.fromkeys(sent) if name not in names][:MOST_SENT]
    task, schema = question(names, bool(attached), sent)
    data = {
        "files_made": names,
        "assistant_said_last": said[-1][-SAID_CHARS:] if said else "",
        "pictures_attached_now": [item[:PICTURE_CHARS] for item in attached],
        "user_message": text[:MESSAGE_CHARS],
    }
    if sent:
        data = {"user_sent_files": sent, **data}
    answer = await request_intent.ask(inference, "made_file", task, schema, data)
    kind = answer["wants"] if answer else ""
    if answer and (kind == READ_AGAIN or answer["file"] in sent):
        kind = OWN
    LOGGER.info("request_intent kind=made_file wanted=%s", kind or "-")
    if kind == OWN:
        return Wish(OWN, None, answer["file"])
    # Adding to a file is a change; asked as a kind of its own it is not taken for a new file.
    kind = CHANGE if kind == ADD else kind
    if kind not in (CHANGE, SEND, ABOUT, FROM):
        return None
    if kind == CHANGE and CONVERTS.search(folded(text)):
        # "chuyển thành file word" asks for another kind of file, which no edit gives.
        kind = FROM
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


def other_kind(wish, rows, requested):
    """The wish as a new file when the kind asked for is not the kind of any file made.

    "Từ kế hoạch này làm cho tôi bộ slide 6 trang" was taken for an addition to the Word plan and
    made nothing (2026-12-31). ``requested`` is the creation tools the message names.
    """
    kinds = {
        tool.rsplit("_", 1)[-1]
        for tool in requested
        if tool.rsplit("_", 1)[-1] in ("docx", "xlsx", "pptx")
    }
    held = {name.rsplit(".", 1)[-1].lower() for _, _, name in rows}
    if wish is None or wish.kind != CHANGE or not kinds or kinds & held:
        return wish
    return Wish(FROM, wish.identifier, wish.name)
