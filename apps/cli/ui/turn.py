"""One turn on the screen: tool steps, the streamed answer, new files and how it ended.

A finished part becomes an entry, a function from a width to styled lines, which is printed once;
only the unfinished part is drawn again while the turn runs.
"""

import time
from functools import partial

from apps.cli.assets import human_size
from apps.cli.ui import markdown, words
from apps.cli.ui.cells import cut, visible, wrap

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPIN_SECONDS = 0.1
MAX_SOURCES, MAX_OUTPUT_LINES = 6, 5
SETTLED = {"done", "completed", "failed", "rejected", "cancelled"}
HISTORY_LEFT_OUT = (
    "Lượt này không đủ chỗ cho cả hội thoại nên các cặp hỏi đáp cũ nhất không được đọc; "
    "chúng vẫn còn trong hội thoại."
)


def one_line(value, limit=200):
    """Foreign text on one line, escaped and bounded."""
    text = " ".join(visible(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def hanging(lead, rest, spans, cells):
    """Wrapped text whose first line starts with ``lead`` and the others with ``rest``."""
    size = sum(len(text) for text, _ in lead)
    lines = wrap(spans, cells - size)
    return [[*lead, *lines[0]], *([(rest, ""), *line] for line in lines[1:])]


def note(text, style="muted", mark="", cells=0):
    """An entry or its lines: a remark of the interface itself under an answer."""
    if not cells:
        return lambda width: note(text, style, mark, width)
    lead = [(f"{mark} " if mark else "  ", style)]
    return hanging(lead, "  ", [(visible(text), style)], cells)


def blank(_):
    """An empty line."""
    return [[]]


def answer_block(block, first, cells):
    """One block of the answer, indented; the first line of an answer carries a bullet."""
    lines = markdown.render(block, cells - 2)
    lines = [[("  ", ""), *line] for line in lines]
    if first and lines:
        lines[0] = [("● ", "accent"), *lines[0][1:]]
    return [[], *lines] if block.gap or first else lines


def arguments_of(text):
    """The text after a /command as shown beside its step."""
    return one_line(text, 120) if isinstance(text, str) else ""


def tool_details(name, record):
    """What an explicit /tool found, from its ``event: tool`` frame."""
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    details = []
    if name == "calc" and "value" in result:
        details.append([("= ", "muted"), (one_line(result["value"]), "bold")])
    elif name == "time" and result.get("iso"):
        day, _, hour = one_line(result["iso"]).partition("T")
        details.append(
            [
                (f"{hour[:5]}, {one_line(result.get('weekday') or '')} {day}", ""),
                (f" · {one_line(result.get('time_zone') or '')}", "muted"),
            ]
        )
    if result.get("unit") and result.get("name"):
        details.append(
            [
                (f"{one_line(result['name'])}: ", ""),
                (
                    f"{one_line(result['unit'])} {result.get('first')}–{result.get('last')}"
                    f" / {result.get('total')}",
                    "muted",
                ),
            ]
        )
    if result.get("final_url"):
        details.append(
            [
                (one_line(result.get("title") or "") + " ", ""),
                (one_line(result["final_url"]), "link underline"),
            ]
        )
    if name == "search" and result.get("sources") == []:
        details.append([("Không tìm thấy trang nào", "muted")])
    return details + sources_of(result.get("sources"))


def sources_of(rows):
    """The numbered sources of a search."""
    rows = (
        [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    )
    details = []
    for row in rows[:MAX_SOURCES]:
        title = row.get("title") or row.get("name") or row.get("file_id") or ""
        line = [(f"[{one_line(row.get('id'))}] ", "accent"), (one_line(title, 70), "")]
        if row.get("url"):
            line.append((" " + one_line(row["url"], 90), "muted"))
        details.append(line)
    if len(rows) > MAX_SOURCES:
        details.append([(f"và {len(rows) - MAX_SOURCES} nguồn nữa", "muted")])
    return details


def program_details(run):
    """What a program of the model printed, from the ``code_run`` of its step."""
    if not isinstance(run, dict):
        return []
    lines = str(run.get("stdout") or "").strip("\n").split("\n")
    lines = [line for line in lines if line.strip()]
    details = [[(one_line(line), "muted")] for line in lines[:MAX_OUTPUT_LINES]]
    if len(lines) > MAX_OUTPUT_LINES:
        details.append([(f"và {len(lines) - MAX_OUTPUT_LINES} dòng nữa", "muted")])
    return details


class Step:
    """One tool run, explicit or chosen by the model."""

    def __init__(self, name, argument=""):
        """A step starts running."""
        self.name, self.argument = name, argument
        self.state, self.code, self.seconds = "running", None, None
        self.details, self.truncated, self.approval = [], False, None

    @property
    def settled(self):
        """Whether the step has ended."""
        return self.state in SETTLED

    def settle(self, record, details):
        """Take over the result frame."""
        self.state = record.get("state")
        self.code = record.get("code") if isinstance(record.get("code"), str) else None
        self.truncated = record.get("truncated") is True
        if isinstance(record.get("seconds"), (int, float)):
            self.seconds = record["seconds"]
        approval = record.get("approval")
        if isinstance(approval, dict):
            self.approval = approval.get("kind")
        self.details = details

    def outcome(self):
        """The lines under a settled step."""
        if self.approval == "connector_action":
            return [[("Cần bạn duyệt. ", "warn bold"), (words.NO_APPROVAL, "")]]
        if self.approval == "memory_proposal":
            return [[("Đề xuất ghi nhớ; duyệt ở mục Bộ nhớ trên trang web.", "warn")]]
        if self.state == "cancelled":
            return [[("Đã dừng", "muted")]]
        if self.state in {"failed", "rejected"}:
            return [[(words.reason(self.code or "tool_failed"), "danger")]]
        details = list(self.details)
        if self.truncated:
            details.append([("Chỉ đọc được một phần kết quả", "muted")])
        return details

    def lines(self, cells, spin=""):
        """The step as a bullet, its name and argument, and what came out of it."""
        good = self.state in {"done", "completed"}
        bad = self.state in {"failed", "rejected"} and not self.approval
        style = (
            "ok" if good else "danger" if bad else "warn" if self.approval else "muted"
        )
        bullet = ("● ", style) if self.settled else (f"{spin or '●'} ", "accent")
        title = [(words.tool_title(self.name), "bold")]
        slow = self.seconds is not None and self.seconds >= 0.95
        took = f" · {words.seconds(self.seconds)}" if slow else ""
        if self.argument:
            room = cells - 5 - len(title[0][0]) - len(took)
            title.append(("  " + cut(self.argument, max(room, 8)), "muted"))
        if took:
            title.append((took, "muted"))
        lines = hanging([bullet], "  ", title, cells)
        for number, detail in enumerate(self.outcome() if self.settled else []):
            lead = "  └ " if number == 0 else "    "
            lines += hanging([(lead, "faint")], "    ", detail, cells)
        return [[], *lines]


def file_entry(number, row, cells):
    """A new file: its number for /save, its name, size and id."""
    name, size = (
        one_line(row.get("name")),
        human_size(row.get("size")).replace(".", ","),
    )
    head = [("▪ ", "accent"), (name, "bold"), (f"  {size}", "muted")]
    lines = hanging([("  ", "")], "    ", head, cells)
    how = [
        (f"/save {number}", "accent"),
        (" để tải về thư mục này · id ", "muted"),
        (one_line(row.get("id")), "muted"),
    ]
    return lines + hanging([("    ", "")], "    ", how, cells)


class TurnView:
    """Follow the frames of one turn."""

    def __init__(self, files=0, clock=time.monotonic):
        """``files`` is how many files earlier turns made, for the numbers of /save."""
        self.clock, self.started = clock, clock()
        self.status, self.steps = "Đang xử lý", {}
        self.shown_steps, self.answer, self.blocks = 0, "", []
        # Blocks that cannot change any more, whatever the model writes next.
        self.final_blocks = 0
        self.shown_blocks, self.artifacts, self.files = 0, [], files
        self.parsed = True
        self.usage, self.context, self.notices = None, {}, []
        self.done = False

    def frame(self, event, payload):
        """Take one server-sent event of /chat/stream."""
        handler = getattr(self, "on_" + event.replace(".", "_"), None)
        if handler is not None and isinstance(payload, dict):
            handler(payload)

    def on_status(self, payload):
        """Waiting, reading or thinking."""
        self.status = words.waiting(payload) or "Đang xử lý"
        if payload.get("state") == "thought" and payload.get("used") is False:
            self.notices.append("Bước suy nghĩ không dùng được nên Aevra trả lời ngay.")

    def on_tool(self, payload):
        """An explicit /tool started or ended."""
        key = f"tool:{payload.get('id')}"
        name = str(payload.get("name"))
        step = self.steps.setdefault(
            key, Step(name, arguments_of(payload.get("arguments")))
        )
        if payload.get("state") in SETTLED:
            step.settle(payload, tool_details(name, payload))
        self.status = "Đang xử lý"

    def on_tool_call(self, payload):
        """The model chose a tool."""
        key = f"{payload.get('call_id')}:{payload.get('tool')}"
        self.steps[key] = Step(str(payload.get("tool")))

    def on_tool_result(self, payload):
        """A tool of the model ended."""
        key = f"{payload.get('call_id')}:{payload.get('tool')}"
        step = self.steps.setdefault(key, Step(str(payload.get("tool"))))
        step.settle(payload, program_details(payload.get("code_run")))
        self.status = "Đang xử lý"

    def on_plan_update(self, payload):
        """Progress of a planned run; a turn without a plan has no real total."""
        step, total = payload.get("step"), payload.get("total")
        if payload.get("state") == "running" and type(step) is int and step > 0:
            planned = isinstance(payload.get("run_id"), str) and type(total) is int
            self.status = f"Đang làm bước {step}" + (f"/{total}" if planned else "")

    def on_artifact(self, payload):
        """A tool stored a file."""
        if payload.get("id") not in {row.get("id") for row in self.artifacts}:
            self.artifacts.append(payload)

    def on_memory(self, payload):
        """Aevra saved or proposed something about the user."""
        said = [
            one_line(op.get("text"))
            for op in payload.get("ops") or []
            if isinstance(op, dict) and op.get("text")
        ]
        what = f": {'; '.join(said)}" if said else ""
        if payload.get("type") == "saved":
            self.notices.append(f"Đã ghi nhớ{what}")
        elif payload.get("type") == "proposed":
            self.notices.append(
                f"Đề xuất ghi nhớ{what}. Duyệt ở mục Bộ nhớ trên trang web."
            )

    def on_notice(self, payload):
        """A note of the host; its other texts arrive inside the answer."""
        if payload.get("code") == "history_left_out":
            self.notices.append(HISTORY_LEFT_OUT)

    def on_context(self, payload):
        """The numbers of the request, and the earlier files it did not read."""
        self.context = {**self.context, **payload}
        self.status = "Đang xử lý"

    def on_context_usage(self, payload):
        """Token counts that came after the answer."""
        self.context["usage"] = payload

    def on_message(self, payload):
        """A piece of the answer, or the token counts at its end."""
        if isinstance(payload.get("usage"), dict):
            self.usage = payload["usage"]
        choices = payload.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else {}
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if not isinstance(delta, dict):
            return
        if isinstance(delta.get("content"), str) and delta["content"]:
            self.write(delta["content"])
        elif delta.get("reasoning_content"):
            self.status = "Đang suy nghĩ"

    def write(self, text):
        """Add answer text; it is parsed once for each drawing, not for each token."""
        self.answer, self.parsed = self.answer + text, False
        self.status = "Đang trả lời"

    def settle(self, state):
        """The stream ended: no step runs any more and every block is final."""
        for step in self.steps.values():
            if not step.settled:
                step.state, step.code = state, None
        self.done = True

    def refresh(self):
        """Parse the answer when it has grown."""
        if not self.parsed:
            self.blocks, self.final_blocks = markdown.parse_growing(self.answer)
            self.parsed = True

    def finished(self):
        """The entries that are final and not yet printed."""
        self.refresh()
        entries, steps = [], list(self.steps.values())
        while self.shown_steps < len(steps) and steps[self.shown_steps].settled:
            entries.append(steps[self.shown_steps].lines)
            self.shown_steps += 1
        if self.shown_steps == len(steps):
            # An answer starts after the steps before it.
            final = len(self.blocks) if self.done else self.final_blocks
            for number in range(self.shown_blocks, max(final, self.shown_blocks)):
                entries.append(partial(answer_block, self.blocks[number], number == 0))
                self.shown_blocks = number + 1
        return entries

    def closing(self):
        """The entries after the answer: new files, notes, time and tokens."""
        entries = []
        if self.artifacts:
            entries.append(blank)
        for number, row in enumerate(self.artifacts, self.files + 1):
            entries.append(partial(file_entry, number, row))
        entries += [note(text) for text in self.notices]
        return entries

    def summary(self):
        """How long the turn took and how many tokens its answer has."""
        parts = [words.seconds(self.clock() - self.started)]
        count = (self.usage or {}).get("completion_tokens")
        if type(count) is int:
            parts.append(f"{words.tokens(count)} token")
        return " · ".join(parts)

    def live(self, cells, rows):
        """The unfinished part: running steps, the block being written and the spinner."""
        self.refresh()
        elapsed = self.clock() - self.started
        spin = SPINNER[int(elapsed / SPIN_SECONDS) % len(SPINNER)]
        lines = []
        for step in list(self.steps.values())[self.shown_steps :]:
            lines += step.lines(cells, spin)
        if self.shown_steps == len(self.steps):
            for number in range(self.shown_blocks, len(self.blocks)):
                lines += answer_block(self.blocks[number], number == 0, cells)
        wait = [
            (f"{spin} ", "accent"),
            (self.status + "…", "accent"),
            (f" {int(elapsed)} s · Esc để dừng", "muted"),
        ]
        return [*lines[-max(rows - 2, 1) :], [], wait]
