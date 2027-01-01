"""Terminal interface of `aevra chat`: turns, stops, local commands, the stream client, logs and a real pty."""

import fcntl
import json
import logging
import os
import pty
import re
import select
import signal
import socket
import stat
import struct
import sys
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from apps.cli import logs
from apps.cli import main as cli
from apps.cli.chat import ChatSession, Turn
from apps.cli.client import ApiClient, ClientError
from apps.cli.ui import app as ui
from apps.cli.ui import jobs, view
from apps.cli.ui.theme import Theme
from apps.cli.ui.turn import TurnView

REPO = Path(__file__).resolve().parents[1]
TOKEN = "t" * 48
FILE_ID = "0587fe4b-b2a6-4cf9-930f-79c81be7021c"
HOSTILE = "\x1b]0;pwned\x07\x1b[2J"
CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
STATUS = {
    "profile": "core",
    "chat_tools": {"tools": {"calc": True, "docx": True}},
}
MODELS = {
    "active": "core",
    "models": [dict(profile="core", id="qwen-test", online=True, loaded=True)],
}
USAGE = {
    "context_size": 32768,
    "input_tokens": 3277,
    "free": 29000,
    "categories": [dict(id="messages", tokens=3277, in_request=True)],
}


def sse(*frames):
    """Server-sent events from (event, payload) pairs, closed with [DONE]."""
    text = ""
    for event, payload in frames:
        name = f"event: {event}\n" if event else ""
        text += f"{name}data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    return (text + "data: [DONE]\n\n").encode()


def delta(text):
    """One piece of an answer."""
    return None, {"choices": [{"delta": {"content": text}}]}


class Server:
    """A mock harness: each turn takes the next prepared reply."""

    def __init__(self, *turns, skills=()):
        """``turns`` are bodies of bytes, httpx responses or exceptions."""
        self.turns, self.skills = list(turns), list(skills)
        self.bodies, self.paths = [], []

    def __call__(self, request):
        """Answer one request."""
        path = request.url.path.removeprefix("/api/v1/harness")
        self.paths.append(path)
        fixed = {"/status": STATUS, "/models": MODELS, "/skills": self.skills}
        if path in fixed:
            return httpx.Response(200, json=fixed[path])
        if path == "/context/usage":
            return httpx.Response(200, json=USAGE)
        self.bodies.append(json.loads(request.content))
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        if isinstance(turn, httpx.Response):
            return turn
        return httpx.Response(200, content=turn)


class FakeTerminal:
    """Play typed bytes; a function in the script waits until it returns true."""

    def __init__(self, script, size=(100, 40)):
        """``script`` holds text to type and conditions to wait for."""
        self.script, self.screen = list(script), size
        self.out, self.resized, self.event = "", False, threading.Event()

    def size(self):
        """Columns and rows."""
        return self.screen

    def write(self, text):
        """Keep what was drawn."""
        self.out += text

    def wake(self):
        """An event of a job arrived."""
        self.event.set()

    def read(self, seconds):
        """The next input; the end of the script is the end of the input."""
        if not self.script:
            return None
        if isinstance(self.script[0], str):
            return self.script.pop(0).encode()
        if self.script[0]():
            self.script.pop(0)
        else:
            self.event.wait(0.02 if seconds is None else min(seconds, 0.02))
            self.event.clear()
        return b""

    @property
    def text(self):
        """Everything drawn, without control sequences."""
        return CONTROL.sub("", self.out)


def chat(server, *script, session=None, theme=None, size=(100, 40), attach=()):
    """Run the interface over a script; returns (app, terminal)."""
    client = ApiClient(
        "http://127.0.0.1:1", TOKEN, transport=httpx.MockTransport(server)
    )
    terminal = FakeTerminal([], size)
    app = ui.App(client, session or ChatSession(), terminal, theme or Theme(0))
    limit = time.monotonic() + 15

    def until(condition):
        """Wait for a condition about the app, but not forever."""

        def check():
            assert time.monotonic() < limit, terminal.text[-3000:]
            return condition(app)

        return check

    terminal.script = [
        step if isinstance(step, str) else until(step) for step in script
    ]
    app.run(attach)
    return app, terminal


def idle(app):
    """Nothing runs."""
    return app.job is None and app.meter is None


ANSWER = sse(("context", {"usage": {}}), delta("Xin "), delta("**chào**"), (None, {"choices": [], "usage": {"completion_tokens": 7}}))  # fmt: skip


# Turns ------------------------------------------------------------------------------------


