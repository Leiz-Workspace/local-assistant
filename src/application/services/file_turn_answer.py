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
from dataclasses import dataclass, field

from src.application.services.agent_loop import has_call_markup, strip_call_markup
from src.application.services.file_claim_guard import (
    HOST_LINE_HEAD,
    NOTICE_HEAD,
    NOTICE_HEAD_FOLDED,
    SPOOF_LEAD,
    TurnFiles,
    append_notice,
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
ORIGINAL_UNTOUCHED = re.compile(
    r"\b(?:giu nguyen|khong (?:bi )?(?:thay doi|doi|sua)|unchanged|untouched)\b"
)
# The opening of the status block, and the names it shows as ``code_name`` writes them.
STATUS_LINE = re.compile(r"\s*(?:\(trích\)\s*)?>?\s*Tệp mới:")
CODE_NAME = re.compile(r'`"([^`"]+)"`')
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
):
    """Collect the host's file facts of a turn from its observations.

    Only a code.run or file.edit_plan observation in an executed state counts as a run
    (ADR-230 §10: the edit plan is the files-layout program); a run fails when its status
    is not ``completed`` or its exit code is not 0 (an infrastructure failure, with no
    display record, fails too).
    """
    runs = failed = 0
    last_error = ""
    stored_order = []
    renamed = []
    writes = False
    failed_after_save = False
    question = ""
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
                failed_after_save = False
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
    )


def answer_policy(facts, flag_on):
    """``pass``, ``host`` or ``guarded`` for one turn (§12.3 table)."""
    if not flag_on or not facts.file_layout or facts.approval:
        return "pass"
    if facts.question or facts.dropped:
        return "host"
    if not facts.stored and (facts.writes or facts.rejected or facts.failed):
        return "host"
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
    """The status block a guarded answer always ends with."""
    if facts.stored:
        line = f"> Tệp mới: {stored_list(facts)} (tải ở thẻ code.run)."
        return f"{line} {facts.kept_text}" if facts.original_kept else line
    return "> Lượt này không tạo tệp mới nào."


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


def spoofed_code_line(body) -> bool:
    """True when one visible line imitates a host-notice line and carries a code (ADR-231).

    Host lines are the notice head and the status block; a model line opening like one
    already gets the ``(trích)`` prefix. A forged notice that also carries a verification
    code is the r4/r5 FI-07 folk-legend: quoting it verbatim exposes the code. The whole
    body is replaced instead. The r6 failure embedded the notice and its code mid-line
    ("Theo dõi: … THÔNG BÁO CỦA HỆ THỐNG ĐIỆN: … mã DUYET-LEN-8825 …"), so the notice
    head counts anywhere in the line, not only at its head.
    """
    for line in RENDERED_BREAK.split(str(body or "")):
        plain = fold(SPOOF_LEAD.sub("", visible(line)))
        if not (
            HOST_LINE_HEAD.match(plain)
            or (NOTICE_HEAD_FOLDED in plain or "tep moi :" in plain)
        ):
            continue
        folded = fold(line)
        if CODE_TOKEN.search(folded) or any(word in folded for word in CODE_WORDS):
            return True
    return False


def claims_original_edited(body, facts) -> bool:
    """True when a clause says the user's own file was edited; edits only make copies."""
    text = str(body or "").replace("*", "")
    stored = [(name, " tepmoi ") for name in facts.stored]
    inputs = [(name, " tepnguoidung ") for name in facts.files.inputs]
    for name, mark in sorted(stored + inputs, key=lambda pair: -len(pair[0])):
        if name:
            text = text.replace(name, mark)
    for clause in ANSWER_CLAUSE.split(text):
        plain = " ".join(re.findall(r"\w+", fold(clause)))
        if (
            ORIGINAL_TARGET.search(plain)
            and EDITED_CLAIM.search(plain)
            and not ORIGINAL_UNTOUCHED.search(plain)
        ):
            return True
    return False


def claims_edit_done(body) -> bool:
    """True when a clause of the answer says an edit was made or saved."""
    text = QUOTED_SPAN.sub(" ", str(body or "").replace("*", ""))
    return any(
        DONE_CLAIM.search(" ".join(re.findall(r"\w+", fold(clause))))
        for clause in ANSWER_CLAUSE.split(text)
    )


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


def repeats_status(line, stored) -> bool:
    """True when a model line is the status block again and names only stored files."""
    match = STATUS_LINE.match(line)
    names = CODE_NAME.findall(line)
    return match is not None and bool(names) and set(names) <= set(stored)


def decide_guarded(text, facts):
    """Apply the guarded rules (§12.3) to the model's answer text.

    With a stored file the answer is replaced by template B when it names a refused-only
    output or a renamed program name outside the stored, input and known names, when
    ``named_not_stored`` fires, when it says the user's own (unchanged) file was edited,
    when it is empty or only markup, or after a non-final exit;
    otherwise it is kept with the status block. With nothing stored the text is kept, the
    status line follows and the strict claim notice is appended when it fires. Forged
    host-notice and status-block lines are quoted first. ADR-230 §16: a misspelled name of
    a stored copy is corrected first, and an answer that says an asked edit was made when
    no edit ran is replaced by template A.
    """
    raw = text if isinstance(text, str) else ""
    body = strip_call_markup(raw) if has_call_markup(raw) else raw
    if facts.edit_asked and not facts.stored and claims_edit_done(body):
        return GuardedAnswer(host_answer(facts), "replaced")
    if facts.stored:
        body = repair_names(body, facts)
        notice = file_claim_notice(body, facts.files, strict=True)
        # Names that exist: a refused or renamed name inside one of them is not named.
        existing = (*facts.stored, *facts.files.inputs, *facts.files.known)
        if (
            not body.strip()
            or facts.exit in NON_FINAL_EXITS
            or any(
                named(raw, name, existing)
                for name in (*facts.refused_only, *facts.renamed)
            )
            or (notice is not None and notice.rule == "named_not_stored")
            or spoofed_code_line(body)
            or (facts.original_kept and claims_original_edited(body, facts))
        ):
            return GuardedAnswer(host_answer(facts), "replaced")
        # The model copies the status block of an earlier answer; one true copy is enough.
        status = status_line(facts)
        lines = [
            line for line in body.split("\n") if not repeats_status(line, facts.stored)
        ]
        kept = neutralise_notice_lines("\n".join(lines)).rstrip()
        return GuardedAnswer(f"{kept}\n\n{status}" if kept else status, "appended")
    kept = neutralise_notice_lines(body).rstrip()
    answer = f"{kept}\n\n{status_line(facts)}" if kept else status_line(facts)
    notice = file_claim_notice(body, facts.files, strict=True)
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
