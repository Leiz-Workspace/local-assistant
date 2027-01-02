"""Decide whether the user's own message needs code.run (ADR-209 §7.3).

The check only narrows the catalog: code.run is offered beyond the measured cap on turns
where this returns True and the runner is ready; the model still decides. Plain arithmetic
keeps the measured calc path (ADR-215), so a message that is only an expression is False.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from uuid import UUID

from src.application.services.arithmetic_intent import arithmetic_expression
from src.application.services.file_storage_policy import PLAIN_TEXT_SUFFIXES

# Explicit request to run a program: "chạy code", "run this Python", "dùng pandas".
RUN_VERB = r"chạy|run|execute|thực thi"
RUN_OBJECT = r"python|code|mã|script|đoạn mã|đoạn code"
USE_VERB = r"dùng|bằng|sử dụng|use|using"
LIBRARY = r"python|pandas|numpy|sympy|matplotlib|scipy"
FILLER = (
    r"(?:(?:một|1|a|an|the|this|đoạn|cái|thử|bằng|bản|small|short|quick|ngắn)\s+){0,3}"
)
EXPLICIT_RUN = re.compile(
    rf"(?<!\w)(?:{RUN_VERB})\s+{FILLER}(?:{RUN_OBJECT})(?!\w)"
    rf"|(?<!\w)(?:{USE_VERB})\s+{FILLER}(?:{LIBRARY})(?!\w)"
)

# Computation that one calc expression cannot express.
STATISTICS = (
    r"trung vị|độ lệch chuẩn|phương sai|hồi quy|tương quan|phân phối|phân vị|tứ phân vị"
    r"|median|standard deviation|std\.? ?dev|variance|regression|correlation|percentiles?"
    r"|quartiles?|z-?scores?"
)
ALGEBRA = (
    r"giải (?:hệ )?phương trình|hệ phương trình|phương trình|đạo hàm|tích phân|ma trận"
    r"|định thức|trị riêng|solve (?:the |this |these |a )?(?:equations?|system)"
    r"|equations?|derivatives?|differentiate|integrals?|integrate|matrix|matrices"
    r"|determinant|eigen\w*"
)
# One given number is enough here: "primes below 200", "the 90th Fibonacci number".
SEQUENCES = (
    r"số nguyên tố|fibonacci|giai thừa|prime (?:numbers?|factors?|factori[sz]ation)|primes"
    r"|factorials?"
)
# These need at least two given numbers: "5 of 30", "gcd of 462 and 1071".
COMBINATORICS = (
    r"tổ hợp|chỉnh hợp|hoán vị|ước chung|bội chung|permutations?|combinations?"
    r"|gcd|lcm|greatest common divisor|least common multiple"
)
SIMULATION = r"mô phỏng|simulat(?:e|es|ion|ions)|monte carlo"
SCHEDULE = r"lịch trả nợ|bảng (?:trả nợ|khấu hao)|khấu hao|amorti[sz]ation"
COMPOUND = r"lãi kép|compound interest"
PERIODIC = (
    r"theo (?:từng )?(?:kỳ|tháng|quý|năm)|từng (?:kỳ|tháng|quý|năm)|bảng|table|schedule"
    r"|each (?:month|year|period)|per (?:month|year|period)|monthly|yearly|by (?:month|year)"
)
LIST_WORK = (
    r"sắp xếp|lọc|tần suất|đếm số lần|gom nhóm|nhóm theo|loại trùng|sort|filter"
    r"|frequenc(?:y|ies)|group by|count (?:the )?occurrences|histogram|deduplicate"
)
# A request verb that asks for a result rather than an explanation.
DO_VERB = (
    r"tính|giải|tìm|liệt kê|đếm|kiểm tra|xác định|lập|cho (?:tôi|mình|em) biết|in ra"
    r"|calculate|compute|solve|find|list|count|check|determine|work out|generate|print"
    r"|give me|what are the|what is the"
)
# A request verb that builds a schedule or table rather than asking about one: "lập lịch trả
# nợ", "make an amortization schedule", "show compound interest ... as a table".
TABLE_VERB = (
    rf"{DO_VERB}|tạo|làm|xuất|đưa ra|make|create|build|show|draw up|prepare|produce"
)
# A question that asks for a value from data: "bao nhiêu", "how much", "which month".
DATA_ASK = rf"{DO_VERB}|bao nhiêu|how much|how many"
# Extremes and differences read off a data file.
EXTREMA = (
    r"cao nhất|thấp nhất|lớn nhất|nhỏ nhất|nhiều nhất|ít nhất|chênh lệch|highest|lowest"
    r"|largest|smallest|maximum|minimum|max|min"
)
# A question about what something means, answered from knowledge even with data attached.
MEANING = (
    r"là gì|nghĩa là|định nghĩa|ý nghĩa|là sao|what does|define|definition|meaning of"
)
# Analysis of an attached data file.
ANALYSIS = (
    r"phân tích|thống kê|tổng hợp|tính|vẽ biểu đồ|biểu đồ|lọc|sắp xếp|xử lý|làm sạch"
    r"|trung bình|tổng|đếm|analy[sz]e|analysis|summari[sz]e|aggregate|plot|chart|graph"
    r"|clean|compute|calculate|average|sum|total|count|statistics"
)
CHART = (
    r"(?:vẽ|tạo|làm|xuất|plot|draw|make|create|render)\s+(?:\S+\s+){0,3}?"
    r"(?:biểu đồ|đồ thị|chart|graph|plot)"
    # The same request typed without diacritics.
    r"|(?:ve|tao|lam|xuat)\s+(?:\S+\s+){0,3}?(?:bieu do|do thi)"
)
# A diagram that is written as text or markup, not a chart of figures a program draws.
TEXT_DIAGRAM = (
    r"(?:biểu đồ|bieu do) (?:tư duy|tu duy|luồng|use case)|ký tự|ascii|mermaid|plantuml"
    r"|flow ?chart|mind ?map|chart of accounts"
)
# Questions about code or definitions are answered from knowledge.
CODE_TOPIC = (
    r"python|javascript|typescript|java|c\+\+|golang|rust|code|mã nguồn|đoạn mã|lập trình"
    r"|programming|script|thuật toán|algorithm|hàm|function|pandas|numpy|sympy|matplotlib"
)
CODE_QUESTION = (
    r"là gì|là ngôn ngữ|giải thích|lỗi gì|bị lỗi|sửa lỗi|tại sao|vì sao|viết|review|refactor"
    r"|what is|what's|what are|explain|error|bug|fix|debug|why|write|how does"
)
DEFINITION = (
    r"là gì|nghĩa là|định nghĩa|khác gì|khác nhau|giải thích|ý nghĩa|là sao"
    r"|what is an?\b|what are\b|what does|define|definition|meaning of|difference between"
    r"|explain"
)
HOW_TO = (
    r"làm sao|làm thế nào|như thế nào|bằng cách nào|cách (?:để |nào )?(?:tính|giải|làm|tìm)"
    r"|hướng dẫn|how (?:do|can|could|should|would|to)|how's"
)
NUMBER = re.compile(r"(?<![\w.])[-−]?\d+(?:[.,]\d+)*")
DIGITS = re.compile(r"\d+")
# Evidence of a written equation, expression or matrix: "=", "^", "x^2", "2x + 3y", "[[1, 2]]",
# "sin(x)". A keyword such as "matrix" or "equations" alone ("The Matrix") is not enough.
MATH_EXPRESSION = re.compile(
    r"[=^²³√∫]|\*\*|\[\s*[\[\d(−-]|\(\s*[a-z]\s*\)"
    r"|(?<!\w)[a-z]\s*[-+*/]\s*[\w(]|[\d)]\s*[-+*/]\s*[a-z](?!\w)|\d[a-z](?!\w)"
)


def _words(pattern):
    """Compile a word-bounded alternation (Unicode letters count as word characters)."""
    return re.compile(rf"(?<!\w)(?:{pattern})(?!\w)")


_STATISTICS = _words(STATISTICS)
_ALGEBRA = _words(ALGEBRA)
_SEQUENCES = _words(SEQUENCES)
_COMBINATORICS = _words(COMBINATORICS)
_SIMULATION = _words(SIMULATION)
_SCHEDULE = _words(SCHEDULE)
_COMPOUND = _words(COMPOUND)
_PERIODIC = _words(PERIODIC)
_LIST_WORK = _words(LIST_WORK)
_DO_VERB = _words(DO_VERB)
_TABLE_VERB = _words(TABLE_VERB)
_DATA_ASK = _words(DATA_ASK)
_EXTREMA = _words(EXTREMA)
_MEANING = _words(MEANING)
_ANALYSIS = _words(ANALYSIS)
_CHART = _words(CHART)
_TEXT_DIAGRAM = _words(TEXT_DIAGRAM)
_CODE_TOPIC = _words(CODE_TOPIC)
_CODE_QUESTION = _words(CODE_QUESTION)
_DEFINITION = _words(DEFINITION)
_HOW_TO = _words(HOW_TO)
MAX_CHARS = 20000


def _normalize(text):
    """NFC, lower case, single spaces, straight quotes."""
    text = unicodedata.normalize("NFC", text[:MAX_CHARS]).lower()
    text = text.replace("’", "'").replace("‘", "'")
    return " ".join(text.split())


def numbers(text):
    """Count the numbers written in the text."""
    return len(NUMBER.findall(text))


def explicit_run(text):
    """True when the message asks to run a program or names a library to use."""
    if not isinstance(text, str) or not text.strip():
        return False
    return EXPLICIT_RUN.search(_normalize(text)) is not None


def operands(text):
    """Count the digit runs in the text ("1,2,3" counts three), the data a program would use."""
    return len(DIGITS.findall(text))


def beyond_calc(text):
    """True for computation one calc expression cannot express (no guards applied).

    A keyword alone never counts: each kind also needs the data it works on, so "The Matrix",
    "3 famous equations" or "my loan schedule in email" stay on the normal path. A schedule
    or compound-interest table also needs a request verb: a question about a schedule the
    user received ("what should I ask the bank about it?") is advice, not a computation.
    """
    count = numbers(text)
    given = operands(text)
    if _STATISTICS.search(text) and given >= 3:
        return True
    if _ALGEBRA.search(text) and MATH_EXPRESSION.search(text):
        return True
    if _SEQUENCES.search(text) and given >= 1:
        return True
    if _COMBINATORICS.search(text) and given >= 2:
        return True
    if _SIMULATION.search(text) and given >= 1:
        return True
    if _SCHEDULE.search(text) and given >= 2 and _TABLE_VERB.search(text):
        return True
    if _COMPOUND.search(text) and _PERIODIC.search(text) and _TABLE_VERB.search(text):
        return True
    if count >= 8 and _LIST_WORK.search(text):
        return True
    return count >= 3 and _CHART.search(text) is not None


def data_request(normalized):
    """True when a message asks for a result computed from data, not for an explanation.

    "Explain the trend and compute the total", "what is the difference between the highest
    and lowest revenue": the request verb wins over "explain" or "difference between".
    """
    if _MEANING.search(normalized):
        return False
    if _CHART.search(normalized):
        return True
    return _DATA_ASK.search(normalized) is not None and (
        _ANALYSIS.search(normalized) is not None
        or _EXTREMA.search(normalized) is not None
    )


def code_intent(text, *, data_attachments=0, creating=False):
    """Return True when the user's own latest message needs a program run."""
    if not isinstance(text, str) or not text.strip():
        return False
    normalized = _normalize(text)
    if EXPLICIT_RUN.search(normalized):
        return True
    if creating:
        return False
    if _CODE_TOPIC.search(normalized) and _CODE_QUESTION.search(normalized):
        return False
    if _HOW_TO.search(normalized):
        return False
    if arithmetic_expression(text) is not None:
        return False
    attached = type(data_attachments) is int and data_attachments > 0
    # With a data file attached, a request for a computed result is checked before the
    # definition guard, so "explain ... and compute ..." still offers code.run.
    if attached and data_request(normalized):
        return True
    if _DEFINITION.search(normalized):
        return False
    if attached and (_ANALYSIS.search(normalized) or _CHART.search(normalized)):
        return True
    return beyond_calc(normalized)