def test_a_turn_is_streamed_kept_and_measured():
    server = Server(ANSWER, ANSWER)
    app, terminal = chat(server, "Chào bạn\r", idle, "tiếp\r", idle)
    assert "● Xin chào" in terminal.text and "7 token" in terminal.text
    assert "ngữ cảnh 10%" in terminal.text and "qwen-test" in terminal.text
    assert [m["role"] for m in server.bodies[1]["messages"]] == [
        "user",
        "assistant",
        "user",
    ]
    assert server.bodies[1]["messages"][1]["content"] == "Xin **chào**"
    assert server.bodies[0]["preset"] == "fast"
    assert set(server.paths) >= {"/chat/stream", "/context/usage"}
    assert len(app.session.messages) == 4


def test_server_and_model_text_cannot_drive_the_terminal():
    step = dict(call_id="1", tool="x" + HOSTILE)
    server = Server(
        sse(
            ("status", dict(state=HOSTILE)),
            ("tool_call", step),
            ("tool_result", dict(step, state="completed", code_run=dict(stdout=HOSTILE))),
            ("tool", dict(id="2", name="search", state="done", arguments=HOSTILE,
                          result=dict(sources=[dict(id=HOSTILE, title=HOSTILE, url=HOSTILE)]))),
            ("tool_result", dict(call_id="3", tool="y", state="failed", code=HOSTILE)),
            ("artifact", dict(id=FILE_ID, name=HOSTILE + ".docx", size=1)),
            ("memory", dict(type="saved", ops=[dict(text=HOSTILE)])),
            delta(f"{HOSTILE}\n\n```{HOSTILE}\n{HOSTILE}\n```\n\n| {HOSTILE} |\n|---|\n| a |"),
        )
    )  # fmt: skip
    _, terminal = chat(server, f"xin {HOSTILE}\r", idle, theme=Theme(24, (0, 0, 0)))
    assert "\x1b]" not in terminal.out and "\x07" not in terminal.out
    assert "\x1b[2J" not in terminal.out and "\x9b" not in terminal.out
    assert terminal.text.count("pwned") >= 8


def test_a_failed_turn_keeps_the_conversation():
    refused = httpx.Response(429, json={"detail": {"code": "inference_busy"}})
    server = Server(
        ANSWER, refused, sse(("error", dict(code="stream_timeout"))), ANSWER
    )
    app, terminal = chat(
        server, "một\r", idle, "hai\r", idle, "ba\r", idle, "bốn\r", idle
    )
    sent = [[m["content"] for m in body["messages"]] for body in server.bodies]
    assert sent[3] == ["một", "Xin **chào**", "bốn"]
    assert (
        "Model đang bận" in terminal.text and "Hội thoại vẫn được giữ" in terminal.text
    )
    assert len(app.session.messages) == 4


def test_a_broken_connection_says_how_to_start_the_server():
    server = Server(httpx.ConnectError("no"))
    _, terminal = chat(server, "một\r", idle)
    assert "Không kết nối được máy chủ Aevra" in terminal.text
    assert (
        "aevra stack switch core" in terminal.text and "Traceback" not in terminal.text
    )


def test_a_cut_answer_is_kept_with_its_note_and_an_empty_one_is_a_failure():
    cut = sse(delta("Một nửa"), ("error", dict(code="incomplete_completion")))
    empty = sse(("error", dict(code="incomplete_completion")))
    app, terminal = chat(Server(cut, empty), "dài\r", idle, "nữa\r", idle)
    assert "viết tiếp" in terminal.text
    assert [m["content"] for m in app.session.messages] == ["dài", "Một nửa"]


def test_attachments_are_carried_after_a_passing_failure_only(tmp_path):
    (tmp_path / "ghi chú.txt").write_text("số 12")
    path = tmp_path / "ghi chú.txt"
    busy = httpx.Response(429, json={"detail": {"code": "inference_busy"}})
    full = httpx.Response(413, json={"detail": {"code": "context_overflow"}})
    server = Server(busy, full, ANSWER)
    attached = lambda app: app.job is None and app.session.attachments  # noqa: E731
    app, terminal = chat(
        server, f"/attach '{path}'\r", attached, "a\r", idle, "b\r", idle, "c\r", idle
    )
    files = [
        [f["name"] for f in body.get("attachments") or []] for body in server.bodies
    ]
    assert files == [["ghi chú.txt"], ["ghi chú.txt"], []]
    assert "1 tệp đính kèm" in terminal.text and app.session.attachments == []


