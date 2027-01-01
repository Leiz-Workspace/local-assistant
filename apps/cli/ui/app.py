"""`aevra chat` on a real terminal: one loop over the keyboard, the running turn and the screen."""

import contextlib
import logging
import time
from functools import partial
from pathlib import Path
from threading import Thread
from uuid import UUID

from apps.cli.chat import PREFIX
from apps.cli.client import ClientError
from apps.cli.tools import cut_note
from apps.cli.ui import commands, usage, view, welcome, words
from apps.cli.ui.editor import Editor
from apps.cli.ui.jobs import Job, stream_turn, whole_turn
from apps.cli.ui.keys import Decoder
from apps.cli.ui.screen import Screen
from apps.cli.ui.terminal import Terminal, Terminated
from apps.cli.ui.turn import SPIN_SECONDS, SPINNER, TurnView, note

LOGGER = logging.getLogger(__name__)
ESCAPE_SECONDS, FRAME_SECONDS, HINT_SECONDS = 0.04, 0.03, 2.5
STATE_SECONDS = 3
# A server on this machine answers within this time, and then nothing else is drawn before the box.
QUIET_SECONDS = 0.25
NO_FILE = "Không thấy tệp này. Cách dùng: /attach <đường dẫn>."
TRANSCRIPT = 1500
PROBE = [{"role": "user", "content": "…"}]


def server_state(client):
    """Ask the server for its state, models and skills; return (ServerState, skills)."""

    found = {}

    def ask(path):
        """One short read; a failure is an answer too."""
        try:
            found[path] = client.request("GET", PREFIX + path, timeout=STATE_SECONDS)
        except ClientError as error:
            found[path] = error
        except Exception as error:
            LOGGER.error("cli_server_state_failed type=%s", type(error).__name__)
            found[path] = ClientError("invalid_server_response")

    # Daemon threads: leaving the chat never waits for a server that does not answer.
    paths = ("/status", "/models", "/skills")
    threads = [Thread(target=ask, args=(path,), daemon=True) for path in paths]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    status, models, skills = (found[path] for path in paths)
    error = status.code if isinstance(status, ClientError) else None
    return (
        welcome.ServerState(client.url, status, models, error),
        skills if isinstance(skills, list) else [],
    )


