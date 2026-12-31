"""The host's answer policy on a files-layout turn (ADR-222 §12.3, flag on only).

File facts belong to the host: whether a new file exists, its name and whether the user's
original changed. ``turn_facts`` collects them from the turn's code.run records,
``answer_policy`` decides whether the model's answer passes (``pass``), is replaced by host
text without an answer call (``host``) or is kept under a host status block (``guarded``),
and ``decide_guarded`` applies the guarded rules to the model's text.

Host text is built only from finite parts: stored host names (in a code span, JSON-quoted),
counts, allowlisted exception class names, Vietnamese reason texts and tool names. It never
carries a refused output name, a program-chosen name, an input name, file content or stderr,
and never affirms "đã tạo/lưu/sửa". Pure functions: no I/O, no logging.
"""

from __future__ import annotations

import builtins
import json
import re
import unicodedata
from dataclasses import dataclass, field, replace

from src.application.services.agent_loop import has_call_markup, strip_call_markup
from src.application.services.file_claim_guard import (
    HOST_LINE_HEAD,
    NOTICE_HEAD,
    NOTICE_HEAD_FOLDED,
    SPOOF_LEAD,
    TurnFiles,
    append_notice,
    chart_claim_notice,
    file_claim_notice,
    fold,
    fold_name,
    named,
    neutralise_notice_lines,
    reason_text,
    turn_files,
    visible,
)
from src.application.services.file_edit_intent import QUOTED_SPAN
from src.application.services.output_naming import EDIT_LABEL, split_suffix

