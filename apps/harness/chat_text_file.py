"""The text an answer wrote into the chat, as a Word file, word for word (ADR-253).

2026-12-31: a notice was written in the chat; "File đâu, gửi lại đi" was answered "tôi không có chức
năng tạo file". With the creation tool offered, CORE wrote another notice into the file: "sáng thứ
Bảy, ngày 02 tháng 01 năm 2027" had become "cần xác định ngày cụ thể". So CORE only says whether
that text is wanted and where it begins and ends, and the host copies the lines.
"""

import logging
import re

from apps.harness import document_tools, request_intent
from src.application.services import turn_record
from src.application.services.agent_loop import AgentResult
from src.application.services.created_files import asks_for_file
from src.application.services.file_claim_guard import fold
from src.application.services.office_plan_contract import file_name, validate_plan

LOGGER = logging.getLogger(__name__)
LEAST_CHARS, MOST_LINES, LINE_CHARS = 300, 400, 160
QUESTION = (
    "An assistant wrote the numbered lines of assistant_wrote into the chat. No file was made of "
    "them. Vietnamese may be typed without accents. What does the user's new message want?\n"
    'words: the words of the message that ask to be given a file, copied exactly, or "" when '
    "it only speaks of a file.\n"
    "wants:\n"
    "give_text_as_file: the text the assistant just wrote, unchanged, as a Word file: to get, "
    "send, export, save, print or download it, or they ask where it is or say they did not get "
    "it.\n"
    "answer: an answer, not a file: a question on what a file or a page says, holds or is, who "
    "signed it, how many pages it has, or how files work; or to read, translate, check, sum up "
    "or find something.\n"
    "change: the text or a file changed, shortened or written again.\n"
    "other_file: a file of another kind, such as Excel, slides or a chart, or on another "
    "subject.\n"
    'The user sent the files in user_sent_files, if any. "Tệp", "file" or "trang" then '
    "mostly means one of those, which they already have.\n"
    "first, last: the numbers of the first and the last line of the document itself, without what "
    "the assistant says to the user before and after it.\n"
    "title: a short name for the file in the language of the document."
)
WANTS = ("give_text_as_file", "answer", "change", "other_file")
RULE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
HEADING = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*$")
BULLET = re.compile(r"^\s*(?:[-*+•]\s+)(.+)$")
STEP = re.compile(r"^\s*\d{1,3}[.)]\s+(.+)$")
CELLS = re.compile(r"^\s*\|(.+)\|\s*$")
UNDER_HEADER = re.compile(r"^[\s|:-]+$")
WHOLE_BOLD = re.compile(r"^\W*\*\*.+\*\*\W*$")
WHOLE_ITALIC = re.compile(r"^\*(?!\*)[^*]+\*$")
STATE = re.compile(r"^(?:cong hoa xa hoi|doc lap\b.*hanh phuc)")
MOST_ITEMS = 50


