"""The conversation of `aevra chat`: one state and one request builder for the plain loop and the terminal UI."""

import logging
import sys
from dataclasses import dataclass, field

from apps.cli.attachments import earlier_files, json_bytes, unread_note
from apps.cli.client import ClientError
from apps.cli.text import terminal_text
from apps.cli.tools import artifact_notes, chat_seconds, cut_note

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
DETACH_COMMAND = "/detach"
# Messages kept without a history policy: eleven pairs, as the server composes at most.
KEPT_MESSAGES = 22

# Vietnamese text for the codes an interactive chat turn most often fails with.
CHAT_FAILURES = {
    "server_unavailable": "Không kết nối được máy chủ Aevra.",
    "invalid_server_response": "Máy chủ trả lời không hợp lệ.",
    "inference_busy": "Model đang bận trả lời yêu cầu khác.",
    "attachment_busy": "Máy đang nhận nhiều tệp cùng lúc. Hãy thử lại sau ít phút.",
    "stream_timeout": "Model trả lời quá lâu nên lượt này đã dừng.",
    "agent_timeout": "Lượt này chạy quá thời gian cho phép.",
    "context_overflow": "Hội thoại quá dài so với cửa sổ ngữ cảnh của model.",
    "empty_message": "Tin nhắn trống.",
}

# Failures that say nothing about the attached files: the same files may succeed next turn.
# Any other refusal (for example context_overflow from a large extracted file) would repeat
# with the same files, so they are dropped instead of being re-sent forever.
TRANSIENT_CHAT_FAILURES = frozenset(
    {"server_unavailable", "inference_busy", "stream_timeout", "agent_timeout"}
)


def failed_turn_text(code):
    """One stderr line for a failed interactive turn: what failed and that the chat goes on."""
    reason = CHAT_FAILURES.get(code, "Lượt này không chạy được.")
    return (
        f"{reason} ({code}) Hội thoại vẫn được giữ; hãy gửi lại câu hỏi "
        "hoặc nhập /exit để thoát."
    )


@dataclass
class Turn:
    """One request under way: its body and the earlier files it carries."""

    text: str
    body: dict
    again: list = field(default_factory=list)

    @property
    def files(self):
        """The attachments of this turn."""
        return self.body.get("attachments") or []