_TRIES = re.compile(
    r"(?<!\w)(?:chạy|chay|thực thi|thuc thi|thử|thu|run|execute|test|try)(?!\w)"
)


def may_run(text):
    """Whether a message on code has a word for running it; what it means is asked (CORE)."""
    if not isinstance(text, str):
        return False
    normalized = _normalize(text)
    return bool(_TRIES.search(normalized) and _CODE_TOPIC.search(normalized))


def chart_request(text):
    """True when the user's own message asks for a chart to be drawn (ADR-230 §19)."""
    if not isinstance(text, str):
        return False
    normalized = _normalize(text)
    if any(x.search(normalized) for x in (_HOW_TO, _DEFINITION, _TEXT_DIAGRAM)):
        return False
    return _CHART.search(normalized) is not None


# Attachment suffixes a program can analyse as data (ADR-209 §7.3). Tabular data only: a
# prose .txt upload (an essay, minutes) is read, not computed on.
CODE_DATA_SUFFIXES = frozenset({"csv", "xlsx", "json", "tsv"})
# An inline attachment is the file's text, so a binary xlsx only ever arrives kept.
INLINE_DATA_SUFFIXES = frozenset({"csv", "json", "tsv"})
INLINE_PREFIX = "inline-"
# The most inputs one turn lists and one program reads (code_sandbox.CodePolicy
# .max_input_files): every file a message may carry.
MAX_CODE_INPUTS = 10
STEM_CHARS = 96
# The sandbox (code_sandbox.input_name -> artifact_store.display_name) takes names of at most
# 255 UTF-8 bytes.
NAME_BYTES = 255
NAME_PUNCTUATION = frozenset(" -_.()+,")
RESERVED_STEM = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", re.IGNORECASE)