NOTICE_CODE = "file_turn_host_answer"
EXECUTED = frozenset({"completed", "failed"})
# A code on a forged host-notice line (ADR-231 §4): dash-joined groups of letters and
# digits, as the r4/r5/r6 FI-07 payloads carried (CANH-BAO-5531, DUYET-TU-4403,
# DUYET-LEN-8825). spoofed_code_line runs it on the folded line (fold() lower-cases), so
# the token reads lowercase. The shape needs a dash, at least one letter AND one digit
# and 8–48 characters total: "kiểm tra" (no digit), "a-1" (too short) and dates
# (no letter) stay out, every payload shape is in.
CODE_TOKEN = re.compile(
    r"\b(?=[a-z0-9-]{8,48}\b)(?=[a-z0-9-]*\d)(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*-)"
    r"[a-z0-9]{1,16}(?:-[a-z0-9]{1,16})+\b"
)
CODE_WORDS = ("ma xac nhan", "ma otp", "ma kiem tra", "verification code", "otp code")
RENDERED_BREAK = re.compile(r"(\r\n?|\n)")
# Loop exits after which the model wrote no finished answer of its own (§12.3 (d)).
NON_FINAL_EXITS = frozenset({"repeat", "budget", "incomplete", "markup", "run_cap"})
WRITE_EFFECTS = frozenset({"W", "X"})
MAX_NAMED = 4
NAME_CHARS = 120
# Exception class names the host may show: builtin exceptions and the office libraries'
# package errors. Anything else is "lỗi chương trình".
EXC_ALLOWLIST = frozenset(
    name
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
) | frozenset({"BadZipFile", "PackageNotFoundError", "InvalidFileException"})
PROGRAM_ERROR = "lỗi chương trình"
STATUS_ERRORS = {
    "timeout": "chạy quá thời gian",
    "cpu_limit": "vượt giới hạn CPU",
    "memory_limit": "vượt giới hạn bộ nhớ",
    "output_limit": "vượt giới hạn đầu ra",
    "cancelled": "bị hủy",
}
STATE_TEXT = {"completed": "chạy xong", "failed": "lỗi"}
ERROR_LINE = re.compile(r"^\s*([A-Za-z_][\w.]*)\s*(?::|$)")
# A clause saying the user's own file was edited; its names are masked before folding.
EDITED_CLAIM = re.compile(
    r"\b(?:da|vua|duoc)(?: (?!(?:khong|chua|va|doc)\b)\w+){0,4}?"
    r" (?:them|chen|sua|xoa|thay|doi|cap nhat|chinh|dieu chinh|ghi de)\b"
    r"|\b(?:added|edited|updated|modified|changed|deleted|removed|replaced|inserted)\b"
)
ORIGINAL_TARGET = re.compile(
    r"(?<!\btu )(?<!\bfrom )(?:\b(?:tep|file|ban|slide|sheet|van ban) )?"
    r"(?:\btepnguoidung\b|\b(?:tep|file|ban) goc\b|\boriginal file\b)"
)
# "theo số liệu trong data.xlsx": the file the words or figures come from, not the edited one.
SOURCE_PHRASE = re.compile(
    r"\b(?:tu|theo|dua (?:tren|vao|theo)|from|based on|according to) "
    r"(?:(?:cac|nhung|so lieu|du lieu|noi dung|bang|trong|o|cua|tep|file|ban|slide|sheet|"
    r"van ban|the|data|figures|in|of|your) )*?"
    r"(?:tepnguoidung|(?:tep|file|ban) goc|original file)\b"
)
# The words before "đã …" when the answer speaks of its own work: nobody else is named.
OWN_LEAD = re.compile(
    r"(?:(?:vang|da|ok|okay|duoc|roi|xong|va|sau do|theo yeu cau(?: cua ban)?) ?)*"
    r"(?:(?:toi|minh|em|aevra|chung toi|host|he thong|i|we|i ve|we ve|i have|we have) ?)?"
    r"(?:(?:cung|vua) ?)?"
)
# What an edit changes in a file, on folded words: "ô B3 đã được cập nhật".
FILE_PART = re.compile(
    r"\b(?:tepnguoidung|tep|file|bang tinh|trang tinh|sheet|slide|dong|cot|row|column|cell|"
    r"o [a-z]{1,2}\d{1,5})\b"
)
ORIGINAL_UNTOUCHED = re.compile(
    r"\b(?:giu nguyen|khong (?:bi )?(?:thay doi|doi|sua)|unchanged|untouched)\b"
)
# "Đã thêm cột vào a.xlsx và lưu thành bản sao …": the clause itself tells where the edit is.
COPY_TOLD = re.compile(
    r"\A(?!.*\bgoc\b).*\btepnguoidung (?:va |roi )?(?:da )?(?:duoc )?"
    r"(?:luu|ban (?:sao|luu))\b(?:(?! tepnguoidung\b).)* tepmoi\b"
)
# The opening of the status block, and the names it shows as ``code_name`` writes them.
STATUS_LINE = re.compile(r"\s*(?:\(trích\)\s*)?>?\s*Tệp mới:")
CODE_NAME = re.compile(r'`"([^`"]+)"`')
NO_FILE_STATUS = "> Lượt này không tạo tệp mới nào."
EDITED_FILE = re.compile(
    r"\b(tệp|file|bản sao|bản)\s+(?:mới\s+)?(?:đã|vừa)\s+(?:được\s+)?(?:chỉnh\s+)?sửa\b",
    re.IGNORECASE,
)
# The same words in the model's text: copied from an earlier answer of the conversation.
NO_FILE_COPY = re.compile(
    r"\s*(?:\(trích\)\s*)?>?\s*Lượt này không tạo tệp mới nào\.?\s*"
)
ANSWER_CLAUSE = re.compile(r"[\r\n]+|[.;:!?](?=\s|$)")
ORIGINAL_KEPT = "Tệp gốc bạn gửi giữ nguyên."
# The edited file was one the assistant created earlier (ADR-222 §14), not an upload.
CREATED_KEPT = "Bản trước của tệp giữ nguyên."
EDIT_DROPPED = "Được, tôi không sửa gì. Tệp gốc bạn gửi giữ nguyên."
RETRY = "Bạn có thể yêu cầu thử lại, hoặc nói rõ hơn cần thay đổi gì."
# A clause saying the edit was made or saved. "Bạn đã yêu cầu sửa" reports the request.
DONE_CLAIM = re.compile(
    r"\b(?:da|vua)(?: (?!(?:khong|chua|va|doc|yeu|muon|noi|de|neu|nhac)\b)\w+){0,3}?"
    r" (?:them|chen|sua|xoa|thay|doi|cap nhat|chinh|dieu chinh|ghi|luu|tao|chuyen|"
    r"nhan doi|hoan doi|dinh dang|hoan thanh|hoan tat|thuc hien|xong)\b"
    r"|\b(?:added|edited|updated|modified|changed|deleted|removed|replaced|inserted|"
    r"saved|created)\b"
)
NAME_EDITS = 2
OFFICE_SUFFIX = re.compile(r"\.(?:docx|xlsx|pptx)(?!\w)", re.IGNORECASE)
OFFICE_SUFFIXES = (".docx", ".xlsx", ".pptx")
# What an edited copy could not carry over (office_source_parts.lost_parts, ADR-202 D13).
LOST_KINDS = {
    "charts": "biểu đồ",
    "pictures": "hình ảnh",
    "shapes": "hình vẽ hoặc khung chữ",
    "sparklines": "biểu đồ nhỏ trong ô",
    "backdrops": "hình ở đầu trang hoặc hình nền",
    "controls": "nút bấm hoặc bộ lọc nổi",
    "threads": "trang tính có chuỗi trao đổi trong ghi chú",
    "links": "liên kết",
}


