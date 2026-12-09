"""Run the web's explicit chat tools from the CLI: one /chat turn whose first line is /<tool> (ADR-202 D8)."""

import logging
import re
import unicodedata

from apps.cli.client import ClientError

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
# Tool bounds mirror apps/harness/chat_tools.TOOLS; /chat allows 120 s for the answer plus the tool.
TOOL_SECONDS = {
    "search": 20,
    "fetch": 25,
    "read": 90,
    "kb": 60,
    "docx": 240,
    "xlsx": 240,
    "edit-docx": 240,
    "image": 960,
}
# Every tool the server runs from a chat turn, for `aevra chat --message '/<tool> ...'`.
CHAT_TOOL_SECONDS = {
    **TOOL_SECONDS,
    "time": 2,
    "calc": 2,
    "md": 240,
    "csv": 240,
    "convert": 100,
    "pdf": 300,
    "pptx": 300,
}
COMMAND = re.compile(r"/([a-z][a-z-]{0,15})(?:[ \t]|$)")
NEEDS_ARGUMENT = frozenset({"search", "fetch", "kb", "docx", "xlsx", "image"})
# Person-facing help for subcommands whose purpose the bare /name does not tell.
TOOL_HELP = {
    "kb": "chạy /kb: tra tài liệu đã index, tìm ngữ nghĩa trong tệp đã tải lên (RAG), trả đoạn trích [K1]",
    "image": "chạy /image: tạo một ảnh PNG bằng Stable Diffusion 1.5 trên máy chủ, lưu thành artifact mới",
}
ANSWER_SECONDS = 120
SLACK_SECONDS = 15
# The server waits up to this long for the CORE slot before a turn's own bound starts
# (apps/harness/routes.ADMISSION_SECONDS), so the client adds it to every chat timeout.
ADMISSION_SECONDS = 120
# A plain turn may run the O2 loop (ADR-203 §13): the server bounds it by the loop budget, the
# longest creation tool it may call and a slack (apps/harness/routes.AGENT_SECONDS and
# AGENT_SLACK_SECONDS); the client waits for that bound plus its own slack.
AGENT_SECONDS = 300
AGENT_SLACK_SECONDS = 15
CREATION_TOOLS = ("docx", "xlsx", "md", "csv", "image", "pdf", "pptx")
# A ready code.run sandbox adds its bound (src/application/services/tool_registry.CODE_RUN_SECONDS).
CODE_RUN_SECONDS = 120
ARGUMENT_CHARS = 2048
QUESTION_BYTES = 65536
# The tool result takes one of the composer's four evidence slots.
MAX_TOOL_ATTACHMENTS = 3
STATE_TEXT = {"done": "xong", "failed": "lỗi", "running": "đang chạy"}


def command_text(name, words, question=None):
    """Build the user turn the web composer would send: ``/name argument`` plus later lines.

    The first line follows the server's rules: one line, at most 2048 characters of argument and
    no control characters; tools that need an argument refuse an empty one.
    """
    if name not in TOOL_SECONDS:
        raise ClientError("unsupported_command", 2)
    argument = " ".join(words).strip()
    if (
        (name in NEEDS_ARGUMENT and not argument)
        or len(argument) > ARGUMENT_CHARS
        or any(unicodedata.category(character) == "Cc" for character in argument)
    ):
        raise ClientError("tool_arguments_invalid", 2)
    line = f"/{name} {argument}".rstrip()
    if question is None or not question.strip():
        return line
    if len(question.encode("utf-8")) > QUESTION_BYTES or "\x00" in question:
        raise ClientError("tool_arguments_invalid", 2)
    return line + "\n" + question.strip()


def request_seconds(name):
    """Client timeout for one tool turn: the slot wait, the server's bound and a little slack."""
    return ADMISSION_SECONDS + ANSWER_SECONDS + CHAT_TOOL_SECONDS[name] + SLACK_SECONDS