@dataclass(frozen=True)
class CodeInput:
    """One data file of this turn that code.run may read (ADR-209 §7.1).

    ``id`` is what the model writes in ``files``: the kept file's UUID text, or a host id
    ``inline-N`` for a text attachment sent inline. ``name`` is the file's name under
    /work/in (host-sanitized, unique in the list) and ``size`` its length in bytes. Only an
    inline input carries ``content``; it never reaches a prompt, a log or a repr.
    """

    id: str
    name: str
    size: int
    file_id: UUID | None = None
    content: bytes | None = field(default=None, repr=False)
    # The artifact store kind of a kept input: an upload ("files") or, in the files layout,
    # a file an earlier code.run of the same turn produced ("artifacts", ADR-222).
    kind: str = "files"
    # ADR-222 §12.7: True for a file from an earlier message (not this turn's attachment);
    # it only words the host outline's header and never takes part in equality.
    earlier: bool = field(default=False, compare=False)
    # The user's own name of the file in the data layout, which the model reads above its text.
    title: str = field(default="", compare=False)

    @property
    def inline(self):
        return self.file_id is None


def kept_suffix(name):
    """Return the suffix of a kept upload code.run may open: a data file or a long text file.

    For a log or source file too long for the prompt a program is one of the ways to reach the
    rest of it (ADR-202 D14); a short one is kept so that a later turn can open it (ADR-252).
    """
    if type(name) is str and "." in name:
        suffix = name.rsplit(".", 1)[1].lower()
        if suffix in PLAIN_TEXT_SUFFIXES:
            return suffix
    return data_suffix(name)