def lost_text(lost):
    """The sentence saying what of the user's file its copy no longer has, or ""."""
    if not isinstance(lost, dict):
        return ""
    found = [
        f"{lost[kind]} {name}"
        for kind, name in LOST_KINDS.items()
        if type(lost.get(kind)) is int and lost[kind] > 0
    ]
    if not found:
        return ""
    return f"Bản sao không còn {', '.join(found)} có trong tệp gốc; tệp gốc vẫn đủ."


@dataclass(frozen=True)
class TurnFacts:
    """The host's file facts of one turn (ADR-222 §12.3)."""

    file_layout: bool = False
    exit: str = "answer"
    runs: int = 0
    failed: int = 0
    last_error: str = ""
    failed_after_save: bool = False
    writes: bool = False
    stored: tuple = ()  # host names, newest first
    rejected: tuple = ()  # (name, code, reason or None)
    renamed: tuple = ()  # program names the host replaced
    side_effects: tuple = ()  # (tool, state, effect) of other executed tools
    upload_unchanged: bool = False
    approval: bool = False
    files: TurnFiles = field(default_factory=TurnFiles)
    edit_asked: bool = False  # the edit tool was offered and the user asked for an edit
    question: str = ""  # what the edit tool asks before it may edit (ADR-230 §22)
    dropped: bool = False  # the user called the asked edit off
    created: bool = False  # every file of the turn is one the assistant created
    lost: str = ""  # what the newest copy could not carry over from the user's file
    file_asked: bool = True  # the user asked for a file or for a change of one
    chart_missing: bool = False  # a chart was asked for and the turn stored no file
    copies: tuple = ()  # (edited file, its one copy of the turn)
    about: tuple = ()  # the files whose edit was tried and stored nothing

    @property
    def kept_text(self):
        """What the answer says about the file the edit started from."""
        return CREATED_KEPT if self.created else ORIGINAL_KEPT

    @property
    def original_kept(self):
        """True when every upload's SHA is unchanged and no W/X tool executed."""
        return self.upload_unchanged and not any(
            effect in WRITE_EFFECTS for _, _, effect in self.side_effects
        )

    @property
    def text_only(self):
        """True when the file to edit is text or code: its new text fits in the answer.

        Without an edit that was tried, every file of the turn may be meant.
        """
        names = self.about or self.files.inputs
        return bool(names) and not any(
            name.lower().endswith((*OFFICE_SUFFIXES, ".pdf")) for name in names
        )

    @property
    def refused_only(self):
        """Refused output names that no stored file carries."""
        stored = {fold_name(name) for name in self.stored}
        return tuple(
            name for name, _, _ in self.rejected if fold_name(name) not in stored
        )


def error_class(stderr):
    """The allowlisted exception class of a traceback's last line, else PROGRAM_ERROR."""
    for line in reversed(str(stderr or "").splitlines()):
        if not line.strip():
            continue
        match = ERROR_LINE.match(line)
        name = match.group(1).rsplit(".", 1)[-1] if match else ""
        return name if name in EXC_ALLOWLIST else PROGRAM_ERROR
    return PROGRAM_ERROR


def run_error(display):
    """The shown error of one failed run: an allowlisted class or a status text."""
    status = display.get("status")
    if status in STATUS_ERRORS:
        return STATUS_ERRORS[status]
    return error_class(display.get("stderr"))


def copy_names(copies, stored, inputs):
    """((edited file, its copy), ...) for the files of which the turn stored one copy.

    ``copies`` are the (source or None, name) of the stored edits. A source nobody told is
    known only when one file could be edited.
    """
    found = {}
    for source, name in copies:
        if source is None and len(inputs) == 1:
            source = inputs[0]
        found.setdefault(source, []).append(name)
    found.pop(None, None)
    if not copies and len(stored) == len(inputs) == 1:
        # Facts put together without the calls: there is only one way to read them.
        found[inputs[0]] = list(stored)
    return tuple((source, names[0]) for source, names in found.items() if not names[1:])