def agent_turn_seconds():
    """Client timeout for a plain turn: the server's O2 bound with any creation tool and code.run, plus slack."""
    return (
        ADMISSION_SECONDS
        + AGENT_SECONDS
        + max(CHAT_TOOL_SECONDS[name] for name in CREATION_TOOLS)
        + CODE_RUN_SECONDS
        + AGENT_SLACK_SECONDS
        + SLACK_SECONDS
    )


def chat_seconds(text):
    """Client timeout for a chat turn: a /tool command's bound, else the O2 turn's bound."""
    match = COMMAND.match(text.split("\n", 1)[0])
    if match is None or match[1] not in CHAT_TOOL_SECONDS:
        return agent_turn_seconds()
    return request_seconds(match[1])


def run_tool(client, name, words, *, question=None, attachments=(), preset="fast"):
    """Send one explicit tool turn through /chat with the CLI bearer and return the server reply."""
    if len(attachments) > MAX_TOOL_ATTACHMENTS:
        raise ClientError("too_many_attachments", 2)
    body = dict(
        messages=[dict(role="user", content=command_text(name, words, question))],
        preset=preset,
        context_strategy="evidence-first",
    )
    if attachments:
        body["attachments"] = list(attachments)
    reply = client.request(
        "POST", PREFIX + "/chat", body, timeout=request_seconds(name)
    )
    if not isinstance(reply, dict) or not isinstance(reply.get("tools"), list):
        raise ClientError("invalid_server_response", 6)
    LOGGER.info(
        "cli_chat_tool_completed tool=%s artifacts=%d",
        name,
        len(reply.get("artifacts") or []),
    )
    return reply


def answer_text(reply):
    """Return the model's answer from a /chat reply."""
    try:
        content = reply["result"]["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ClientError("invalid_server_response", 6) from None
    if not isinstance(content, str):
        raise ClientError("invalid_server_response", 6)
    return content


def tool_notes(reply):
    """Describe the tool card for a person: state, time, evidence size, sources and stored files."""
    notes = []
    for record in reply.get("tools") or []:
        if not isinstance(record, dict):
            continue
        parts = [
            f"/{record.get('name')}: {STATE_TEXT.get(record.get('state'), record.get('state'))}"
        ]
        if isinstance(record.get("seconds"), (int, float)):
            parts.append(f"{record['seconds']:.1f} s")
        if type(record.get("bytes")) is int and record["bytes"]:
            parts.append(f"{record['bytes']} byte bằng chứng")
        if record.get("truncated") is True:
            parts.append("đã cắt bớt")
        notes.append(" · ".join(parts))
        result = record.get("result") if isinstance(record.get("result"), dict) else {}
        for source in result.get("sources") or []:
            if isinstance(source, dict) and record.get("name") == "kb":
                score = source.get("score")
                score = (
                    f" (điểm {score:.2f})"
                    if isinstance(score, (int, float)) and not isinstance(score, bool)
                    else ""
                )
                notes.append(
                    f"  [{source.get('id')}] {source.get('name') or source.get('file_id')}{score}"
                )
            elif isinstance(source, dict):
                notes.append(
                    f"  [{source.get('id')}] {source.get('title')} — {source.get('url')}"
                )
        if result.get("final_url"):
            notes.append(
                f"  Nguồn: {result.get('title') or ''} — {result['final_url']}"
            )
        if result.get("name") and result.get("unit"):
            notes.append(
                f"  Đã đọc {result['name']}: {result.get('unit')} "
                f"{result.get('first')}-{result.get('last')} / {result.get('total')}"
            )
    notes.extend(artifact_notes(reply.get("artifacts") or []))
    return notes


def artifact_notes(rows):
    """Name each stored file with its id and the command that downloads it."""
    return [
        f"Tệp mới: {row.get('name')} ({row.get('size')} byte) · id {row.get('id')}"
        f" · tải về: aevra assets get {row.get('id')} -o <đường dẫn>"
        for row in rows
        if isinstance(row, dict)
    ]
