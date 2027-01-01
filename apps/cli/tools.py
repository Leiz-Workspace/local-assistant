"""Run the web's explicit chat tools from the CLI: one /chat turn whose first line is /<tool> (ADR-202 D8)."""

import logging
import re
import unicodedata

from apps.cli.client import ClientError
from src.application.services import capabilities

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
# Tool bounds of apps/harness/chat_tools.TOOLS, from the capability registry: every explicit
# /command is also a CLI subcommand (ADR-210 D1); /chat allows 120 s for the answer plus the tool.
TOOL_SECONDS = {
    name: capabilities.BY_COMMAND[name].seconds for name in capabilities.COMMAND_ORDER
}
# Every tool the server runs from a chat turn, for `aevra chat --message '/<tool> ...'`.
CHAT_TOOL_SECONDS = dict(TOOL_SECONDS)
COMMAND = re.compile(r"/([a-z][a-z-]{0,15})(?:[ \t]|$)")
NEEDS_ARGUMENT = frozenset(
    name for name, item in capabilities.BY_COMMAND.items() if item.needs_argument
)
# Person-facing help for subcommands whose purpose the bare /name does not tell.
TOOL_HELP = {
    name: capabilities.BY_COMMAND[name].cli_help
    for name in capabilities.COMMAND_ORDER
    if capabilities.BY_COMMAND[name].cli_help
}
ANSWER_SECONDS = 120
SLACK_SECONDS = 15
# The server waits up to this long for the CORE slot before a turn's own bound starts
# (apps/harness/routes.ADMISSION_SECONDS), so the client adds it to every chat timeout.
ADMISSION_SECONDS = 300
# A turn may first read scanned pages its files still miss: at most 75 s on the server, which moves
# the turn's own bound back by that time, plus the wait to prepare the last page.
PAGES_SECONDS = 90
# Before an agent loop or an answer the server may wait this long for the shared memory of CORE
# (apps/harness/core_pool.WAIT_SECONDS), and moves the turn's own bound back by that time too.
ROOM_SECONDS = 240
# A plain turn may run the agent loop (ADR-203 §13): the server bounds it by the loop budget, the
# longest creation tool it may call and a slack (apps/harness/routes.AGENT_SECONDS and
# AGENT_SLACK_SECONDS); the client waits for that bound plus its own slack. A server with one place
# of CORE (ADR-258) stops a turn earlier.
AGENT_SECONDS = 480
AGENT_SLACK_SECONDS = 15
CREATION_TOOLS = tuple(
    capabilities.BY_ID[name].command for name in capabilities.CREATE_ORDER
)
# A ready code.run sandbox adds its bound (src/application/services/tool_registry.CODE_RUN_SECONDS),
# or FILE_CODE_RUN_SECONDS when a step works on the user's files (ADR-222). The client waits
# for the larger one.
CODE_RUN_SECONDS = 120
FILE_CODE_RUN_SECONDS = 240
# The server runs these as an agent turn (ADR-222 §2.5), or as a tool turn when it has no
# sandbox runner. The client waits for the larger of the two bounds.
FILE_EDIT_COMMANDS = frozenset({"edit", "edit-docx", "edit-xlsx", "edit-pptx"})
ARGUMENT_CHARS = 2048
QUESTION_BYTES = 65536
# The tool result has a place of its own beside every file a message may carry (ADR-252).
MAX_TOOL_ATTACHMENTS = 10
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
    """Client timeout for one tool turn: the slot wait, unread scanned pages, the wait for memory, the server's bound and a little slack."""
    return (
        ADMISSION_SECONDS
        + PAGES_SECONDS
        + ROOM_SECONDS
        + ANSWER_SECONDS
        + CHAT_TOOL_SECONDS[name]
        + SLACK_SECONDS
    )


def agent_turn_seconds():
    """Client timeout for a plain turn: unread scanned pages, the waits for memory before the loop and the answer, the server's agent bound with any creation tool and code.run, plus slack."""
    return (
        ADMISSION_SECONDS
        + PAGES_SECONDS
        + 2 * ROOM_SECONDS
        + AGENT_SECONDS
        + max(CHAT_TOOL_SECONDS[name] for name in CREATION_TOOLS)
        + max(CODE_RUN_SECONDS, FILE_CODE_RUN_SECONDS)
        + AGENT_SLACK_SECONDS
        + SLACK_SECONDS
    )


def chat_seconds(text):
    """Client timeout for a chat turn: a /tool command's bound, else the agent turn's bound."""
    match = COMMAND.match(text.split("\n", 1)[0])
    if match is None or match[1] not in CHAT_TOOL_SECONDS:
        return agent_turn_seconds()
    if match[1] in FILE_EDIT_COMMANDS:
        return max(request_seconds(match[1]), agent_turn_seconds())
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
    edit = name in FILE_EDIT_COMMANDS
    seconds = request_seconds(name)
    reply = client.request(
        "POST",
        PREFIX + "/chat",
        body,
        timeout=max(seconds, agent_turn_seconds()) if edit else seconds,
    )
    # A routed edit command (ADR-222 §2.5) answers as an agent turn, without a tool card.
    tools = (
        reply.get("tools", [] if edit else None) if isinstance(reply, dict) else None
    )
    if not isinstance(tools, list):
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


def cut_note(reply, chat=False):
    """What to tell a person whose answer stopped at its length limit, or "".

    Only in a ``chat`` can the next message go on with it.
    """
    if reply.get("code") != "incomplete_completion":
        return ""
    return 'Câu trả lời bị cắt; gõ "viết tiếp"' if chat else "Câu trả lời bị cắt."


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