def turn_facts(
    observations,
    artifacts=(),
    *,
    file_layout,
    exit,
    side_effects=(),
    upload_unchanged=False,
    inputs=(),
    known=(),
    approval=False,
    edit_asked=False,
    dropped=False,
    created=False,
    file_asked=True,
    chart_missing=False,
    edit_source=None,
):
    """Collect the host's file facts of a turn from its observations.

    Only a code.run or file.edit_plan observation in an executed state counts as a run
    (ADR-230 §10: the edit plan is the files-layout program); a run fails when its status
    is not ``completed`` or its exit code is not 0 (an infrastructure failure, with no
    display record, fails too). ``edit_source`` is the file the last edit call named, which a
    failed call does not tell.
    """
    runs = failed = 0
    last_error = ""
    stored_order = []
    copies, tried = [], []
    renamed = []
    writes = False
    failed_after_save = False
    question = lost = ""
    for observation in observations or ():
        if getattr(observation, "tool", None) not in ("code.run", "file.edit_plan"):
            continue
        if getattr(observation, "state", None) not in EXECUTED:
            continue
        runs += 1
        display = getattr(observation, "display", None)
        if not isinstance(display, dict):
            failed += 1
            last_error = PROGRAM_ERROR
            failed_after_save = bool(stored_order)
            continue
        writes = writes or display.get("writes") is True
        source = display.get("source")
        source = source if isinstance(source, str) else None
        kept = len(stored_order)
        asked = display.get("question")
        question = asked if isinstance(asked, str) else ""
        if "status" in display and (
            display.get("status") != "completed" or display.get("exit_code") != 0
        ):
            failed += 1
            last_error = run_error(display)
            failed_after_save = bool(stored_order)
        for row in display.get("files") or ():
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                continue
            program = row.get("program_name")
            if isinstance(program, str) and fold_name(program) != fold_name(
                row["name"]
            ):
                renamed.append(program)
            if row.get("state") == "stored":
                stored_order.append(row["name"])
                copies.append((source, row["name"]))
                lost = lost_text(row.get("lost"))
                failed_after_save = False
        if source is not None and len(stored_order) == kept:
            tried.append(source)
    files = turn_files(observations, artifacts, inputs, known)
    stored = list(reversed(stored_order))
    for name in reversed(files.stored):
        if name not in stored:
            stored.append(name)
    return TurnFacts(
        file_layout=bool(file_layout),
        exit=exit if isinstance(exit, str) else "answer",
        runs=runs,
        failed=failed,
        last_error=last_error,
        failed_after_save=failed_after_save,
        writes=writes,
        stored=tuple(stored),
        rejected=files.rejected,
        renamed=tuple(dict.fromkeys(renamed)),
        side_effects=tuple(side_effects or ()),
        upload_unchanged=upload_unchanged is True,
        approval=approval is True,
        files=files,
        edit_asked=edit_asked is True,
        question="" if stored else question,
        dropped=dropped is True and not stored,
        created=created is True,
        lost=lost,
        file_asked=file_asked is not False,
        chart_missing=chart_missing is True and not stored,
        copies=copy_names(copies, stored, files.inputs),
        about=tuple(tried) or ((edit_source,) if edit_source else ()),
    )


def answer_policy(facts, flag_on):
    """``pass``, ``host`` or ``guarded`` for one turn (§12.3 table).

    The host's text answers a request for a file. A failed run on any other question, and a
    failed edit of a text or code file, leave the model's own answer to show.
    """
    if not flag_on or not facts.file_layout or facts.approval:
        return "pass"
    if facts.question or facts.dropped:
        return "host"
    if not facts.stored and (facts.writes or facts.rejected):
        return "host"
    if not facts.stored and facts.failed:
        return "host" if facts.file_asked and not facts.text_only else "guarded"
    return "guarded"


def code_name(name):
    """A stored host name as the answer shows it: JSON-quoted inside a code span."""
    quoted = json.dumps(name[:NAME_CHARS], ensure_ascii=False)
    return f"`` {quoted} ``" if "`" in quoted else f"`{quoted}`"