class App:
    """The interactive chat. Only this thread touches the screen and the session."""

    def __init__(self, client, session, terminal, theme):
        """Prepare the screen; nothing is drawn or asked yet."""
        self.client, self.session, self.terminal = client, session, terminal
        self.screen = Screen(terminal.write, theme, *terminal.size())
        self.editor, self.decoder = Editor(), Decoder()
        self.adopt(self.silent())
        # While the server is asked for the first time: the files of the command line that wait.
        self.opening, self.first_files = False, ()
        # Entries printed so far (for a redraw) and those of the next drawing.
        self.transcript, self.fresh = [], []
        self.job = self.turn = self.view = self.meter = None
        self.label, self.began, self.done = "", 0.0, None
        self.queue, self.paths, self.files = [], {}, []
        self.items, self.active, self.closed = [], 0, None
        self.usage, self.hint, self.hint_until = None, "", 0.0
        self.quitting, self.running, self.drawn = False, True, 0.0

    # Output -------------------------------------------------------------------------------

    @property
    def cells(self):
        """The usable width: one column is kept free so that no line wraps by itself."""
        return self.screen.columns - 1

    def say(self, *entries):
        """Print entries for good."""
        self.fresh += entries

    def tell(self, text, style="muted", mark=""):
        """Print a remark of the interface on a line of its own."""
        self.say(lambda _: [[]], note(text, style, mark))

    def welcome(self):
        """Start the transcript with the box."""
        depth = self.screen.theme.depth
        self.say(welcome.welcome_entry(self.state, self.session, depth, self.screen))

    def live(self):
        """The lines under the transcript and the cursor."""
        cells, rows = self.cells, self.screen.rows
        typed, (row, cell) = view.input_lines(
            self.editor, self.commands.knows, cells, rows
        )
        waiting = [
            [
                ("  + ", "faint"),
                (view.cut(" ".join(text.split()), cells - 20), "muted"),
                ("  đang chờ", "faint"),
            ]
            for text in self.queue
        ]
        # The screen without its last row, the typed text, an empty line and two rules.
        room = max(rows - len(typed) - 4, 1)
        below = (
            view.menu_lines(self.items, self.active, cells, room)
            if self.items
            else [
                view.status_line(self.state, self.session, self.usage, self.hint, cells)
            ]
        )
        rule = [("─" * cells, "border")]
        frame = len(typed) + len(waiting) + len(below) + 4
        above = self.progress(max(rows - frame, 2))
        top = [*above, *waiting, [], rule]
        return [*top, *typed, rule, *below], (len(top) + row, cell)

    def progress(self, rows):
        """What runs now: the turn, or the spinner of a local command."""
        if self.view is not None:
            return self.view.live(self.cells, rows)
        if self.job is None:
            return []
        elapsed = time.monotonic() - self.began
        spin = SPINNER[int(elapsed / SPIN_SECONDS) % len(SPINNER)]
        return [
            [],
            [
                (f"{spin} {self.label}…", "accent"),
                (f" {int(elapsed)} s · Esc để thôi chờ", "muted"),
            ],
        ]

    def draw(self):
        """Print what is new and draw the live area."""
        if self.view is not None:
            self.fresh += self.view.finished()
        finished = [line for entry in self.fresh for line in entry(self.cells)]
        self.transcript = [*self.transcript, *self.fresh][-TRANSCRIPT:]
        self.fresh = []
        self.screen.draw(*self.live(), finished)
        self.drawn = time.monotonic()

    def redraw(self):
        """After a new size or Ctrl+L: print what fits of the transcript again."""
        while self.terminal.resized:
            # Dragging a window sends many sizes; the last one counts.
            self.terminal.resized = False
            time.sleep(0.06)
        columns, rows = self.terminal.size()
        self.screen.columns, self.screen.rows = columns, rows
        room, lines = max(rows - len(self.live()[0]), 1), []
        for entry in reversed(self.transcript):
            lines = entry(columns - 1) + lines
            if len(lines) >= room:
                break
        self.screen.restart(columns, rows, lines[-room:])

    # The loop -----------------------------------------------------------------------------

    def run(self, attach=()):
        """Serve the keyboard and the jobs until the user leaves."""
        self.opening, self.first_files = True, attach
        self.ask_server(self.opened)
        try:
            while self.running:
                if not self.opening or time.monotonic() > self.began + QUIET_SECONDS:
                    self.draw()
                self.step()
        finally:
            if self.job is not None:
                self.job.stop()
            # A closed window cannot be written to; the way out goes on.
            with contextlib.suppress(OSError):
                self.screen.leave()

    def silent(self):
        """The state of a server that has not answered."""
        return welcome.ServerState(self.client.url, error="server_silent"), []

    def opened(self, found):
        """The server answered, or nobody waits for it any more: start the transcript."""
        self.opening = False
        self.adopt(found)
        self.welcome()
        if self.first_files:
            self.attach(self.first_files)

    def step(self):
        """Wait for something to happen and handle it."""
        raw = self.terminal.read(self.patience())
        if raw is None:
            self.running = False
            return
        keys = self.decoder.feed(raw) if raw else []
        if not raw and self.decoder.waiting:
            keys = self.decoder.flush()
        for key in keys:
            self.press(key)
        self.collect()
        if self.terminal.resized:
            self.redraw()
        if self.hint and time.monotonic() >= self.hint_until:
            self.hint, self.quitting = "", False
        if self.job is not None and not keys:
            # Tokens may come faster than a screen can show them.
            time.sleep(max(0, FRAME_SECONDS - (time.monotonic() - self.drawn)))

    def patience(self):
        """How long the loop may wait for the next event."""
        if self.decoder.waiting:
            return ESCAPE_SECONDS
        if self.job is not None:
            return SPIN_SECONDS
        return max(self.hint_until - time.monotonic(), 0.01) if self.hint else None

    def collect(self):
        """Handle what the jobs posted; events of a stopped one are left out."""
        for job in (self.job, self.meter):
            while job is not None and not job.events.empty():
                sender, kind, *values = job.events.get()
                if sender is self.meter:
                    self.measured(kind, *values)
                elif sender is self.job:
                    self.happened(kind, *values)

    def happened(self, kind, *values):
        """One event of the running turn or command."""
        if kind == "frame":
            if self.view is not None:
                self.view.frame(*values)
            return
        job_done, self.job = self.done, None
        if self.turn is not None:
            code, artifacts = (None, ()) if kind == "result" else values
            self.answered(code, artifacts)
        elif kind == "result":
            job_done(values[0])
        elif self.opening:
            self.opened(self.silent())
        else:
            self.tell(words.reason(values[0]), "danger", "●")
        self.next()

    def start(self, label, work, done=None):
        """Run a local command beside the keyboard."""
        self.label, self.began, self.done = label, time.monotonic(), done
        self.job = Job(work, self.terminal.wake).start()

    def next(self):
        """Send the waiting messages up to the first one that runs; a local command may run nothing."""
        while self.queue and self.job is None and self.running:
            self.send(self.queue.pop(0))

    # Keys ---------------------------------------------------------------------------------

    def press(self, key):
        """One key, text or paste."""
        name = key.name
        if name != "ctrl-c":
            self.quitting, self.hint = False, ""
        if name == "text":
            self.editor.insert(key.text)
        elif name == "paste":
            self.editor.paste(key.text)
        elif name in ACTIONS:
            ACTIONS[name](self)
        else:
            self.editor.press(name)
        self.update_menu()

    def update_menu(self):
        """Offer the commands for what is typed now; Esc keeps it closed until the text changes."""
        text = self.editor.text
        items = [] if text == self.closed else self.commands.menu(text, self.session)
        if [item.label for item in items] != [item.label for item in self.items]:
            self.active = 0
        self.items = items
        if text != self.closed:
            self.closed = None

    def enter(self):
        """Choose the menu line, go to a new line after a backslash, or send."""
        if self.items:
            item = self.items[self.active]
            if not item.run:
                self.editor.set(item.fill)
                return
            self.editor.set(item.fill)
        elif self.editor.text[: self.editor.cursor].endswith("\\"):
            self.editor.press("backspace")
            self.editor.press("newline")
            return
        text = self.editor.submit().rstrip()
        self.closed = None
        if not text.strip():
            return
        if self.job is not None and commands.split(text)[0] not in {"exit", "quit"}:
            self.queue.append(text)
            return
        self.send(text)

    def tab(self):
        """Write the chosen menu line into the input."""
        if self.items:
            self.editor.set(self.items[self.active].fill)

    def up(self):
        """The menu line above, the row above, or an earlier message."""
        if self.items:
            self.active = (self.active - 1) % len(self.items)
        elif not self.editor.vertical(-1, self.cells - 3):
            self.editor.remember(-1)
            self.closed = self.editor.text

    def down(self):
        """The menu line below, the row below, or a later message."""
        if self.items:
            self.active = (self.active + 1) % len(self.items)
        elif not self.editor.vertical(1, self.cells - 3):
            self.editor.remember(1)
            self.closed = self.editor.text

    def escape(self):
        """Close the menu, else stop the turn."""
        if self.items:
            self.closed = self.editor.text
        else:
            self.stop()

    def interrupt(self):
        """Ctrl+C: clear the input, else stop the turn, else leave when pressed twice."""
        if self.editor.text:
            self.editor.clear()
        elif self.job is not None and not self.opening:
            self.stop()
        elif self.quitting:
            self.running = False
        else:
            self.quitting = True
            self.hint = "Nhấn Ctrl+C lần nữa để thoát"
            self.hint_until = time.monotonic() + HINT_SECONDS

    def end_of_input(self):
        """Ctrl+D: delete a character, or leave when nothing is typed."""
        if self.editor.text:
            self.editor.press("delete")
        else:
            self.running = False

    def suspend(self):
        """Ctrl+Z: back to the shell until `fg`."""
        self.screen.leave()
        self.terminal.suspend()

    # Turns --------------------------------------------------------------------------------

    def send(self, text):
        """A local command, or a turn for the server."""
        name, rest = commands.split(text)
        if name in commands.LOCAL_NAMES:
            self.say(partial(view.user_entry, text, [], name))
            getattr(self, "do_" + {"quit": "exit", "file": "attach"}.get(name, name))(
                rest
            )
            return
        skill = None
        if name is not None and name not in commands.capabilities.BY_COMMAND:
            skill = self.commands.skill(name)
            if skill is None:
                self.tell(f"Không có lệnh /{name}. Gõ / để xem các lệnh.", "warn", "●")
                return
            if not rest.strip():
                self.tell(f"Hãy gõ yêu cầu sau /{name}.", "warn", "●")
                return
        try:
            self.turn = self.session.begin(rest if skill else text, skill=skill)
        except ClientError as error:
            self.tell(words.reason(error.code), "danger", "●")
            return
        self.say(partial(view.user_entry, text, self.turn.files, name))
        self.view = TurnView(len(self.files))
        # Only the reply of /chat has the receipt of a history policy, so those turns wait for it.
        work = whole_turn if self.session.policy is not None else stream_turn
        self.job = Job(work(self.client, self.turn), self.terminal.wake).start()

    def close_turn(self, state):
        """Print the rest of the turn and return it."""
        turn, shown = self.turn, self.view
        shown.settle(state)
        self.say(*shown.finished(), *shown.closing())
        self.files += shown.artifacts
        self.turn = self.view = None
        return turn, shown

    def answered(self, code, artifacts):
        """The stream ended: keep the answer, or say why there is none."""
        for row in artifacts:
            self.view.on_artifact(row)
        has_answer = bool(self.view.answer.strip())
        if code is None and not has_answer:
            code = "empty_answer"
        cut = code == "incomplete_completion" and has_answer
        turn, shown = self.close_turn("failed" if code and not cut else "done")
        if code and not cut:
            self.say(lambda _: [[]], note(words.reason(code), "danger", "●"))
            again = "Đính kèm lại bằng /attach nếu cần."
            _, *more = self.session.fail(turn, code, again)
            if code == "server_unavailable":
                more.append(f"Khởi động máy chủ bằng lệnh {welcome.START_SERVER}.")
            more.append("Hội thoại vẫn được giữ; nhấn ↑ để lấy lại tin nhắn vừa gửi.")
            self.say(*map(note, more))
            if code == "server_unavailable":
                self.refresh_state()
            return
        if cut:
            self.say(note(cut_note({"code": code}, chat=True) + ".", "warn"))
        self.say(*map(note, self.session.finish(turn, shown.answer, shown.context)))
        self.say(lambda _: [[]], note(shown.summary(), "faint"))
        self.measure()
        if self.state.error is not None:
            self.refresh_state()

    def stop(self):
        """Stop what runs at once: an answer begun stays in the conversation."""
        if self.job is None:
            return
        if self.turn is None:
            # A local command has no connection to close: its result is thrown away when it comes.
            self.job = self.done = None
            if self.opening:
                self.opened(self.silent())
                self.restore_queue()
                return
            self.tell(
                f"Đã thôi chờ: {self.label.lower()}. Việc này có thể vẫn chạy nốt.",
                "warn",
                "●",
            )
            self.restore_queue()
            return
        whole = self.session.policy is not None
        self.job.stop()
        self.job = None
        turn, shown = self.close_turn("cancelled")
        if shown.answer.strip():
            self.session.finish(turn, shown.answer, shown.context)
            self.measure()
            text = "Đã dừng. Phần đã viết vẫn nằm trong hội thoại."
        else:
            self.session.drop(turn)
            text = "Đã dừng. Tin nhắn này không được giữ trong hội thoại."
        if whole:
            text += " Máy chủ có thể vẫn làm nốt lượt này."
        self.tell(text, "warn", "●")
        self.restore_queue()
        LOGGER.info("cli_chat_turn_stopped answer=%s", bool(shown.answer.strip()))

    def restore_queue(self):
        """What was typed ahead goes back into the input instead of being sent after a stop."""
        if self.queue:
            self.editor.set("\n".join([*self.queue, self.editor.value]).strip("\n"))
            self.queue = []

    # Context ------------------------------------------------------------------------------

    def usage_request(self):
        """Work that counts the tokens of the conversation as it would be sent now."""
        body = dict(
            messages=list(self.session.messages) or PROBE,
            **self.session.request_options(),
        )
        return lambda job: self.client.request(
            "POST", PREFIX + "/context/usage", body, timeout=30
        )

    def measure(self):
        """Count in the background for the status line."""
        self.meter = Job(self.usage_request(), self.terminal.wake).start()

    def measured(self, kind, value, *_):
        """Keep a new count; after a failure the line shows that nobody knows."""
        self.meter = None
        self.usage = value if kind == "result" and isinstance(value, dict) else None

    # Local commands -----------------------------------------------------------------------

    def do_exit(self, _):
        """/exit."""
        self.running = False

    def do_help(self, _):
        """/help."""
        self.say(view.help_lines)

    def do_clear(self, _):
        """/clear: a new conversation on a clean screen; the scrollback stays."""
        self.session.clear()
        self.usage, self.files = None, []
        self.transcript, self.fresh = [], []
        self.welcome()
        self.screen.restart(self.screen.columns, self.screen.rows, [])

    def do_preset(self, rest):
        """/preset <name>."""
        value = rest.strip()
        if value not in words.PRESETS:
            self.tell("Các mức: " + ", ".join(words.PRESETS) + ".", "warn", "●")
            return
        self.session.preset = value
        self.tell(f"Mức trả lời: {value}. {words.PRESETS[value]}.")

    def do_skill(self, rest):
        """/skill <name> or /skill off."""
        value = rest.strip()
        if value == "off":
            self.session.skill = None
            self.tell("Không dùng skill nữa.")
        elif skill := self.commands.skill(value):
            self.session.skill = skill
            self.tell(
                f"Mọi tin nhắn từ bây giờ dùng skill {value}. Tắt bằng /skill off."
            )
        elif not self.commands.skills:
            self.tell(
                "Chưa có skill nào. Tạo bằng lệnh aevra skills new <tên>.", "warn", "●"
            )
        else:
            self.tell(f"Không có skill {value}. Gõ /skill rồi chọn.", "warn", "●")

    def do_detach(self, _):
        """/detach."""
        self.tell(self.session.detach())

    def do_attach(self, rest):
        """/attach <path>; quotes and "\\ " around a dropped file name are taken away."""
        typed = rest.strip()
        if len(typed) > 1 and typed[0] == typed[-1] and typed[0] in "'\"":
            typed = typed[1:-1]
        try:
            path = Path(typed).expanduser()
            if typed and not path.exists() and "\\ " in typed:
                path = Path(typed.replace("\\ ", " ")).expanduser()
            found = bool(typed) and path.is_file()
        except (OSError, RuntimeError, ValueError):
            # Too long for a name, an unknown ~user or a folder that may not be read.
            found = False
        if found:
            self.attach([path])
        else:
            self.tell(NO_FILE, "warn", "●")

    def attach(self, paths):
        """Read files for the next message, all of them within the limits of one message."""
        from apps.cli.attachments import (
            MAX_ATTACHMENTS,
            collect,
            evidence_bytes,
            fit_together,
            MAX_ATTACHMENTS_TOTAL,
        )

        waiting = self.session.attachments
        if len(waiting) + len(paths) > MAX_ATTACHMENTS:
            self.tell(words.reason("too_many_attachments"), "warn", "●")
            return

        def work(_):
            """Read, upload where the server must read, and shorten when they are too long together."""
            notes = []
            try:
                items = collect(self.client, paths, notify=notes.append)
            except (OSError, ValueError):
                raise ClientError("file_read_failed") from None
            self.paths.update({item["name"]: path for item, path in zip(items, paths)})
            every = [*waiting, *items]
            size = sum(evidence_bytes(i["name"], i["content"]) for i in every)
            if size > MAX_ATTACHMENTS_TOTAL:
                known = [self.paths.get(i["name"], Path(i["name"])) for i in every]
                fit_together(self.client, known, every, None, notes.append)
            return every, items, notes

        def done(result):
            """Show what will go with the next message."""
            every, items, notes = result
            self.session.attachments = every
            names = ", ".join(item["name"] for item in items)
            self.tell(f"Đã đính kèm {names}; gửi cùng tin nhắn tới.", "ok", "▪")
            self.say(*map(note, notes))

        self.start("Đang đọc tệp", work, done)

    def do_save(self, rest):
        """/save [number] [folder]: download a file this chat made, never over another one."""
        number, _, folder = rest.strip().partition(" ")
        if not number.isdecimal() or len(number) > 9:
            number, folder = "", rest.strip()
        index = int(number) if number else len(self.files)
        if not 1 <= index <= len(self.files):
            self.tell("Chưa có tệp nào với số đó trong hội thoại này.", "warn", "●")
            return
        try:
            target = Path(folder.strip() or ".").expanduser()
            usable = target.is_dir()
        except (OSError, RuntimeError, ValueError):
            usable = False
        if not usable:
            self.tell("Không có thư mục này.", "warn", "●")
            return
        row = self.files[index - 1]

        def work(_):
            """Fetch and check one file."""
            from apps.cli.assets import download_artifact

            try:
                return download_artifact(
                    self.client, UUID(str(row["id"])), target, exact=False
                )
            except (OSError, ValueError):
                raise ClientError("output_dir_missing") from None

        self.start(
            "Đang tải tệp",
            work,
            lambda saved: self.tell(f"Đã lưu: {saved['output']}", "ok", "▪"),
        )

    def do_context(self, _):
        """/context: measure now and show the bars."""

        def done(value):
            """Print the panel and refresh the status line."""
            if not isinstance(value, dict):
                self.tell(words.reason("invalid_server_response"), "danger", "●")
                return
            self.usage = value
            model, preset = self.state.model_name, self.session.preset
            self.say(partial(usage.context_lines, value, model, preset))

        self.start("Đang đo ngữ cảnh", self.usage_request(), done)

    def do_status(self, _):
        """/status: ask the server again."""

        def done(found):
            """Print the state and take over the tools and skills."""
            self.adopt(found)
            lines = welcome.status_lines(self.state, self.session, self.cells - 4)
            lines.append([("Model: ", "muted"), (self.state.model_name, "")])
            lines.append([("Mức trả lời: ", "muted"), (self.session.preset, "")])
            tools = ", ".join(self.commands.tools) if self.state.status else "—"
            lines.append([("Công cụ: ", "muted"), (tools, "")])
            self.say(
                lambda cells: [
                    [],
                    *(
                        [("  ", ""), *row]
                        for line in lines
                        for row in view.wrap(line, cells - 2)
                    ),
                ]
            )

        self.ask_server(done)

    def adopt(self, found):
        """Use a new state of the server."""
        self.state, skills = found
        self.commands = commands.Commands(self.state.status, skills)

    def refresh_state(self):
        """The server went away or came back: bring the status line up to date."""
        if self.job is None:
            self.ask_server(self.adopt)

    def ask_server(self, done):
        """Ask for the state beside the keyboard."""
        self.start("Đang hỏi máy chủ", lambda _: server_state(self.client), done)


ACTIONS = {
    "enter": App.enter,
    "tab": App.tab,
    "up": App.up,
    "down": App.down,
    "esc": App.escape,
    "ctrl-c": App.interrupt,
    "ctrl-d": App.end_of_input,
    "ctrl-l": App.redraw,
    "ctrl-z": App.suspend,
}


def run_chat(client, session, attach=()):
    """Run the interface; the terminal is given back on every way out."""
    with Terminal() as terminal:
        try:
            App(client, session, terminal, terminal.theme()).run(attach)
        except Terminated:
            LOGGER.info("cli_chat_terminated")
            raise KeyboardInterrupt from None