def test_attach_refuses_missing_and_too_many_files(tmp_path):
    for number in range(11):
        (tmp_path / f"{number}.txt").write_text("x")
    every = [tmp_path / f"{number}.txt" for number in range(11)]
    app, terminal = chat(Server(), "/attach khong-co.txt\r", idle, attach=every)
    assert "Không thấy tệp này" in terminal.text and app.session.attachments == []
    app, _ = chat(
        Server(), lambda app: app.session.attachments, "/detach\r", attach=every[:2]
    )
    assert app.session.attachments == []


def test_esc_stops_and_keeps_what_was_written():
    gate = threading.Event()

    def slow():
        yield sse(delta("Phần đầu"))[: -len(b"data: [DONE]\n\n")]
        gate.wait(10)

    server = Server(httpx.Response(200, content=slow()), ANSWER)
    writing = lambda app: app.view and app.view.answer  # noqa: E731
    app, terminal = chat(
        server, "dài\r", writing, "gõ trước\r", "\x1b", lambda app: app.job is None,
        lambda app: app.editor.value == "gõ trước", "\r", idle,
    )  # fmt: skip
    gate.set()
    assert "Đã dừng" in terminal.text
    sent = [m["content"] for m in server.bodies[1]["messages"]]
    assert sent == ["dài", "Phần đầu", "gõ trước"]


def test_a_turn_stopped_before_any_text_gives_its_files_back():
    gate = threading.Event()

    def silent():
        gate.wait(10)
        yield b""

    session = ChatSession(attachments=[dict(name="a.txt", content="x")])
    server = Server(httpx.Response(200, content=silent()))
    app, terminal = chat(
        server, "hỏi\r", lambda app: server.bodies, "\x03", idle, session=session
    )
    gate.set()
    assert session.messages == [] and [f["name"] for f in session.attachments] == [
        "a.txt"
    ]
    assert "không được giữ trong hội thoại" in terminal.text


def test_stop_closes_the_connection_of_the_stream():
    """The server must notice the stop, or it would go on writing for nobody."""
    closed, started = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"data: {}\n\n")
            self.wfile.flush()
            started.set()
            if self.connection.recv(1) == b"":
                closed.set()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = ApiClient(f"http://127.0.0.1:{server.server_port}", TOKEN)
        work = jobs.stream_turn(client, Turn("x", {"messages": []}))
        job = jobs.Job(work, lambda: None).start()
        assert started.wait(5)
        time.sleep(0.1)
        job.stop()
        assert closed.wait(5)
        job.thread.join(5)
        assert not job.thread.is_alive()
    finally:
        server.shutdown()
        server.server_close()


def test_a_connector_action_is_never_approved_here():
    step = dict(call_id="1", tool="google.send_mail")
    waiting = dict(step, state="rejected", code="approval_required",
                   approval=dict(kind="connector_action", operation_id="op-1"))  # fmt: skip
    server = Server(sse(("tool_call", step), ("tool_result", waiting), ("error", dict(code="approval_required"))))  # fmt: skip
    _, terminal = chat(server, "gửi thư\r", idle)
    assert "Cần bạn duyệt" in terminal.text and "trang web" in terminal.text
    assert set(server.paths) <= {"/status", "/models", "/skills", "/chat/stream", "/context/usage"}  # fmt: skip


def test_a_history_policy_uses_the_whole_reply_with_its_receipt():
    """Only /chat returns the receipt, so the carried state stays right."""
    items = [dict(turn=1, text="nhớ")]
    reply = dict(
        result=dict(choices=[dict(message=dict(content="Xong"))], usage={}),
        context=dict(
            history_policy=dict(working_state=dict(items=items), evicted_turns=[])
        ),
        agent_steps=[dict(index=0, tool="calc", state="completed")],
        artifacts=[dict(id=FILE_ID, name="a.md", size=3)],
    )
    policy = dict(mode="window", window=2, pinned_turns=[1], working_state=True)
    session = ChatSession(policy=policy)
    session.offset = 1
    server = Server(httpx.Response(200, json=reply), httpx.Response(200, json=reply))
    app, terminal = chat(server, "a\r", idle, "b\r", idle, session=session)
    assert "/chat/stream" not in server.paths and server.paths.count("/chat") == 2
    assert server.bodies[0]["history_policy"]["pinned_turns"] == []
    assert server.bodies[1]["history_policy"]["pinned_turns"] == [1]
    assert server.bodies[1]["history_policy"]["carried_state"] == items
    assert "● Xong" in terminal.text and "a.md" in terminal.text