def plain(line):
    """A line without the marks of Markdown."""
    line = re.sub(r"!?\[([^\]]+)\]\((?:[^()\s]+)\)", r"\1", line)
    line = re.sub(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", r"\2", line)
    line = re.sub(r"(?<![\w*])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])", r"\1", line)
    return " ".join(line.replace("`", "").replace("<br>", " ").split())


def blocks_of(lines):
    """The blocks of a Word plan for lines of Markdown; every word stays."""
    blocks, body = [], False
    for line in lines:
        words = plain(HEADING.sub(r"\2", line))
        if RULE.match(line) or not words:
            continue
        last = blocks[-1] if blocks else {}
        if found := CELLS.match(line):
            if UNDER_HEADER.match(line):
                continue
            row = [plain(cell) for cell in found[1].split("|")]
            if last.get("type") == "table":
                last["rows"].append(row)
            else:
                blocks.append(dict(type="table", header=row, rows=[]))
            body = True
            continue
        step, bullet = STEP.match(line), BULLET.match(line)
        if (step or bullet) and not WHOLE_BOLD.match((step or bullet)[1]):
            item = plain((step or bullet)[1])
            same = last.get("type") == "list" and last["ordered"] is bool(step)
            if same and len(last["items"]) < MOST_ITEMS:
                last["items"].append(item)
            else:
                blocks.append(dict(type="list", ordered=bool(step), items=[item]))
            body = True
            continue
        state = STATE.match(fold(words))
        bold = bool(WHOLE_BOLD.match(line) or state)
        if (found := HEADING.match(line)) and len(words) <= 200:
            level = min(3, len(found[1]))
            blocks.append(dict(type="heading", level=level, text=words))
            continue
        # What stands over the first sentence is the head of the page.
        body = body or not bold
        blocks.append(
            dict(
                type="paragraph",
                text=words,
                bold=bold,
                italic=bool(WHOLE_ITALIC.match(line.strip())),
                align="left" if body and not state else "center",
            )
        )
    return blocks


def own_title(blocks):
    """The title that stands over the text, "Thông báo tổ chức tiêm phòng …", or ""."""
    head = []
    for block in blocks[:8]:
        words = str(block.get("text") or "")
        if block["type"] == "paragraph" and not block["bold"]:
            break
        if block["type"] not in ("paragraph", "heading"):
            break
        if words and not STATE.match(fold(words)):
            head.append(words)
    if not head:
        return ""
    title = head[0]
    if title.isupper() and len(title.split()) <= 5:
        # A longer one may hold a name, which small letters would spoil.
        title = title.capitalize()
    if len(title.split()) <= 3 and len(head) > 1:
        rest = re.sub(r"^\W*(?:v/v|về việc|về)\W*", "", head[1], flags=re.I)
        title = f"{title} {rest[:1].lower()}{rest[1:]}"
    return " ".join(title.strip(" .:;–-").split())[:120]


async def wanted(inference, text, written, sent=()):
    """(title, lines) of the document in ``written`` that ``text`` asks for, or None.

    ``sent`` are the names of the files the user sent in this chat: "Trang 12 của tệp là giấy
    gì?" is about one of them, and gave a Word file of the last answer (2026-12-31).
    """
    lines = [line for line in (written or "").splitlines() if line.strip()]
    if len(written or "") < LEAST_CHARS or not 3 <= len(lines) <= MOST_LINES:
        return None
    if not asks_for_file(text):
        return None
    number = {"type": "integer", "minimum": 1, "maximum": len(lines)}
    schema = {
        "type": "object",
        "properties": {
            "words": {"type": "string", "maxLength": 200},
            "wants": {"type": "string", "enum": list(WANTS)},
            "first": number,
            "last": number,
            "title": {"type": "string"},
        },
        "required": ["words", "wants", "first", "last", "title"],
        "additionalProperties": False,
    }
    data = {
        "user_sent_files": [str(name)[:120] for name in sent][:10],
        "assistant_wrote": [
            f"{place}: {line.strip()[:LINE_CHARS]}"
            for place, line in enumerate(lines, 1)
        ],
        "user_message": text[: request_intent.MESSAGE_CHARS],
    }
    answer = await request_intent.ask(inference, "chat_file", QUESTION, schema, data)
    found = bool(answer) and answer["wants"] == WANTS[0]
    LOGGER.info("request_intent kind=chat_file wanted=%s", found)
    if not found:
        return None
    first, last = answer["first"], answer["last"]
    if not 1 <= first < last <= len(lines):
        first, last = 1, len(lines)
    return " ".join(answer["title"].split())[:120], lines[first - 1 : last]


async def made(tools, owner, inference, text, written, sent=()):
    """The finished turn with that text in a Word file, or None to go on as before."""
    from apps.harness.chat_tools import ToolCall

    found = await wanted(inference, text, written, sent)
    if found is None or getattr(tools, "office", None) is None:
        return None
    title, lines = found
    try:
        blocks = blocks_of(lines)
        # CORE named a notice "thong_bao_tiem_phoong_dai" (2026-12-31).
        title = own_title(blocks) or title or "Văn bản"
        plan = validate_plan("docx", dict(title=title, blocks=blocks))

        async def make():
            content, _ = await tools.office.create(
                "docx", dict(title=plan["title"], blocks=blocks), []
            )
            call = ToolCall("docx", text)
            name = file_name(plan["title"], "docx")
            return await document_tools.finish_output(
                tools, owner, call, turn_record.run_id(), content, name, "docx"
            )

        row = await turn_record.effect(
            "chat_text_file", [title, blocks], make, files=lambda row: [row["id"]]
        )
    except Exception as error:
        # The creation tool still makes a file of it.
        LOGGER.warning("chat_text_file_failed type=%s", type(error).__name__)
        return None
    LOGGER.info("chat_text_file_made owner_id=%s blocks=%d", owner, len(blocks))
    answer = (
        f"Tệp **{row['name']}** nằm ngay trong câu trả lời này; bạn bấm Tải về hoặc Xem trước. "
        "Tôi đưa đúng văn bản vừa viết trong khung chat vào tệp Word, không đổi chữ nào. Nếu còn "
        "chỗ cần sửa, bạn nói rõ chỗ đó để tôi sửa trong tệp."
    )
    return AgentResult(answer, artifacts=[row], final_text=True, exit="final_text")