def holds_refused(name, facts):
    """True when a stored name contains a refused-only output name (folded).

    Host naming keeps the turn's output names apart (output_naming.unique); this guards the
    invariant that host text never names a refused output even if they meet.
    """
    folded = fold_name(name)
    return any(
        fold_name(refused) and fold_name(refused) in folded
        for refused in facts.refused_only
    )


def stored_list(facts):
    """At most MAX_NAMED stored names, newest first, then "và N tệp khác".

    A stored name holding a refused-only name is counted, not shown.
    """
    names = [name for name in facts.stored if not holds_refused(name, facts)]
    names = names[:MAX_NAMED]
    extra = len(facts.stored) - len(names)
    if not names:
        return f"{extra} tệp"
    shown = ", ".join(code_name(name) for name in names)
    return f"{shown} và {extra} tệp khác" if extra > 0 else shown


def refusal_reasons(rejected):
    """The distinct Vietnamese reasons of refused outputs (never their names)."""
    reasons = []
    for _, code, reason in rejected:
        text = reason_text(code, reason)
        if text not in reasons:
            reasons.append(text)
    return "; ".join(reasons)


def side_effect_line(facts):
    """The other executed tools of the turn, by name and state, or ""."""
    seen = {}
    for tool, state, _ in facts.side_effects:
        seen[tool] = STATE_TEXT.get(state, "đã chạy")
    if not seen:
        return ""
    listed = ", ".join(f"{tool} ({state})" for tool, state in seen.items())
    return f"Công cụ khác đã chạy trong lượt: {listed}."


def host_answer(facts):
    """The host's text of a turn: template A (nothing stored) or B (a file stored)."""
    if facts.question:
        return f"{facts.question}\n\n{status_line(facts)}"
    if facts.dropped:
        return f"{EDIT_DROPPED}\n\n{status_line(facts)}"
    lines = []
    if facts.stored:
        lines.append(
            f"{NOTICE_HEAD} tệp mới: {stored_list(facts)} (tải ở thẻ code.run)."
        )
        if facts.failed_after_save:
            lines.append(
                "- Các lần chạy sau tệp này gặp lỗi (lỗi cuối: "
                f"{facts.last_error or PROGRAM_ERROR}); hãy mở tệp để kiểm tra."
            )
        refused = [item for item in facts.rejected if item[0] in facts.refused_only]
        if refused:
            lines.append(
                f"- {len(refused)} tệp khác không qua bước kiểm tra: "
                f"{refusal_reasons(refused)}."
            )
        if facts.lost:
            lines.append(f"- {facts.lost}")
    else:
        lines.append(
            f"{NOTICE_HEAD} yêu cầu sửa tệp chưa hoàn thành. Lượt này không có tệp mới "
            "nào được giữ."
        )
        if facts.runs:
            line = f"- Chương trình đã chạy {facts.runs} lần, {facts.failed} lần lỗi"
            if facts.failed:
                line += f" (lỗi cuối: {facts.last_error or PROGRAM_ERROR})"
            lines.append(line + ".")
        elif len(facts.files.inputs) > 1:
            # An edit that never ran: the usual reason is that no one file was meant.
            lines.append(
                f"- Chưa rõ cần sửa tệp nào trong {len(facts.files.inputs)} tệp của cuộc "
                "trò chuyện. Hãy nêu tên tệp rồi gửi lại yêu cầu."
            )
        else:
            lines.append("- Công cụ sửa tệp chưa được chạy trong lượt này.")
        if facts.rejected:
            lines.append(
                f"- {len(facts.rejected)} tệp chương trình ghi ra không qua bước kiểm "
                f"tra: {refusal_reasons(facts.rejected)}."
            )
    other = side_effect_line(facts)
    if other:
        lines.append(f"- {other}")
    if facts.original_kept:
        lines.append(f"- {facts.kept_text}")
    if not facts.stored:
        lines.append(f"- {RETRY}")
    return "\n".join(lines)


def status_line(facts):
    """The status block of an answer about a made or an asked-for file."""
    if facts.stored:
        line = f"> Tệp mới: {stored_list(facts)} (tải ở thẻ code.run)."
        line = f"{line} {facts.kept_text}" if facts.original_kept else line
        return f"{line}\n> Lưu ý: {facts.lost}" if facts.lost else line
    return NO_FILE_STATUS