def test_messages_typed_during_a_turn_wait_their_turn():
    gate = threading.Event()

    def slow():
        gate.wait(10)
        yield ANSWER

    def release(app):
        gate.set()
        return True

    server = Server(httpx.Response(200, content=slow()), ANSWER)
    _, terminal = chat(
        server, "một\r", "hai\r", lambda app: app.queue == ["hai"], "", release,
        lambda app: idle(app) and not app.queue,
    )  # fmt: skip
    assert "đang chờ" in terminal.text and len(server.bodies) == 2
    assert len(server.bodies[1]["messages"]) == 3


def test_waiting_local_commands_do_not_hold_up_the_messages_after_them():
    gate = threading.Event()

    def slow():
        gate.wait(10)
        yield ANSWER

    def release(app):
        gate.set()
        return True

    server = Server(httpx.Response(200, content=slow()), ANSWER, ANSWER)
    app, _ = chat(
        server, "một\r", lambda app: server.bodies, "/preset deep\r", "/khong-co\r", "hai\r",
        "/help\r", "ba\r", lambda app: len(app.queue) == 5, release,
        lambda app: idle(app) and len(server.bodies) == 3,
    )  # fmt: skip
    assert [b["messages"][-1]["content"] for b in server.bodies] == ["một", "hai", "ba"]
    assert server.bodies[1]["preset"] == "deep" and app.queue == []


def test_a_streamed_table_without_outer_bars_keeps_its_rows():
    shown, printed = TurnView(clock=lambda: 0), []
    for char in "Bảng giá:\n\nTên | Giá\n--- | ---\nBút | 5\nVở | 10\n\nHết.":
        shown.write(char)
        printed += shown.finished()
    shown.settle("done")
    printed += shown.finished()
    text = "\n".join("".join(t for t, _ in line) for e in printed for line in e(40))
    assert "│ Bút │ 5" in text and "│ Vở" in text and text.count("Giá") == 1


# Commands ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "/attach baocao.pdf " + "tóm tắt giúp tôi nội dung chính " * 12,
        "/attach ~khong-co-ai/x.pdf",
        "/attach {locked}/a.pdf",
        "/save ²",
        "/save 1 ~khong-co-ai/x",
        "/save 1 " + "a" * 400,
        "/save " + "9" * 5000,
    ],
)
def test_no_path_or_number_ends_the_chat(tmp_path, line, monkeypatch):
    """A name that is too long, an unknown ~user or a locked folder is answered with a sentence."""
    locked = tmp_path / "locked"
    locked.mkdir(mode=0)
    server = Server(sse(("artifact", dict(id=FILE_ID, name="a.md", size=3)), delta("x")), ANSWER)  # fmt: skip
    typed = line.format(locked=locked)
    _, terminal = chat(server, "một\r", idle, typed + "\r", idle, "hai\r", idle)
    said = "Không thấy tệp này" if "attach" in line else "Không có thư mục này"
    assert said in terminal.text and len(server.bodies[1]["messages"]) == 3
    locked.chmod(0o700)


def test_a_refused_file_names_the_command_of_this_interface():
    full = httpx.Response(413, json={"detail": {"code": "context_overflow"}})
    session = ChatSession(attachments=[dict(name="a.txt", content="x")])
    _, terminal = chat(Server(full), "a\r", idle, session=session)
    assert "/attach" in terminal.text and "--attach" not in terminal.text


def rows_of(terminal, columns, rows):
    """A small terminal emulator: the rows on the screen and where the cursor stands."""
    from apps.cli.ui.cells import char_width

    grid, x, y = [[" "] * columns for _ in range(rows)], 0, 0
    for match in re.finditer(r"\x1b\[([0-9;?]*)([A-Za-z])|(.)", terminal.out, re.S):
        number, code, char = match.groups()
        count = int(number) if (number or "").isdigit() else 1
        if code == "A":
            y = max(0, y - count)
        elif code == "C":
            x = min(columns - 1, x + count)
        elif code == "H":
            x = y = 0
        elif code in {"K", "J"}:
            grid[y][x:] = [" "] * (columns - x)
            if code == "J":
                grid[y + 1 :] = [[" "] * columns for _ in grid[y + 1 :]]
        elif char == "\r":
            x = 0
        elif char and (char == "\n" or x >= columns):
            x = 0 if char != "\n" else x
            if y == rows - 1:
                grid = [*grid[1:], [" "] * columns]
            y = min(y + 1, rows - 1)
        if char and char not in "\r\n":
            grid[y][x] = char
            x += char_width(char)
    return ["".join(row).rstrip() for row in grid], y