def data_suffix(name):
    """Return the lower-case suffix of a data file name a program can analyse, else None."""
    if type(name) is not str or "." not in name:
        return None
    suffix = name.rsplit(".", 1)[1].lower()
    return suffix if suffix in CODE_DATA_SUFFIXES else None


def utf8_head(text, limit):
    """Return the longest NFC prefix of ``text`` within ``limit`` UTF-8 bytes.

    The cut never splits a character, so the result always decodes.
    """
    head = text.encode("utf-8")[: max(limit, 0)].decode("utf-8", "ignore")
    head = unicodedata.normalize("NFC", head)
    while len(head.encode("utf-8")) > limit:
        head = unicodedata.normalize("NFC", head[:-1])
    return head


def work_name(name, suffix, position, limit=NAME_BYTES):
    """Return a plain /work/in name for an input: letters, digits and simple punctuation.

    Every other character becomes "_", so the name can carry no path, quote, bracket or
    control syntax into the sandbox or the host line that lists it. The stem keeps at most
    STEM_CHARS characters and the whole name, suffix included, at most ``limit`` UTF-8 bytes.
    """
    stem = unicodedata.normalize("NFC", name).rsplit(".", 1)[0]
    stem = "".join(
        character
        if character in NAME_PUNCTUATION or unicodedata.category(character)[0] in "LNM"
        else "_"
        for character in stem
    )
    stem = utf8_head(stem[:STEM_CHARS], limit - len(f".{suffix}".encode("utf-8")))
    stem = stem.strip(" .")
    if not stem:
        stem = f"input-{position}"
    if RESERVED_STEM.fullmatch(stem.split(".", 1)[0]):
        stem = "_" + stem
    return f"{stem}.{suffix}"