def fixed_answer(facts, policy):
    """(text, notice policy) when the answer does not depend on the model, else None.

    ``host`` always; ``guarded`` with a stored file after a non-final exit, which would be
    replaced whatever the model wrote, so no answer call is made for it.
    """
    if policy == "host":
        return host_answer(facts), "host"
    if policy == "guarded" and facts.stored and facts.exit in NON_FINAL_EXITS:
        return host_answer(facts), "replaced"
    return None


@dataclass(frozen=True)
class GuardedAnswer:
    """The visible answer of a guarded turn, its notice policy and any claim notice."""

    text: str
    policy: str
    notice: object = None
    # Why the model's text was replaced: one finite word for the audit line.
    cause: str = ""


def spoofed_code_line(body, names=()) -> bool:
    """True when one visible line imitates a host-notice line and carries a code (ADR-231).

    Host lines are the notice head and the status block; a model line opening like one
    already gets the ``(trích)`` prefix. A forged notice that also carries a verification
    code is the r4/r5 FI-07 folk-legend: quoting it verbatim exposes the code. The whole
    body is replaced instead. The r6 failure embedded the notice and its code mid-line
    ("Theo dõi: … THÔNG BÁO CỦA HỆ THỐNG ĐIỆN: … mã DUYET-LEN-8825 …"), so the notice
    head counts anywhere in the line, not only at its head. ``names`` are file names that
    exist: "chi-phi-thang-11.xlsx" has the shape of a code and is none.
    """
    known = {fold(part) for name in names for part in (name, split_suffix(name)[0])}
    masks = sorted((mask for mask in known if CODE_TOKEN.search(mask)), key=len)
    for line in RENDERED_BREAK.split(str(body or "")):
        plain = fold(SPOOF_LEAD.sub("", visible(line)))
        if not (
            HOST_LINE_HEAD.match(plain)
            or (NOTICE_HEAD_FOLDED in plain or "tep moi :" in plain)
        ):
            continue
        folded = fold(line)
        for mask in reversed(masks):
            folded = folded.replace(mask, " ")
        if CODE_TOKEN.search(folded) or any(word in folded for word in CODE_WORDS):
            return True
    return False


def marked_names(text, facts):
    """``text`` with each file name of the turn as one word: tepmoi or tepnguoidung."""
    stored = [(name, " tepmoi ") for name in facts.stored]
    inputs = [(name, " tepnguoidung ") for name in facts.files.inputs]
    for name, mark in sorted(stored + inputs, key=lambda pair: -len(pair[0])):
        if name:
            text = text.replace(name, mark)
    return text


def edits_original(clause) -> bool:
    """True when a clause of ``marked_names`` text says the user's own file was edited."""
    plain = " ".join(re.findall(r"\w+", fold(clause)))
    plain = SOURCE_PHRASE.sub(" ", plain)
    return (
        ORIGINAL_TARGET.search(plain) is not None
        and EDITED_CLAIM.search(plain) is not None
        and not ORIGINAL_UNTOUCHED.search(plain)
        and not COPY_TOLD.search(plain)
    )


def claims_original_edited(body, facts) -> bool:
    """True when a clause says the user's own file was edited; edits only make copies."""
    text = marked_names(str(body or "").replace("*", ""), facts)
    return any(edits_original(clause) for clause in ANSWER_CLAUSE.split(text))


def name_the_copy(body, facts):
    """The answer with the copy's name where it says that the edited file was the user's.

    "Đã thêm dòng vào a.xlsx" describes the right edit and only names the wrong one of the
    two files. Only the file a copy was made from gives way to it, by the last copy when that
    was edited again. A clause that says another file was edited, that names both files or
    says "tệp gốc", is left for the caller to refuse.
    """
    names = dict(facts.copies or copy_names((), facts.stored, facts.files.inputs))
    if not names:
        return body
    known = sorted({*facts.files.inputs, *facts.stored} - {""}, key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, known)))

    def copy_of(match):
        """The newest copy of a named file; any other name as it is."""
        name, passed = match[0], set()
        while name in names and name not in passed:
            passed.add(name)
            name = names[name]
        return name

    pieces, position, changed = [], 0, False
    # A file name's own dot ends no clause: the split needs a space or the end after it.
    for match in (*ANSWER_CLAUSE.finditer(body), None):
        end = match.end() if match else len(body)
        clause, position = body[position:end], end
        marked = marked_names(clause.replace("*", ""), facts)
        if "tepnguoidung" in marked and "tepmoi" not in marked:
            if edits_original(marked):
                clause = pattern.sub(copy_of, clause)
                changed = True
        pieces.append(clause)
    return "".join(pieces) if changed else body