@pytest.mark.parametrize("size", [(80, 6), (20, 8), (80, 10), (80, 13), (80, 16)])
def test_the_typed_line_stays_visible_above_the_menu(size):
    seen = {}

    def look(app):
        seen["rows"], seen["at"] = rows_of(app.terminal, *size)
        return True

    drawn = lambda app: app.items and not app.opening  # noqa: E731
    chat(Server(), idle, "/", drawn, "\x1b[B", lambda app: app.active == 1, look, size=size)  # fmt: skip
    assert seen["rows"][seen["at"]] == "❯ /"
    assert any("/attach" in row for row in seen["rows"])


def test_a_description_with_odd_characters_leaves_no_old_rows():
    about = "Viết\u00a0báo\u200b cáo tuần theo mẫu của công ty, gửi\u00a0trước\u200b thứ Sáu, có bảng"
    skill = dict(name="bao-cao", scope="user", state="ok", description=about)
    seen = {}

    def look(app):
        seen["rows"], _ = rows_of(app.terminal, 80, 24)
        return True

    chat(Server(skills=[skill]), idle, "/bao", "\x7f", "o", lambda app: app.items, look, size=(80, 24))  # fmt: skip
    assert sum(row.startswith("❯") for row in seen["rows"]) == 1
    assert sum("/bao-cao" in row for row in seen["rows"]) == 1


class SilentServer(Server):
    """A server that takes connections and answers only when it is let go."""

    def __init__(self, *turns):
        super().__init__(*turns)
        self.gate = threading.Event()

    def __call__(self, request):
        if request.url.path.rpartition("/")[2] in {"status", "models", "skills"}:
            self.gate.wait(10)
        return super().__call__(request)


def test_a_slow_server_does_not_hold_up_the_keyboard():
    server = SilentServer(ANSWER)

    def release(app):
        server.gate.set()
        return True

    drawn = lambda app: "Đang hỏi máy chủ" in app.terminal.text  # noqa: E731
    _, terminal = chat(server, drawn, "một\r", lambda app: app.queue == ["một"], release, lambda app: server.bodies, idle)  # fmt: skip
    assert "Model sẵn sàng" in terminal.text and "● Xin chào" in terminal.text

    server = SilentServer()
    began = time.monotonic()
    app, _ = chat(
        server, drawn, "\x03", lambda app: app.quitting, "\x03", "không gửi\r"
    )
    assert not app.running and time.monotonic() - began < 3
    # Esc stops the waiting: the box says that nobody knows.
    _, terminal = chat(server, drawn, "\x1b", lambda app: not app.opening)
    server.gate.set()
    assert "Máy chủ chưa trả lời" in terminal.text and "đang chạy" not in terminal.text


def test_local_commands_never_reach_the_server():
    session = ChatSession()
    app, terminal = chat(
        Server(), "/preset deep\r", "/preset x\r", "/help\r", "/detach\r", "/khong-co\r",
        "/skill la\r", "/context\r", idle, "/status\r", idle, "/save 3\r", session=session,
    )  # fmt: skip
    assert session.preset == "deep" and session.messages == []
    for said in ("Mức trả lời: deep", "Phím tắt", "Không có lệnh /khong-co", "10% đã dùng",
                 "Chưa có skill nào", "Model sẵn sàng", "Chưa có tệp nào với số đó"):  # fmt: skip
        assert said in terminal.text


def test_a_skill_by_name_goes_with_one_message_only():
    skill = dict(name="bao-cao", scope="user", state="ok", description="x")
    server = Server(ANSWER, ANSWER, skills=[skill])
    chat(server, "/bao-cao tuần này\r", idle, "khác\r", idle)
    assert server.bodies[0]["skill"] == dict(scope="user", name="bao-cao")
    assert server.bodies[0]["messages"][-1]["content"] == "tuần này"
    assert "skill" not in server.bodies[1]


def test_a_sent_command_shows_its_name_bold_italic_without_the_slash():
    lines = view.user_entry("/docx giấy mời", [], "docx", 60)
    assert lines[1][1] == ("docx", "accent bold italic surface")
    assert "/docx" not in "".join(text for text, _ in lines[1])
    # The server still gets the command as it was typed.
    server = Server(ANSWER)
    chat(server, "/docx giấy mời\r", idle)
    assert server.bodies[0]["messages"][-1]["content"] == "/docx giấy mời"


def test_a_long_message_is_shortened_on_the_screen_only():
    text = "\n".join(f"dòng {n}" for n in range(300))
    lines = view.user_entry(text, [], None, 60)
    assert len(lines) == view.SHOWN_ROWS + 1 and "và 285 dòng nữa" in lines[-1][1][0]
    server = Server(ANSWER)
    chat(server, f"\x1b[200~{text}\x1b[201~\r", idle)
    assert server.bodies[0]["messages"][0]["content"] == text