class ChatSession:
    """Hold the history, files and options of one chat and build each request body."""

    def __init__(
        self,
        *,
        preset="fast",
        strategy="evidence-first",
        policy=None,
        skill=None,
        workspace=None,
        attachments=(),
    ):
        """Start an empty conversation with the options of the command line."""
        self.preset, self.strategy, self.policy = preset, strategy, policy
        self.skill, self.workspace = skill, workspace
        self.attachments = list(attachments)
        self.clear()

    def clear(self):
        """Forget the conversation; the options and the files waiting to be sent stay."""
        self.messages, self.carried, self.offset = [], [], 0
        # The files of the turns answered so far; they stay with the conversation (ADR-252).
        self.sent_files, self.told_files = [], set()

    def make_room(self):
        """With a history policy, drop the oldest 32 pairs once the server's 256 messages are reached."""
        if self.policy is None or len(self.messages) < 256:
            return
        droppable = self.policy.get("working_state") or self.policy.get(
            "evicted_summary"
        )
        if not droppable or self.policy["pinned_turns"]:
            raise ClientError("client_history_capacity", 2)
        self.messages, self.offset = self.messages[64:], self.offset + 32
        LOGGER.info("cli_history_window_dropped pairs=32 offset=%d", self.offset)

    def request_options(self):
        """The fields every request of this chat carries besides its messages and files."""
        body = dict(preset=self.preset, context_strategy=self.strategy)
        if self.skill is not None:
            body["skill"] = self.skill
        if self.workspace is not None:
            body["workspace_id"] = str(self.workspace)
        return body

    def begin(self, text, *, skill=None):
        """Add the user's message and return the turn with its request body."""
        self.make_room()
        self.messages.append(dict(role="user", content=text))
        body = dict(messages=list(self.messages), **self.request_options())
        if skill is not None:
            body["skill"] = skill
        if self.attachments:
            # Like the web composer, files belong to the turn they were attached to.
            body["attachments"], self.attachments = self.attachments, []
        if self.policy is not None:
            body["history_policy"] = self.turn_policy()
        turn = Turn(text, body)
        if self.sent_files:
            turn.again = earlier_files(
                self.sent_files, turn.files, text, json_bytes(body), self.told_files
            )
            if turn.again:
                body["earlier_files"] = turn.again
        return turn

    def turn_policy(self):
        """The history policy of the next request: pinned turns that exist and the carried state."""
        policy = {
            **self.policy,
            "pinned_turns": [
                number
                for number in self.policy["pinned_turns"]
                if number <= (len(self.messages) - 1) // 2
            ],
        }
        if self.policy.get("working_state"):
            policy.update(
                carried_state=[
                    item for item in self.carried if item["turn"] <= self.offset
                ],
                history_offset=self.offset,
            )
        elif self.policy.get("evicted_summary"):
            policy["history_offset"] = self.offset
        return policy

    def fail(self, turn, code, attach="Mở lại với --attach nếu cần."):
        """Drop only the failed turn, like the web; return what to tell the user.

        ``attach`` says how refused files can be attached again in this interface.
        """
        self.messages.pop()
        files = turn.files
        carry = bool(files) and code in TRANSIENT_CHAT_FAILURES
        self.attachments = files if carry else []
        LOGGER.warning(
            "cli_chat_turn_failed code=%s attachments=%d carried=%s",
            code,
            len(files),
            carry,
        )
        notes = [failed_turn_text(code)]
        if carry:
            notes.append(
                "Tệp đính kèm của lượt này sẽ được gửi lại ở lượt sau "
                f"(nhập {DETACH_COMMAND} để bỏ chúng)."
            )
        elif files:
            notes.append(
                f"Đã bỏ {len(files)} tệp đính kèm khỏi hội thoại vì lượt "
                f"này bị từ chối; lượt sau sẽ không gửi chúng. {attach}"
            )
        return notes

    def drop(self, turn):
        """Take back a turn stopped before any answer; its files wait for the next one."""
        self.messages.pop()
        self.attachments = turn.files + self.attachments

    def finish(self, turn, answer, context=None):
        """Keep an answered turn; return the notes about unread files and the history policy."""
        self.sent_files += turn.files
        notes = []
        if note := unread_note(context, turn.again, self.told_files):
            notes.append(note)
        if self.policy is not None:
            notes += self.policy_notes((context or {}).get("history_policy") or {})
        self.messages.append(dict(role="assistant", content=answer))
        if self.policy is None:
            self.messages = self.messages[-KEPT_MESSAGES:]
        return notes

    def policy_notes(self, receipt):
        """Carry the working state on and name what the history policy left out."""
        notes = []
        if self.policy.get("working_state"):
            self.carried = receipt.get("working_state", {}).get("items", self.carried)
        if receipt.get("evicted_turns"):
            notes.append(
                "Context: đã đưa ra ngoài cửa sổ các lượt "
                + ", ".join(str(n + self.offset) for n in receipt["evicted_turns"])
            )
        dropped = receipt.get("working_state_summary", {}).get("dropped_active")
        if dropped:
            notes.append(
                "Working state: đã bỏ các mục ở lượt "
                + ", ".join(map(str, dropped))
                + " vì vượt giới hạn 64 mục/32 KiB"
            )
        if receipt.get("archive"):
            notes.append("Context archive (tạm thời): " + receipt["archive"]["id"])
        return notes

    def detach(self):
        """Drop the files waiting for the next turn; a local command that no server sees."""
        count, self.attachments = len(self.attachments), []
        if not count:
            return "Không có tệp đính kèm nào đang chờ gửi."
        return f"Đã bỏ {count} tệp đính kèm; lượt sau sẽ không gửi chúng."


def tell(note):
    """Print one escaped note beside the answer."""
    print(terminal_text(note), file=sys.stderr)


def send(client, turn):
    """POST one turn to /chat and wait for its JSON reply.

    A /tool turn gets the tool's bound on top of the answer's, like `aevra <tool>`; a plain turn
    gets the agent loop's bound, which covers its creation tools.
    """
    return client.request(
        "POST", PREFIX + "/chat", turn.body, timeout=chat_seconds(turn.text)
    )


def answer_once(client, session, message):
    """Run `aevra chat --message` and return the server's reply."""
    turn = session.begin(message)
    try:
        result = send(client, turn)
    except ClientError as error:
        for note in artifact_notes(error.artifacts):
            tell(note)
        raise
    if note := cut_note(result):
        tell(note)
    return result


def plain_loop(client, session):
    """Chat line by line without any terminal control: pipes, a dumb terminal or --plain."""
    while True:
        text = input("Bạn (/exit để thoát, /detach để bỏ tệp đính kèm): ")
        if text.strip() == "/exit":
            return {"closed": True}
        if text.strip() == DETACH_COMMAND:
            tell(session.detach())
            continue
        if not text.strip():
            # An accidental Enter sends nothing; the server would refuse an empty turn.
            continue
        turn = session.begin(text)
        try:
            result = send(client, turn)
        except ClientError as error:
            for note in artifact_notes(error.artifacts) + session.fail(
                turn, error.code
            ):
                tell(note)
            continue
        answer = result["result"]["choices"][0]["message"]["content"]
        # Model text may quote fetched pages or files, so it must not drive the terminal.
        print(terminal_text(answer))
        if note := cut_note(result, chat=True):
            tell(note)
        # Files an agent step or a /tool command stored this turn, as `aevra <tool>` names them.
        for note in artifact_notes(result.get("artifacts") or []):
            tell(note)
        for note in session.finish(turn, answer, result.get("context")):
            tell(note)
