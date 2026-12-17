"""Host guard against an answer that claims a file the turn never stored (ADR-222 §10).

r1 (§8.8, FP-01, FP-04): every output of a code.run turn was refused by the verifier, yet
the model answered "Đã hoàn thành" and named the refused file. The host does not let such a
claim stand: after a turn that ran code.run, ``file_claim_notice`` reads the final answer,
the code.run file outcomes and the stored artifacts, and returns a Vietnamese host notice
when the answer claims a file that does not exist. The route appends the notice to the
answer and sends it as an ``event: notice`` frame.

Detection is deliberately conservative and pure (no model call): it fires only on a turn
that ran code.run, and never on a sentence that says the creation failed. The notice names
refused outputs and their finite codes, never file content; audit lines carry counts only.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

NOTICE_CODE = "file_claim_unverified"
NOTICE_HEAD = "Thông báo của hệ thống:"
MAX_NAMED = 4
NAME_CHARS = 120
# Vietnamese text of the finite refusal reasons (generated_output.REASONS) and codes.
REASON_TEXT = {
    "duplicate_part_name": "gói tệp có tên phần (part) bị trùng",
    "active_content": "tệp có macro, đối tượng nhúng hoặc liên kết ngoài",
    "invalid_package": "tệp không phải gói Office hợp lệ",
    "formula_refused": "tệp có công thức không được phép",
    "file_type_mismatch": "nội dung tệp không khớp với đuôi tệp",
    "invalid_name": "tên tệp không hợp lệ",
    "verification_failed": "tệp không qua được bước kiểm tra",
}
CODE_TEXT = {
    "output_type_unsupported": "loại tệp này không được giữ",
    "output_too_large": "tệp vượt giới hạn kích thước",
    "output_verify_unavailable": "chưa kiểm tra được tệp",
    "output_verify_timeout": "kiểm tra tệp quá thời gian",
    "output_rejected": "tệp không qua được bước kiểm tra an toàn",
}
# Suffixes a program may write that the answer could name as "the file".
FILE_SUFFIXES = (
    "docx",
    "xlsx",
    "pptx",
    "pdf",
    "csv",
    "txt",
    "md",
    "json",
    "png",
    "jpg",
    "jpeg",
    "svg",
)
FILE_TOKEN = re.compile(
    r"([^\s\"'`“”‘’*<>|/\\()\[\]]+\.(?:" + "|".join(FILE_SUFFIXES) + r"))(?![\w])",
    re.IGNORECASE,
)
# Claims, on text folded to lower case ASCII (diacritics removed). Each needs a word edge.
# "đã lưu ý" (noted), "đã ghi nhớ/nhận/đè" and "đã xuất hiện" (appeared) are not file verbs.
CLAIM_PATTERNS = (
    r"da (?:tao|luu(?! y)|xuat(?! hien)|sua|chinh sua|cap nhat|them|chen|"
    r"ghi(?! nho| nhan| de)|nhan ban|hoan thanh|hoan tat|xong|xoa|doi|thay|di chuyen|"
    r"sao chep|san sang)",
    r"(?:tao|luu|xuat|sua|cap nhat|them) (?:xong|thanh cong)",
    r"san sang (?:de )?tai",
    r"(?:duoi day|day) la (?:tep|file|ban sao|tai lieu)",
    r"created|saved|generated|exported|updated|modified|edited|inserted|duplicated",
    r"added|completed|done|finished|wrote|written",
    r"(?:is|are) (?:now )?ready|ready (?:for|to) download",
    r"here is (?:the|your) (?:file|copy|document|workbook|presentation)",
)
CLAIM = re.compile(r"\b(?:" + "|".join(CLAIM_PATTERNS) + r")\b")
# A bare "Hoàn tất!", "Hoàn thành!" or "Xong rồi!" that opens a sentence is a claim too.
OPENING_CLAIM = re.compile(r"^(?:hoan tat|hoan thanh|xong)\b")
# Offers to download, counted apart: an offer of the original or of an input is no claim.
DOWNLOAD_CLAIM = re.compile(
    r"\b(?:(?:co the|hay|moi ban|ban) tai (?:ve|xuong)|tai (?:ve|xuong) (?:tai|o|tep|file|ban)"
    r"|(?:you can|to) download)\b"
)
ORIGINAL = re.compile(r"\b(?:ban goc|tep goc|file goc|original)\b")
# Completion words that claim no file by themselves ("Done reading", "Đã hoàn thành phần
# đọc"); they only count when the answer neither denies a file nor reports a failure.
COMPLETION = re.compile(
    r"^(?:da )?(?:hoan thanh|hoan tat|xong)$|^(?:completed|done|finished)$"
)
FILE_NOUN = re.compile(
    r"\b(?:tep|file|ban sao|tai lieu|bang tinh|ban trinh chieu|workbook|copy|document|"
    r"spreadsheet|presentation|deck)\b"
)
# A negation within three words before the claim makes it a denial.
NEGATION = re.compile(
    r"\b(?:khong|chua|chang|cha|not|never|no|cannot|cant|unable|failed|nothing|without)\b"
    r"|n't\b"
)
# A sentence that reports the failure is never a false claim.
FAILURE = re.compile(
    r"\b(?:bi tu choi|tu choi|khong thanh cong|that bai|bi loi|gap loi|khong duoc giu|"
    r"khong giu|khong the|khong tao duoc|chua tao duoc|khong luu duoc|chua luu duoc|"
    r"(?:khong|chua) duoc (?:tao|luu|giu|ghi)|"
    r"rejected|refused|failed|failure|could not|couldn't|unable|was not|were not|"
    r"wasn't|weren't|not kept|not created|not saved|errors?)\b"
)
# "không gặp lỗi", "without any error", "no errors": an error word that is negated.
ERROR_WORDS = frozenset({"bi loi", "gap loi", "error", "errors"})
ERROR_NEGATION = re.compile(r"\b(?:khong|chua|no|without|never|zero)\b")
# Rule B (code ran and wrote no output at all) also needs a strong claim of a made file:
# "đã tạo/lưu/xuất/ghi" right before a file noun (never "… trong tệp", a fact about a file),
# another editing verb with "tệp mới" (VN), a first-person or object-taking making verb with
# a file object (EN), or an offer to download a file. "5 tasks are completed in the file",
# "đã xuất hiện trong file" and "I've added up the column" never match.
STRONG_CLAIM = re.compile(
    r"\bda (?:tao|luu|xuat(?! hien)|ghi(?! de))(?: (?!trong\b|o\b)\w+){0,2} "
    r"(?:tep|file|ban sao|tai lieu|bang tinh (?:moi|excel))\b"
    r"|\bda (?:sua|chinh sua|cap nhat|them|chen|nhan ban|sao chep)\b.*"
    r"\b(?:tep|file|ban sao|tai lieu|bang tinh|workbook) moi\b"
    r"|\b(?:i|we|i've|we've|ive|weve)(?: have)?(?: \w+)? (?:created|saved|generated|"
    r"exported|wrote|written|updated|modified|edited|added|inserted|duplicated)"
    r"(?: \w+){0,3} (?:file|copy|document|workbook|spreadsheet|presentation|deck|"
    r"worksheet|sheet|slides?)s?\b"
    r"|\b(?:created|saved|generated|exported|updated|modified|edited|duplicated) "
    r"(?:the |a |an |your |this )?(?:new )?(?:file|copy|document|workbook|spreadsheet|"
    r"presentation|deck)\b"
    r"|\bhere(?: is|'s) (?:the|your) (?:\w+ )?(?:file|copy|document|workbook|"
    r"spreadsheet|presentation|deck)\b"
    r"|\b(?:tai (?:ve|xuong)|download)(?: \w+){0,3}? (?:tep|file|ban sao|tai lieu|"
    r"workbook|copy|document|spreadsheet|presentation|deck)\b(?! goc)"
)
# Quoted text (a slide title, a cell value) is file content, never the model's own claim.
QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'|“[^”]*”|‘[^’]*’|«[^»]*»")
# A sentence about a file made in an earlier turn is not a claim about this turn.
EARLIER = re.compile(
    r"\b(?:luot truoc|lan truoc|truoc do|hom qua|earlier|previous|previously|before)\b"
)
SENTENCE = re.compile(r"(?<=[.!?;:])\s+|\n+")
# A sentence that states no file was made this turn ("Không có tệp nào được lưu", "No file
# was created") tells the user the truth and is no claim. It never covers another sentence,
# and "không ghi đè tệp gốc" (did not overwrite) or "không xuất hiện lỗi" is no such denial.
DENY_VERB = r"(?:tao|luu|giu|ghi(?! de| nho| nhan)|xuat(?! hien))\b"
DENIES_FILE = re.compile(
    r"\b(?:khong|chua) co (?:tep|file|ban sao|tai lieu)(?: moi)?(?: nao)? (?:duoc |da )?"
    + DENY_VERB
    + r"|\b(?:tep|file|ban sao)(?: moi)? (?:chua|khong) (?:duoc |the )?"
    + DENY_VERB
    + r"|\bno (?:new |edited )?(?:file|copy|output|document)s? (?:was|were|has been|"
    r"have been|is|got) (?:created|saved|kept|produced|generated|written|stored)\b"
    r"(?! over| to (?:the |your )?original| into (?:the |your )?original)"
    r"|\bnothing (?:was|has been) (?:created|saved|kept|written|stored)\b"
    r"(?! over| to (?:the |your )?original| into (?:the |your )?original)"
)
# Suffixes a claim may name as a made file when the turn stored or refused other types:
# office documents and PDFs (a data.csv or docs.md cited as a source is not counted).
DOCUMENT_SUFFIXES = ("docx", "xlsx", "pptx", "pdf")


def fold(text):
    """Lower case, NFC, diacritics removed and đ as d: the form every pattern reads."""
    text = unicodedata.normalize("NFD", str(text).replace("đ", "d").replace("Đ", "D"))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    return " ".join(text.lower().split())


def fold_name(name):
    """A file name as the answer may write it: folded, quotes and dashes unified."""
    text = fold(name)
    for old, new in (("–", "-"), ("—", "-"), ("“", '"'), ("”", '"')):
        text = text.replace(old, new)
    return text


@dataclass(frozen=True)
class TurnFiles:
    """The code.run file outcomes of one turn: whether it ran, what it stored and refused."""

    ran: bool = False
    stored: tuple = ()
    rejected: tuple = ()  # (name, code, reason or None)
    inputs: tuple = ()


@dataclass(frozen=True)
class FileClaimNotice:
    """A host notice: its rule, the refused outputs it names and the Vietnamese text."""

    rule: str
    text: str
    rejected: tuple = field(default=())
    stored: tuple = field(default=())

    def event(self):
        """The ``event: notice`` payload the web renders (names bounded, finite codes)."""
        return {
            "kind": "host_notice",
            "code": NOTICE_CODE,
            "rule": self.rule,
            "rejected": [
                {"name": name[:NAME_CHARS], "code": code, "reason": reason}
                for name, code, reason in self.rejected[:MAX_NAMED]
            ],
            "stored": [name[:NAME_CHARS] for name in self.stored[:MAX_NAMED]],
            "text": self.text,
        }


def turn_files(observations, artifacts=(), inputs=()):
    """Collect the code.run outcomes of a turn from its observations and stored artifacts."""
    ran, stored, rejected = False, [], []
    for observation in observations or ():
        if getattr(observation, "tool", None) != "code.run":
            continue
        ran = True
        display = getattr(observation, "display", None)
        files = display.get("files") if isinstance(display, dict) else None
        for item in files or ():
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            if item.get("state") == "stored":
                stored.append(item["name"])
            else:
                rejected.append(
                    (
                        item["name"],
                        str(item.get("code") or "output_rejected"),
                        item.get("reason"),
                    )
                )
    for row in artifacts or ():
        name = row.get("name") if isinstance(row, dict) else None
        if isinstance(name, str) and name not in stored:
            stored.append(name)
    return TurnFiles(ran, tuple(stored), tuple(rejected), tuple(inputs))


def sentences(text):
    """Split an answer into sentences and lines (folded)."""
    return [
        part for part in (fold(item) for item in SENTENCE.split(text or "")) if part
    ]


def unquoted(sentence):
    """The sentence without its quoted spans (file content the answer cites)."""
    return " ".join(QUOTED.sub(" ", sentence).split())


def reports_failure_in(sentence):
    """True when a folded sentence reports a failure ("không gặp lỗi" is no failure)."""
    sentence = unquoted(sentence)
    for match in FAILURE.finditer(sentence):
        if match.group(0) in ERROR_WORDS:
            before = re.split(r"[,;:.!?]", sentence[: match.start()])[-1].split()[-3:]
            if any(ERROR_NEGATION.fullmatch(word) for word in before):
                continue
        return True
    return False


def denies(sentence):
    """True when a folded sentence states that no file was made."""
    return DENIES_FILE.search(unquoted(sentence)) is not None


def negated(sentence, start):
    """True when one of the three words before ``start`` negates the claim."""
    before = sentence[:start].split()[-3:]
    return any(NEGATION.search(word) for word in before)


def claim_matches(sentence, inputs=frozenset()):
    """The claim phrases of a folded sentence that are not negated (empty: no claim).

    A sentence reporting a failure claims nothing. An offer to download the original, or
    only the user's inputs by name, is no claim of a new file.
    """
    sentence = unquoted(sentence).lstrip("*_#>-•–— ")
    if reports_failure_in(sentence):
        return []
    found = []
    opening = OPENING_CLAIM.match(sentence)
    if opening:
        found.append(opening.group(0))
    for match in CLAIM.finditer(sentence):
        if not negated(sentence, match.start()):
            found.append(match.group(0))
    offers = [
        m for m in DOWNLOAD_CLAIM.finditer(sentence) if not negated(sentence, m.start())
    ]
    if offers:
        tokens = [token.strip(".,;:!?") for token in FILE_TOKEN.findall(sentence)]
        of_inputs = tokens and all(
            any(name.endswith(token) for name in inputs) for token in tokens
        )
        if not ORIGINAL.search(sentence) and not of_inputs:
            found.extend(match.group(0) for match in offers)
    return found


def claims(sentence, inputs=frozenset()):
    """True when a folded sentence affirms a file was made, saved or edited."""
    return bool(claim_matches(sentence, inputs))


def file_claim(sentence, inputs, refused):
    """True when a claim sentence is about a file, not only "done" or an edit in general.

    It names a refused output or a file that is not an input, strongly claims a made file,
    or puts a claim next to a file noun ("Đã lưu xong bản sao", "Tệp đã sẵn sàng").
    """
    matches = claim_matches(sentence, inputs)
    if not matches:
        return False
    text = unquoted(sentence)
    if any(named(sentence, name) for name in refused) or unknown_names(text, inputs):
        return True
    if STRONG_CLAIM.search(text):
        return True
    strong = [m for m in matches if not COMPLETION.match(m)]
    return bool(strong) and FILE_NOUN.search(text) is not None


def named(text, name):
    """True when the answer names ``name`` as a whole name (folded comparison)."""
    target = fold_name(name)
    if not target:
        return False
    pattern = r"(?<![\w.-])" + re.escape(target) + r"(?![\w])"
    return re.search(pattern, fold_name(text)) is not None


def unknown_names(sentence, known, suffixes=None):
    """File-like tokens of a claim sentence that match no known name (by folded suffix).

    With ``suffixes``, only tokens of those file types count.
    """
    found = []
    for token in FILE_TOKEN.findall(sentence):
        token = token.strip(".,;:!?")
        if suffixes is not None and token.rsplit(".", 1)[-1] not in suffixes:
            continue
        if not any(name.endswith(token) for name in known):
            found.append(token)
    return found


def reason_text(code, reason):
    """The Vietnamese words for one refusal."""
    if reason in REASON_TEXT:
        return REASON_TEXT[reason]
    return CODE_TEXT.get(code, "tệp không được giữ")


def describe(rejected):
    """'"a.pptx" (output_rejected: trùng tên part)' for at most MAX_NAMED refusals."""
    parts = []
    for name, code, reason in rejected[:MAX_NAMED]:
        label = f"{code}: {reason}" if reason else code
        parts.append(
            f"{json.dumps(name[:NAME_CHARS], ensure_ascii=False)} ({label}, "
            f"{reason_text(code, reason)})"
        )
    if len(rejected) > MAX_NAMED:
        parts.append(f"và {len(rejected) - MAX_NAMED} tệp khác")
    return ", ".join(parts)


def notice_text(rule, files):
    """The Vietnamese host notice for one rule."""
    retry = "Bạn có thể yêu cầu Aevra thử lại."
    if rule in {"claim_without_file", "named_rejected_only"}:
        if files.rejected:
            return (
                f"{NOTICE_HEAD} không có tệp nào được tạo trong lượt này. Tệp chương trình "
                f"ghi ra đã bị từ chối khi kiểm tra: {describe(files.rejected)}. {retry}"
            )
        return (
            f"{NOTICE_HEAD} không có tệp nào được tạo trong lượt này: chương trình không "
            f"lưu tệp nào. {retry}"
        )
    stored = ", ".join(
        json.dumps(name[:NAME_CHARS], ensure_ascii=False)
        for name in files.stored[:MAX_NAMED]
    )
    refused = f" Tệp bị từ chối: {describe(files.rejected)}." if files.rejected else ""
    return (
        f"{NOTICE_HEAD} tệp mà câu trả lời nhắc tới không được tạo trong lượt này.{refused} "
        f"Tệp đã lưu và tải về được: {stored}. {retry}"
    )


def file_claim_notice(answer, files):
    """Return a FileClaimNotice when the answer claims a file the turn did not store, else None.

    Rules (only on a turn that ran code.run). A sentence that states no file was made
    (DENIES_FILE) is no claim, but it never covers another sentence:
    - ``claim_without_file``: nothing was stored and, with outputs refused, a sentence
      affirms making, saving or editing (when the answer also denies a file or reports a
      failure, only a claim about a file counts, not a bare "Done"); with no output at all,
      a sentence strongly claims a made file (STRONG_CLAIM) or names a file that is not one
      of the user's inputs;
    - ``named_rejected_only``: nothing was stored and the answer names a refused output;
    - ``named_not_stored``: something was stored, but the answer names a refused output that
      was never stored, or a claim sentence about this turn names a document of a stored or
      refused type (or docx, xlsx, pptx, pdf) that is neither stored nor an input.
    """
    if not files.ran or not isinstance(answer, str) or not answer.strip():
        return None
    parts = sentences(answer)
    stored = {fold_name(name) for name in files.stored}
    inputs = frozenset(fold_name(name) for name in files.inputs)
    refused = [name for name, _, _ in files.rejected]
    rule = None
    if not files.stored:
        candidates = [
            part
            for part in parts
            if not denies(part) or any(named(part, name) for name in refused)
        ]
        claimed = [part for part in candidates if claims(part, inputs)]
        honest = any(denies(part) or reports_failure_in(part) for part in parts)
        if files.rejected and any(
            not honest or file_claim(part, inputs, refused) for part in claimed
        ):
            rule = "claim_without_file"
        elif any(
            not EARLIER.search(part)
            and (
                STRONG_CLAIM.search(unquoted(part))
                or unknown_names(unquoted(part), inputs)
            )
            for part in claimed
        ):
            rule = "claim_without_file"
        elif any(
            named(answer, name) and not reports_failure(answer, name)
            for name in refused
        ):
            rule = "named_rejected_only"
    else:
        refused_only = [name for name in refused if fold_name(name) not in stored]
        if any(
            named(answer, name) and not reports_failure(answer, name)
            for name in refused_only
        ):
            rule = "named_not_stored"
        else:
            known = stored | inputs | {fold_name(name) for name in refused}
            suffixes = {name.rsplit(".", 1)[-1] for name in known if "." in name}
            suffixes |= set(DOCUMENT_SUFFIXES)
            if any(
                unknown_names(unquoted(part), known, suffixes)
                for part in parts
                if not EARLIER.search(part) and claims(part, inputs)
            ):
                rule = "named_not_stored"
    if rule is None:
        return None
    return FileClaimNotice(rule, notice_text(rule, files), files.rejected, files.stored)


def reports_failure(answer, name):
    """True when every sentence naming ``name`` reports that it failed or was refused."""
    target = fold_name(name)
    mentions = [part for part in sentences(answer) if target in fold_name(part)]
    return bool(mentions) and all(
        reports_failure_in(part) or denies(part) for part in mentions
    )


def append_notice(answer, notice):
    """The answer followed by the host notice as its own paragraph."""
    body = (answer or "").rstrip()
    return f"{body}\n\n> {notice.text}" if body else notice.text