def test_clear_starts_a_new_conversation():
    server = Server(ANSWER, ANSWER)
    chat(server, "một\r", idle, "/clear\r", "hai\r", idle)
    assert [m["content"] for m in server.bodies[1]["messages"]] == ["hai"]


def test_multi_line_input_and_quitting():
    server = Server(ANSWER)
    app, _ = chat(server, "a\x1b\rb\\\rc\r", idle, "x\x03", "\x03", lambda app: app.quitting, "\x03", "không gửi\r")  # fmt: skip
    assert server.bodies[0]["messages"][0]["content"] == "a\nb\nc"
    assert not app.running and len(server.bodies) == 1
    app, _ = chat(Server(), "\x04", "không gửi\r")
    assert not app.running


@pytest.mark.parametrize("size", [(20, 6), (50, 12), (200, 60)])
def test_every_size_draws_lines_that_fit(size):
    table = delta("| cột một | cột hai |\n|---|---|\n| " + "rất dài " * 20 + "| x |")
    _, terminal = chat(Server(sse(table)), "/", "\x1b", "\x15", "chào " * 30 + "\r", idle, "/context\r", idle, size=size)  # fmt: skip
    from apps.cli.ui.cells import width

    for line in re.split(r"\r\n|\r", terminal.text):
        assert width(line) < size[0], line


# Turn view --------------------------------------------------------------------------------


def test_finished_blocks_are_printed_once_and_in_order():
    shown = TurnView(clock=lambda: 0)
    printed = []
    text = "Một\n\n- a\n- b\n\n```py\nx = 1\n```\n\nhết"
    for char in text:
        shown.write(char)
        printed += shown.finished()
    shown.settle("done")
    printed += shown.finished()
    lines = [
        "".join(t for t, _ in line).rstrip() for entry in printed for line in entry(40)
    ]
    assert [line for line in lines if line] == [
        "● Một", "  • a", "  • b", "  ▎ py", "  ▎ x = 1", "  hết",
    ]  # fmt: skip
    assert shown.finished() == []


def test_a_step_stays_on_one_line_and_names_an_empty_search():
    shown = TurnView(clock=lambda: 0)
    found = dict(id="1", name="search", state="done", seconds=1.9, arguments="từ " * 60,
                 result=dict(sources=[]))  # fmt: skip
    shown.frame("tool", found)
    _, head, below = shown.finished()[0](60)
    assert "1,9 s" in "".join(text for text, _ in head)
    assert below[-1][0] == "Không tìm thấy trang nào"


def test_odd_frames_are_ignored():
    shown = TurnView(clock=lambda: 0)
    for event in ("status", "tool", "tool_call", "tool_result", "plan.update", "artifact",
                  "memory", "notice", "context", "context_usage", "message", "la", "frame"):  # fmt: skip
        for payload in ({}, {"choices": "x"}, {"choices": [None]}, {"step": "1"}, []):
            shown.frame(event, payload)
    shown.settle("failed")
    for entry in [*shown.finished(), *shown.closing()]:
        entry(30)


# Stream client ----------------------------------------------------------------------------


def streamed(body, status=200):
    """All events of one stream."""
    server = httpx.MockTransport(lambda request: httpx.Response(status, content=body))
    client = ApiClient("http://127.0.0.1:1", TOKEN, transport=server)
    return list(client.stream("/x", {}))


def test_stream_reads_events_across_chunks_and_bounds_them(monkeypatch):
    def pieces():
        for (
            byte
        ) in ': nhịp\n\nevent: a\ndata: {"x":\ndata: "ế"}\n\ndata: [DONE]\n\n'.encode():
            yield bytes([byte])

    assert streamed(pieces()) == [("a", '{"x":\n"ế"}'), ("message", "[DONE]")]
    with pytest.raises(ClientError, match="inference_busy"):
        streamed(b'{"detail": {"code": "inference_busy"}}', 429)
    from apps.cli import client as module

    monkeypatch.setattr(module, "RECORD_LIMIT", 50)
    with pytest.raises(ClientError, match="invalid_server_response"):
        streamed(b"data: " + b"x" * 200)
    monkeypatch.setattr(module, "RECORD_LIMIT", 10**6)
    monkeypatch.setattr(module, "STREAM_LIMIT", 50)
    with pytest.raises(ClientError, match="invalid_server_response"):
        streamed(b"data: x\n\n" * 20)