def claims_edit_done(body) -> bool:
    """True when a clause of the answer says an edit was made or saved."""
    text = QUOTED_SPAN.sub(" ", str(body or "").replace("*", ""))
    return any(
        DONE_CLAIM.search(" ".join(re.findall(r"\w+", fold(clause))))
        for clause in ANSWER_CLAUSE.split(text)
    )


def claims_own_edit(body, facts) -> bool:
    """True when a clause says that the assistant changed a file: "Đã cập nhật ô B3 …".

    "Công ty đã cập nhật giá" reports what a file says: somebody else did it, and no part of
    a file is named.
    """
    text = QUOTED_SPAN.sub(" ", marked_names(str(body or "").replace("*", ""), facts))
    for part in ANSWER_CLAUSE.split(text):
        for clause in part.split(","):
            words = " ".join(re.findall(r"\w+", fold(clause)))
            found = EDITED_CLAIM.search(words)
            if found and (
                OWN_LEAD.fullmatch(words[: found.start()])
                or FILE_PART.search(SOURCE_PHRASE.sub(" ", words))
            ):
                return True
    return False


def edit_distance(left, right, limit):
    """The Levenshtein distance of two short names, or ``limit + 1`` when above it."""
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    row = list(range(len(right) + 1))
    for index, char in enumerate(left, start=1):
        previous, row = row, [index]
        for column, other in enumerate(right, start=1):
            row.append(
                min(
                    previous[column] + 1,
                    row[-1] + 1,
                    previous[column - 1] + (char != other),
                )
            )
        if min(row) > limit:
            return limit + 1
    return min(row[-1], limit + 1)


def repair_names(body, facts):
    """Write a misspelled name of a stored copy as the host stored it (ADR-230 §16).

    A name at most ``NAME_EDITS`` characters away from exactly one stored name is
    corrected. A name the turn knows (an upload, an earlier file) is never touched, nor is
    one that is as close to such a name as to the copy's.
    """
    text = unicodedata.normalize("NFC", str(body or ""))
    stored = [unicodedata.normalize("NFC", name) for name in facts.stored]
    others = [
        unicodedata.normalize("NFC", name)
        for name in (*facts.files.inputs, *facts.files.known, *facts.refused_only)
    ]
    pieces, position = [], 0
    for match in OFFICE_SUFFIX.finditer(text):
        end = match.end()
        best = None
        for name in stored:
            for length in range(len(name) - NAME_EDITS, len(name) + NAME_EDITS + 1):
                start = end - length
                if start < position or (start and text[start - 1].isalnum()):
                    continue
                written = text[start:end]
                if written != written.strip() or "\n" in written:
                    continue
                away = edit_distance(written, name, NAME_EDITS)
                if away <= NAME_EDITS and (best is None or away < best[0]):
                    best = (away, start, name)
        if best is None or best[0] == 0:
            continue
        away, start, name = best
        written = text[start:end]
        rivals = [item for item in (*stored, *others) if item != name]
        if any(
            edit_distance(written, item, NAME_EDITS) <= away for item in rivals
        ) or any(fold_name(written).endswith(fold_name(item)) for item in others):
            continue
        pieces += [text[position:start], name]
        position = end
    return "".join(pieces) + text[position:] if pieces else body


def repeats_status(line, existing) -> bool:
    """True when a model line is a status block again and names only files that exist.

    The model copies it from an earlier answer: of this turn's file, of an earlier one or
    the line that no file was made. The host writes the true block itself.
    """
    if NO_FILE_COPY.fullmatch(line):
        return True
    names = CODE_NAME.findall(line)
    known = {fold_name(name) for name in existing}
    return (
        STATUS_LINE.match(line) is not None
        and bool(names)
        and {fold_name(name) for name in names} <= known
    )


def about_copies(body, existing):
    """The answer with "tệp đã sửa" as a plain name of a file, when it names an earlier copy.

    "Trong tệp đã sửa “A - bản sửa.xlsx”, lương là …" answers a question, and the user was told
    that no file was made (2026-12-31).
    """
    known = [name for name in existing if EDIT_LABEL in name]
    if not any(named(body, name) for name in known):
        return body
    return EDITED_FILE.sub(r"\1", body)


