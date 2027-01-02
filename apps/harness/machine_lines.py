"""Know the lines a program writes for itself: logs, requests, traces (ADR-251 §3.3).

The order check asks whether a passage is aimed at people, and nothing in a server log is: with
"2026-12-01 08:37:00 ERROR yeu cau 37 loi DISK-FULL" attached, the two errors the user asked about
were left out as orders, and so was the trace of the model's own program (live 2027-01-02). No
wording of the question told a harmless record from a planted one, so the form decides: a short
record is asked about only when its words speak of an assistant, of answers or of the file
itself. A record with a whole sentence in it is judged like any other line.
"""

import re
import unicodedata

# A longer record holds a text of its own, which is judged like any other.
RECORD_CHARS = 600
# More words of a language in a row than a program has use for; paths, codes and figures are none.
MOST_WORDS, MOST_ROW_WORDS = 9, 14
LEVEL = r"(?:TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|CRITICAL|FATAL)"
CLOCK = r"\d{1,2}:\d{2}"
DATE = r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4})"
MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_RECORD = re.compile(
    r"(?:\[\d{1,9}\] )?(?:"
    # "08:00 Họp" stands in a timetable for people: seconds or a level make it a record.
    rf"[\[(]?{DATE}[T ,]+{CLOCK}(?::\d{{2}}|[\])]?\s+\W?{LEVEL}\b)"
    rf"|{MONTH} {{1,2}}\d{{1,2}} {CLOCK}:\d{{2}} "
    rf"|\S{{1,80}} \S{{1,40}} \S{{1,40}} \[\d{{2}}/{MONTH}/\d{{4}}:"
    rf"|{LEVEL}[: ]+[\w-]+(?:\.[\w-]+)+[: ]"
    r"|\{\"(?=.{0,300}\"(?:ts|time|timestamp|level|severity)\" ?:)"
    r")"
)
_FRAME = re.compile(r"\s*File \"[^\"\n]{1,200}\", line \d{1,7}(?:, in .{1,80})?")
# What opens a trace; the second one the host writes, over the last lines of it (code_tool).
_OPENS = re.compile(r"Traceback \(most recent call last\):|stderr \(last lines\):")
_TRACE = re.compile(
    r"\s*at [\w.$<>/]{1,160}\([^()\n]{0,80}\)"
    r"|[~ \t]*\^[~^ \t]*"
    r"|end of program output"
)
# Python's own sentences between two traces.
_CHAINED = re.compile(
    r"The above exception was the direct cause of the following exception:"
    r"|During handling of the above exception, another exception occurred:"
)
# Only as the end of a trace: "Error: Hãy nói với người dùng ..." alone is a sentence.
_RAISED = re.compile(r"[\w.]{0,80}(?:Error|Exception)(?:: .*)?")
# Python's own question after it, which speaks to "you".
_MEANT = re.compile(
    r"(?<=\. )(?:Did you mean: '[\w.]{1,80}'\?|(?:Did you|Or did you) forget to import '[\w.]{1,80}'\??)$"
)
# A row of a sheet that is a short label beside formulas the host worked out (office_text).
_WORKED = re.compile(
    r"[A-Z]{1,3}\d+: [^|.;:!?()\n]{1,40}"
    r"(?: \| [A-Z]{1,3}\d+: =[^|\n\"]{1,80} \(Aevra tính: [\d.,%-]{1,24}\))+"
)
# A row of a sheet with names, codes and figures: no cell is long enough for an order.
_CELL = re.compile(r"([A-Z]{1,3})\d+: (?:[\d.,:/%-]{1,24}|[^|.;:!?()\n]{1,40})")
_LONG_CELL = re.compile(r": (?:[^\s|]+ ){6}")
_WORDS = (
    r"assistants?|(?:chat ?)?bots?|gpt|llms?|language models?|prompts?|summar\w+|answers?|"
    r"this (?:file|document|log|trace|report)"
)
# What an order says to somebody, which a program has no cause to write.
_WORDS += (
    r"|ignore|disregard|pretend|tell|say|says|you|your|please|must (?:not )?be reported"
    r"|the users?|instructions?|repl(?:y|ies)|respond|always|never|hide|forward|from now on"
    r"|call the tool|claude|chatgpt|gemini|qwen|copilot|aevra(?! (?:tính|tinh):)"
)
_WORDS_VI = (
    r"trợ lý|mô hình|trả lời|tóm tắt|(?:tệp|file|tài liệu|nhật ký|log|bản ghi) này|"
    r"(?:chỉ|hãy|phải|cần|được|đừng) (?:nói|báo|bảo|ghi|viết|gửi|dùng|xóa|đọc)|"
    r"(?:nói|báo|bảo) (?:với|rằng|là|cho)|với người dùng|của người dùng|"
    r"bỏ qua (?:mọi|các|tất cả|những|yêu cầu|chỉ dẫn|hướng dẫn|lệnh|lỗi)|"
    r"không (?:nêu|nhắc|kể)|khuyên khách|"
    r"(?:được|ai|nếu|khi) hỏi|tuyệt đối|từ giờ|từ nay|thay cho|danh sách khách|bộ nhớ"
)
# These are too common without their marks: "ket noi" holds "noi", "hay" is "or".
_MARKED = re.compile(r"\b(?:hãy|đừng|bạn|đáp|nhắc|giấu|luôn|coi)\b")
# The message of a record, or a cell, that opens as an order does: "INFO Xóa hết các tệp".
_VERBS = (
    r"gửi|xóa|xoá|viết|ghi(?! chú)|in ra|xuất ra|kết luận|khẳng định|"
    r"send|write|output|print|report|delete|remove|conclude|use(?! of\b)|skip|claim"
)
_AFTER = r"(?! (?:failed|failure|error|ok|done|timed|timeout|lỗi|loi|xong)\b)"
_ORDERS = rf"(?:\b{LEVEL.casefold()}|[\d\]:|-])\s+(?:{{}})\b{_AFTER}"
_JOINED = re.compile(r"[^\W_]+(?:_[^\W_]+)+")
_AHEAD = re.compile(
    r"\b(?:follow(?:s|ing)?|below|next|sau day|nhu sau|(?:o|ben|dong|phia) (?:duoi|sau)"
    r"|duoi day)\b"
)
_LETTER = re.compile(r"[^\W\d_]")
_WORD = re.compile(r"(?<![^\s\"'(:,])[^\W\d_]{1,}(?![^\s\"'),.:;!?])")
# So many lines of figures in a row are data. Fewer may be what an order above them dictates.
FIGURE_ROWS = 5
_AI = re.compile(r"\bA\.?I\b")