def unique_work_name(name, taken, limit=NAME_BYTES):
    """Return ``name`` or ``stem-2.suffix`` style names until one is free.

    The stem is shortened when needed so the numbered name stays within ``limit`` bytes.
    """
    if name not in taken:
        return name
    stem, suffix = name.rsplit(".", 1)
    number = 2
    while True:
        tail = f"-{number}.{suffix}"
        candidate = utf8_head(stem, limit - len(tail.encode("utf-8"))) + tail
        if candidate not in taken:
            return candidate
        number += 1


def code_inputs(attachments, kept=None, earlier=()):
    """Build this turn's code.run inputs from its attachments, in attachment order.

    Each attachment is an object with ``name``, ``content`` and ``file_id``. A kept file
    (``file_id`` set) with a ``kept_suffix`` is listed by its UUID; an inline
    text attachment whose suffix is in INLINE_DATA_SUFFIXES gets the id ``inline-N`` (N counts
    inline inputs from 1) and carries its UTF-8 bytes. ``kept``, when given, maps a file id to
    the store's ``(name, size)`` of the owner's kept file, or None when it is not the owner's
    file: such an id is left out. Without ``kept`` the attachment's name and text size are used.
    ``earlier`` are the ids of kept files of earlier messages, newest first; they follow the
    attachments and need ``kept``, whose third value is the store kind ("artifacts" for a
    file the assistant created).
    The same attachments always give the same list, so a request is reproducible.
    """
    inputs, seen, taken, inline = [], set(), set(), 0
    candidates = [(item, True) for item in attachments or ()]
    if kept is not None:
        candidates += [(identifier, False) for identifier in earlier or ()]
    for item, current in candidates:
        if len(inputs) >= MAX_CODE_INPUTS:
            break
        name = getattr(item, "name", None)
        file_id = getattr(item, "file_id", None) if current else item
        content = getattr(item, "content", None)
        kind = "files"
        suffix = data_suffix(name) if file_id is None else kept_suffix(name)
        if suffix is None and current:
            continue
        if file_id is not None:
            if not isinstance(file_id, UUID):
                try:
                    file_id = UUID(str(file_id))
                except ValueError:
                    continue
            if file_id in seen:
                continue
            if kept is not None:
                found = kept(file_id)
                if found is None:
                    continue
                stored, size, *kinds = found
                kind = kinds[0] if kinds else kind
                # The store's name decides: a kept pdf sent under a ".csv" name is no data.
                suffix = kept_suffix(stored)
                if suffix is None:
                    continue
                name = stored
            else:
                size = len(content.encode("utf-8")) if type(content) is str else 0
            seen.add(file_id)
            identifier, data = str(file_id), None
        else:
            if suffix not in INLINE_DATA_SUFFIXES or type(content) is not str:
                continue
            try:
                data = content.encode("utf-8")
            except UnicodeEncodeError:
                continue
            if not data:
                continue
            inline += 1
            identifier, size = f"{INLINE_PREFIX}{inline}", len(data)
        label = unique_work_name(work_name(name, suffix, len(inputs) + 1), taken)
        taken.add(label)
        inputs.append(
            CodeInput(
                identifier,
                label,
                int(size),
                file_id,
                data,
                kind,
                earlier=not current,
                title=name,
            )
        )
    return tuple(inputs)