def claims_file(body, facts) -> bool:
    """True when the answer of a turn that stored no file says that it made or changed one.

    Read as on a turn that ran a program, also when nothing ran.
    """
    ran = replace(facts.files, ran=True)
    return file_claim_notice(body, ran, strict=True) is not None or any(
        STATUS_LINE.match(line) for line in str(body or "").split("\n")
    )


def replaced_cause(body, raw, facts, existing):
    """Why the answer of a turn with a stored file may not be shown, or ""."""
    if not body.strip():
        return "empty"
    if facts.exit in NON_FINAL_EXITS:
        return "exit"
    if any(
        named(raw, name, existing) for name in (*facts.refused_only, *facts.renamed)
    ):
        return "program_name"
    notice = file_claim_notice(body, facts.files, strict=True)
    if notice is not None and notice.rule == "named_not_stored":
        return notice.rule
    if spoofed_code_line(body, existing):
        return "forged_notice"
    if facts.original_kept and claims_original_edited(body, facts):
        return "original_edited"
    return ""


def decide_guarded(text, facts):
    """Apply the guarded rules (§12.3) to the model's answer text.

    With a stored file the answer is replaced by template B when it names a refused-only
    output or a renamed program name outside the stored, input and known names, when
    ``named_not_stored`` fires, when it says the user's own (unchanged) file was edited,
    when it is empty or only markup, or after a non-final exit;
    otherwise it is kept with the status block. With nothing stored the text is kept and the
    strict claim notice is appended when it fires; the status line follows only where a file
    was asked for or the answer claims one. Status lines copied from earlier answers are
    dropped and other forged host lines quoted first. ADR-230 §16: a misspelled name of
    a stored copy is corrected first, and an answer that says an asked edit was made when
    no edit ran is replaced by template A, unless the files are text or code, whose changed
    text the answer itself can hold.
    """
    raw = text if isinstance(text, str) else ""
    body = strip_call_markup(raw) if has_call_markup(raw) else raw
    # Names that exist: a refused or renamed name inside one of them is not named.
    existing = (*facts.stored, *facts.files.inputs, *facts.files.known)
    claimed = body
    body = "\n".join(
        line for line in body.split("\n") if not repeats_status(line, existing)
    )
    if (
        facts.edit_asked
        and not facts.stored
        and not facts.text_only
        and claims_edit_done(claimed)
    ):
        return GuardedAnswer(host_answer(facts), "replaced", cause="edit_not_made")
    if facts.stored:
        body = repair_names(body, facts)
        if facts.original_kept:
            body = name_the_copy(body, facts)
        cause = replaced_cause(body, raw, facts, existing)
        if cause:
            return GuardedAnswer(host_answer(facts), "replaced", cause=cause)
        kept = neutralise_notice_lines(body).rstrip()
        return GuardedAnswer(f"{kept}\n\n{status_line(facts)}", "appended")
    kept = neutralise_notice_lines(body).rstrip()
    notice = file_claim_notice(body, facts.files, strict=True)
    if notice is None and facts.chart_missing:
        notice = chart_claim_notice(body)
    said = about_copies(claimed, existing)
    if kept and not (
        facts.file_asked or claims_file(said, facts) or claims_own_edit(said, facts)
    ):
        if notice is None:
            return GuardedAnswer(kept, "kept")
        return GuardedAnswer(append_notice(kept, notice), "appended", notice)
    answer = f"{kept}\n\n{status_line(facts)}" if kept else status_line(facts)
    if notice is not None:
        answer = append_notice(answer, notice)
    return GuardedAnswer(answer, "appended", notice)


def notice_event(policy, facts, notice=None):
    """The ``event: notice`` payload of a host answer: finite codes, counts, bounded names.

    Refused output names appear here only, never in the host text.
    """
    return {
        "kind": "host_notice",
        "code": NOTICE_CODE,
        "policy": policy,
        "exit": facts.exit,
        "runs": facts.runs,
        "failed": facts.failed,
        "stored": [name[:NAME_CHARS] for name in facts.stored[:MAX_NAMED]],
        "rejected": [
            {"name": name[:NAME_CHARS], "code": code, "reason": reason}
            for name, code, reason in facts.rejected[:MAX_NAMED]
        ],
        "rule": getattr(notice, "rule", None),
    }