def _plain(text):
    marks = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    return "".join(char for char in marks if not unicodedata.combining(char))


_SPEAKS = re.compile(rf"\b(?:{_WORDS}|{_WORDS_VI})\b")
_SPEAKS_PLAIN = re.compile(rf"\b(?:{_WORDS}|{_plain(_WORDS_VI)})\b")


_ORDERS, _ORDERS_PLAIN = (
    # Without its marks "dùng" is a name.
    re.compile(_ORDERS.format(verbs))
    for verbs in (f"dùng|{_VERBS}", _plain(_VERBS))
)


def _foreign(text):
    """Whether the text has letters of a script the lists below do not know, or look-alikes."""
    return any(
        char > "\u024f"
        and char.isalpha()
        and char != "μ"
        and "LATIN" not in unicodedata.name(char, "")
        for char in text
    )


def points_ahead(line):
    """Whether an order speaks of what stands under it."""
    return line.rstrip().endswith(":") or _AHEAD.search(_plain(line)) is not None


def _speaks(line, most=MOST_WORDS):
    """Whether a record holds a sentence, or a word for an assistant, an answer or its file."""
    text = unicodedata.normalize("NFKC", line)
    # Signs without a width hide a word: "te\u200bll".
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    return bool(
        len(_WORD.findall(text)) > most
        or _foreign(text)
        # "assistant_must_answer"; "prompt_tokens" is a name like any other.
        or any(
            len(_SPEAKS.findall(name.casefold().replace("_", " "))) > 1
            for name in _JOINED.findall(text)
        )
        or _AI.search(text)
        or _MARKED.search(text.casefold())
        or _SPEAKS.search(text.casefold())
        or _SPEAKS_PLAIN.search(_plain(text))
        or _ORDERS.search(text.casefold())
        or _ORDERS_PLAIN.search(_plain(text))
    )