def test_error_codes_of_a_stream_are_finite():
    assert jobs.error_code(dict(code="stream_timeout")) == "stream_timeout"
    assert jobs.error_code(dict(error=dict(code="inference_busy"))) == "inference_busy"
    for code in (HOSTILE, "x" * 99, None, 5, "a b"):
        assert jobs.error_code(dict(code=code)) == "inference_unavailable"


# Logs -------------------------------------------------------------------------------------


def test_the_log_file_is_private_bounded_and_refuses_a_link(tmp_path):
    path = tmp_path / "state" / "cli.log"
    handler = logs.private_handler(path)
    logger = logging.Logger("x")
    logger.addHandler(handler)
    for _ in range(6000):
        logger.warning("code=%s", "x" * 80)
    handler.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    sizes = [item.stat().st_size for item in path.parent.iterdir()]
    assert len(sizes) == 2 and max(sizes) <= logs.LOG_BYTES
    target = tmp_path / "target"
    target.write_text("giữ")
    link = tmp_path / "cli.log"
    link.symlink_to(target)
    assert isinstance(logs.private_handler(link), logging.NullHandler)
    assert target.read_text() == "giữ"


def test_log_lines_stay_on_stderr_outside_a_terminal(monkeypatch):
    args = SimpleNamespace(verbose=False, json=False, command="status")
    assert logs.on_screen(args)
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(logs.sys, "stdout", tty)
    monkeypatch.setattr(logs.sys, "stderr", tty)
    monkeypatch.delenv(logs.VERBOSE, raising=False)
    assert not logs.on_screen(args)
    assert logs.on_screen(SimpleNamespace(verbose=True, json=False, command="status"))
    assert logs.on_screen(SimpleNamespace(verbose=False, json=False, command="serve"))
    monkeypatch.setenv(logs.VERBOSE, "1")
    assert logs.on_screen(args)


def test_logs_of_a_chat_hold_no_text_of_it(caplog):
    caplog.set_level(logging.INFO)
    secret = "câu hỏi riêng tư"
    answer = sse(delta("trả lời riêng tư"))
    chat(Server(answer, sse(("error", dict(code="stream_timeout")))), secret + "\r", idle, secret + "\r", idle)  # fmt: skip
    written = "\n".join(record.getMessage() for record in caplog.records)
    assert "cli_chat_turn_failed" in written
    assert "riêng tư" not in written and TOKEN not in written


# Choice of the interface, and a real terminal ---------------------------------------------


def test_only_a_person_at_a_capable_terminal_gets_the_interface(monkeypatch):
    chosen = lambda *argv: cli.interactive(cli.parser().parse_args([*argv]))  # noqa: E731
    assert not chosen("chat")
    tty = SimpleNamespace(isatty=lambda: True, encoding="utf-8")
    monkeypatch.setattr(cli.sys, "stdin", tty)
    monkeypatch.setattr(cli.sys, "stdout", tty)
    monkeypatch.setenv("TERM", "xterm-256color")
    assert chosen("chat")
    assert not chosen("chat", "--plain") and not chosen("chat", "--message", "x")
    assert not chosen("--json", "chat") and not chosen("status")
    monkeypatch.setenv("TERM", "dumb")
    assert not chosen("chat")


class Pty:
    """The real command in a real pseudo terminal."""

    def __init__(self, tmp_path, *argv, **environ):
        """Start `aevra` with a private token and home."""
        token = tmp_path / "token"
        token.write_text(TOKEN)
        token.chmod(0o600)
        environ = dict(
            PATH=os.environ["PATH"], HOME=str(tmp_path), TERM="xterm-256color",
            COLORTERM="truecolor", LANG="C.UTF-8", PYTHONPATH=str(REPO),
        ) | environ  # fmt: skip
        command = [sys.executable, "-m", "apps.cli.main", "--url", "http://127.0.0.1:9", "--token-file", str(token), *argv]  # fmt: skip
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 90, 0, 0))
        self.before = termios.tcgetattr(self.slave)
        self.pid = os.fork()
        if self.pid == 0:
            try:
                os.login_tty(self.slave)
                os.chdir(REPO)
                os.execve(sys.executable, command, environ)
            finally:
                os._exit(127)
        self.raw = b""

    def until(self, text, seconds=20):
        """Read until some text is on the screen, or the program ends."""
        end = time.monotonic() + seconds
        while text.encode() not in self.raw and time.monotonic() < end:
            ready, _, _ = select.select([self.master], [], [], 0.1)
            if ready:
                try:
                    self.raw += os.read(self.master, 65536)
                except OSError:
                    break
        assert text.encode() in self.raw, self.raw[-2000:]

    def exit_code(self):
        """Wait for the end."""
        end = time.monotonic() + 10
        while time.monotonic() < end:
            ready, _, _ = select.select([self.master], [], [], 0.05)
            if ready:
                self.raw += os.read(self.master, 65536)
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                return os.waitstatus_to_exitcode(status)
        os.kill(self.pid, signal.SIGKILL)
        os.waitpid(self.pid, 0)
        raise AssertionError("still running")

    def check_restored(self):
        """The mode of the terminal is the one from before; paste mode is off, the cursor visible."""
        assert termios.tcgetattr(self.slave) == self.before
        assert self.raw.rfind(b"\x1b[?2004l") > self.raw.rfind(b"\x1b[?2004h")
        assert self.raw.rfind(b"\x1b[?25h") > self.raw.rfind(b"\x1b[?25l")
        os.close(self.master)
        os.close(self.slave)


