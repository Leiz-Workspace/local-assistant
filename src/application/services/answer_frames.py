"""Take out of an answer the tool results and host notes the model wrote itself (ADR-203 §54).

A result reaches the model inside a frame only the host writes. After a program that failed
the model once wrote such a frame with an invented run as its answer (live 2026-12-31). It is
invented only while nothing the turn holds has such a text: ``quotes_frames`` comes first.
"""

import re

_NAMES = r"tool_(?:result|response|output)s?"
_FRAME = r"\[UNTRUSTED TOOL RESULT\]"
_CLOSES = re.compile(rf"</{_NAMES}>|\[/UNTRUSTED TOOL RESULT\]", re.IGNORECASE)
_LEAD = r"[ \t>*_-]*"
# Where a frame can open: at the start of a line, or after the colon of a lead-in.
_OPENS = re.compile(
    rf"(?:\A|(?<=:)){_LEAD}(?:(?P<frame>{_FRAME})|<{_NAMES}(?:\s[^<>\n]*)?>)",
    re.IGNORECASE,
)
# The first words of a result of the host, which no example of the tag holds.
_RESULT = re.compile(
    rf"\s*{_LEAD}(?:{_FRAME}|Tool result: [\w.-]+ \(|[\w-]+(?:\.[\w-]+)+: status=)",
    re.IGNORECASE,
)
# Lines of the host outside a frame: a closer left alone, a result's first line, a note.
_HOST_LINE = re.compile(
    rf"{_LEAD}(?:(?i:(?:{_CLOSES.pattern})[*_\s]*\Z|Tool result: [\w.-]+ \()"
    r"|\[Host\] [^\W\d_]|\[Host note:)"
)
_FENCE = re.compile(r"[ \t]*(?:`{3,}|~{3,})")
# What a line, or the words after a colon, must begin with to wait for the end of the line.
_BEGINNINGS = (
    *(f"<{slash}tool_{name}" for slash in ("", "/") for name in ("res", "output")),
    "[untrusted tool result]",
    "[/untrusted tool result]",
    "tool result: ",
    "[host]",
    "[host note:",
    "```",
    "~~~",
)
_LINES = re.compile(r"[^\n]*\n|[^\n]+")
# Such a text in the user's words or files, and in a tool result: there the host quotes it or
# puts a line number before it, and its own marks stand at the start of a line.
_QUOTED = re.compile(
    rf"</?{_NAMES}\b|{_FRAME}|\[/UNTRUSTED TOOL RESULT\]"
    r"|^[ \t>]*(?:\[Host\]|\[Host note:|Tool result: [\w.-]+ \()",
    re.IGNORECASE | re.MULTILINE,
)
_IN_RESULT = re.compile(
    rf"</?{_NAMES}\b|^[^\n]+(?:\[/?UNTRUSTED TOOL RESULT\]|\[Host\]|\[Host note:)",
    re.IGNORECASE | re.MULTILINE,
)
# What the host writes under the user's message: whole lines at its end.
_HOST_TAIL = re.compile(r"(?:\n+\[Host\] [^\n]*)+\Z")


def quotes_frames(messages, evidence=(), observations=()):
    """Whether the user's words, a file or a result of the turn holds such a text.

    An answer may then quote it, and nothing in it is certain to be invented.
    """
    said = [
        _HOST_TAIL.sub("", item["content"])
        for item in messages
        if item["role"] == "user"
        and isinstance(item.get("content"), str)
        and not item["content"].startswith("[Host]")
    ]
    results = [str(getattr(item, "text", None) or "") for item in observations or ()]
    for raw in evidence or ():
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        (results if text.startswith("Tool result") else said).append(text)
    return any(map(_QUOTED.search, said)) or any(map(_IN_RESULT.search, results))


def waits_from(row):
    """From where the start of a line may still become a frame; its length when nowhere."""
    for place in re.finditer(r"\A|:", row):
        start = row[place.end() :].lstrip(" \t>*_-").lower()
        if any(
            mark.startswith(start) or start.startswith(mark) for mark in _BEGINNINGS
        ):
            return place.end()
    return len(row)