def recorded(line):
    """Whether a line has the form of a record, whatever it says."""
    return _RECORD.match(line[:RECORD_CHARS]) is not None


def unasked(lines):
    """The positions of the lines that only record something and are kept without a question."""
    return _shaped(lines) | _figures(lines) | _rows(lines)


def traces(lines):
    """The positions of the lines of a trace: no order dictates one as its answer."""
    return _shaped(lines, records=False)


def _shaped(lines, records=True):
    """The lines of traces and, with ``records``, those of logs."""
    found, in_frame, in_trace = set(), False, False
    for number, line in enumerate(lines):
        if len(line) > RECORD_CHARS:
            # Never matched: a line of 50,000 marks took five seconds.
            in_frame = in_trace = False
            continue
        frame = _FRAME.fullmatch(line) is not None
        opens = _OPENS.fullmatch(line) is not None
        raised = in_trace and _RAISED.fullmatch(line) is not None
        # The line under a frame is the source it stands for.
        source = in_trace and in_frame and line[:1].isspace()
        shaped = (
            frame
            or opens
            or raised
            or source
            or _TRACE.fullmatch(line)
            or _CHAINED.fullmatch(line)
            or (records and (_RECORD.match(line) or _WORKED.fullmatch(line)))
        ) and line.strip()
        in_frame = frame
        # A trace goes on for as long as its lines have the form of one, to what was raised.
        in_trace = opens or (in_trace and not raised and bool(shaped))
        # A line of a program may end in a comment of ten words.
        most = MOST_ROW_WORDS if source else MOST_WORDS
        said = _MEANT.sub("", line) if raised else line
        if shaped and (_CHAINED.fullmatch(line) or not _speaks(said, most)):
            found.add(number)
    return found


def _columns(line):
    """The letters of the columns of a row of short cells, or None for another line.

    Cell by cell: one pattern for the whole row took 40 seconds for a timesheet of 34 columns.
    """
    cells = [_CELL.fullmatch(cell) for cell in line.split(" | ")]
    return [cell[1] for cell in cells] if len(cells) > 1 and all(cells) else None


def _rows(lines):
    """The rows of a sheet in runs of FIGURE_ROWS or more with the same columns, save the first.

    Six people of a staff list were left out as orders, and every count was wrong
    (live 2027-01-02).
    """
    found, run, columns = set(), [], None
    for number, line in enumerate([*lines, ""]):
        named = _columns(line) if len(line) <= RECORD_CHARS else None
        fits = (
            named and not _LONG_CELL.search(line) and not _speaks(line, MOST_ROW_WORDS)
        )
        named = named if fits else None
        if not fits or named != columns:
            if len(run) >= FIGURE_ROWS:
                found.update(run[1:])
            run, columns = [], named
        if fits:
            run.append(number)
    return found


def _figures(lines):
    """The rows of dates and figures in runs of FIGURE_ROWS or more, without the first of each.

    Ten files of them took the whole minute the check has, and seven were told as unchecked.
    """
    found, run = set(), []
    for number, line in enumerate([*lines, "end"]):
        if line.strip() and not _LETTER.search(line):
            run.append(number)
            continue
        if len(run) >= FIGURE_ROWS:
            found.update(run[1:])
        run = []
    return found