@pytest.mark.parametrize("ending", ["ctrl-d", "SIGTERM", "SIGHUP"])
def test_the_terminal_is_given_back_on_every_way_out(tmp_path, ending):
    run = Pty(tmp_path, "chat")
    run.until("/help")
    assert termios.tcgetattr(run.slave)[3] & termios.ICANON == 0
    # The help line is there before the server has been asked.
    run.until("Máy chủ chưa chạy")
    if ending == "ctrl-d":
        os.write(run.master, b"\x04")
        assert run.exit_code() == 0
    else:
        os.kill(run.pid, getattr(signal, ending))
        assert run.exit_code() != 0
    assert b"Traceback" not in run.raw and b"INFO" not in run.raw
    run.check_restored()


def test_leaving_does_not_wait_for_a_server_that_never_answers(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
        run = Pty(tmp_path, "--url", url, "chat")
        run.until("Đang hỏi máy chủ")
        began = time.monotonic()
        os.write(run.master, b"\x04")
        assert run.exit_code() == 0 and time.monotonic() - began < 2
        run.check_restored()


def test_the_terminal_is_given_back_after_a_crash(tmp_path):
    """Even an error of the interface itself leaves a usable terminal."""
    (tmp_path / "sitecustomize.py").write_text(
        "import apps.cli.ui.view as view\n"
        "def broken(*_):\n    raise RuntimeError('hỏng')\n"
        "view.help_lines = broken\n"
    )
    run = Pty(tmp_path, "chat", PYTHONPATH=f"{tmp_path}:{REPO}")
    run.until("/help")
    os.write(run.master, b"/help\r")
    assert run.exit_code() != 0
    run.check_restored()


def test_plain_mode_and_a_dumb_terminal_have_no_control_codes(tmp_path):
    run = Pty(tmp_path, "chat", TERM="dumb")
    run.until("/exit")
    os.write(run.master, b"/exit\n")
    assert run.exit_code() == 0
    assert b"\x1b" not in run.raw
    run.before and os.close(run.master)


def test_logo_on_a_terminal_without_colours_has_no_colour_codes(tmp_path):
    run = Pty(tmp_path, "logo", NO_COLOR="1")
    run.until("Aevra")
    assert run.exit_code() == 0
    assert b"\x1b[38" not in run.raw and b"\x1b[3" not in run.raw
    coloured = Pty(tmp_path, "logo")
    coloured.until("Aevra")
    assert coloured.exit_code() == 0 and b"\x1b[38;2;" in coloured.raw


def test_without_a_command_a_terminal_gets_the_chat_and_a_script_an_error(
    monkeypatch, capsys
):
    def terminals(stdin, stdout):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: stdin))
        monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout, raising=False)

    terminals(True, True)
    args = cli.parse_command(["--url", "http://127.0.0.1:7199", "--verbose"])
    assert (args.command, args.message, args.attach) == ("chat", None, [])
    assert (args.url, args.verbose) == ("http://127.0.0.1:7199", True)
    monkeypatch.setattr(sys, "argv", ["aevra"])
    assert cli.parse_command().command == "chat"
    assert cli.parse_command(["status"]).command == "status"
    for stdin, stdout, argv in (
        (False, True, []),
        (True, False, []),
        (True, True, ["--json"]),
    ):
        terminals(stdin, stdout)
        with pytest.raises(SystemExit) as stopped:
            cli.parse_command(argv)
        assert stopped.value.code == 2
        assert "required: command" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", None)
    with pytest.raises(SystemExit):
        cli.parse_command([])