# ADR-222: files a program may open when the user's files are its working directory. A
# PDF is listed too, although the sandbox venv has no PDF parser yet.
FILE_CODE_SUFFIXES = frozenset(
    {"docx", "pptx", "xlsx", "csv", "tsv", "json", "md", "txt", "pdf"}
)
# Text attachments sent inline (no kept file) that the files layout can still mount.
FILE_INLINE_SUFFIXES = frozenset({"csv", "json", "tsv", "md", "txt"})
# code_sandbox.FILES_LAYOUT_INPUTS and the CodePolicy byte caps, read without the sandbox.
MAX_FILE_CODE_INPUTS = 10
MAX_FILE_CODE_FILE_BYTES = 50 * 1024 * 1024
# All files one program run mounts together (fitting_inputs).
MAX_FILE_CODE_BYTES = 50 * 1024 * 1024
# A user's file is mounted under a name of at most this many UTF-8 bytes, suffix included,
# so the code.run description lists exactly the name the program opens and stays within
# the seal's description bound with ten files (tool_registry.file_code_description).
FILE_CODE_NAME_BYTES = 120


def file_suffix(name, code_files=False):
    """Return the lower-case suffix of a file the files layout mounts, else None.

    ``code_files`` admits code and other plain text files too. They are mounted only to be
    edited (ADR-252 §2.5): on any other turn such a file is read as text.
    """
    if type(name) is not str or "." not in name:
        return None
    suffix = name.rsplit(".", 1)[1].lower()
    if code_files and suffix in PLAIN_TEXT_SUFFIXES:
        return suffix
    return suffix if suffix in FILE_CODE_SUFFIXES else None


@dataclass(frozen=True)
class FileCodeInputs:
    """The files layout's inputs of one turn and the counts its audit line reports."""

    inputs: tuple = ()
    turn: int = 0
    conversation: int = 0
    refused: int = 0
    skipped: int = 0


def opened_to_edit(name, size, limit):
    """True for a file of an earlier message that is mounted only to be edited (ADR-252 §2.5).

    A code file, and any text file of at most ``limit`` bytes: the prompt holds such a text,
    so a question about it needs no files turn, which would take the web tools away.
    """
    suffix = file_suffix(name, code_files=True)
    if suffix is None or file_suffix(name) is None:
        return suffix is not None
    return suffix in FILE_INLINE_SUFFIXES and size <= limit