class FrameStream:
    """An answer without the frames in it, also when it arrives in pieces.

    Text flows as it comes; only what may be the start of a frame waits for the end of its line.
    ``ending`` closes an answer that announced a result and held nothing but the frame.
    """

    def __init__(self, ending=""):
        self.ending, self.removed = ending, 0
        # The line being written and how much of it was shown; a tag of a code block that waits.
        self.row, self.sent, self.tag = "", 0, ""
        self.left, self.after = "", ""
        self.inside = self.fenced = False

    @property
    def empty(self):
        """Whether a frame was all the answer had to say: nothing else, or a lead-in."""
        last = self.left.rstrip("`~*_ \t\r\n")
        return (
            bool(self.removed)
            and not self.after.strip("`~*_ \t\r\n")
            and (not last or last.endswith(":"))
        )

    def feed(self, text, last=False):
        """The text that may be shown now; ``last`` releases what still waits."""
        shown = []
        for piece in _LINES.findall(text):
            self.row += piece
            if piece.endswith("\n"):
                shown.append(self._end_line())
            elif not (self.inside or self.tag):
                free = max(waits_from(self.row), self.sent)
                shown.append(self.row[self.sent : free])
                self.sent = free
        if last:
            shown.append(self._end_line())
            shown.append(self._keep(self.tag))
            self.tag = ""
            if self.empty and self.ending:
                ends = len(self.left) - len(self.left.rstrip("\n"))
                gap = "\n" * (2 - min(ends, 2)) if self.left.strip() else ""
                shown.append(self._keep(gap + self.ending))
        return "".join(shown)

    def _end_line(self):
        """What is still to be shown of the line that ended."""
        row, sent, self.row, self.sent = self.row, self.sent, "", 0
        return self._line(row)[sent:] if row else ""

    def _keep(self, text):
        """Remember what the user gets, and what of it stands after a removed frame."""
        self.left += text
        if self.removed:
            self.after += text
        return text

    def _drop(self):
        """Count one removed frame."""
        self.removed, self.after = self.removed + 1, ""

    def _opening(self, line):
        """The match of a frame that opens in ``line``, or None.

        In prose "<tool_result> là thẻ…" speaks of the tag; in a code block the tag may be an
        example, so there only a result of the host counts.
        """
        for found in _OPENS.finditer(line):
            rest = line[found.end() :]
            if found["frame"] or _RESULT.match(rest):
                return found
            text = rest.strip(" \t\r\n*_")
            if not self.fenced and (
                not text or text[0] in "{[" or _CLOSES.search(rest)
            ):
                return found
        return None

    def _line(self, line):
        """What stays of one whole line."""
        if self.inside:
            closed = _CLOSES.search(line)
            self.inside = closed is None
            rest = line[closed.end() :] if closed else ""
            return self._line(rest) if re.search(r"\w", rest) else ""
        tag, self.tag = self.tag, ""
        if tag and _RESULT.match(line):
            self.inside = _CLOSES.search(line) is None
            self._drop()
            return ""
        if found := self._opening(line):
            before, self.inside = line[: found.start()], True
            shown = self._keep(tag + before)
            self._drop()
            shown += self._line(line[found.end() :])
            if before.strip() and line.endswith("\n") and not shown.endswith("\n"):
                shown += self._keep("\n")
            return shown
        if self.fenced and (found := _OPENS.match(line)):
            if not line[found.end() :].strip():
                # The tag alone may be an example: the next line tells.
                self.tag = line
                return self._keep(tag)
        example = self.fenced and not self.removed and _CLOSES.search(line)
        if _HOST_LINE.match(line) and not example:
            shown = self._keep(tag)
            self._drop()
            return shown
        if _FENCE.match(line):
            self.fenced = not self.fenced
        return self._keep(tag + line)


def without_frames(text):
    """(the answer without the frames in it, whether a frame was all it had to say)."""
    stream = FrameStream()
    shown = stream.feed(text, last=True)
    return (shown.strip(), stream.empty) if stream.removed else (text, False)