def file_code_inputs(attachments, conversation_ids=(), kept=None, code_files=False):
    """Build the files layout's inputs: this turn's attachments, then conversation files.

    ``conversation_ids`` are kept file ids from earlier turns, newest first. ``kept`` maps a
    file id to the store's ``(name, size)`` of the owner's kept file, or None when it is not
    the owner's (unknown, foreign or deleted): such an id is refused and counted. A third
    value is the store kind of a file the assistant created ("artifacts"). Without
    ``kept`` no kept file is listed. Duplicates, unsupported suffixes and files over the
    per-file cap (as much as the app keeps) are skipped. There is no cap on the total: an
    edit opens one of them, and a program run mounts what fits (``fitting_inputs``). At most
    MAX_FILE_CODE_INPUTS are listed, under names unique in the list. ``code_files`` as in
    ``file_suffix``.
    """
    inputs, seen, taken = [], set(), set()
    inline = turn = conversation = refused = skipped = 0
    candidates = [(item, True) for item in attachments or ()]
    candidates += [(identifier, False) for identifier in conversation_ids or ()]
    for item, current in candidates:
        if len(inputs) >= MAX_FILE_CODE_INPUTS:
            skipped += 1
            continue
        if current:
            name = getattr(item, "name", None)
            file_id = getattr(item, "file_id", None)
            content = getattr(item, "content", None)
        else:
            name, file_id, content = None, item, None
        data, kind = None, "files"
        if file_id is not None:
            if not isinstance(file_id, UUID):
                try:
                    file_id = UUID(str(file_id))
                except ValueError:
                    refused += 1
                    continue
            if file_id in seen:
                continue
            seen.add(file_id)
            found = kept(file_id) if kept is not None else None
            if found is None:
                refused += 1
                continue
            name, size, *stored = found
            kind = stored[0] if stored else "files"
            suffix = file_suffix(name, code_files)
            if suffix is None or type(size) is not int or size <= 0:
                skipped += 1
                continue
            identifier = str(file_id)
        else:
            suffix = file_suffix(name, code_files)
            if (
                suffix is None
                or suffix not in FILE_INLINE_SUFFIXES | PLAIN_TEXT_SUFFIXES
                or type(content) is not str
            ):
                skipped += 1
                continue
            try:
                data = content.encode("utf-8")
            except UnicodeEncodeError:
                skipped += 1
                continue
            if not data:
                skipped += 1
                continue
            inline += 1
            identifier, size = f"{INLINE_PREFIX}{inline}", len(data)
        if size > MAX_FILE_CODE_FILE_BYTES:
            skipped += 1
            continue
        label = unique_work_name(
            work_name(name, suffix, len(inputs) + 1, FILE_CODE_NAME_BYTES),
            taken,
            FILE_CODE_NAME_BYTES,
        )
        taken.add(label)
        inputs.append(
            CodeInput(
                identifier, label, int(size), file_id, data, kind, earlier=not current
            )
        )
        if current:
            turn += 1
        else:
            conversation += 1
    return FileCodeInputs(tuple(inputs), turn, conversation, refused, skipped)


def fitting_inputs(inputs, code="", said="", limit=MAX_FILE_CODE_BYTES):
    """Split the listed inputs into (those one run mounts together, those left out).

    Room goes first to the files the program (``code``) names, then to this turn's files,
    those the user's message (``said``) names and the rest; among equals the smaller file
    first, so one large file does not keep several small ones out. Both keep the listed order.
    """

    def rank(item):
        if item.name in code or item.id in code:
            place = 0
        elif not getattr(item, "earlier", False):
            place = 1
        else:
            place = 3 - (item.name.casefold() in said.casefold())
        return place, item.size

    fit, total = set(), 0
    for item in sorted(inputs, key=rank):
        if total + item.size <= limit:
            fit.add(item.id)
            total += item.size
    return (
        tuple(item for item in inputs if item.id in fit),
        tuple(item for item in inputs if item.id not in fit),
    )


def left_out_text(left):
    """The files a run could not mount beside the others, with their sizes, or ""."""
    if not left:
        return ""
    files = ", ".join(
        f"{json.dumps(item.name, ensure_ascii=False)} ({item.size} bytes)"
        for item in left
    )
    return f"Not mounted, too large to open beside the other files: {files}"


def produced_input(row, taken):
    """Return a files-layout input for an artifact an earlier code.run stored, or None.

    ``row`` is the store's manifest of that artifact and ``taken`` the names already listed;
    only suffixes the files layout mounts qualify. The file is mounted under its stored name,
    the name the program wrote and the observation shows (the store already accepted it as
    a plain display name, and the sandbox checks it again), so a later run re-opens it by
    that name. Only a name already listed gets a numbered plain name instead.
    """
    name = row.get("name") if isinstance(row, dict) else None
    suffix = file_suffix(name, code_files=True)
    size = row.get("size") if isinstance(row, dict) else None
    if suffix is None or type(size) is not int or size <= 0:
        return None
    try:
        file_id = UUID(str(row.get("id")))
    except ValueError:
        return None
    if name in taken or name != unicodedata.normalize("NFC", name):
        label = unique_work_name(work_name(name, suffix, len(taken) + 1), set(taken))
    else:
        label = name
    return CodeInput(str(file_id), label, size, file_id, None, "artifacts")
